"""Installation planner for AI OS.

Turns a natural-language request plus a hardware inventory and a resolved
component set into a concrete, ordered, verifiable :class:`InstallPlan`.

The planner never invents measurements.  Size and time numbers are labelled
estimates.  Destructive stages are flagged and carry approval metadata; the
command executor enforces the approvals.
"""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from .types import Disk, HardwareInventory, InstallPlan, PlannedStage, Resolution

SUPPORTED_BASES = ("debian", "arch", "fedora", "independent")
UPDATER_POLICIES = ("auto", "security", "notify", "manual")
SUPPORTED_MODES = ("disk", "rootfs")
MIN_FREE_DISK_BYTES = 12 * 1024 ** 3

# Base-system profiles.  ``packages_*`` lists are the minimal bootable set for
# the base distribution; requested component packages are added by the planner.
BASE_PROFILES: dict[str, dict[str, Any]] = {
    "debian": {
        "manager": "apt",
        "package_manager": "apt",
        "download_mb": 230.0,
        "installed_mb": 950.0,
        "packages_uefi": [
            "linux-image-amd64", "initramfs-tools", "systemd-sysv", "dbus",
            "ca-certificates", "locales", "sudo", "python3", "iproute2",
            "network-manager", "grub-efi-amd64-signed", "grub-efi-amd64-bin",
            "shim-signed", "efibootmgr", "os-prober", "kmod",
        ],
        "packages_bios": [
            "linux-image-amd64", "initramfs-tools", "systemd-sysv", "dbus",
            "ca-certificates", "locales", "sudo", "python3", "iproute2",
            "network-manager", "grub-pc", "os-prober", "kmod",
        ],
    },
    "arch": {
        "manager": "pacman",
        "package_manager": "pacman",
        "download_mb": 480.0,
        "installed_mb": 1400.0,
        "packages_uefi": [
            "base", "linux", "linux-firmware", "sudo", "python",
            "networkmanager", "os-prober", "grub", "efibootmgr",
        ],
        "packages_bios": [
            "base", "linux", "linux-firmware", "sudo", "python",
            "networkmanager", "os-prober", "grub",
        ],
    },
    "fedora": {
        "manager": "dnf",
        "package_manager": "dnf",
        "download_mb": 560.0,
        "installed_mb": 1600.0,
        "packages_uefi": [
            "kernel", "systemd", "dnf", "sudo", "python3", "NetworkManager",
            "grub2-tools", "grub2-tools-extra", "grub2-efi-x64", "shim-x64",
            "efibootmgr", "dracut", "os-prober",
        ],
        "packages_bios": [
            "kernel", "systemd", "dnf", "sudo", "python3", "NetworkManager",
            "grub2-tools", "grub2-tools-extra", "grub2-pc", "dracut", "os-prober",
        ],
    },
    "independent": {
        "manager": None,
        "package_manager": "busybox",
        "download_mb": 20.0,
        "installed_mb": 12.0,
        "packages_uefi": [],
        "packages_bios": [],
    },
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _dedupe(items: list[Any]) -> list[Any]:
    """Remove duplicates while keeping order. Unhashable dicts are compared by JSON."""
    seen: set[str] = set()
    out: list[Any] = []
    for item in items:
        if not item:
            continue
        key = item if isinstance(item, (str, int, float, bool)) else json.dumps(item, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _part_device(disk_path: str, index: int) -> str:
    if disk_path and disk_path[-1].isdigit():
        return f"{disk_path}p{index}"
    return f"{disk_path}{index}"


def _manager_key(base: str) -> str | None:
    profile = BASE_PROFILES.get(base, {})
    return profile.get("manager")


def _base_packages(base: str, boot_mode: str, encrypted: bool = False) -> list[str]:
    profile = BASE_PROFILES[base]
    pkgs = list(profile["packages_uefi"] if boot_mode == "uefi" else profile["packages_bios"])
    if encrypted:
        extra = {
            "debian": ["cryptsetup", "cryptsetup-initramfs"],
            "arch": ["cryptsetup"],
            "fedora": ["cryptsetup"],
        }.get(base, [])
        for pkg in extra:
            if pkg not in pkgs:
                pkgs.append(pkg)
    return pkgs


def _in_chroot(base: str, root: str, argv: list[str]) -> list[str]:
    if base == "arch":
        return ["arch-chroot", root, *argv]
    return ["chroot", root, *argv]


def _disk_by_path(inventory: HardwareInventory, device: str) -> Disk | None:
    for disk in inventory.disks:
        if disk.path == device or disk.name == device or f"/dev/{disk.name}" == device:
            return disk
    return None


def _usable_disks(inventory: HardwareInventory) -> list[Disk]:
    return [
        d for d in inventory.disks
        if d.size_bytes > 0 and not d.readonly and not d.is_live_media
    ]


_DEVICE_RE = re.compile(r"/dev/[A-Za-z0-9][A-Za-z0-9_.\-]*")
_BARE_DEVICE_RE = re.compile(r"\b(?:install|target|onto|to)\s+(?:on\s+)?(sd[a-z]+|nvme\d+n\d+|vd[a-z]+|xvd[a-z]+|mmcblk\d+)\b", re.I)


def _requested_device(request: str) -> str | None:
    match = _DEVICE_RE.search(request or "")
    if match:
        return match.group(0).rstrip(".,;:")
    bare = _BARE_DEVICE_RE.search(request or "")
    if bare:
        return "/dev/" + bare.group(1)
    return None


def choose_target_disk(inventory: HardwareInventory, request: str = "") -> Disk | None:
    """Pick a safe installation target.

    A device named explicitly in the request is returned as-is (the planner
    still requires approval before erasing an existing system).  Otherwise an
    OS-free internal disk is preferred, and ``None`` is returned when every
    disk holds an operating system -- the planner never auto-erases.
    """
    disks = _usable_disks(inventory)
    named = _requested_device(request or "")
    if named:
        return _disk_by_path(inventory, named)
    candidates = [d for d in disks if not d.detected_os]
    if not candidates:
        return None

    def score(disk: Disk) -> tuple[int, int, int]:
        transport = {"nvme": 3, "sata": 2, "virtio": 2, "usb": 1, "mmc": 1}.get((disk.transport or "").lower(), 0)
        return (0 if not disk.removable else -1, transport, disk.size_bytes)

    return max(candidates, key=score)


def plan_partitioning(disk: Disk, boot_mode: str, mode: str = "disk", encrypted: bool = False,
                      dual_boot: bool = False, use_free_space: bool = False) -> list[dict]:
    """Return the GPT partition layout for the target disk."""
    if mode != "disk":
        return []
    disk_path = disk.path
    start_index = 1
    if use_free_space:
        # Never reuse partition numbers of an existing operating system.
        start_index = len(disk.partitions) + 1
    parts: list[dict] = []
    index = start_index
    if boot_mode == "uefi":
        parts.append({
            "index": index,
            "name": _part_device(disk_path, index),
            "role": "efi",
            "size": "512MiB",
            "fstype": "vfat",
            "mountpoint": "/boot/efi",
            "label": "AIOS-EFI",
            "partcode": "ef00",
            "use_free_space": bool(use_free_space),
        })
        index += 1
    else:
        parts.append({
            "index": index,
            "name": _part_device(disk_path, index),
            "role": "bios_grub",
            "size": "1MiB",
            "fstype": "",
            "mountpoint": "",
            "label": "AIOS-BIOS",
            "partcode": "ef02",
            "use_free_space": bool(use_free_space),
        })
        index += 1
    parts.append({
        "index": index,
        "name": _part_device(disk_path, index),
        "role": "root",
        "size": "rest",
        "fstype": "crypt" if encrypted else "ext4",
        "mountpoint": "/",
        "label": "AIOS-ROOT",
        "partcode": "8300",
        "use_free_space": bool(use_free_space),
    })
    return parts


def _partition_commands(disk_path: str, partitions: list[dict], use_free_space: bool) -> list[list[str]]:
    cmds: list[list[str]] = []
    if not use_free_space:
        cmds.append(["sgdisk", "--zap-all", disk_path])
    for part in partitions:
        idx = part["index"]
        if part["size"] == "rest" and use_free_space:
            cmds.append([
                "sgdisk", "--largest-new", str(idx),
                "--typecode", f"{idx}:{part['partcode']}",
                "--change-name", f"{idx}:{part['label']}",
                disk_path,
            ])
        else:
            size_arg = "0:0" if part["size"] == "rest" else f"0:+{part['size']}"
            cmds.append([
                "sgdisk", f"--new={idx}:{size_arg}",
                "--typecode", f"{idx}:{part['partcode']}",
                "--change-name", f"{idx}:{part['label']}",
                disk_path,
            ])
    cmds.append(["partprobe", disk_path])
    return cmds


def parse_os_name(request: str) -> str | None:
    """Extract an explicitly requested name: 'called Nova', 'named "Nova Gaming"'."""
    text = request or ""
    quoted = re.search(r"(?i)\b(?:called|named|call it|name it)\s+[\"']([^\"']{1,48})[\"']", text)
    if quoted:
        return _clean_name(quoted.group(1))
    bare = re.search(r"(?i)\b(?:called|named|call it|name it)\s+([A-Za-z0-9][A-Za-z0-9_\-\.]{0,30})", text)
    if bare:
        return _clean_name(bare.group(1))
    return None


def _clean_name(name: str) -> str:
    value = re.sub(r"\s+", " ", (name or "").strip())
    return value[:48]


def _default_os_name(res: Resolution, base: str) -> str:
    categories = [c.lower() for c in (res.categories or [])]
    wm = (res.window_manager or "").lower()
    desktop = (res.desktop or "").lower()
    if "gaming" in categories:
        return "AI OS Gaming"
    if "server" in categories:
        return "AI OS Server"
    if wm == "i3":
        return "AI OS i3"
    if desktop:
        pretty = {"kde": "KDE", "gnome": "GNOME", "xfce": "XFCE", "lxqt": "LXQt",
                  "mate": "MATE", "cinnamon": "Cinnamon", "budgie": "Budgie"}
        return "AI OS " + pretty.get(desktop, desktop.title())
    if "minimal" in categories or res.display_server in ("", "none", None):
        return "AI OS Minimal"
    return "AI OS"


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "aios").lower()).strip("-")
    return (slug or "aios")[:63]


