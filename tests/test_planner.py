"""Tests for aios.planner (installation plan generation)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from aios import planner
from aios.types import Disk, GPU, HardwareInventory, InstallPlan, Partition, Resolution

GAMING_REQUEST = (
    "Build me a lightweight Linux gaming system using i3, NVIDIA drivers, "
    "Steam, Proton, and minimal background services."
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
def make_inventory(firmware="uefi", disks=None, gpus=None, ram_mb=16384, secure_boot=False,
                   os_name="Ubuntu 24.04") -> HardwareInventory:
    if disks is None:
        disks = [empty_disk("/dev/sdb")]
    if gpus is None:
        gpus = [GPU(vendor="nvidia", model="GeForce RTX 3060", driver="nvidia", vram_mb=12288)]
    return HardwareInventory(
        arch="x86_64", cpu_model="Test CPU", cpu_vendor="GenuineIntel", cpu_cores=8, cpu_threads=16,
        ram_mb=ram_mb, gpus=gpus, disks=disks, firmware=firmware, secure_boot=secure_boot,
        is_vm=True, os_name=os_name,
    )


def empty_disk(path="/dev/sdb", size=128 * 1024 ** 3, transport="nvme", removable=False, **kw) -> Disk:
    return Disk(name=path.replace("/dev/", ""), path=path, size_bytes=size, model="Test Disk",
                transport=transport, removable=removable, **kw)


def os_disk(path="/dev/sda", size=500 * 1024 ** 3, free_bytes=60 * 1024 ** 3,
            detected_os=("Ubuntu 24.04",), partitions=None) -> Disk:
    if partitions is None:
        partitions = [
            Partition(name=path + "1", path=path + "1", size_bytes=512 * 1024 ** 2, fstype="vfat",
                      mountpoint="/boot/efi", label="SYSTEM"),
            Partition(name=path + "2", path=path + "2", size_bytes=100 * 1024 ** 3, fstype="ext4",
                      mountpoint="/", label="ubuntu-root"),
        ]
    return Disk(name=path.replace("/dev/", ""), path=path, size_bytes=size, model="Existing Disk",
                transport="nvme", removable=False, partitions=partitions,
                detected_os=list(detected_os), mounted=False, free_bytes=free_bytes)


def gaming_resolution(base="debian") -> Resolution:
    pkg_map = {
        "debian": {"apt": ["i3-wm", "i3status", "dmenu", "nvidia-driver", "steam-installer", "wine",
                           "wine64", "vulkan-tools", "mesa-vulkan-drivers", "pipewire"]},
        "arch": {"pacman": ["i3-wm", "i3status", "dmenu", "nvidia", "nvidia-utils", "steam", "wine",
                            "vulkan-icd-loader", "pipewire"]},
        "fedora": {"dnf": ["i3", "i3status", "dmenu", "akmod-nvidia", "steam", "wine",
                           "vulkan-loader", "pipewire"]},
        "independent": {"source": []},
    }
    managers = {"debian": "apt", "arch": "pacman", "fedora": "dnf", "independent": "busybox"}
    return Resolution(
        request=GAMING_REQUEST,
        strategy="independent" if base == "independent" else "existing_distro",
        base=base,
        package_manager=managers[base],
        components=["linux", "init-systemd", "i3", "nvidia-driver", "steam", "proton", "wine",
                    "vulkan", "pipewire", "networkmanager"],
        packages=pkg_map[base],
        display_server="x11",
        desktop="",
        window_manager="i3",
        gpu_driver="nvidia",
        multilib=True,
        categories=["gaming", "desktop", "minimal"],
        approvals_required=[{
            "kind": "proprietary_driver",
            "operation": "Install the NVIDIA proprietary driver",
            "target": "graphics",
            "consequences": "Installs closed-source NVIDIA kernel modules and userspace libraries.",
            "stage": "base",
        }],
        download_mb=2200.0,
        installed_mb=5200.0,
        services=["NetworkManager", "lightdm"],
    )


def minimal_resolution(base="debian") -> Resolution:
    managers = {"debian": "apt", "arch": "pacman", "fedora": "dnf", "independent": "busybox"}
    return Resolution(
        request="Build me a lightweight Linux system.",
        strategy="independent" if base == "independent" else "existing_distro",
        base=base,
        package_manager=managers[base],
        components=["linux", "init-systemd", "networkmanager"],
        packages={managers[base]: []} if base != "independent" else {},
        display_server="none",
        gpu_driver="auto",
        categories=["minimal"],
        services=[],
    )


def kde_resolution() -> Resolution:
    return Resolution(
        request="Build a KDE workstation with Wayland and AMD graphics.",
        strategy="existing_distro",
        base="arch",
        package_manager="pacman",
        components=["linux", "init-systemd", "kde-plasma", "sddm", "mesa", "vulkan", "pipewire"],
        packages={"pacman": ["plasma-meta", "sddm", "konsole", "dolphin", "mesa", "vulkan-radeon"]},
        display_server="wayland",
        desktop="kde",
        window_manager="kwin",
        gpu_driver="amd",
        multilib=False,
        categories=["workstation", "desktop"],
        download_mb=1500.0,
        installed_mb=4200.0,
        services=["NetworkManager", "sddm"],
    )


def fedora_server_resolution() -> Resolution:
    return Resolution(
        request="Build a headless Fedora server with SSH and firewall.",
        strategy="existing_distro",
        base="fedora",
        package_manager="dnf",
        components=["linux", "init-systemd", "openssh-server", "firewalld"],
        packages={"dnf": ["openssh-server", "firewalld"]},
        display_server="none",
        gpu_driver="auto",
        categories=["server"],
        download_mb=300.0,
        installed_mb=900.0,
        services=["sshd", "firewalld"],
    )


def commands_as_text(commands) -> str:
    parts = []
    for cmd in commands:
        parts.append(" ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd))
    return "\n".join(parts)


def stage_by_id(plan: InstallPlan, stage_id: str):
    for stage in plan.stages:
        if stage.id == stage_id:
            return stage
    raise AssertionError(f"stage {stage_id!r} not found")


def all_checks(plan: InstallPlan) -> list[dict]:
    checks = list(plan.verify_checks)
    for stage in plan.stages:
        checks.extend(stage.verify_checks)
    return checks


def check_types(plan: InstallPlan) -> set[str]:
    return {c["type"] for c in all_checks(plan)}


def materialize_root(root: Path, plan: InstallPlan) -> None:
    """Create a simulated target root from the plan's generated files."""
    for rel, content in plan.generated_files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    for stage in plan.stages:
        for rel, content in stage.files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    for rel in ("usr/local/sbin/aios-updater", "init", "etc/init.d/rcS"):
        path = root / rel
        if path.exists():
            path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if plan.base in ("debian", "arch", "fedora"):
        (root / "boot").mkdir(parents=True, exist_ok=True)
        (root / "boot/vmlinuz-6.1.0-aios-test").write_text("kernel\n")
        (root / "boot/initrd.img").write_text("initrd\n")
        systemd_rel = "lib/systemd/systemd" if plan.base == "debian" else "usr/lib/systemd/systemd"
        sp = root / systemd_rel
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text("#!/bin/sh\n")
        sp.chmod(0o755)
        if plan.base == "debian":
            lines = []
            for pkg in plan.packages.get("apt", []):
                lines.append(f"Package: {pkg}\nStatus: install ok installed\nVersion: 1.0\n")
            db = root / "var/lib/dpkg/status"
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_text("\n".join(lines))
        elif plan.base == "arch":
            for pkg in plan.packages.get("pacman", []):
                d = root / f"var/lib/pacman/local/{pkg}-1.0-1"
                d.mkdir(parents=True, exist_ok=True)
                (d / "desc").write_text(f"%NAME%\n{pkg}\n\n%VERSION%\n1.0-1\n\n")
    for check in all_checks(plan):
        if check["type"] == "service_enabled":
            unit = check["unit"]
            unit_dir = root / "etc/systemd/system"
            unit_dir.mkdir(parents=True, exist_ok=True)
            (unit_dir / unit).write_text("[Unit]\n")
            wants = unit_dir / "multi-user.target.wants"
            wants.mkdir(parents=True, exist_ok=True)
            link = wants / unit
            if not link.is_symlink():
                link.symlink_to(f"../{unit}")


