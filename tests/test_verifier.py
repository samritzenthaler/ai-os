"""Tests for aios.verifier."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from aios.verifier import (
    Verifier, normalize_checks, resolve_in_root, safe_rel, verify_installation,
)


def make_root(tmp: str) -> Path:
    root = Path(tmp) / "root"
    (root / "etc/aios").mkdir(parents=True)
    (root / "etc/systemd/system/multi-user.target.wants").mkdir(parents=True)
    (root / "boot/grub").mkdir(parents=True)
    (root / "bin").mkdir(parents=True)
    (root / "lib/systemd").mkdir(parents=True)
    (root / "usr/bin").mkdir(parents=True)
    (root / "var/lib/dpkg").mkdir(parents=True)
    (root / "etc/os-release").write_text('NAME="AI OS Gaming"\nID=debian\n')
    (root / "etc/fstab").write_text(
        "# AI OS fstab\nproc /proc proc defaults 0 0\n"
        "UUID=1234-5678 / ext4 defaults,noatime 0 1\n"
        "/dev/sda1 /boot/efi vfat umask=0077 0 1 # EFI\n"
    )
    manifest = {
        "schema_version": 1, "os_name": "AI OS Gaming", "base": "debian",
        "package_managers": ["apt"], "components": ["base-debian", "xorg", "i3"],
        "update_policy": "notify", "services": ["NetworkManager.service"],
    }
    (root / "etc/aios/system.json").write_text(json.dumps(manifest))
    (root / "boot/vmlinuz-6.8.0-test").write_bytes(b"\x7fELFkernel")
    (root / "boot/grub/grub.cfg").write_text(
        'menuentry "AI OS" {\n  linux /boot/vmlinuz-6.8.0-test root=UUID=1234-5678 rw\n  initrd /boot/initrd.img\n}\n'
    )
    busybox = root / "bin/busybox"
    busybox.write_bytes(b"#!/bin/sh\necho busybox\n")
    busybox.chmod(0o755)
    os.symlink("busybox", root / "bin/sh")
    systemd = root / "lib/systemd/systemd"
    systemd.write_bytes(b"#!/bin/sh\nexit 0\n")
    systemd.chmod(0o755)
    (root / "usr/bin/Xorg").write_bytes(b"#!/bin/sh\nexit 0\n")
    (root / "usr/bin/Xorg").chmod(0o755)
    (root / "usr/bin/i3").write_bytes(b"#!/bin/sh\nexit 0\n")
    (root / "usr/bin/i3").chmod(0o755)
    # dpkg database
    status = (
        "Package: base-files\nArchitecture: amd64\nStatus: install ok installed\n\n"
        "Package: steam-installer\nArchitecture: amd64\nStatus: install ok installed\n\n"
        "Package: libgl1\nArchitecture: i386\nStatus: install ok installed\n\n"
        "Package: removed-pkg\nArchitecture: amd64\nStatus: deinstall ok config-files\n\n"
        "Package: dpkg\nArchitecture: amd64\nStatus: install ok installed\n\n"
    )
    (root / "var/lib/dpkg/status").write_text(status)
    wants = root / "etc/systemd/system/multi-user.target.wants"
    (root / "etc/systemd/system/NetworkManager.service").write_text("[Unit]\n")
    os.symlink("../NetworkManager.service", wants / "NetworkManager.service")
    (root / "lib/x86_64-linux-gnu").mkdir(parents=True)
    (root / "lib/x86_64-linux-gnu/libc.so.6").write_bytes(b"lib")
    return root


class VerifierTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_root(self.tmp.name)
        self.v = Verifier(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def one(self, check: dict):
        return self.v.verify_check(check)

    # -- basic checks ------------------------------------------------------
    def test_full_good_installation_passes(self):
        checks = [
            {"type": "file_exists", "path": "etc/fstab"},
            {"type": "glob_exists", "pattern": "boot/vmlinuz*"},
            {"type": "executable", "path": "bin/sh"},
            {"type": "executable", "path": "lib/systemd/systemd"},
            {"type": "config_contains", "path": "etc/fstab", "pattern": "UUID="},
            {"type": "fstab_valid", "path": "etc/fstab"},
            {"type": "bootloader_has_kernel", "path": "boot/grub/grub.cfg"},
            {"type": "service_enabled", "unit": "NetworkManager.service"},
            {"type": "package_installed", "name": "base-files"},
            {"type": "package_installed", "name": "steam-installer"},
            {"type": "package_installed", "name": "libgl1:i386"},
            {"type": "file_not_empty", "path": "boot/vmlinuz-6.8.0-test"},
            {"type": "symlink_resolves", "path": "bin/sh"},
            {"type": "lib_resolves", "path": "bin/busybox", "libs": ["libc.so.6"]},
            {"type": "display_stack", "server": "x11"},
            {"type": "updater_manifest", "path": "etc/aios/system.json"},
        ]
        res = self.v.verify(checks)
        self.assertTrue(res.ok, res.summary + " " + str([(c.name, c.detail) for c in res.checks if not c.ok]))
        self.assertEqual(len(res.checks), len(checks))
        self.assertIn("16/16 checks passed", res.summary)

    def test_file_exists_and_not_empty(self):
        self.assertTrue(self.one({"type": "file_exists", "path": "etc/fstab"}).ok)
        self.assertFalse(self.one({"type": "file_exists", "path": "etc/missing"}).ok)
        self.assertFalse(self.one({"type": "file_exists", "path": "etc/fstab", "min_size": 10**6}).ok)
        self.assertTrue(self.one({"type": "file_not_empty", "path": "etc/fstab"}).ok)
        (self.root / "etc/empty").write_text("")
        self.assertFalse(self.one({"type": "file_not_empty", "path": "etc/empty"}).ok)
        os.symlink("does-not-exist", self.root / "etc/broken-link")
        self.assertFalse(self.one({"type": "file_exists", "path": "etc/broken-link"}).ok)

    def test_glob_exists(self):
        self.assertTrue(self.one({"type": "glob_exists", "pattern": "boot/vmlinuz*"}).ok)
        self.assertFalse(self.one({"type": "glob_exists", "pattern": "boot/nothere*"}).ok)
        self.assertFalse(self.one({"type": "glob_exists", "pattern": "../*"}).ok)
        self.assertFalse(self.one({"type": "glob_exists", "pattern": "/etc/fstab"}).ok)
        # directories do not satisfy a file glob
        self.assertFalse(self.one({"type": "glob_exists", "pattern": "etc/systemd*"}).ok)

    def test_executable(self):
        self.assertTrue(self.one({"type": "executable", "path": "bin/busybox"}).ok)
        (self.root / "bin/notexec").write_text("x")
        (self.root / "bin/notexec").chmod(0o644)
        r = self.one({"type": "executable", "path": "bin/notexec"})
        self.assertFalse(r.ok)
        self.assertIn("not executable", r.detail)
        self.assertFalse(self.one({"type": "executable", "path": "bin/missing"}).ok)

    def test_config_contains(self):
        self.assertTrue(self.one({"type": "config_contains", "path": "etc/fstab", "pattern": r"^UUID="}).ok)
        self.assertFalse(self.one({"type": "config_contains", "path": "etc/fstab", "pattern": "NO_SUCH"}).ok)
        self.assertFalse(self.one({"type": "config_contains", "path": "etc/nope", "pattern": "x"}).ok)
        self.assertFalse(self.one({"type": "config_contains", "path": "etc/fstab"}).ok)
        self.assertFalse(self.one({"type": "config_contains", "path": "etc/fstab", "pattern": "("}).ok)

    # -- fstab -------------------------------------------------------------
    def test_fstab_invalid_variants(self):
        fstab = self.root / "etc/fstab"
        fstab.write_text("/dev/sda2 / ext4 defaults\n")
        r = self.one({"type": "fstab_valid", "path": "etc/fstab"})
        self.assertFalse(r.ok)
        self.assertIn("6 fields", r.detail)
        fstab.write_text("/dev/sda2 / ext4 defaults 0 1\n/dev/sdb1 /data ext4 defaults zero 2\n")
        r = self.one({"type": "fstab_valid", "path": "etc/fstab"})
        self.assertFalse(r.ok)
        self.assertIn("integers", r.detail)
        fstab.write_text("proc /proc proc defaults 0 0\n")
        r = self.one({"type": "fstab_valid", "path": "etc/fstab"})
        self.assertFalse(r.ok)
        self.assertIn("root", r.detail)
        fstab.unlink()
        self.assertFalse(self.one({"type": "fstab_valid", "path": "etc/fstab"}).ok)

    # -- bootloader --------------------------------------------------------
    def test_bootloader_has_kernel(self):
        self.assertTrue(self.one({"type": "bootloader_has_kernel", "path": "boot/grub/grub.cfg"}).ok)
        self.assertFalse(self.one({"type": "bootloader_has_kernel", "path": "boot/grub/grub.cfg", "pattern": "windows"}).ok)
        (self.root / "boot/grub/grub.cfg").write_text('# empty config\n')
        self.assertFalse(self.one({"type": "bootloader_has_kernel", "path": "boot/grub/grub.cfg"}).ok)
        self.assertFalse(self.one({"type": "bootloader_has_kernel", "path": "boot/grub/missing.cfg"}).ok)

    # -- services ----------------------------------------------------------
    def test_service_enabled(self):
        self.assertTrue(self.one({"type": "service_enabled", "unit": "NetworkManager.service"}).ok)
        self.assertFalse(self.one({"type": "service_enabled", "unit": "sshd.service"}).ok)
        # Listed in manifest services also counts.
        svc = self.root / "etc/systemd/system/multi-user.target.wants/pipewire.service"
        self.assertFalse(self.one({"type": "service_enabled", "unit": "pipewire.service"}).ok)
        manifest = json.loads((self.root / "etc/aios/system.json").read_text())
        manifest["services"].append("pipewire.service")
        (self.root / "etc/aios/system.json").write_text(json.dumps(manifest))
        self.v = Verifier(self.root)
        self.assertTrue(self.one({"type": "service_enabled", "unit": "pipewire.service"}).ok)
        # Wants symlink works even without manifest.
        manifest["services"] = []
        (self.root / "etc/aios/system.json").write_text(json.dumps(manifest))
        self.v = Verifier(self.root)
        self.assertFalse(self.one({"type": "service_enabled", "unit": "pipewire.service"}).ok)
        os.symlink("../pipewire.service", svc)
        (self.root / "etc/systemd/system/pipewire.service").write_text("[Unit]\n")
        self.assertTrue(self.one({"type": "service_enabled", "unit": "pipewire.service"}).ok)

    # -- packages ----------------------------------------------------------
    def test_package_installed_dpkg(self):
        self.assertTrue(self.one({"type": "package_installed", "name": "dpkg"}).ok)
        self.assertTrue(self.one({"type": "package_installed", "name": "libgl1:i386"}).ok)
        self.assertFalse(self.one({"type": "package_installed", "name": "libgl1"}).ok)  # only i386 entry exists? amd64 missing
        self.assertFalse(self.one({"type": "package_installed", "name": "removed-pkg"}).ok)
        self.assertFalse(self.one({"type": "package_installed", "name": "ghost-pkg"}).ok)

    def test_package_installed_apk_and_pacman(self):
        root = Path(self.tmp.name) / "other"
        (root / "lib/apk/db").mkdir(parents=True)
        (root / "lib/apk/db/installed").write_text("P:busybox\nV:1.36\n\nP:musl\nV:1.2\n\n")
        v = Verifier(root)
        self.assertTrue(v.verify_check({"type": "package_installed", "name": "busybox"}).ok)
        self.assertFalse(v.verify_check({"type": "package_installed", "name": "steam"}).ok)
        root2 = Path(self.tmp.name) / "arch"
        (root2 / "var/lib/pacman/local/linux-6.8.1-1").mkdir(parents=True)
        (root2 / "var/lib/pacman/local/linux-6.8.1-1/desc").write_text("%NAME%\nlinux\n\n%VERSION%\n6.8.1-1\n")
        v2 = Verifier(root2)
        self.assertTrue(v2.verify_check({"type": "package_installed", "name": "linux"}).ok)
        self.assertFalse(v2.verify_check({"type": "package_installed", "name": "vim"}).ok)

    def test_package_installed_no_database(self):
        root = Path(self.tmp.name) / "nodb"
        root.mkdir()
        v = Verifier(root)
        r = v.verify_check({"type": "package_installed", "name": "bash"})
        self.assertFalse(r.ok)
        self.assertIn("not recorded", r.detail)

    # -- symlinks and libs -------------------------------------------------
    def test_symlink_resolves_absolute_and_relative(self):
        self.assertTrue(self.one({"type": "symlink_resolves", "path": "bin/sh"}).ok)
        # absolute symlink inside target (root-relative)
        os.symlink("/usr/bin/Xorg", self.root / "bin/x-start")
        self.assertTrue(self.one({"type": "symlink_resolves", "path": "bin/x-start"}).ok)
        # broken
        os.symlink("nowhere", self.root / "bin/broken")
        r = self.one({"type": "symlink_resolves", "path": "bin/broken"})
        self.assertFalse(r.ok)
        self.assertIn("broken", r.detail)
        self.assertFalse(self.one({"type": "symlink_resolves", "path": "bin/missing"}).ok)
        # loop
        os.symlink("loop-b", self.root / "bin/loop-a")
        os.symlink("loop-a", self.root / "bin/loop-b")
        self.assertFalse(self.one({"type": "symlink_resolves", "path": "bin/loop-a"}).ok)
        # escape attempt
        os.symlink("../../../etc/passwd", self.root / "bin/escape")
        self.assertFalse(self.one({"type": "symlink_resolves", "path": "bin/escape"}).ok)

    def test_resolve_in_root_rejects_escapes(self):
        self.assertIsNone(resolve_in_root(self.root, "../outside"))
        self.assertIsNone(resolve_in_root(self.root, "/etc/passwd"))
        self.assertIsNone(safe_rel(self.root, "a/../../x"))
        self.assertEqual(safe_rel(self.root, "etc/fstab"), self.root / "etc/fstab")
        # symlinked directory escaping the root must not be followed
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "secret").write_text("secret")
        os.symlink(str(outside), self.root / "escape-dir")
        self.assertIsNone(resolve_in_root(self.root, "escape-dir/secret"))

    def test_lib_resolves(self):
        self.assertTrue(self.one({"type": "lib_resolves", "path": "bin/busybox"}).ok)
        self.assertTrue(self.one({"type": "lib_resolves", "path": "bin/busybox", "libs": ["libc.so.6"]}).ok)
        r = self.one({"type": "lib_resolves", "path": "bin/busybox", "libs": ["libc.so.6", "libnope.so.1"]})
        self.assertFalse(r.ok)
        self.assertIn("libnope.so.1", r.detail)
        self.assertFalse(self.one({"type": "lib_resolves", "path": "bin/missing", "libs": []}).ok)
        # versioned soname glob (libc.so.6 matched by libc.so pattern)
        self.assertTrue(self.one({"type": "lib_resolves", "path": "bin/busybox", "libs": ["libc.so"]}).ok)

    # -- display stack -----------------------------------------------------
    def test_display_stack(self):
        self.assertTrue(self.one({"type": "display_stack", "server": "x11"}).ok)
        self.assertTrue(self.one({"type": "display_stack", "server": "none"}).ok)
        self.assertFalse(self.one({"type": "display_stack", "server": "wayland"}).ok)
        (self.root / "usr/bin/sway").write_bytes(b"#!/bin/sh\n")
        self.assertTrue(self.one({"type": "display_stack", "server": "wayland"}).ok)
        self.assertFalse(self.one({"type": "display_stack", "server": "mir"}).ok)
        os.unlink(self.root / "usr/bin/Xorg")
        self.assertFalse(self.one({"type": "display_stack", "server": "x11"}).ok)
        # Xwayland + wayland sessions counts as wayland
        (self.root / "usr/bin/sway").unlink()
        (self.root / "usr/share/wayland-sessions").mkdir(parents=True)
        (self.root / "usr/share/wayland-sessions/kde.desktop").write_text("[Desktop Entry]\n")
        (self.root / "usr/bin/Xwayland").write_bytes(b"#!/bin/sh\n")
        (self.root / "usr/bin/Xwayland").chmod(0o755)
        self.assertTrue(self.one({"type": "display_stack", "server": "wayland"}).ok)

    # -- manifest ----------------------------------------------------------
    def test_updater_manifest(self):
        self.assertTrue(self.one({"type": "updater_manifest", "path": "etc/aios/system.json"}).ok)
        manifest = json.loads((self.root / "etc/aios/system.json").read_text())
        (self.root / "etc/aios/bad.json").write_text(json.dumps({k: v for k, v in manifest.items() if k != "base"}))
        r = self.one({"type": "updater_manifest", "path": "etc/aios/bad.json"})
        self.assertFalse(r.ok)
        self.assertIn("base", r.detail)
        (self.root / "etc/aios/bad2.json").write_text("{not json")
        self.assertFalse(self.one({"type": "updater_manifest", "path": "etc/aios/bad2.json"}).ok)
        bad = dict(manifest, base="windows", update_policy="always", schema_version="1")
        (self.root / "etc/aios/bad3.json").write_text(json.dumps(bad))
        r = self.one({"type": "updater_manifest", "path": "etc/aios/bad3.json"})
        self.assertFalse(r.ok)
        self.assertIn("base", r.detail)
        self.assertIn("update_policy", r.detail)
        self.assertFalse(self.one({"type": "updater_manifest", "path": "etc/aios/missing.json"}).ok)

    # -- custom checks and runners ----------------------------------------
    def test_custom_check_with_runners(self):
        seen = []

        def runner(argv, timeout=60):
            seen.append(argv)
            if argv[-1] == "ok":
                return 0, "all good", ""
            return 3, "", "boom"

        r = self.one({"type": "custom", "command": ["systemctl", "is-system-running"], "host": True})
        # no self.v runner: fails cleanly
        self.assertFalse(r.ok)
        self.assertIn("no runner", r.detail)
        r_skip = self.one({"type": "custom", "command": ["x"], "skip_if_no_runner": True})
        self.assertTrue(r_skip.ok)

        v = Verifier(self.root, runner=runner)
        good = v.verify_check({"type": "custom", "command": ["check", "ok"]})
        self.assertTrue(good.ok, good.detail)
        self.assertEqual(seen[0], ["chroot", str(self.root), "check", "ok"])
        bad = v.verify_check({"type": "custom", "command": ["check", "bad"]})
        self.assertFalse(bad.ok)
        self.assertIn("exited 3", bad.detail)
        host = v.verify_check({"type": "custom", "command": ["hostcmd", "ok"], "host": True})
        self.assertTrue(host.ok)
        self.assertEqual(seen[-1], ["hostcmd", "ok"])
        # custom exit expectation
        exp = v.verify_check({"type": "custom", "command": ["check", "bad"], "expect_exit": 3})
        self.assertTrue(exp.ok)

        class RunnerObj:
            def run(self, argv, timeout=60):
                return {"exit_code": 0, "stdout": "obj ok", "stderr": ""}

        v2 = Verifier(self.root, runner=RunnerObj())
        self.assertTrue(v2.verify_check({"type": "custom", "command": ["a"]}).ok)

        class Res:
            exit_code = 1
            stdout = ""
            stderr = "fail"

        v3 = Verifier(self.root, runner=lambda argv, timeout=60: Res())
        bad2 = v3.verify_check({"type": "custom", "command": ["a"]})
        self.assertFalse(bad2.ok)

    def test_custom_package_query_through_runner(self):
        root = Path(self.tmp.name) / "nopkgdb"
        root.mkdir()

        def runner(argv, timeout=60):
            if "dpkg-query" in argv:
                return 0, "install ok installed", ""
            return 1, "", ""

        v = Verifier(root, runner=runner)
        self.assertFalse(v.verify_check({"type": "package_installed", "name": "steam-installer"}).ok)
        r = v.verify_check({"type": "package_installed", "name": "steam-installer", "use_runner": True})
        self.assertTrue(r.ok, r.detail)

    # -- aggregation and normalisation ------------------------------------
    def test_verify_aggregation_critical_vs_noncritical(self):
        checks = [
            {"type": "file_exists", "path": "etc/fstab", "critical": True},
            {"type": "file_exists", "path": "etc/not-there", "critical": False, "label": "optional thing"},
        ]
        res = self.v.verify(checks)
        self.assertTrue(res.ok)
        self.assertEqual(len(res.checks), 2)
        self.assertFalse(res.checks[1].ok)
        self.assertIn("non-critical", res.summary)
        res2 = self.v.verify(checks + [{"type": "file_exists", "path": "etc/missing-critical"}])
        self.assertFalse(res2.ok)
        self.assertIn("critical failures", res2.summary)
        self.assertEqual(res2.checks[-1].name, "file_exists: etc/missing-critical")

    def test_unknown_check_type_and_empty(self):
        r = self.one({"type": "teleport", "critical": True})
        self.assertFalse(r.ok)
        self.assertIn("unknown check type", r.detail)
        res = self.v.verify([])
        self.assertTrue(res.ok)
        self.assertEqual(res.summary, "0/0 checks passed")
        self.assertEqual(normalize_checks("file_exists")[0]["type"], "file_exists")
        self.assertEqual(len(normalize_checks(None)), 0)
        self.assertEqual(len(normalize_checks({"checks": [{"type": "file_exists", "path": "x"}]})), 1)

    def test_verify_installation_wrapper(self):
        res = verify_installation(self.root, [{"type": "file_exists", "path": "etc/os-release"}])
        self.assertTrue(res.ok)

    def test_check_exception_is_contained(self):
        bad = self.one({"type": "fstab_valid", "path": "\x00bad"})
        self.assertFalse(bad.ok)

    def test_symlink_within_root_executable(self):
        # /bin/sh -> busybox resolves and is executable
        self.assertTrue(self.one({"type": "executable", "path": "bin/sh"}).ok)
        (self.root / "bin/busybox").chmod(stat.S_IRUSR | stat.S_IWUSR)
        self.assertFalse(self.one({"type": "executable", "path": "bin/sh"}).ok)


if __name__ == "__main__":
    unittest.main()