def _normalize_services(services: list[str], base: str) -> list[str]:
    out: list[str] = []
    alias = {
        "networkmanager": "NetworkManager.service",
        "network-manager": "NetworkManager.service",
        "network manager": "NetworkManager.service",
        "nm": "NetworkManager.service",
        "sshd": "ssh.service" if base == "debian" else "sshd.service",
        "ssh": "ssh.service" if base == "debian" else "sshd.service",
        "openssh": "ssh.service" if base == "debian" else "sshd.service",
        "gdm": "gdm.service",
        "gdm3": "gdm.service",
        "sddm": "sddm.service",
        "lightdm": "lightdm.service",
        "bluetooth": "bluetooth.service",
        "docker": "docker.service",
        "libvirtd": "libvirtd.service",
        "libvirt": "libvirtd.service",
        "ufw": "ufw.service",
        "nftables": "nftables.service",
        "iwd": "iwd.service",
        "cups": "cups.service",
        "avahi": "avahi-daemon.service",
        "avahi-daemon": "avahi-daemon.service",
        "timesyncd": "systemd-timesyncd.service",
        "systemd-timesyncd": "systemd-timesyncd.service",
        "firewalld": "firewalld.service",
        "pipewire": "pipewire.service",
        "wireplumber": "wireplumber.service",
        "tor": "tor.service",
        "fstrim": "fstrim.timer",
    }
    for raw in services or []:
        name = str(raw).strip()
        if not name:
            continue
        key = name.lower()
        if key in alias:
            unit = alias[key]
        elif "." in name:
            unit = name
        else:
            unit = name + ".service"
        if unit not in out:
            out.append(unit)
    return out


def _chroot_user_setup() -> str:
    return (
        "id -u aios >/dev/null 2>&1 || useradd -m -s /bin/bash aios; "
        'for g in sudo wheel video audio render input plugdev games docker libvirt kvm; do '
        'getent group "$g" >/dev/null 2>&1 && usermod -aG "$g" aios; done; '
        "passwd -l root >/dev/null 2>&1 || true"
    )