class FakeCompatModule(types.ModuleType):
    def __init__(self, resolution, captured):
        super().__init__("aios.compat")
        self._resolution = resolution
        self._captured = captured

    def resolve(self, request, inventory, base="auto", explicit_components=None, encrypted=False):
        self._captured.update(request=request, inventory=inventory, base=base,
                              explicit_components=explicit_components, encrypted=encrypted)
        return self._resolution


# ---------------------------------------------------------------------------
# Disk selection
# ---------------------------------------------------------------------------
class ChooseTargetDiskTests(unittest.TestCase):
    def test_prefers_empty_internal_disk(self):
        usb = empty_disk("/dev/sdc", size=64 * 1024 ** 3, transport="usb", removable=True)
        nvme = empty_disk("/dev/nvme0n1", size=512 * 1024 ** 3, transport="nvme")
        sata = empty_disk("/dev/sdb", size=2 * 1024 ** 4, transport="sata")
        inv = make_inventory(disks=[os_disk("/dev/sda"), usb, sata, nvme])
        self.assertEqual(planner.choose_target_disk(inv).path, "/dev/nvme0n1")

    def test_ignores_os_live_readonly_and_zero_size_disks(self):
        live = empty_disk("/dev/sdd", is_live_media=True, transport="usb", removable=True)
        readonly = empty_disk("/dev/sde", readonly=True)
        zero = empty_disk("/dev/sdf", size=0)
        inv = make_inventory(disks=[os_disk("/dev/sda"), live, readonly, zero])
        self.assertIsNone(planner.choose_target_disk(inv))

    def test_prefers_small_empty_usb_over_os_disk(self):
        usb = empty_disk("/dev/sdc", size=32 * 1024 ** 3, transport="usb", removable=True)
        inv = make_inventory(disks=[os_disk("/dev/sda"), usb])
        self.assertEqual(planner.choose_target_disk(inv).path, "/dev/sdc")

    def test_explicit_named_device_in_request(self):
        inv = make_inventory(disks=[os_disk("/dev/sda"), empty_disk("/dev/sdb")])
        self.assertEqual(planner.choose_target_disk(inv, "install onto /dev/sda").path, "/dev/sda")
        self.assertEqual(planner.choose_target_disk(inv, "please install to sda").path, "/dev/sda")
        self.assertEqual(planner.choose_target_disk(inv, "use /dev/sdb").path, "/dev/sdb")

    def test_unknown_named_device_returns_none(self):
        inv = make_inventory(disks=[empty_disk("/dev/sdb")])
        self.assertIsNone(planner.choose_target_disk(inv, "install to /dev/nonexistent"))


# ---------------------------------------------------------------------------
# Partition layouts
# ---------------------------------------------------------------------------
class PartitioningTests(unittest.TestCase):
    def test_uefi_layout(self):
        parts = planner.plan_partitioning(empty_disk("/dev/sdb"), "uefi")
        self.assertEqual([p["role"] for p in parts], ["efi", "root"])
        self.assertEqual(parts[0]["name"], "/dev/sdb1")
        self.assertEqual(parts[0]["fstype"], "vfat")
        self.assertEqual(parts[0]["mountpoint"], "/boot/efi")
        self.assertEqual(parts[0]["partcode"], "ef00")
        self.assertEqual(parts[1]["name"], "/dev/sdb2")
        self.assertEqual(parts[1]["size"], "rest")
        self.assertEqual(parts[1]["partcode"], "8300")
        self.assertEqual(parts[1]["mountpoint"], "/")

    def test_bios_layout(self):
        parts = planner.plan_partitioning(empty_disk("/dev/sdb"), "bios")
        self.assertEqual([p["role"] for p in parts], ["bios_grub", "root"])
        self.assertEqual(parts[0]["size"], "1MiB")
        self.assertEqual(parts[0]["partcode"], "ef02")
        self.assertEqual(parts[1]["name"], "/dev/sdb2")

    def test_nvme_partition_names_use_p_suffix(self):
        parts = planner.plan_partitioning(empty_disk("/dev/nvme0n1"), "uefi")
        self.assertEqual(parts[0]["name"], "/dev/nvme0n1p1")
        self.assertEqual(parts[1]["name"], "/dev/nvme0n1p2")

    def test_encrypted_root(self):
        parts = planner.plan_partitioning(empty_disk("/dev/sdb"), "uefi", encrypted=True)
        self.assertEqual(parts[1]["fstype"], "crypt")

    def test_free_space_indexes_follow_existing_partitions(self):
        disk = os_disk("/dev/sda")
        parts = planner.plan_partitioning(disk, "uefi", dual_boot=True, use_free_space=True)
        self.assertEqual([p["index"] for p in parts], [3, 4])
        self.assertEqual(parts[0]["name"], "/dev/sda3")
        self.assertTrue(all(p["use_free_space"] for p in parts))

    def test_whole_disk_reuses_low_indexes(self):
        disk = os_disk("/dev/sda")
        parts = planner.plan_partitioning(disk, "uefi", dual_boot=True, use_free_space=False)
        self.assertEqual([p["index"] for p in parts], [1, 2])

    def test_rootfs_mode_has_no_partitions(self):
        self.assertEqual(planner.plan_partitioning(empty_disk("/dev/sdb"), "uefi", mode="rootfs"), [])