# ---------------------------------------------------------------------------
# Independent base script and generated files
# ---------------------------------------------------------------------------
def _independent_build_script() -> str:
    return r'''#!/bin/sh
# AI OS independent base builder: constructs a minimal BusyBox root filesystem.
# No distribution package manager is used.  Works as an unprivileged user when
# AIOS_BUSYBOX points at a static busybox binary (or busybox is on PATH);
# otherwise busybox-static is downloaded from the Ubuntu archive and verified
# by the archive's TLS transport plus dpkg-deb extraction.
set -eu
ROOT="${1:?usage: aios-build-rootfs.sh ROOT}"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

for d in bin sbin usr/bin usr/sbin etc etc/init.d proc sys dev dev/pts tmp root \
         var var/log run boot home mnt opt usr/local/sbin usr/local/bin; do
    mkdir -p "$ROOT/$d"
done

BB=""
if [ -n "${AIOS_BUSYBOX:-}" ] && [ -x "${AIOS_BUSYBOX}" ]; then
    BB="${AIOS_BUSYBOX}"
elif command -v busybox >/dev/null 2>&1; then
    BB="$(command -v busybox)"
else
    DEB_URL="${AIOS_BUSYBOX_DEB_URL:-https://archive.ubuntu.com/ubuntu/pool/main/b/busybox/busybox-static_1.36.1-6ubuntu3_amd64.deb}"
    DEB_SHA256="${AIOS_BUSYBOX_DEB_SHA256:-9936a597976a42088f977bfb204b84f02615feb42bb732ff1fdb8bef5b5c13f4}"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$DEB_URL" -o "$TMP/busybox.deb"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$TMP/busybox.deb" "$DEB_URL"
    else
        echo "error: need curl or wget to download busybox-static" >&2
        exit 1
    fi
    if command -v sha256sum >/dev/null 2>&1; then
        echo "$DEB_SHA256  $TMP/busybox.deb" | sha256sum -c - >/dev/null 2>&1 || {
            echo "error: busybox-static checksum mismatch (refusing unverified package)" >&2
            exit 1
        }
    else
        echo "error: sha256sum is required to verify busybox-static" >&2
        exit 1
    fi
    if command -v dpkg-deb >/dev/null 2>&1; then
        dpkg-deb -x "$TMP/busybox.deb" "$TMP/x"
    else
        echo "error: dpkg-deb is required to extract busybox-static" >&2
        exit 1
    fi
    if [ -x "$TMP/x/usr/bin/busybox" ]; then
        BB="$TMP/x/usr/bin/busybox"
    else
        BB="$TMP/x/bin/busybox"
    fi
fi
[ -x "$BB" ] || { echo "error: busybox binary not found" >&2; exit 1; }

cp "$BB" "$ROOT/bin/busybox"
chmod 0755 "$ROOT/bin/busybox"

# BusyBox applet farm: every applet is a symlink to /bin/busybox.
"$ROOT/bin/busybox" --list | while IFS= read -r applet; do
    [ -n "$applet" ] || continue
    [ "$applet" = "busybox" ] && continue
    ln -sf busybox "$ROOT/bin/$applet"
done
ln -sf ../bin/busybox "$ROOT/sbin/init"
ln -sf ../bin/busybox "$ROOT/sbin/reboot"
ln -sf ../bin/busybox "$ROOT/sbin/poweroff"
ln -sf ../bin/busybox "$ROOT/sbin/halt"
ln -sf ../../bin/busybox "$ROOT/usr/bin/env"
echo "independent base created at $ROOT"
'''


def _grub_config_path(base: str) -> str:
    if base == "fedora":
        return "boot/grub2/grub.cfg"
    return "boot/grub/grub.cfg"


def _build_generated_files(plan: InstallPlan, services: list[str],
                           source_entries: list[Any]) -> dict[str, str]:
    base = plan.base
    boot_mode = plan.boot_mode
    root = plan.target_root
    hostname = _slug(plan.os_name)
    files: dict[str, str] = {}

    files["etc/hostname"] = hostname + "\n"
    files["etc/hosts"] = (
        "127.0.0.1\tlocalhost\n"
        "::1\t\tlocalhost\n"
        f"127.0.1.1\t{hostname}.localdomain\t{hostname}\n"
    )

    id_like = {"debian": "debian", "arch": "arch", "fedora": "fedora"}.get(base)
    os_release = [
        f'NAME="{plan.os_name}"',
        f'PRETTY_NAME="{plan.os_name}"',
        'ID=aios',
    ]
    if id_like:
        os_release.append(f'ID_LIKE="{id_like}"')
    os_release += [
        'VERSION="1.0"',
        'VERSION_ID="1.0"',
        'ANSI_COLOR="0;38;2;120;180;255"',
        f'AIOS_BASE="{base}"',
    ]
    files["etc/os-release"] = "\n".join(os_release) + "\n"

    # ---- fstab -----------------------------------------------------------
    if plan.mode == "disk":
        root_source = "/dev/mapper/aios_crypt" if plan.encrypted else "/dev/disk/by-partlabel/AIOS-ROOT"
        lines = ["# AI OS generated fstab", "# <file system> <mount point> <type> <options> <dump> <pass>"]
        lines.append(f"{root_source} / ext4 defaults,noatime 0 1")
        if boot_mode == "uefi":
            lines.append("/dev/disk/by-partlabel/AIOS-EFI /boot/efi vfat umask=0077 0 2")
    else:
        lines = [
            "# AI OS generated fstab (directory/rootfs build)",
            "proc /proc proc defaults 0 0",
            "sysfs /sys sysfs defaults 0 0",
            "devtmpfs /dev devtmpfs mode=0755 0 0",
            "tmpfs /tmp tmpfs defaults 0 0",
            "/dev/root / ext4 defaults 0 1",
        ]
    files["etc/fstab"] = "\n".join(lines) + "\n"
    if plan.encrypted and plan.mode == "disk":
        files["etc/crypttab"] = (
            "# AI OS encrypted root (LUKS2). The initramfs prompts for the passphrase at boot.\n"
            "aios_crypt PARTLABEL=AIOS-ROOT none luks,discard\n"
        )

    # ---- updater manifest ------------------------------------------------
    source_built = []
    for entry in source_entries:
        if isinstance(entry, dict):
            source_built.append({
                "name": entry.get("name", ""),
                "version": entry.get("version", ""),
                "source_url": entry.get("source_url", ""),
                "build_commands": entry.get("build_commands", []),
                "dependencies": entry.get("dependencies", []),
                "installed_files": entry.get("installed_files", []),
                "checksum": entry.get("checksum", ""),
                "update_strategy": entry.get("update_strategy", "rebuild"),
            })
    package_managers = [plan.package_manager] if base != "independent" else ["busybox"]
    manifest = {
        "schema_version": 1,
        "os_name": plan.os_name,
        "base": base,
        "strategy": plan.strategy,
        "package_managers": package_managers,
        "components": plan.components,
        "update_policy": plan.updater_policy.get("policy", "notify"),
        "source_built": source_built,
        "config_migrations": [],
        "snapshot": {"strategy": plan.updater_policy.get("snapshots", "tar")},
        "services": services,
        "updater": {"command": "aios-updater", "python_required": base != "independent"},
        "created_at": plan.created_at,
    }
    files["etc/aios/system.json"] = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    files["etc/aios/updater.conf"] = (
        f"update_policy={plan.updater_policy.get('policy', 'notify')}\n"
        f"snapshots={plan.updater_policy.get('snapshots', 'tar')}\n"
        "ai_required=no\n"
    )
    files["etc/aios/README.txt"] = (
        f"{plan.os_name}\n"
        f"Constructed by AI OS (base: {base}, strategy: {plan.strategy}).\n\n"
        "Maintenance (no AI model required):\n"
        "  sudo aios-updater status\n"
        "  sudo aios-updater check\n"
        "  sudo aios-updater update\n"
        "  sudo aios-updater ui\n\n"
        "If this system will not boot, start the AI OS installation USB and ask the\n"
        "agent to diagnose and repair this installation.\n"
    )
    files["usr/local/sbin/aios-updater"] = (
        "#!/bin/sh\n"
        "# AI OS universal updater launcher. Runs without any AI model.\n"
        "PYTHONPATH=/usr/lib/aios${PYTHONPATH:+:$PYTHONPATH}\n"
        "export PYTHONPATH\n"
        'exec python3 -m aios.updater.cli "$@"\n'
    )

    # ---- bootloader configuration templates -------------------------------
    grub_root = "/dev/mapper/aios_crypt" if plan.encrypted else "PARTLABEL=AIOS-ROOT"
    if base == "independent":
        files["boot/grub/grub.cfg"] = (
            "# AI OS reference GRUB entry for the independent base (initramfs boot).\n"
            "set default=0\n"
            "set timeout=3\n"
            f'menuentry "AI OS ({plan.os_name})" {{\n'
            "    linux /boot/vmlinuz root=/dev/ram0 rw init=/init\n"
            "    initrd /boot/initrd.img\n"
            "}\n"
        )
    elif base == "debian":
        files[_grub_config_path(base)] = (
            "# AI OS GRUB configuration template.\n"
            "# On disk installs grub-mkconfig regenerates this file with real kernel paths.\n"
            "set default=0\n"
            "set timeout=3\n"
            "insmod part_gpt\n"
            "insmod ext2\n"
            "insmod fat\n"
            "search --no-floppy --label --set=root AIOS-ROOT\n"
            f'menuentry "AI OS ({plan.os_name})" {{\n'
            f"    linux /boot/vmlinuz root={grub_root} ro quiet\n"
            "    initrd /boot/initrd.img\n"
            "}\n"
        )
    else:
        files[_grub_config_path(base)] = (
            "# AI OS GRUB configuration template.\n"
            "# On disk installs grub-mkconfig regenerates this file with real kernel paths.\n"
            "set default=0\n"
            "set timeout=3\n"
            "insmod part_gpt\n"
            "insmod ext2\n"
            "insmod fat\n"
            "search --no-floppy --label --set=root AIOS-ROOT\n"
            f'menuentry "AI OS ({plan.os_name})" {{\n'
            f"    linux /boot/vmlinuz root={grub_root} ro quiet\n"
            "    initrd /boot/initrd.img\n"
            "}\n"
        )

    # ---- window manager / graphics configuration ---------------------------
    wm = (plan.window_manager or "").lower()
    if wm == "i3" and base != "independent":
        files["etc/skel/.config/i3/config"] = (
            "# AI OS i3 configuration (minimal dark theme)\n"
            "set $mod Mod4\n"
            "font pango:monospace 9\n"
            "floating_modifier $mod\n"
            "\n"
            "# Window management\n"
            "bindsym $mod+Return exec i3-sensible-terminal\n"
            "bindsym $mod+d exec --no-startup-id dmenu_run\n"
            "bindsym $mod+Shift+q kill\n"
            "bindsym $mod+Shift+c reload\n"
            "bindsym $mod+Shift+r restart\n"
            "bindsym $mod+Shift+e exec i3-nagbar -t warning -m 'Exit i3?' -B 'Yes' 'i3-msg exit'\n"
            "bindsym $mod+h focus left\n"
            "bindsym $mod+j focus down\n"
            "bindsym $mod+k focus up\n"
            "bindsym $mod+l focus right\n"
            "bindsym $mod+Shift+h move left\n"
            "bindsym $mod+Shift+j move down\n"
            "bindsym $mod+Shift+k move up\n"
            "bindsym $mod+Shift+l move right\n"
            "\n"
            "# Workspaces\n"
            'set $ws1 "1: main"\n'
            'set $ws2 "2: web"\n'
            'set $ws3 "3: code"\n'
            'set $ws4 "4: games"\n'
            "bindsym $mod+1 workspace $ws1\n"
            "bindsym $mod+2 workspace $ws2\n"
            "bindsym $mod+3 workspace $ws3\n"
            "bindsym $mod+4 workspace $ws4\n"
            "bindsym $mod+Shift+1 move container to workspace $ws1\n"
            "bindsym $mod+Shift+2 move container to workspace $ws2\n"
            "bindsym $mod+Shift+3 move container to workspace $ws3\n"
            "bindsym $mod+Shift+4 move container to workspace $ws4\n"
            "\n"
            'exec --no-startup-id xsetroot -solid "#0b0e14"\n'
            "\n"
            "# Minimal dark colours\n"
            "client.focused          #2b3446 #1f6feb #ffffff #1f6feb #1f6feb\n"
            "client.focused_inactive #1a1f2b #121620 #9aa4b2 #1a1f2b #1a1f2b\n"
            "client.unfocused        #1a1f2b #121620 #9aa4b2 #1a1f2b #1a1f2b\n"
            "\n"
            "bar {\n"
            "    position top\n"
            "    mode hide\n"
            "    colors {\n"
            "        background #0b0e14\n"
            "        statusline #d7dde7\n"
            "        focused_workspace #1f6feb #1f6feb #ffffff\n"
            "        active_workspace #1a1f2b #1a1f2b #d7dde7\n"
            "        inactive_workspace #0b0e14 #0b0e14 #6b7280\n"
            "    }\n"
            "}\n"
        )

    if (plan.gpu_driver or "").lower() == "nvidia" and base != "independent":
        files["etc/X11/xorg.conf.d/20-nvidia.conf"] = (
            "# AI OS NVIDIA proprietary driver configuration\n"
            'Section "Device"\n'
            '    Identifier "AI OS NVIDIA"\n'
            '    Driver "nvidia"\n'
            '    Option "ForceFullCompositionPipeline" "on"\n'
            '    Option "Coolbits" "28"\n'
            "EndSection\n"
        )

    # ---- independent base runtime files ------------------------------------
    if base == "independent":
        files["init"] = (
            "#!/bin/busybox sh\n"
            "# AI OS minimal init (independent BusyBox base)\n"
            "/bin/busybox mount -t proc proc /proc 2>/dev/null || true\n"
            "/bin/busybox mount -t sysfs sys /sys 2>/dev/null || true\n"
            "/bin/busybox mount -t devtmpfs dev /dev 2>/dev/null || true\n"
            "/bin/busybox mount -t tmpfs tmpfs /tmp 2>/dev/null || true\n"
            "/bin/busybox hostname -F /etc/hostname 2>/dev/null || true\n"
            "/bin/busybox ip link set lo up 2>/dev/null || true\n"
            f'echo "AI OS ({plan.os_name}) ready. Minimal BusyBox environment."\n'
            'echo "Type poweroff -f to power off."\n'
            "exec /bin/busybox sh\n"
        )
        files["etc/inittab"] = (
            "::sysinit:/etc/init.d/rcS\n"
            "tty1::askfirst:-/bin/sh\n"
            "ttyS0::askfirst:-/bin/sh\n"
            "::ctrlaltdel:/sbin/reboot\n"
            "::shutdown:/bin/umount -a -r\n"
        )
        files["etc/init.d/rcS"] = (
            "#!/bin/busybox sh\n"
            "/bin/busybox mount -t proc proc /proc 2>/dev/null || true\n"
            "/bin/busybox mount -t sysfs sys /sys 2>/dev/null || true\n"
            "/bin/busybox mount -t devtmpfs dev /dev 2>/dev/null || true\n"
            "/bin/busybox hostname -F /etc/hostname 2>/dev/null || true\n"
            "/bin/busybox ip link set lo up 2>/dev/null || true\n"
            'for i in /sys/class/net/eth* /sys/class/net/en*; do\n'
            '    [ -e "$i" ] || continue\n'
            '    n="${i##*/}"\n'
            '    /bin/busybox ip link set "$n" up 2>/dev/null || true\n'
            '    /bin/busybox udhcpc -i "$n" -t 3 -T 2 -q -n 2>/dev/null || true\n'
            "done\n"
        )
        files["etc/passwd"] = (
            "root:x:0:0:root:/root:/bin/sh\n"
            "aios:x:1000:1000:AI OS User:/home/aios:/bin/sh\n"
        )
        files["etc/group"] = "root:x:0:\naios:x:1000:\n"
        files["etc/shadow"] = "root::19000:0:99999:7:::\n"
        files["etc/profile"] = (
            "export PATH=/bin:/sbin:/usr/bin:/usr/sbin\n"
            "export PS1='aios# '\n"
        )
    return files