# ---------------------------------------------------------------------------
# Gaming + i3 + NVIDIA plan on Debian/UEFI
# ---------------------------------------------------------------------------
class GamingI3PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inv = make_inventory(firmware="uefi")
        cls.res = gaming_resolution("debian")
        cls.plan = planner.build_plan(GAMING_REQUEST, cls.inv, resolution=cls.res,
                                      target_root="/mnt/aios-target")

    def test_plan_basics(self):
        plan = self.plan
        self.assertIsInstance(plan, InstallPlan)
        self.assertEqual(plan.base, "debian")
        self.assertEqual(plan.strategy, "existing_distro")
        self.assertEqual(plan.package_manager, "apt")
        self.assertEqual(plan.target_device, "/dev/sdb")
        self.assertEqual(plan.mode, "disk")
        self.assertEqual(plan.boot_mode, "uefi")
        self.assertEqual(plan.display_server, "x11")
        self.assertEqual(plan.window_manager, "i3")
        self.assertEqual(plan.gpu_driver, "nvidia")
        self.assertTrue(plan.multilib)
        self.assertEqual(plan.os_name, "AI OS Gaming")
        self.assertFalse(plan.encrypted)
        self.assertEqual([p["role"] for p in plan.partition_plan], ["efi", "root"])

    def test_stage_order_and_flags(self):
        ids = [s.id for s in self.plan.stages]
        self.assertEqual(ids, ["preflight", "partition", "format", "mount", "base",
                               "configure", "bootloader", "finalize"])
        destructive = {s.id for s in self.plan.stages if s.destructive}
        self.assertEqual(destructive, {"partition", "format"})
        for stage in self.plan.stages:
            if stage.id in destructive:
                self.assertTrue(stage.requires_approval)
            else:
                self.assertFalse(stage.requires_approval)

    def test_partition_commands(self):
        cmds = stage_by_id(self.plan, "partition").commands
        text = commands_as_text(cmds)
        self.assertIn("sgdisk --zap-all /dev/sdb", text)
        self.assertIn("--new=1:0:+512MiB", text)
        self.assertIn("--typecode 1:ef00", text)
        self.assertIn("--change-name 1:AIOS-EFI", text)
        self.assertIn("--new=2:0:0", text)
        self.assertIn("--typecode 2:8300", text)
        self.assertIn("partprobe /dev/sdb", text)

    def test_format_and_mount_commands(self):
        fmt = commands_as_text(stage_by_id(self.plan, "format").commands)
        self.assertIn("mkfs.vfat -F32 -n AIOS-EFI /dev/sdb1", fmt)
        self.assertIn("mkfs.ext4 -F -L AIOS-ROOT /dev/sdb2", fmt)
        self.assertNotIn("cryptsetup", fmt)
        mount = stage_by_id(self.plan, "mount").commands
        self.assertIn(["mount", "/dev/sdb2", "/mnt/aios-target"], mount)
        self.assertIn(["mkdir", "-p", "/mnt/aios-target/boot/efi"], mount)
        self.assertIn(["mount", "/dev/sdb1", "/mnt/aios-target/boot/efi"], mount)

    def test_base_commands(self):
        base_cmds = stage_by_id(self.plan, "base").commands
        text = commands_as_text(base_cmds)
        self.assertIn("debootstrap --arch=amd64 --variant=minbase stable /mnt/aios-target "
                      "http://deb.debian.org/debian", text)
        install_cmd = [c for c in base_cmds if isinstance(c, list) and "install" in c][0]
        self.assertEqual(install_cmd[:7], ["chroot", "/mnt/aios-target", "env", "DEBIAN_FRONTEND=noninteractive",
                                           "apt-get", "install", "-y"])
        self.assertIn("--no-install-recommends", install_cmd)
        for pkg in ("nvidia-driver", "steam-installer", "i3-wm", "linux-image-amd64", "shim-signed",
                    "grub-efi-amd64-signed", "network-manager", "python3"):
            self.assertIn(pkg, install_cmd, pkg)
        self.assertIn("update-initramfs", text)
        merged = self.plan.packages["apt"]
        self.assertEqual(len(merged), len(set(merged)))  # deduplicated
        self.assertIn("nvidia-driver", merged)

    def test_configure_commands(self):
        cfg = stage_by_id(self.plan, "configure").commands
        text = commands_as_text(cfg)
        self.assertIn("useradd -m -s /bin/bash aios", text)
        self.assertIn("systemctl enable NetworkManager.service", text)
        self.assertIn("systemctl enable lightdm.service", text)
        self.assertTrue(all(c[:2] == ["chroot", "/mnt/aios-target"] for c in cfg))

    def test_bootloader_commands_and_checks(self):
        stage = stage_by_id(self.plan, "bootloader")
        text = commands_as_text(stage.commands)
        self.assertIn("grub-install --target=x86_64-efi --efi-directory=/boot/efi "
                      "--bootloader-id=AIOS --uefi-secure-boot --recheck", text)
        self.assertIn("grub-mkconfig -o /boot/grub/grub.cfg", text)
        self.assertTrue(stage.verify_checks)
        check = stage.verify_checks[0]
        self.assertEqual(check["type"], "bootloader_has_kernel")
        self.assertEqual(check["path"], "boot/grub/grub.cfg")
        self.assertTrue(check["critical"])

    def test_generated_files_content(self):
        files = self.plan.generated_files
        for required in ("etc/hostname", "etc/hosts", "etc/os-release", "etc/fstab",
                         "etc/aios/system.json", "etc/aios/updater.conf", "etc/aios/README.txt",
                         "usr/local/sbin/aios-updater", "boot/grub/grub.cfg",
                         "etc/skel/.config/i3/config", "etc/X11/xorg.conf.d/20-nvidia.conf"):
            self.assertIn(required, files, required)
        manifest = json.loads(files["etc/aios/system.json"])
        for key in ("schema_version", "os_name", "base", "package_managers", "components",
                    "update_policy", "source_built", "config_migrations", "snapshot", "created_at"):
            self.assertIn(key, manifest, key)
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["os_name"], "AI OS Gaming")
        self.assertEqual(manifest["base"], "debian")
        self.assertEqual(manifest["package_managers"], ["apt"])
        self.assertEqual(manifest["update_policy"], "notify")
        self.assertIn("steam", manifest["components"])
        self.assertEqual(manifest["services"], ["NetworkManager.service", "lightdm.service"])
        self.assertIs(manifest["updater"]["python_required"], True)

        i3 = files["etc/skel/.config/i3/config"]
        self.assertIn("bindsym $mod+Return exec i3-sensible-terminal", i3)
        self.assertIn("#0b0e14", i3)
        nvidia = files["etc/X11/xorg.conf.d/20-nvidia.conf"]
        self.assertIn('Driver "nvidia"', nvidia)
        grub = files["boot/grub/grub.cfg"]
        self.assertIn("linux /boot/vmlinuz", grub)
        self.assertIn("AI OS (AI OS Gaming)", grub)
        self.assertIn("PARTLABEL=AIOS-ROOT", grub)

        # fstab: six fields per non-comment line, root entry present.
        fstab_lines = [l for l in files["etc/fstab"].splitlines() if l.strip() and not l.startswith("#")]
        self.assertTrue(any(len(l.split()) == 6 and l.split()[1] == "/" for l in fstab_lines))
        for line in fstab_lines:
            self.assertEqual(len(line.split()), 6, line)
        self.assertIn("/boot/efi", files["etc/fstab"])
        self.assertIn("/usr/lib/aios", files["usr/local/sbin/aios-updater"])
        self.assertIn("ai_required=no", files["etc/aios/updater.conf"])

        configure = stage_by_id(self.plan, "configure")
        self.assertEqual(configure.files, files)

    def test_verify_checks(self):
        types_found = check_types(self.plan)
        for required in ("glob_exists", "executable", "fstab_valid", "updater_manifest",
                         "bootloader_has_kernel", "display_stack", "service_enabled",
                         "package_installed", "config_contains"):
            self.assertIn(required, types_found, required)
        checks = all_checks(self.plan)
        display = [c for c in checks if c["type"] == "display_stack"][0]
        self.assertEqual(display["server"], "x11")
        self.assertTrue(display["critical"])
        self.assertIn("etc/skel/.config/i3/config",
                      [c.get("path") for c in checks if c["type"] == "config_contains"])
        self.assertIn("etc/X11/xorg.conf.d/20-nvidia.conf",
                      [c.get("path") for c in checks if c["type"] == "config_contains"])
        units = {c["unit"] for c in checks if c["type"] == "service_enabled"}
        self.assertEqual(units, {"NetworkManager.service", "lightdm.service"})
        pkg_checks = {c["name"] for c in checks if c["type"] == "package_installed"}
        self.assertIn("nvidia-driver", pkg_checks)
        self.assertIn("steam-installer", pkg_checks)
        self.assertIn("i3-wm", pkg_checks)
        # Base-only packages are installed by the base stage but are not listed as
        # requested package checks.
        self.assertNotIn("linux-image-amd64", pkg_checks)
        for check in checks:
            self.assertIn("type", check)
            self.assertIn("critical", check)
            self.assertNotEqual(check["type"], "file_contains")  # not in the contract
            self.assertNotIn("percentage", json.dumps(check).lower())

    def test_approvals(self):
        approvals = self.plan.approvals_required
        kinds = [a["kind"] for a in approvals]
        self.assertIn("proprietary_driver", kinds)
        self.assertIn("partition_disk", kinds)
        self.assertIn("format_disk", kinds)
        for approval in approvals:
            self.assertTrue(approval.get("operation"))
            self.assertTrue(approval.get("consequences"))
            self.assertTrue(approval.get("target"))
        proprietary = [a for a in approvals if a["kind"] == "proprietary_driver"][0]
        self.assertEqual(proprietary["operation"], "Install the NVIDIA proprietary driver")
        partition = [a for a in approvals if a["kind"] == "partition_disk"][0]
        self.assertEqual(partition["target"], "/dev/sdb")
        format_approval = [a for a in approvals if a["kind"] == "format_disk"][0]
        self.assertIn("destroyed", format_approval["consequences"])

    def test_estimates_are_labelled(self):
        est = self.plan.estimates
        self.assertTrue(est["labelled"])
        self.assertEqual(est["kind"], "estimate")
        self.assertAlmostEqual(est["download_mb"], 2430.0, places=1)
        self.assertAlmostEqual(est["installed_mb"], 6150.0, places=1)
        self.assertGreaterEqual(est["minutes_min"], 1)
        self.assertGreater(est["minutes_max"], est["minutes_min"])
        self.assertIn("Estimate", est["basis"])
        self.assertIn("basis", est)

    def test_updater_policy_default(self):
        pol = self.plan.updater_policy
        self.assertEqual(pol["policy"], "notify")
        self.assertFalse(pol["auto_updates"])
        self.assertEqual(pol["snapshots"], "tar")
        self.assertFalse(pol["ai_required"])

    def test_summary(self):
        summary = planner.render_plan_summary(self.plan)
        self.assertIn("AI OS Gaming", summary)
        self.assertIn("debian", summary)
        self.assertIn("/dev/sdb", summary)
        self.assertIn("display=x11", summary)
        self.assertIn("wm=i3", summary)
        self.assertIn("gpu_driver=nvidia", summary)
        self.assertIn("Estimates (labelled estimates, not measurements)", summary)
        self.assertIn("about 2430.0 MB", summary)
        self.assertIn("[proprietary_driver]", summary)
        self.assertIn("[partition_disk]", summary)
        self.assertIn("Verification:", summary)
        self.assertIn("finalize", summary)

    def test_materialized_root_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            materialize_root(root, self.plan)
            self.assertTrue((root / "etc/skel/.config/i3/config").exists())
            self.assertTrue((root / "etc/X11/xorg.conf.d/20-nvidia.conf").exists())
            self.assertTrue(os.access(root / "usr/local/sbin/aios-updater", os.X_OK))
            self.assertTrue((root / "boot/grub/grub.cfg").exists())
            self.assertTrue((root / "boot/vmlinuz-6.1.0-aios-test").exists())
            self.assertTrue((root / "etc/systemd/system/multi-user.target.wants/lightdm.service").is_symlink())
            self.assertIn("nvidia-driver", (root / "var/lib/dpkg/status").read_text())

    def test_serialization_roundtrip(self):
        data = json.loads(json.dumps(self.plan.to_dict()))
        restored = InstallPlan.from_dict(data)
        self.assertEqual(restored.os_name, self.plan.os_name)
        self.assertEqual(restored.base, self.plan.base)
        self.assertEqual(len(restored.stages), len(self.plan.stages))
        self.assertEqual(len(restored.verify_checks), len(self.plan.verify_checks))
        self.assertEqual(restored.estimates, self.plan.estimates)