# ---------------------------------------------------------------------------
# Verification checks
# ---------------------------------------------------------------------------
def _build_verify_checks(plan: InstallPlan, res: Resolution, services: list[str],
                         requested_packages: list[str]) -> list[dict]:
    base = plan.base
    checks: list[dict] = []

    def add(label: str, critical: bool = True, **kw: Any) -> None:
        check = {"type": kw.pop("type"), "critical": bool(critical), "label": label}
        check.update(kw)
        checks.append(check)

    if base == "independent":
        add("init script present and executable", True, type="executable", path="init")
        add("inittab present", True, type="file_exists", path="etc/inittab")
        add("inittab starts rcS", True, type="config_contains", path="etc/inittab", pattern="::sysinit:/etc/init.d/rcS")
        add("busybox binary present and executable", True, type="executable", path="bin/busybox")
        add("root shell applet present", True, type="symlink_resolves", path="bin/sh")
        add("busybox base selected", True, type="config_contains", path="etc/os-release", pattern="^AIOS_BASE=\"independent\"")
        add("fstab valid", True, type="fstab_valid", path="etc/fstab")
        add("updater manifest valid", True, type="updater_manifest", path="etc/aios/system.json")
        add("updater launcher present", False, type="executable", path="usr/local/sbin/aios-updater")
        return checks

    profile = BASE_PROFILES[base]
    add("kernel image present", True, type="glob_exists", pattern="boot/vmlinuz*")
    add("root shell present", True, type="executable", path="bin/sh")
    systemd_path = "lib/systemd/systemd" if base == "debian" else "usr/lib/systemd/systemd"
    add("systemd init present", True, type="glob_exists", pattern=systemd_path)
    add("fstab valid", True, type="fstab_valid", path="etc/fstab")
    if plan.encrypted and plan.mode == "disk":
        add("crypttab present for encrypted root", True, type="file_exists", path="etc/crypttab")
    add("os-release identifies system", True, type="config_contains", path="etc/os-release", pattern="^NAME=")
    add("updater manifest valid", True, type="updater_manifest", path="etc/aios/system.json")
    add("updater launcher present", True, type="executable", path="usr/local/sbin/aios-updater")
    cfg_path = _grub_config_path(base)
    add("bootloader references kernel", True, type="bootloader_has_kernel", path=cfg_path, pattern="vmlinuz|linux")
    if plan.display_server in ("x11", "wayland"):
        add(f"{plan.display_server} display stack present", True, type="display_stack", server=plan.display_server)
    if (plan.window_manager or "").lower() == "i3":
        add("i3 configuration present", True, type="config_contains", path="etc/skel/.config/i3/config", pattern="bindsym")
    if (plan.gpu_driver or "").lower() == "nvidia":
        add("NVIDIA X11 configuration present", True, type="config_contains",
            path="etc/X11/xorg.conf.d/20-nvidia.conf", pattern=r'Driver\s+"nvidia"')
    for unit in services:
        add(f"service enabled: {unit}", True, type="service_enabled", unit=unit)
    # Verify each explicitly requested component package is installed.
    for pkg in _dedupe(requested_packages):
        checks.append({"type": "package_installed", "name": pkg, "label": f"package installed: {pkg}", "critical": True})
    return checks


# ---------------------------------------------------------------------------
# Main planning entry point
# ---------------------------------------------------------------------------
def build_plan(request: str, inventory: HardwareInventory, *, base: str = "auto",
               target_device: str | None = None, target_root: str = "/mnt/aios-target",
               mode: str = "disk", os_name: str | None = None, encrypted: bool = False,
               updater_policy: str = "notify", approved_whole_disk: bool = False,
               resolution: Resolution | None = None) -> InstallPlan:
    """Create a complete installation plan."""
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Unsupported mode: {mode!r} (supported: {', '.join(SUPPORTED_MODES)})")
    if base != "auto" and base not in SUPPORTED_BASES:
        raise ValueError(f"Unsupported base: {base!r} (supported: {', '.join(SUPPORTED_BASES)})")
    if updater_policy not in UPDATER_POLICIES:
        raise ValueError(f"Unsupported updater policy: {updater_policy!r}")

    if resolution is None:
        from .compat import resolve  # imported lazily so planner tests can inject a fake
        resolution = resolve(request, inventory, base=base, encrypted=encrypted)
    res = Resolution.from_dict(resolution.to_dict())

    chosen_base = res.base if res.base in SUPPORTED_BASES else (base if base != "auto" else "debian")
    if base != "auto" and base != res.base and base in SUPPORTED_BASES:
        # Explicit override: keep the resolved component data but honour the base.
        chosen_base = base
    if chosen_base not in SUPPORTED_BASES:
        raise ValueError(f"Unsupported base from resolver: {chosen_base!r}")

    warnings: list[str] = list(res.warnings or [])
    compromises: list[str] = list(res.compromises or [])
    approvals: list[dict] = [dict(a) if isinstance(a, dict) else {"kind": str(a)} for a in (res.approvals_required or [])]

    # ---- OS name -----------------------------------------------------------
    requested_name = _clean_name(os_name) if os_name else None
    if not requested_name:
        requested_name = parse_os_name(request)
    final_name = requested_name or _default_os_name(res, chosen_base)

    manager = _manager_key(chosen_base)
    profile = BASE_PROFILES[chosen_base]
    boot_mode = "uefi" if inventory.firmware == "uefi" else "bios"
    device = ""
    partitions: list[dict] = []
    dual_boot = False
    use_free_space = False
    whole_disk = False

    if mode == "disk":
        if target_device:
            disk = _disk_by_path(inventory, target_device)
            if disk is None:
                raise ValueError(f"target device {target_device!r} is not present in the hardware inventory")
            if disk.is_live_media or disk.readonly:
                raise ValueError(f"target device {disk.path} is read-only or is the live boot media")
        else:
            disk = choose_target_disk(inventory, request)
            if disk is None:
                # Dual-boot fallback: an existing-OS disk with enough unallocated space.
                os_disks = [d for d in _usable_disks(inventory) if d.detected_os and d.free_bytes >= MIN_FREE_DISK_BYTES]
                if os_disks:
                    disk = max(os_disks, key=lambda d: d.free_bytes)
                else:
                    raise ValueError("no safe target disk available; specify target_device")
        device = disk.path
        if disk.detected_os:
            dual_boot = True
            os_list = ", ".join(disk.detected_os)
            if disk.free_bytes >= MIN_FREE_DISK_BYTES and not approved_whole_disk:
                use_free_space = True
                warnings.append(
                    f"Existing operating system(s) detected on {device} ({os_list}). "
                    "Only unallocated space on the disk is used; existing systems and data are preserved."
                )
                approvals.append({
                    "kind": "repartition",
                    "operation": f"Create AI OS partitions in unallocated space on {device}",
                    "target": device,
                    "consequences": (
                        f"Adds new GPT partitions in free space on {device}. Existing partitions and "
                        f"operating systems ({os_list}) are preserved."
                    ),
                    "stage": "partition",
                })
            elif not approved_whole_disk:
                whole_disk = True
                warnings.append(
                    f"Existing operating system(s) detected on {device} ({os_list}), and not enough "
                    "unallocated space is available. Erasing the whole disk requires explicit approval."
                )
                approvals.append({
                    "kind": "erase_disk",
                    "operation": f"Erase and repartition the whole disk {device}",
                    "target": device,
                    "consequences": (
                        f"ALL data on {device} will be destroyed, including the existing operating "
                        f"system(s): {os_list}. This cannot be undone."
                    ),
                    "stage": "partition",
                })
            else:
                whole_disk = True
                warnings.append(
                    f"Whole-disk erase approved for {device}; existing operating system(s) ({os_list}) will be removed."
                )
                approvals.append({
                    "kind": "erase_disk",
                    "operation": f"Erase and repartition the whole disk {device}",
                    "target": device,
                    "consequences": (
                        f"ALL data on {device} will be destroyed, including the existing operating "
                        f"system(s): {os_list}. This cannot be undone."
                    ),
                    "stage": "partition",
                })
        else:
            whole_disk = True
        partitions = plan_partitioning(disk, boot_mode, "disk", encrypted=encrypted,
                                       dual_boot=dual_boot, use_free_space=use_free_space)
        approvals.append({
            "kind": "partition_disk",
            "operation": f"Partition {device} for AI OS ({boot_mode})",
            "target": device,
            "consequences": (
                f"Creates GPT partition entries on {device}. "
                + ("Existing partitions are preserved; new partitions use free space." if use_free_space
                   else "The existing partition table is replaced.")
            ),
            "stage": "partition",
        })
        approvals.append({
            "kind": "format_disk",
            "operation": f"Format partitions on {device} for {final_name}",
            "target": device,
            "consequences": (
                f"Formats the new root partition on {device} (ext4{' inside LUKS encryption' if encrypted else ''})"
                + (" and the EFI system partition (FAT32)" if boot_mode == "uefi" else "")
                + ". Data in newly formatted partitions is destroyed."
            ),
            "stage": "format",
        })
    else:
        # rootfs/directory build: no device is touched.
        if target_device:
            warnings.append("mode='rootfs' does not touch block devices; target_device is ignored.")
        device = ""
        partitions = []
        if chosen_base != "independent":
            warnings.append(
                f"rootfs mode with the {chosen_base} base runs debootstrap/pacstrap/dnf and chroot steps "
                "and therefore needs root (or user namespaces) on the build host. No bootloader is installed."
            )
        else:
            warnings.append("rootfs mode: no bootloader is installed; boot the rootfs via an initramfs or 9p.")

    # ---- Packages ----------------------------------------------------------
    package_map: dict[str, list[str]] = {}
    for key, value in (res.packages or {}).items():
        package_map[key] = _dedupe([x if isinstance(x, dict) else str(x) for x in (value or [])])
    requested_packages = [str(x) for x in package_map.get(manager, [])] if manager else []
    source_entries = list(package_map.get("source", []) or [])
    if manager:
        package_map[manager] = _dedupe(_base_packages(chosen_base, boot_mode, encrypted) + requested_packages)
    else:
        package_map = {k: v for k, v in package_map.items() if k != "source"}

    # ---- Services ----------------------------------------------------------
    raw_services = list(res.services or [])
    if chosen_base != "independent":
        if "NetworkManager.service" not in _normalize_services(raw_services, chosen_base):
            raw_services.insert(0, "NetworkManager")
    services = _normalize_services(raw_services, chosen_base) if chosen_base != "independent" else []
    if chosen_base == "independent" and raw_services:
        warnings.append(
            "The independent BusyBox base has no service manager; requested services are not enabled: "
            + ", ".join(raw_services)
        )

    # ---- Base-specific warnings -------------------------------------------
    display_server = (res.display_server or "none").lower()
    if display_server not in ("x11", "wayland", "none", ""):
        display_server = "none"
    wm = (res.window_manager or "").lower()
    if chosen_base == "independent" and (display_server in ("x11", "wayland") or res.multilib
                                         or "gaming" in [c.lower() for c in (res.categories or [])]):
        msg = (
            "The independent base builds only a minimal BusyBox system; the requested graphical, "
            "gaming, or multilib components need source-built packages that this plan does not "
            "install automatically."
        )
        warnings.append(msg)
        if msg not in compromises:
            compromises.append(msg)
        if display_server in ("x11", "wayland"):
            display_server = "none"
    if chosen_base == "debian" and boot_mode == "uefi" and inventory.secure_boot:
        msg = (
            "Secure Boot is enabled. Signed shim and GRUB packages are installed with a signed UEFI "
            "boot chain; kernel signature enforcement depends on the distribution's signed kernel "
            "packages. Verify with 'mokutil --sb-state' after reboot."
        )
        warnings.append(msg)
    if chosen_base in ("arch",) and boot_mode == "uefi" and inventory.secure_boot:
        msg = (
            "Secure Boot is enabled, but the Arch base does not install a pre-signed shim by default. "
            "Enroll custom keys (for example with sbctl) or disable Secure Boot before booting."
        )
        warnings.append(msg)
        if msg not in compromises:
            compromises.append(msg)
    if chosen_base == "arch":
        warnings.append(
            "The Arch base stage uses 'pacstrap' and 'arch-chroot', which must run from an Arch Linux "
            "environment with the arch-install-scripts package."
        )
    if chosen_base == "fedora" and boot_mode == "uefi" and inventory.secure_boot:
        warnings.append(
            "Secure Boot is enabled: Fedora shim packages are installed. Confirm Secure Boot signing "
            "state after installation with 'mokutil --sb-state'."
        )
    if chosen_base == "independent":
        warnings.append(
            "The independent base has no login authentication; do not expose it to untrusted networks."
        )
    if display_server == "wayland" and (res.gpu_driver or "").lower() == "nvidia":
        warnings.append("NVIDIA proprietary driver with Wayland: X11 is more compatible for some setups.")

    # ---- Updater policy ----------------------------------------------------
    updater_pol = {
        "policy": updater_policy,
        "auto_updates": updater_policy in ("auto", "security"),
        "snapshots": "tar",
        "gui": True,
        "ai_required": False,
    }

    # ---- Estimates (labelled) ----------------------------------------------
    download_mb = float(profile["download_mb"]) + float(res.download_mb or 0.0)
    installed_mb = float(profile["installed_mb"]) + float(res.installed_mb or 0.0)
    minutes_min = max(1, int(math.ceil(download_mb / 150.0 + installed_mb / 300.0)))
    minutes_max = max(minutes_min + 1, int(math.ceil(minutes_min * 2.2 + 1)))
    estimates = {
        "labelled": True,
        "kind": "estimate",
        "download_mb": round(download_mb, 1),
        "installed_mb": round(installed_mb, 1),
        "minutes_min": minutes_min,
        "minutes_max": minutes_max,
        "basis": "Estimate only: assumes about 20 Mbit/s download and SSD-speed install. Actual values vary.",
    }

    plan = InstallPlan(
        request=request,
        os_name=final_name,
        strategy=("independent" if chosen_base == "independent" and res.strategy in ("", "existing_distro")
                  else (res.strategy or "existing_distro")),
        base=chosen_base,
        target_device=device,
        target_root=target_root,
        mode=mode,
        partition_plan=partitions,
        filesystem="ext4",
        boot_mode=boot_mode,
        encrypted=bool(encrypted),
        multilib=bool(res.multilib),
        display_server=display_server,
        desktop=res.desktop or "",
        window_manager=res.window_manager or "",
        gpu_driver=res.gpu_driver or "auto",
        package_manager=profile["package_manager"],
        components=list(res.components or []),
        packages=package_map,
        estimates=estimates,
        updater_policy=updater_pol,
        warnings=warnings,
        compromises=_dedupe(compromises),
        approvals_required=approvals,
    )

    # ---- Stages ------------------------------------------------------------
    stages: list[PlannedStage] = []
    root = target_root

    # 1. preflight
    if mode == "disk":
        preflight_cmds: list[Any] = [["test", "-b", device]]
    else:
        preflight_cmds = [["mkdir", "-p", root]]
    stages.append(PlannedStage(
        id="preflight",
        title="Preflight checks",
        description="Check the target device or prepare the target directory.",
        commands=preflight_cmds,
    ))

    # 2. disk preparation
    root_dev = ""
    if mode == "disk":
        partition_cmds = _partition_commands(device, partitions, use_free_space)
        stages.append(PlannedStage(
            id="partition",
            title="Partition target disk",
            description=f"Create GPT partitions on {device} ({'in unallocated space' if use_free_space else 'whole disk'}).",
            commands=partition_cmds,
            destructive=True,
            requires_approval=True,
            verify_checks=[],
        ))
        efi_part = next((p for p in partitions if p["role"] == "efi"), None)
        root_part = next(p for p in partitions if p["role"] == "root")
        format_cmds: list[Any] = []
        if efi_part:
            format_cmds.append(["mkfs.vfat", "-F32", "-n", "AIOS-EFI", efi_part["name"]])
        if encrypted:
            format_cmds += [
                ["cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode", root_part["name"]],
                ["cryptsetup", "open", root_part["name"], "aios_crypt"],
                ["mkfs.ext4", "-F", "-L", "AIOS-ROOT", "/dev/mapper/aios_crypt"],
            ]
            root_dev = "/dev/mapper/aios_crypt"
        else:
            format_cmds.append(["mkfs.ext4", "-F", "-L", "AIOS-ROOT", root_part["name"]])
            root_dev = root_part["name"]
        stages.append(PlannedStage(
            id="format",
            title="Create filesystems",
            description="Format the new partitions (destructive: erases data in those partitions).",
            commands=format_cmds,
            destructive=True,
            requires_approval=True,
        ))
        mount_cmds: list[Any] = [["mount", root_dev, root]]
        if efi_part:
            mount_cmds += [["mkdir", "-p", f"{root}/boot/efi"], ["mount", efi_part["name"], f"{root}/boot/efi"]]
        stages.append(PlannedStage(
            id="mount",
            title="Mount target filesystems",
            commands=mount_cmds,
        ))
    else:
        stages.append(PlannedStage(
            id="prepare",
            title="Prepare target root directory",
            commands=[],
            description="The target directory was created in preflight.",
        ))

    # 3. base system
    base_stage_files: dict[str, str] = {}
    if chosen_base == "debian":
        pkgs = package_map.get("apt", [])
        debootstrap = ["debootstrap", "--arch=amd64", "--variant=minbase", "stable", root, "http://deb.debian.org/debian"]
        base_cmds: list[Any] = [
            debootstrap,
            ["chroot", root, "apt-get", "update"],
            ["chroot", root, "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y",
             "--no-install-recommends", *pkgs],
            ["chroot", root, "apt-get", "clean"],
            ["chroot", root, "update-initramfs", "-c", "-k", "all"],
        ]
        base_description = "Install a minimal Debian base with debootstrap and apt, then add requested packages."
    elif chosen_base == "arch":
        pkgs = package_map.get("pacman", [])
        base_cmds = [
            ["pacstrap", "-K", root, *pkgs],
            ["arch-chroot", root, "mkinitcpio", "-P"],
        ]
        base_description = "Install an Arch Linux base with pacstrap and add requested packages."
    elif chosen_base == "fedora":
        pkgs = package_map.get("dnf", [])
        base_cmds = [
            ["dnf", "--installroot", root, "--releasever", "42", "--setopt=install_weak_deps=False",
             "install", "-y", *pkgs],
            ["chroot", root, "dracut", "--regenerate-all", "--force"],
        ]
        base_description = "Install a Fedora base with dnf --installroot and add requested packages."
    else:  # independent
        script_rel = "root/aios-build-rootfs.sh"
        base_stage_files[script_rel] = _independent_build_script()
        base_cmds = [["sh", f"{root}/{script_rel}", root]]
        base_description = "Construct an independent minimal BusyBox root filesystem without a distribution package manager."

    stages.append(PlannedStage(
        id="base",
        title=f"Install {chosen_base} base system",
        description=base_description,
        commands=base_cmds,
        files=base_stage_files,
    ))

    # 3b. optional source builds
    source_build_cmds: list[Any] = []
    unresolved_source: list[str] = []
    for entry in source_entries:
        if isinstance(entry, dict) and entry.get("build_commands"):
            source_build_cmds.extend(entry.get("build_commands", []))
        else:
            unresolved_source.append(str(entry))
    if unresolved_source:
        warnings.append(
            "Source components need build recipes resolved during research before installation: "
            + ", ".join(unresolved_source)
        )
    if source_build_cmds:
        stages.append(PlannedStage(
            id="source_build",
            title="Build source components",
            description="Build and install source components using recorded recipes.",
            commands=source_build_cmds,
            optional=True,
        ))

    # 4. configuration
    configure_cmds: list[Any] = []
    if chosen_base != "independent":
        configure_cmds.append(_in_chroot(chosen_base, root, ["sh", "-c", _chroot_user_setup()]))
        for unit in services:
            configure_cmds.append(_in_chroot(chosen_base, root, ["systemctl", "enable", unit]))
    stages.append(PlannedStage(
        id="configure",
        title="Configure the new system",
        description="Write system configuration, create the user, enable services, and install desktop/gaming configuration.",
        commands=configure_cmds,
    ))

    # 5. bootloader
    bootloader_cmds: list[Any] = []
    bootloader_checks: list[dict] = []
    cfg_rel = _grub_config_path(chosen_base)
    if chosen_base in ("debian", "arch", "fedora") and chosen_base != "independent":
        if mode == "disk":
            if chosen_base == "fedora":
                if boot_mode == "uefi":
                    bootloader_cmds = [
                        ["chroot", root, "grub2-install", "--target=x86_64-efi", "--efi-directory=/boot/efi",
                         "--bootloader-id=AIOS", "--recheck"],
                        ["chroot", root, "grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"],
                    ]
                else:
                    bootloader_cmds = [
                        ["chroot", root, "grub2-install", "--target=i386-pc", "--recheck", device],
                        ["chroot", root, "grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"],
                    ]
            else:
                grub_cmd = ["grub-install"]
                if boot_mode == "uefi":
                    grub_cmd += ["--target=x86_64-efi", "--efi-directory=/boot/efi", "--bootloader-id=AIOS"]
                    if chosen_base == "debian":
                        grub_cmd.append("--uefi-secure-boot")
                    grub_cmd.append("--recheck")
                else:
                    grub_cmd += ["--target=i386-pc", "--recheck", device]
                bootloader_cmds = [
                    _in_chroot(chosen_base, root, grub_cmd),
                    _in_chroot(chosen_base, root, ["grub-mkconfig", "-o", "/boot/grub/grub.cfg"]),
                ]
        bootloader_checks.append({
            "type": "bootloader_has_kernel", "label": "bootloader references kernel",
            "path": cfg_rel, "pattern": "vmlinuz|linux", "critical": True,
        })
        stages.append(PlannedStage(
            id="bootloader",
            title="Install bootloader",
            description="Install GRUB and generate the boot configuration.",
            commands=bootloader_cmds,
            verify_checks=bootloader_checks,
        ))
    else:
        stages.append(PlannedStage(
            id="bootloader",
            title="Write reference boot configuration",
            description="Write a reference GRUB configuration for the independent base (no bootloader binary is installed).",
            commands=[],
        ))

    # 6. finalize
    finalize_cmds: list[Any] = []
    chmod_paths = [f"{root}/usr/local/sbin/aios-updater"]
    if chosen_base == "independent":
        chmod_paths += [f"{root}/init", f"{root}/etc/init.d/rcS"]
    finalize_cmds.append(["chmod", "0755", *chmod_paths])
    if chosen_base == "independent":
        finalize_cmds.append(["rm", "-f", f"{root}/root/aios-build-rootfs.sh"])
    finalize_cmds.append(["sync"])
    stages.append(PlannedStage(
        id="finalize",
        title="Finalize installation",
        description="Set executable bits, remove build helpers, and flush writes to disk.",
        commands=finalize_cmds,
    ))

    # ---- Generated files ---------------------------------------------------
    generated = _build_generated_files(plan, services, source_entries)
    for stage in stages:
        if stage.id == "configure":
            stage.files = dict(generated)
    plan.generated_files = generated

    # ---- Verification ------------------------------------------------------
    plan.verify_checks = _build_verify_checks(plan, res, services, requested_packages)
    plan.stages = stages

    return plan