# ---------------------------------------------------------------------------
# BIOS plan
# ---------------------------------------------------------------------------
class BiosPlanTests(unittest.TestCase):
    def setUp(self):
        inv = make_inventory(firmware="bios", gpus=[])
        self.plan = planner.build_plan("Build me a lightweight Linux system.", inv,
                                       resolution=minimal_resolution("debian"))

    def test_bios_layout_and_commands(self):
        plan = self.plan
        self.assertEqual(plan.boot_mode, "bios")
        self.assertEqual([p["role"] for p in plan.partition_plan], ["bios_grub", "root"])
        self.assertEqual(plan.partition_plan[0]["size"], "1MiB")
        text = commands_as_text(stage_by_id(plan, "partition").commands)
        self.assertIn("--typecode 1:ef02", text)
        self.assertIn("--new=2:0:0", text)
        fmt = commands_as_text(stage_by_id(plan, "format").commands)
        self.assertIn("mkfs.ext4 -F -L AIOS-ROOT /dev/sdb2", fmt)
        self.assertNotIn("mkfs.vfat", fmt)
        mount = commands_as_text(stage_by_id(plan, "mount").commands)
        self.assertNotIn("/boot/efi", mount)
        boot = commands_as_text(stage_by_id(plan, "bootloader").commands)
        self.assertIn("grub-install --target=i386-pc --recheck /dev/sdb", boot)
        self.assertIn("grub-mkconfig -o /boot/grub/grub.cfg", boot)

    def test_bios_base_packages(self):
        apt_pkgs = self.plan.packages["apt"]
        self.assertIn("grub-pc", apt_pkgs)
        for uefi_only in ("grub-efi-amd64-signed", "grub-efi-amd64-bin", "shim-signed", "efibootmgr"):
            self.assertNotIn(uefi_only, apt_pkgs)
        fstab = self.plan.generated_files["etc/fstab"]
        self.assertNotIn("/boot/efi", fstab)
        self.assertIn("/dev/disk/by-partlabel/AIOS-ROOT / ext4", fstab)

    def test_minimal_plan_has_no_desktop_artifacts(self):
        files = self.plan.generated_files
        self.assertNotIn("etc/skel/.config/i3/config", files)
        self.assertNotIn("etc/X11/xorg.conf.d/20-nvidia.conf", files)
        types_found = check_types(self.plan)
        self.assertNotIn("display_stack", types_found)
        self.assertEqual(self.plan.display_server, "none")
        self.assertEqual(self.plan.os_name, "AI OS Minimal")
        units = {c["unit"] for c in all_checks(self.plan) if c["type"] == "service_enabled"}
        self.assertEqual(units, {"NetworkManager.service"})
        self.assertFalse(self.plan.multilib)
        self.assertIn("bootloader_has_kernel", types_found)


# ---------------------------------------------------------------------------
# rootfs mode
# ---------------------------------------------------------------------------
class RootfsModeTests(unittest.TestCase):
    def test_debian_rootfs_has_no_disk_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            inv = make_inventory(firmware="uefi")
            plan = planner.build_plan("Build a minimal Linux system.", inv,
                                      resolution=minimal_resolution("debian"),
                                      mode="rootfs", target_root=tmp)
        ids = [s.id for s in plan.stages]
        self.assertEqual(ids, ["preflight", "prepare", "base", "configure", "bootloader", "finalize"])
        self.assertEqual(plan.mode, "rootfs")
        self.assertEqual(plan.target_device, "")
        self.assertEqual(plan.partition_plan, [])
        for stage in plan.stages:
            if stage.id in ("partition", "format", "mount"):
                self.fail("disk stages must not exist in rootfs mode")
            self.assertFalse(stage.destructive, stage.id)
            self.assertFalse(stage.requires_approval, stage.id)
        all_text = commands_as_text([c for s in plan.stages for c in s.commands])
        for forbidden in ("sgdisk", "mkfs", "partprobe", "mount /dev", "grub-install"):
            self.assertNotIn(forbidden, all_text, forbidden)
        self.assertIn(tmp, all_text)
        self.assertIn("mkdir -p " + tmp, commands_as_text(stage_by_id(plan, "preflight").commands))
        self.assertTrue(any("rootfs mode" in w and "root" in w for w in plan.warnings))
        self.assertEqual(plan.approvals_required, [])
        fstab = plan.generated_files["etc/fstab"]
        self.assertIn("/dev/root / ext4", fstab)
        self.assertNotIn("/boot/efi", fstab)
        self.assertNotIn("display_stack", check_types(plan))
        boot_stage = stage_by_id(plan, "bootloader")
        self.assertEqual(boot_stage.commands, [])
        self.assertEqual(boot_stage.verify_checks[0]["type"], "bootloader_has_kernel")
        # grub.cfg template exists even though no bootloader was installed to a device.
        self.assertIn("boot/grub/grub.cfg", plan.generated_files)

    def test_rootfs_ignores_target_device_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            inv = make_inventory(disks=[empty_disk("/dev/sdb")])
            plan = planner.build_plan("Build a minimal system.", inv, resolution=minimal_resolution("debian"),
                                      mode="rootfs", target_root=tmp, target_device="/dev/sdb")
        self.assertEqual(plan.target_device, "")
        self.assertTrue(any("target_device is ignored" in w for w in plan.warnings))


# ---------------------------------------------------------------------------
# Arch / KDE / Wayland plan
# ---------------------------------------------------------------------------
class ArchKdeWaylandTests(unittest.TestCase):
    def setUp(self):
        inv = make_inventory(firmware="uefi", gpus=[GPU(vendor="amd", model="RX 7800 XT")],
                             os_name="Arch Linux")
        self.res = kde_resolution()
        self.plan = planner.build_plan(self.res.request, inv, resolution=self.res,
                                      target_root="/mnt/arch")

    def test_base_stage_uses_pacstrap_and_arch_chroot(self):
        plan = self.plan
        self.assertEqual(plan.base, "arch")
        self.assertEqual(plan.package_manager, "pacman")
        base = stage_by_id(plan, "base")
        self.assertEqual(base.commands[0][0], "pacstrap")
        self.assertEqual(base.commands[0][:3], ["pacstrap", "-K", "/mnt/arch"])
        for pkg in ("base", "linux", "linux-firmware", "grub", "efibootmgr", "plasma-meta", "sddm",
                    "NetworkManager" if False else "networkmanager"):
            self.assertIn(pkg, base.commands[0], pkg)
        self.assertIn(["arch-chroot", "/mnt/arch", "mkinitcpio", "-P"], base.commands)
        cfg_text = commands_as_text(stage_by_id(plan, "configure").commands)
        self.assertIn("arch-chroot /mnt/arch systemctl enable sddm.service", cfg_text)
        self.assertIn("arch-chroot /mnt/arch sh -c", cfg_text)
        # Requested packages are checks; no Debian package names leak in.
        pkg_checks = {c["name"] for c in plan.verify_checks if c["type"] == "package_installed"}
        self.assertEqual(pkg_checks, {"plasma-meta", "sddm", "konsole", "dolphin", "mesa", "vulkan-radeon"})
        self.assertNotIn("apt", plan.packages)

    def test_wayland_display_and_kde_files(self):
        plan = self.plan
        self.assertEqual(plan.display_server, "wayland")
        self.assertEqual(plan.desktop, "kde")
        self.assertEqual(plan.gpu_driver, "amd")
        self.assertEqual(plan.os_name, "AI OS KDE")
        display = [c for c in plan.verify_checks if c["type"] == "display_stack"][0]
        self.assertEqual(display["server"], "wayland")
        self.assertNotIn("etc/skel/.config/i3/config", plan.generated_files)
        self.assertNotIn("etc/X11/xorg.conf.d/20-nvidia.conf", plan.generated_files)

    def test_bootloader_uefi_arch(self):
        text = commands_as_text(stage_by_id(self.plan, "bootloader").commands)
        self.assertIn("arch-chroot /mnt/arch grub-install --target=x86_64-efi --efi-directory=/boot/efi "
                      "--bootloader-id=AIOS --recheck", text)
        self.assertNotIn("--uefi-secure-boot", text)
        self.assertIn("grub-mkconfig -o /boot/grub/grub.cfg", text)

    def test_estimates_include_base_profile(self):
        est = self.plan.estimates
        self.assertAlmostEqual(est["download_mb"], 480.0 + 1500.0, places=1)
        self.assertAlmostEqual(est["installed_mb"], 1400.0 + 4200.0, places=1)

    def test_secure_boot_warning_for_arch(self):
        inv = make_inventory(firmware="uefi", secure_boot=True, gpus=[GPU(vendor="amd")])
        plan = planner.build_plan(self.res.request, inv, resolution=self.res)
        self.assertTrue(any("Secure Boot" in w and "Arch" in w for w in plan.warnings))
        self.assertTrue(any("Secure Boot" in c for c in plan.compromises))


# ---------------------------------------------------------------------------
# Fedora server plan
# ---------------------------------------------------------------------------
class FedoraServerTests(unittest.TestCase):
    def setUp(self):
        inv = make_inventory(firmware="uefi", gpus=[])
        self.plan = planner.build_plan("Build a headless Fedora server.", inv,
                                       resolution=fedora_server_resolution())

    def test_fedora_commands_and_config(self):
        plan = self.plan
        self.assertEqual(plan.base, "fedora")
        self.assertEqual(plan.package_manager, "dnf")
        self.assertEqual(plan.os_name, "AI OS Server")
        base = stage_by_id(plan, "base").commands
        install = base[0]
        self.assertEqual(install[:4], ["dnf", "--installroot", "/mnt/aios-target", "--releasever"])
        self.assertIn("42", install)
        self.assertIn("install", install)
        self.assertIn("-y", install)
        for pkg in ("kernel", "systemd", "NetworkManager", "grub2-efi-x64", "shim-x64", "openssh-server",
                    "firewalld"):
            self.assertIn(pkg, install, pkg)
        self.assertNotIn("grub-pc", install)
        boot = stage_by_id(plan, "bootloader")
        boot_text = commands_as_text(boot.commands)
        self.assertIn("grub2-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=AIOS "
                      "--recheck", boot_text)
        self.assertIn("grub2-mkconfig -o /boot/grub2/grub.cfg", boot_text)
        self.assertEqual(boot.verify_checks[0]["path"], "boot/grub2/grub.cfg")
        self.assertIn("boot/grub2/grub.cfg", plan.generated_files)
        self.assertNotIn("boot/grub/grub.cfg", plan.generated_files)

    def test_services_normalized(self):
        units = [c["unit"] for c in all_checks(self.plan) if c["type"] == "service_enabled"]
        self.assertEqual(units, ["NetworkManager.service", "sshd.service", "firewalld.service"])
        cfg_text = commands_as_text(stage_by_id(self.plan, "configure").commands)
        self.assertIn("systemctl enable sshd.service", cfg_text)
        self.assertIn("systemctl enable firewalld.service", cfg_text)

    def test_no_desktop_checks(self):
        self.assertNotIn("display_stack", check_types(self.plan))
        self.assertNotIn("etc/skel/.config/i3/config", self.plan.generated_files)
        self.assertFalse(any(s.id == "source_build" for s in self.plan.stages))


# ---------------------------------------------------------------------------
# Independent BusyBox base
# ---------------------------------------------------------------------------
FAKE_BUSYBOX = """#!/bin/sh
if [ "$1" = "--list" ]; then
  printf '%s\\n' sh ls cat mount umount echo init sleep mkdir
  exit 0
fi
echo "fake-busybox: $*"
exit 0
"""