def plan_os_label(res: Resolution, base: str) -> str:
    return _default_os_name(res, base)


def render_plan_summary(plan: InstallPlan) -> str:
    """Human-readable summary of an installation plan."""
    lines: list[str] = []
    lines.append(f"AI OS installation plan: {plan.os_name}")
    lines.append("=" * (24 + len(plan.os_name)))
    lines.append(f"Request:      {plan.request or '(none)'}")
    lines.append(f"Base:         {plan.base} ({plan.strategy}); package manager: {plan.package_manager}")
    if plan.mode == "disk":
        enc = "encrypted (LUKS)" if plan.encrypted else "not encrypted"
        lines.append(f"Target disk:  {plan.target_device} ({plan.boot_mode}, {plan.filesystem}, {enc})")
        for part in plan.partition_plan:
            lines.append(
                f"  - partition {part['index']}: {part['name']} role={part['role']} size={part['size']} "
                f"fstype={part['fstype'] or '-'} mount={part['mountpoint'] or '-'}"
            )
    else:
        lines.append(f"Target root:  {plan.target_root} (directory build; no disk changes)")
    lines.append(f"Desktop:      display={plan.display_server or 'none'} desktop={plan.desktop or 'none'} "
                 f"wm={plan.window_manager or 'none'} gpu_driver={plan.gpu_driver} multilib={'yes' if plan.multilib else 'no'}")
    lines.append(f"Components:   {', '.join(plan.components) if plan.components else '(none)'}")
    pkg_counts = ", ".join(f"{k}={len(v)}" for k, v in plan.packages.items() if v)
    lines.append(f"Packages:     {pkg_counts or '(none)'}")
    est = plan.estimates
    lines.append("Estimates (labelled estimates, not measurements):")
    lines.append(f"  Download:   about {est.get('download_mb', 0)} MB")
    lines.append(f"  Installed:  about {est.get('installed_mb', 0)} MB")
    lines.append(f"  Duration:   about {est.get('minutes_min', 0)}-{est.get('minutes_max', 0)} minutes")
    lines.append(f"Updater:      policy={plan.updater_policy.get('policy')} snapshots={plan.updater_policy.get('snapshots')} "
                 f"ai_required={'yes' if plan.updater_policy.get('ai_required') else 'no'}")
    if plan.warnings:
        lines.append("Warnings:")
        for warning in plan.warnings:
            lines.append(f"  - {warning}")
    if plan.compromises:
        lines.append("Compromises:")
        for compromise in plan.compromises:
            lines.append(f"  - {compromise}")
    if plan.approvals_required:
        lines.append("Approvals required:")
        for approval in plan.approvals_required:
            lines.append(
                f"  - [{approval.get('kind', 'approval')}] {approval.get('operation', '')} "
                f"(target: {approval.get('target', 'unspecified')}) -- {approval.get('consequences', '')}"
            )
    lines.append(f"Stages:       {', '.join(stage.id for stage in plan.stages)}")
    lines.append(f"Verification: {len(plan.verify_checks)} checks")
    return "\n".join(lines)