class IndependentBaseTests(unittest.TestCase):
    def setUp(self):
        self.inv = make_inventory(firmware="bios", gpus=[])
        self.res = minimal_resolution("independent")

    def test_independent_plan_structure(self):
        plan = planner.build_plan("Build a minimal independent Linux system.", self.inv,
                                  resolution=self.res, mode="rootfs", target_root="/tmp/aios-root")
        self.assertEqual(plan.base, "independent")
        self.assertEqual(plan.strategy, "independent")
        self.assertEqual(plan.package_manager, "busybox")
        self.assertEqual(plan.os_name, "AI OS Minimal")
        self.assertEqual([s.id for s in plan.stages],
                         ["preflight", "prepare", "base", "configure", "bootloader", "finalize"])
        base = stage_by_id(plan, "base")
        self.assertEqual(len(base.commands), 1)
        self.assertEqual(base.commands[0][0], "sh")
        self.assertTrue(base.commands[0][1].endswith("root/aios-build-rootfs.sh"))
        script = base.files["root/aios-build-rootfs.sh"]
        self.assertIn("--list", script)
        self.assertIn("ln -sf busybox", script)
        self.assertIn("AIOS_BUSYBOX", script)
        self.assertIn("dpkg-deb", script)
        text = commands_as_text([c for s in plan.stages for c in s.commands])
        for forbidden in ("debootstrap", "pacstrap", "dnf", "apt-get", "chroot", "sgdisk", "mkfs"):
            self.assertNotIn(forbidden, text, forbidden)
        for stage in plan.stages:
            self.assertFalse(stage.destructive)
        files = plan.generated_files
        for required in ("init", "etc/inittab", "etc/init.d/rcS", "etc/passwd", "etc/group",
                         "etc/shadow", "etc/profile", "etc/fstab", "etc/os-release",
                         "etc/aios/system.json", "boot/grub/grub.cfg", "usr/local/sbin/aios-updater"):
            self.assertIn(required, files, required)
        self.assertIn("exec /bin/busybox sh", files["init"])
        self.assertIn("ttyS0::askfirst:-/bin/sh", files["etc/inittab"])
        self.assertIn("udhcpc", files["etc/init.d/rcS"])
        manifest = json.loads(files["etc/aios/system.json"])
        self.assertEqual(manifest["base"], "independent")
        self.assertEqual(manifest["package_managers"], ["busybox"])
        self.assertEqual(manifest["source_built"], [])
        self.assertIs(manifest["updater"]["python_required"], False)
        self.assertIn("AIOS_BASE=\"independent\"", files["etc/os-release"])
        self.assertIn("root=/dev/ram0", files["boot/grub/grub.cfg"])

        types_found = check_types(plan)
        for required in ("executable", "file_exists", "config_contains", "symlink_resolves",
                         "fstab_valid", "updater_manifest"):
            self.assertIn(required, types_found, required)
        for forbidden in ("display_stack", "bootloader_has_kernel", "package_installed"):
            self.assertNotIn(forbidden, types_found, forbidden)
        paths = {c.get("path") for c in all_checks(plan)}
        self.assertIn("init", paths)
        self.assertIn("bin/busybox", paths)
        self.assertIn("etc/inittab", paths)
        finalize = stage_by_id(plan, "finalize").commands
        chmod = [c for c in finalize if c[0] == "chmod"][0]
        self.assertIn("/tmp/aios-root/init", chmod)
        self.assertIn("/tmp/aios-root/etc/init.d/rcS", chmod)
        self.assertTrue(any("login authentication" in w for w in plan.warnings))
        # Estimates reflect the tiny independent base.
        self.assertAlmostEqual(plan.estimates["download_mb"], 20.0, places=1)

    def test_independent_build_script_runs_unprivileged_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "root"
            plan = planner.build_plan("Build a minimal independent system.", self.inv,
                                      resolution=self.res, mode="rootfs", target_root=str(root))
            script_path = tmp_path / "aios-build-rootfs.sh"
            script_path.write_text(stage_by_id(plan, "base").files["root/aios-build-rootfs.sh"])
            fake_bb = tmp_path / "fake-busybox"
            fake_bb.write_text(FAKE_BUSYBOX)
            fake_bb.chmod(0o755)
            env = dict(os.environ)
            env["AIOS_BUSYBOX"] = str(fake_bb)
            proc = subprocess.run(["sh", str(script_path), str(root)], env=env,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("independent base created", proc.stdout)
            self.assertTrue((root / "bin/busybox").is_file())
            self.assertTrue(os.access(root / "bin/busybox", os.X_OK))
            self.assertTrue((root / "bin/ls").is_symlink())
            self.assertEqual(os.readlink(root / "bin/ls"), "busybox")
            self.assertEqual(os.readlink(root / "bin/sh"), "busybox")
            self.assertTrue((root / "bin/sh").exists())
            self.assertEqual(os.readlink(root / "sbin/init"), "../bin/busybox")
            self.assertTrue((root / "usr/bin/env").exists())
            for d in ("etc/init.d", "proc", "sys", "dev", "tmp", "root", "boot", "usr/local/sbin"):
                self.assertTrue((root / d).is_dir(), d)

            # Generated configuration files land in the constructed root.
            materialize_root(root, plan)
            for rel in ("init", "etc/inittab", "etc/init.d/rcS", "etc/passwd", "etc/shadow",
                        "etc/fstab", "etc/aios/system.json", "usr/local/sbin/aios-updater"):
                self.assertTrue((root / rel).is_file(), rel)
            self.assertTrue(os.access(root / "init", os.X_OK))
            self.assertTrue(os.access(root / "etc/init.d/rcS", os.X_OK))
            # The init script only uses BusyBox applets.
            init_text = (root / "init").read_text()
            self.assertTrue(init_text.startswith("#!/bin/busybox sh"))

    def test_independent_with_graphics_request_downgrades_with_warning(self):
        res = gaming_resolution("independent")
        plan = planner.build_plan(GAMING_REQUEST, self.inv, resolution=res, mode="rootfs",
                                  target_root="/tmp/aios-independent")
        self.assertEqual(plan.display_server, "none")
        self.assertTrue(any("independent base" in w for w in plan.warnings))
        self.assertTrue(any("minimal BusyBox system" in c for c in plan.compromises))
        self.assertNotIn("etc/skel/.config/i3/config", plan.generated_files)
        self.assertNotIn("etc/X11/xorg.conf.d/20-nvidia.conf", plan.generated_files)
        self.assertNotIn("display_stack", check_types(plan))

    def test_independent_services_are_not_enabled(self):
        res = minimal_resolution("independent")
        res.services = ["sshd", "NetworkManager"]
        plan = planner.build_plan("Minimal independent system with ssh.", self.inv, resolution=res,
                                  mode="rootfs", target_root="/tmp/aios-independent")
        self.assertTrue(any("no service manager" in w for w in plan.warnings))
        self.assertFalse(any(c["type"] == "service_enabled" for c in all_checks(plan)))
        manifest = json.loads(plan.generated_files["etc/aios/system.json"])
        self.assertEqual(manifest["services"], [])


# ---------------------------------------------------------------------------
# Dual-boot and existing OS protection
# ---------------------------------------------------------------------------
class DualBootTests(unittest.TestCase):
    def setUp(self):
        self.res = minimal_resolution("debian")
        self.inv_free = make_inventory(firmware="uefi", gpus=[], disks=[os_disk("/dev/sda", free_bytes=60 * 1024 ** 3)])
        self.inv_full = make_inventory(firmware="uefi", gpus=[], disks=[os_disk("/dev/sda", free_bytes=0)])

    def test_auto_select_dual_boot_uses_free_space(self):
        self.assertIsNone(planner.choose_target_disk(self.inv_free))
        plan = planner.build_plan("Install Linux alongside my existing system.", self.inv_free,
                                  resolution=self.res)
        self.assertEqual(plan.target_device, "/dev/sda")
        self.assertEqual([p["index"] for p in plan.partition_plan], [3, 4])
        self.assertEqual(plan.partition_plan[0]["name"], "/dev/sda3")
        self.assertTrue(all(p["use_free_space"] for p in plan.partition_plan))
        part_text = commands_as_text(stage_by_id(plan, "partition").commands)
        self.assertNotIn("--zap-all", part_text)
        self.assertNotIn("sgdisk --new=1:", part_text)
        self.assertIn("--new=3:0:+512MiB", part_text)
        self.assertIn("--largest-new 4", part_text)
        self.assertIn("partprobe /dev/sda", part_text)
        fmt = commands_as_text(stage_by_id(plan, "format").commands)
        self.assertIn("/dev/sda3", fmt)
        self.assertIn("/dev/sda4", fmt)
        self.assertTrue(any("Existing operating system(s) detected on /dev/sda" in w
                            and "preserved" in w for w in plan.warnings))
        kinds = [a["kind"] for a in plan.approvals_required]
        self.assertIn("repartition", kinds)
        self.assertNotIn("erase_disk", kinds)
        repart = [a for a in plan.approvals_required if a["kind"] == "repartition"][0]
        self.assertIn("Ubuntu 24.04", repart["consequences"])
        self.assertIn("preserved", repart["consequences"])
        self.assertTrue(stage_by_id(plan, "partition").destructive)
        self.assertTrue(stage_by_id(plan, "format").destructive)

    def test_full_os_disk_requires_target_device(self):
        with self.assertRaises(ValueError) as ctx:
            planner.build_plan("Build a minimal system.", self.inv_full, resolution=self.res)
        self.assertIn("no safe target disk", str(ctx.exception))

    def test_explicit_os_disk_without_free_space_requires_erase_approval(self):
        plan = planner.build_plan("Build a minimal system.", self.inv_full, resolution=self.res,
                                  target_device="/dev/sda")
        self.assertEqual(plan.target_device, "/dev/sda")
        self.assertEqual([p["index"] for p in plan.partition_plan], [1, 2])
        self.assertFalse(any(p["use_free_space"] for p in plan.partition_plan))
        part_text = commands_as_text(stage_by_id(plan, "partition").commands)
        self.assertIn("sgdisk --zap-all /dev/sda", part_text)
        kinds = [a["kind"] for a in plan.approvals_required]
        self.assertIn("erase_disk", kinds)
        erase = [a for a in plan.approvals_required if a["kind"] == "erase_disk"][0]
        self.assertIn("Ubuntu 24.04", erase["consequences"])
        self.assertIn("cannot be undone", erase["consequences"])
        self.assertEqual(erase["target"], "/dev/sda")
        self.assertTrue(any("not enough unallocated space" in w for w in plan.warnings))

    def test_approved_whole_disk_sets_warning(self):
        plan = planner.build_plan("Build a minimal system.", self.inv_full, resolution=self.res,
                                  target_device="/dev/sda", approved_whole_disk=True)
        self.assertTrue(any("Whole-disk erase approved" in w for w in plan.warnings))
        self.assertIn("erase_disk", [a["kind"] for a in plan.approvals_required])
        self.assertIn("--zap-all", commands_as_text(stage_by_id(plan, "partition").commands))

    def test_explicit_os_disk_with_free_space_preserves_os(self):
        plan = planner.build_plan("Build a minimal system.", self.inv_free, resolution=self.res,
                                  target_device="/dev/sda")
        self.assertEqual([p["index"] for p in plan.partition_plan], [3, 4])
        self.assertNotIn("--zap-all", commands_as_text(stage_by_id(plan, "partition").commands))
        self.assertNotIn("erase_disk", [a["kind"] for a in plan.approvals_required])

    def test_live_media_cannot_be_target(self):
        live = empty_disk("/dev/sdd", is_live_media=True, transport="usb", removable=True)
        inv = make_inventory(disks=[live])
        with self.assertRaises(ValueError):
            planner.build_plan("Build a minimal system.", inv, resolution=self.res,
                               target_device="/dev/sdd")


# ---------------------------------------------------------------------------
# Encryption
# ---------------------------------------------------------------------------
class EncryptedPlanTests(unittest.TestCase):
    def test_luks_commands_and_fstab(self):
        res = minimal_resolution("debian")
        inv = make_inventory(firmware="uefi", gpus=[])
        plan = planner.build_plan("Build an encrypted Linux system.", inv, resolution=res,
                                  encrypted=True)
        self.assertTrue(plan.encrypted)
        fmt = stage_by_id(plan, "format").commands
        text = commands_as_text(fmt)
        self.assertIn("cryptsetup luksFormat --type luks2 --batch-mode /dev/sdb2", text)
        self.assertIn("cryptsetup open /dev/sdb2 aios_crypt", text)
        self.assertIn("mkfs.ext4 -F -L AIOS-ROOT /dev/mapper/aios_crypt", text)
        self.assertEqual(fmt.index(["cryptsetup", "open", "/dev/sdb2", "aios_crypt"]),
                         fmt.index(["cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode", "/dev/sdb2"]) + 1)
        mount = stage_by_id(plan, "mount").commands
        self.assertIn(["mount", "/dev/mapper/aios_crypt", "/mnt/aios-target"], mount)
        fstab = plan.generated_files["etc/fstab"]
        self.assertIn("/dev/mapper/aios_crypt / ext4", fstab)
        self.assertNotIn("AIOS-ROOT / ext4", fstab)
        self.assertEqual(plan.partition_plan[1]["fstype"], "crypt")
        fmt_approval = [a for a in plan.approvals_required if a["kind"] == "format_disk"][0]
        self.assertIn("LUKS", fmt_approval["consequences"])
        self.assertEqual(plan.partition_plan[0]["fstype"], "vfat")
        self.assertIn("mkfs.vfat -F32 -n AIOS-EFI /dev/sdb1", text)
        self.assertIn("etc/crypttab", plan.generated_files)
        self.assertIn("aios_crypt PARTLABEL=AIOS-ROOT none luks,discard", plan.generated_files["etc/crypttab"])
        self.assertIn("linux /boot/vmlinuz root=/dev/mapper/aios_crypt ro quiet",
                      plan.generated_files["boot/grub/grub.cfg"])
        for pkg in ("cryptsetup", "cryptsetup-initramfs"):
            self.assertIn(pkg, plan.packages["apt"])
        crypt_check = [c for c in plan.verify_checks if c.get("path") == "etc/crypttab"]
        self.assertEqual(len(crypt_check), 1)
        self.assertEqual(crypt_check[0]["type"], "file_exists")


# ---------------------------------------------------------------------------
# Validation, defaults, compat integration, source builds
# ---------------------------------------------------------------------------
class ValidationAndDefaultsTests(unittest.TestCase):
    def setUp(self):
        self.inv = make_inventory(firmware="uefi", gpus=[])
        self.res = minimal_resolution("debian")

    def test_invalid_arguments(self):
        with self.assertRaises(ValueError):
            planner.build_plan("x", self.inv, base="gentoo", resolution=self.res)
        with self.assertRaises(ValueError):
            planner.build_plan("x", self.inv, resolution=self.res, updater_policy="sometimes")
        with self.assertRaises(ValueError):
            planner.build_plan("x", self.inv, resolution=self.res, mode="cloud")
        with self.assertRaises(ValueError):
            planner.build_plan("x", self.inv, resolution=self.res, target_device="/dev/nope")

    def test_resolution_none_calls_compat_resolve(self):
        captured = {}
        fake = FakeCompatModule(self.res, captured)
        with mock.patch.dict(sys.modules, {"aios.compat": fake}):
            plan = planner.build_plan("Build a minimal system.", self.inv, base="auto", encrypted=True)
        self.assertEqual(captured["request"], "Build a minimal system.")
        self.assertIs(captured["inventory"], self.inv)
        self.assertEqual(captured["base"], "auto")
        self.assertIs(captured["encrypted"], True)
        self.assertEqual(plan.base, "debian")
        self.assertTrue(plan.encrypted)

    def test_explicit_base_override(self):
        captured = {}
        fake = FakeCompatModule(self.res, captured)
        with mock.patch.dict(sys.modules, {"aios.compat": fake}):
            planner.build_plan("Build a minimal system.", self.inv, base="arch")
        self.assertEqual(captured["base"], "arch")
        plan = planner.build_plan("Build a minimal system.", self.inv, base="arch", resolution=self.res)
        self.assertEqual(plan.base, "arch")
        self.assertEqual(plan.package_manager, "pacman")
        self.assertIn("pacstrap", commands_as_text(stage_by_id(plan, "base").commands))

    def test_os_name_parsing(self):
        self.assertEqual(planner.parse_os_name('Build a system called "Nova Gaming" with i3'), "Nova Gaming")
        self.assertEqual(planner.parse_os_name("Build a system named Atlas with i3"), "Atlas")
        self.assertEqual(planner.parse_os_name("name it Orion using KDE"), "Orion")
        self.assertIsNone(planner.parse_os_name("Build a gaming system with Steam"))
        plan = planner.build_plan('Build a gaming system called "Nova Gaming" using i3.', self.inv,
                                  resolution=gaming_resolution("debian"))
        self.assertEqual(plan.os_name, "Nova Gaming")
        self.assertIn('NAME="Nova Gaming"', plan.generated_files["etc/os-release"])
        self.assertEqual(plan.generated_files["etc/hostname"], "nova-gaming\n")
        plan = planner.build_plan("Build a gaming system.", self.inv,
                                  resolution=gaming_resolution("debian"), os_name="Custom Name")
        self.assertEqual(plan.os_name, "Custom Name")

    def test_default_names(self):
        self.assertEqual(planner.build_plan("gaming", self.inv, resolution=minimal_resolution()).os_name,
                         "AI OS Minimal")
        res = minimal_resolution("debian")
        res.categories = ["server"]
        self.assertEqual(planner.build_plan("server", self.inv, resolution=res).os_name, "AI OS Server")
        self.assertEqual(planner.build_plan("kde", self.inv, resolution=kde_resolution()).os_name, "AI OS KDE")
        res = minimal_resolution("debian")
        res.window_manager = "i3"
        self.assertEqual(planner.build_plan("i3", self.inv, resolution=res).os_name, "AI OS i3")

    def test_updater_policies(self):
        for policy, auto in (("auto", True), ("security", True), ("notify", False), ("manual", False)):
            plan = planner.build_plan("minimal", self.inv, resolution=self.res, updater_policy=policy)
            self.assertEqual(plan.updater_policy["policy"], policy)
            self.assertIs(plan.updater_policy["auto_updates"], auto)
            manifest = json.loads(plan.generated_files["etc/aios/system.json"])
            self.assertEqual(manifest["update_policy"], policy)
            self.assertIn(f"update_policy={policy}", plan.generated_files["etc/aios/updater.conf"])

    def test_secure_boot_warning_debian(self):
        inv = make_inventory(firmware="uefi", secure_boot=True, gpus=[])
        plan = planner.build_plan("minimal", inv, resolution=self.res)
        self.assertTrue(any("Secure Boot is enabled" in w for w in plan.warnings))
        self.assertIn("shim-signed", plan.packages["apt"])
        self.assertTrue(any("mokutil" in w for w in plan.warnings))

    def test_source_packages_recorded_and_built(self):
        res = minimal_resolution("debian")
        res.packages["apt"] = ["wine"]
        res.packages["source"] = [
            {
                "name": "proton-ge",
                "version": "GE-Proton9-20",
                "source_url": "https://example.invalid/proton-ge.tar.gz",
                "build_commands": [["make", "-C", "/src/proton", "DESTDIR={root}", "install"]],
                "dependencies": ["wine"],
                "installed_files": ["usr/lib/proton"],
                "checksum": "abc123",
                "update_strategy": "rebuild",
            },
            "mystery-tool",
        ]
        plan = planner.build_plan("Build a system with Proton.", self.inv, resolution=res)
        ids = [s.id for s in plan.stages]
        self.assertIn("source_build", ids)
        self.assertLess(ids.index("base"), ids.index("source_build"))
        self.assertLess(ids.index("source_build"), ids.index("configure"))
        sb = stage_by_id(plan, "source_build")
        self.assertTrue(sb.optional)
        self.assertEqual(sb.commands, [["make", "-C", "/src/proton", "DESTDIR={root}", "install"]])
        self.assertTrue(any("mystery-tool" in w for w in plan.warnings))
        manifest = json.loads(plan.generated_files["etc/aios/system.json"])
        self.assertEqual(len(manifest["source_built"]), 1)
        recorded = manifest["source_built"][0]
        self.assertEqual(recorded["name"], "proton-ge")
        self.assertEqual(recorded["version"], "GE-Proton9-20")
        self.assertEqual(recorded["build_commands"], [["make", "-C", "/src/proton", "DESTDIR={root}", "install"]])
        self.assertEqual(recorded["installed_files"], ["usr/lib/proton"])
        self.assertEqual(recorded["checksum"], "abc123")

    def test_source_packages_without_recipes_do_not_add_stage(self):
        res = minimal_resolution("debian")
        res.packages["source"] = ["mystery-tool"]
        plan = planner.build_plan("Build a system.", self.inv, resolution=res)
        self.assertNotIn("source_build", [s.id for s in plan.stages])
        self.assertTrue(any("mystery-tool" in w for w in plan.warnings))


# ---------------------------------------------------------------------------
# Service normalization
# ---------------------------------------------------------------------------
class ServiceNormalizationTests(unittest.TestCase):
    def test_debian_aliases(self):
        self.assertEqual(
            planner._normalize_services(["NetworkManager", "sshd", "sddm", "bluetooth", "docker",
                                         "libvirtd", "systemd-timesyncd", "custom.service"], "debian"),
            ["NetworkManager.service", "ssh.service", "sddm.service", "bluetooth.service",
             "docker.service", "libvirtd.service", "systemd-timesyncd.service", "custom.service"],
        )

    def test_arch_sshd_unit(self):
        self.assertEqual(planner._normalize_services(["sshd", "NetworkManager", "gdm3"], "arch"),
                         ["sshd.service", "NetworkManager.service", "gdm.service"])

    def test_deduplication(self):
        self.assertEqual(planner._normalize_services(["NetworkManager", "network-manager", "NetworkManager.service"],
                                                     "debian"), ["NetworkManager.service"])

    def test_enabled_in_plan(self):
        inv = make_inventory(firmware="uefi", gpus=[])
        res = minimal_resolution("debian")
        res.services = ["NetworkManager", "sshd", "sddm", "bluetooth"]
        plan = planner.build_plan("minimal desktop", inv, resolution=res)
        cfg = commands_as_text(stage_by_id(plan, "configure").commands)
        units = [c["unit"] for c in plan.verify_checks if c["type"] == "service_enabled"]
        self.assertEqual(units, ["NetworkManager.service", "ssh.service", "sddm.service", "bluetooth.service"])
        for unit in units:
            self.assertIn(f"systemctl enable {unit}", cfg)
        self.assertEqual(plan.generated_files["etc/os-release"].count("NAME="), 2)  # NAME and PRETTY_NAME


if __name__ == "__main__":
    unittest.main()
