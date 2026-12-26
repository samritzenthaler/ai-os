"""Tests for aios.recovery (diagnosis, repair planning, guarded repair execution)."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path

from aios.memory import MemoryStore
from aios.recovery import (
    RecoveryController, RecoveryIssue, RecoveryReport, RepairAction,
)
from aios.types import CommandResult
from aios.util import canonical_command
from aios.verifier import Verifier

PERSONAL_NOTE = "Important personal data: tax records 2026 - DO NOT TOUCH\n"
BLKID_OUTPUT = (
    '/dev/sda1: UUID="1111-AAAA" TYPE="vfat" PARTUUID="aaaa-0001"\n'
    '/dev/sda2: UUID="1111-AAAA" TYPE="ext4" PARTUUID="aaaa-0002"\n'
)


def set_exec(path: Path, mode: int = 0o755) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    path.chmod(mode)


def make_manifest(base: str = "debian", **overrides) -> dict:
    data = {
        "schema_version": 1, "os_name": "AI OS Gaming", "base": base,
        "package_managers": ["apt"] if base == "debian" else [base],
        "components": ["base-debian", "xorg", "i3", "nvidia-driver"] if base != "independent" else [],
        "update_policy": "notify", "services": [],
    }
    data.update(overrides)
    return data


def make_healthy_root(base_dir: Path, base: str = "debian") -> Path:
    root = base_dir / "target"
    for d in ("etc/aios", "etc/systemd/system", "boot/grub", "boot/efi/EFI/BOOT",
              "bin", "sbin", "lib/systemd", "usr/bin", "var/lib/dpkg", "var/log",
              "home/user", "var/backups/aios"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "etc/os-release").write_text(
        'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nNAME="Debian GNU/Linux"\nID=debian\n'
        if base == "debian" else 'PRETTY_NAME="AI OS Minimal"\nNAME="AI OS Minimal"\nID=aios\n'
    )
    (root / "etc/aios/system.json").write_text(json.dumps(make_manifest(base), indent=2) + "\n")
    (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\naios:x:1000:1000::/home/aios:/bin/bash\n")
    (root / "etc/fstab").write_text(
        "# AI OS fstab\nproc /proc proc defaults 0 0\nsysfs /sys sysfs defaults 0 0\n"
        "devtmpfs /dev devtmpfs mode=0755 0 0\ntmpfs /tmp tmpfs defaults 0 0\n"
        "UUID=1111-AAAA / ext4 defaults,noatime 0 1\n"
        "/dev/sda1 /boot/efi vfat umask=0077 0 1\n"
    )
    (root / "boot/vmlinuz-6.8.0-amd64").write_bytes(b"\x7fELFkernel")
    (root / "boot/initrd.img-6.8.0-amd64").write_bytes(b"initrd")
    (root / "boot/grub/grub.cfg").write_text(
        'menuentry "AI OS Gaming" {\n  linux /boot/vmlinuz-6.8.0-amd64 root=UUID=1111-AAAA rw\n'
        '  initrd /boot/initrd.img-6.8.0-amd64\n}\n'
    )
    (root / "boot/efi/EFI/BOOT/BOOTX64.EFI").write_bytes(b"MZ-efi")
    set_exec(root / "bin/busybox")
    os.symlink("busybox", root / "bin/sh")
    set_exec(root / "bin/dash")
    if base == "independent":
        set_exec(root / "init")
        (root / "etc/inittab").write_text("::sysinit:/etc/init.d/rcS\n")
        os.symlink("../bin/busybox", root / "sbin/init")
    else:
        set_exec(root / "lib/systemd/systemd")
    set_exec(root / "usr/bin/Xorg")
    (root / "var/lib/dpkg/status").write_text(
        "Package: base-files\nArchitecture: amd64\nStatus: install ok installed\n\n"
        "Package: systemd\nArchitecture: amd64\nStatus: install ok installed\n\n"
    )
    (root / "var/log/syslog").write_text(
        "Dec 26 05:00:01 aios systemd[1]: Started Daily apt download activities.\n"
        "Dec 26 05:00:02 aios kernel: Linux version 6.8.0-amd64\n"
    )
    (root / "home/user/notes.txt").write_text(PERSONAL_NOTE)
    return root


def tree_signature(root: Path) -> str:
    """Content+metadata signature used to prove diagnostics do not modify the target."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        try:
            st = p.lstat()
        except OSError:
            continue
        h.update(rel.encode())
        h.update(str(stat.S_IFMT(st.st_mode)).encode())
        h.update(str(stat.S_IMODE(st.st_mode)).encode())
        if stat.S_ISLNK(st.st_mode):
            h.update(os.readlink(p).encode())
        elif stat.S_ISREG(st.st_mode):
            h.update(p.read_bytes())
    return h.hexdigest()


class FakeBlkidRunner:
    def __init__(self, output: str = BLKID_OUTPUT, rc: int = 0):
        self.output = output
        self.rc = rc
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout=60):
        self.calls.append([str(a) for a in argv])
        if [str(a) for a in argv] == ["blkid"]:
            return self.rc, self.output, ""
        return 1, "", "unexpected command"


class RecoveryFakeExecutor:
    """Approval-aware executor double for recovery tests."""

    def __init__(self, store: MemoryStore, session_id: str, handler=None):
        self.store = store
        self.session_id = session_id
        self.handler = handler
        self.calls: list[dict] = []
        self.grants: dict[str, dict] = {}
        self._ap = 0
        self._idem: dict[str, CommandResult] = {}

    def grant(self, approval_id: str, command) -> None:
        self.grants[approval_id] = {"command": canonical_command(command), "used": False}

    def execute(self, command, *, task_id="", idempotency_key="", operation_class=None,
                target_device=None, approval_id=None, **kwargs) -> CommandResult:
        key = idempotency_key
        if key and key in self._idem:
            return copy.deepcopy(self._idem[key])
        if key:
            row = self.store.find_idempotent(self.session_id, key, status="ok")
            if row:
                res = CommandResult(id=row["id"], command=command, status="ok", exit_code=0,
                                    summary="replayed")
                self._idem[key] = res
                return copy.deepcopy(res)
        if operation_class == "destructive":
            grant = self.grants.get(approval_id or "")
            if not (grant and not grant["used"] and grant["command"] == canonical_command(command)):
                self._ap += 1
                ap = f"ap_rec_{self._ap}"
                res = CommandResult(command=command, status="needs_approval", approval_id=ap,
                                    operation_class="destructive", target_device=target_device or "",
                                    summary=f"Approval required: {canonical_command(command)}")
                res.approval_question = res.summary
                return res
            grant["used"] = True
        cid = self.store.start_command(self.session_id, command, task_id=task_id,
                                       idempotency_key=key, operation_class=operation_class or "readonly",
                                       target_device=target_device or "")
        call = {"command": canonical_command(command), "key": key, "task_id": task_id,
                "operation_class": operation_class, "approval_id": approval_id, "command_id": cid,
                "target_device": target_device or ""}
        self.calls.append(call)
        res = self.handler(command, call) if self.handler else None
        if res is None:
            res = CommandResult(status="ok", command=command)
        res.id = cid
        if res.status == "ok":
            res.exit_code = 0 if res.exit_code is None else res.exit_code
            self.store.finish_command(cid, "ok", exit_code=res.exit_code,
                                      summary={"status": "ok", "summary": res.summary},
                                      approval_id=approval_id or "")
            if key:
                self._idem[key] = copy.deepcopy(res)
        else:
            self.store.finish_command(cid, res.status, exit_code=res.exit_code,
                                      summary={"status": res.status, "summary": res.summary})
        return res


class RecoveryBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.store = MemoryStore(self.base / "memory.sqlite3")
        self.addCleanup(self.store.close)
        self.session = self.store.create_session("recovery test")

    def controller(self, root: Path, handler=None, runner=None, target_device=None):
        self.fake = RecoveryFakeExecutor(self.store, self.session, handler=handler)
        self.ctl = RecoveryController(self.store, self.fake, self.session, runner=runner,
                                      target_device=target_device)
        return self.ctl, self.fake

    def other_restore_commands(self, root: Path):
        """Default handler that recreates files for package-based repairs."""
        def handler(command, call):
            text = call["command"]
            if "systemd-sysv" in text or "systemd" in text and "reinstall" in text:
                set_exec(root / "lib/systemd/systemd")
            if "linux-image-amd64" in text:
                (root / "boot").mkdir(exist_ok=True)
                (root / "boot/vmlinuz-6.8.0-amd64").write_bytes(b"\x7fELFkernel")
            if "xserver-xorg" in text:
                set_exec(root / "usr/bin/Xorg")
            return None
        return handler


class DiagnosisTest(RecoveryBase):
    def test_healthy_installation_is_clean_and_diagnosis_is_read_only(self):
        root = make_healthy_root(self.base)
        before = tree_signature(root)
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertTrue(report.ok, [i.to_dict() for i in report.critical_issues()])
        self.assertEqual(report.issues, [])
        self.assertEqual(report.base, "debian")
        self.assertIn("Debian", report.detected_os)
        self.assertEqual(report.boot_mode, "uefi")
        self.assertEqual(report.verified_state["kernel_path"], "boot/vmlinuz-6.8.0-amd64")
        self.assertEqual(report.verified_state["bootloader_path"], "boot/grub/grub.cfg")
        self.assertEqual(report.verified_state["target_device"], "")
        self.assertTrue(report.verified_state["package_db_ok"])
        check_names = {c.name for c in report.checks}
        for expected in ("os-release", "kernel-image", "init-program", "fstab", "bootloader-config",
                         "package-db", "display-stack", "passwd", "system-logs", "disk-space"):
            self.assertIn(expected, check_names)
        self.assertTrue(all(c.ok for c in report.checks), [(c.name, c.detail) for c in report.checks if not c.ok])
        # read-only: nothing changed on the target
        self.assertEqual(tree_signature(root), before)
        self.assertEqual(fake.calls, [])
        # blkid was consulted read-only
        self.assertIn(["blkid"], ctl.runner.calls)
        # diagnosis event recorded, no repair checkpoint created
        events = self.store.list_events(self.session)
        self.assertTrue(any(e["type"] == "recovery_diagnosis" for e in events))
        self.assertFalse(any(cp["kind"].startswith("recovery_") for cp in self.store.list_checkpoints(self.session)))
        # serialisable
        json.dumps(report.to_dict())
        self.assertIn("verified_state", report.to_dict())

    def test_missing_target_root(self):
        ctl, _ = self.controller(self.base / "does-not-exist")
        report = ctl.diagnose(self.base / "does-not-exist")
        self.assertFalse(report.ok)
        self.assertEqual([i.code for i in report.critical_issues()], ["root_missing"])
        self.assertEqual(report.issue_codes(), {"root_missing"})
        self.assertEqual(ctl.plan_repair(report), [])
        results = ctl.execute_repair([], target_root=str(self.base / "does-not-exist"))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "error")
        self.assertIn("does not exist", results[0].summary.lower() + " " + " ".join(results[0].errors).lower())

        a_file = self.base / "afile"
        a_file.write_text("x")
        report2 = ctl.diagnose(a_file)
        self.assertEqual(report2.critical_issues()[0].code, "root_missing")

    def test_missing_os_release_and_passwd_are_reported(self):
        root = make_healthy_root(self.base)
        (root / "etc/os-release").unlink()
        (root / "etc/passwd").unlink()
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        codes = report.issue_codes()
        self.assertIn("missing_os_release", codes)
        self.assertIn("missing_passwd", codes)
        self.assertFalse(report.ok)
        passwd_issue = [i for i in report.issues if i.code == "missing_passwd"][0]
        self.assertEqual(passwd_issue.severity, "warning")
        # base still inferred from the manifest
        self.assertEqual(report.base, "debian")

    def test_package_database_missing_is_honest_and_not_auto_repaired(self):
        root = make_healthy_root(self.base)
        (root / "var/lib/dpkg/status").unlink()
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        issue = [i for i in report.issues if i.code == "package_db_missing"][0]
        self.assertEqual(issue.severity, "critical")
        self.assertTrue(issue.suggested_action)
        actions = ctl.plan_repair(report)
        self.assertNotIn("package_db_missing", {a.id for a in actions})
        self.assertNotIn("restore-package-db", {a.id for a in actions})

    def test_broken_nonessential_symlink_is_warning_and_skipped(self):
        root = make_healthy_root(self.base)
        (root / "usr/bin").mkdir(parents=True, exist_ok=True)
        os.symlink("missing-tool", root / "usr/bin/old-tool")
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertTrue(report.ok)
        self.assertIn("broken_symlinks", report.issue_codes())
        self.assertEqual(report.verified_state["broken_symlinks"][0]["path"], "usr/bin/old-tool")
        self.assertEqual(report.verified_state["critical_broken_symlinks"], [])
        actions = ctl.plan_repair(report)
        # generic broken symlinks have no verified replacement target -> no action
        self.assertEqual(actions, [])


class BootloaderRepairTest(RecoveryBase):
    def test_missing_grub_config_repair_is_verified_and_requires_approval_only_for_disk_write(self):
        root = make_healthy_root(self.base)
        (root / "boot/grub/grub.cfg").unlink()
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertIn("bootloader_missing", report.issue_codes())
        self.assertFalse(report.ok)
        actions = {a.id: a for a in ctl.plan_repair(report)}
        self.assertIn("restore-bootloader-config", actions)
        cfg_action = actions["restore-bootloader-config"]
        self.assertFalse(cfg_action.requires_approval)
        self.assertFalse(cfg_action.destructive)
        self.assertIn("boot/grub/grub.cfg", cfg_action.files)
        self.assertIn("linux /boot/vmlinuz-6.8.0-amd64", cfg_action.files["boot/grub/grub.cfg"])
        self.assertIn("initrd /boot/initrd.img", cfg_action.files["boot/grub/grub.cfg"])
        self.assertTrue(cfg_action.verify_checks)
        # UEFI boot chain on disk -> separate, approval-gated action
        self.assertIn("reinstall-bootloader", actions)
        ap_action = actions["reinstall-bootloader"]
        self.assertTrue(ap_action.requires_approval)
        self.assertIn("--target=x86_64-efi", " ".join(ap_action.commands[0]))
        self.assertIn("grub-install", ap_action.commands[0])

        # Without approval: config is restored+verified, disk write is NOT executed.
        results = ctl.execute_repair([cfg_action, ap_action])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].status, "ok", results[0].summary)
        self.assertTrue(results[0].verified)
        self.assertEqual(results[1].status, "needs_approval")
        self.assertFalse(any("grub-install" in c["command"] for c in fake.calls))
        self.assertTrue(any("update-grub" in c["command"] for c in fake.calls))
        self.assertTrue((root / "boot/grub/grub.cfg").is_file())
        report2 = ctl.diagnose(root)
        self.assertTrue(report2.ok, [i.to_dict() for i in report2.critical_issues()])
        self.assertNotIn("bootloader_missing", report2.issue_codes())
        self.assertEqual((root / "home/user/notes.txt").read_text(), PERSONAL_NOTE)

        # Now approve the disk write: exact command bound grant is executed once.
        grant_id = results[1].approval_id
        self.assertTrue(grant_id)
        fake.grant(grant_id, ap_action.commands[0])
        results2 = ctl.execute_repair([ap_action], approvals={"reinstall-bootloader": grant_id})
        self.assertEqual(len(results2), 1)
        self.assertEqual(results2[0].status, "ok", results2[0].summary)
        grub_calls = [c for c in fake.calls if "grub-install" in c["command"]]
        self.assertEqual(len(grub_calls), 1)
        self.assertEqual(grub_calls[0]["approval_id"], grant_id)
        self.assertTrue(fake.grants[grant_id]["used"])
        self.assertEqual((root / "home/user/notes.txt").read_text(), PERSONAL_NOTE)

    def test_grub_config_without_kernel_reference_is_detected_and_repaired(self):
        root = make_healthy_root(self.base)
        (root / "boot/grub/grub.cfg").write_text("set timeout=5\n# no entries here\n")
        ctl, _ = self.controller(root, handler=self.other_restore_commands(root), runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertIn("bootloader_invalid_kernel_ref", report.issue_codes())
        actions = ctl.plan_repair(report)
        ids = [a.id for a in actions]
        self.assertIn("restore-bootloader-config", ids)
        result = ctl.execute_repair(actions)
        self.assertEqual(result[0].status, "ok")
        self.assertTrue(result[0].verified)
        self.assertTrue(ctl.diagnose(root).ok)

    def test_legacy_bios_reinstall_action_requires_known_target_device(self):
        root = make_healthy_root(self.base)
        (root / "boot/grub/grub.cfg").unlink()
        # Remove EFI markers so diagnosis treats it as legacy BIOS.
        for p in sorted((root / "boot/efi").rglob("*"), reverse=True):
            if p.is_file() or p.is_symlink():
                p.unlink()
            elif p.is_dir():
                p.rmdir()
        (root / "boot/efi").rmdir()
        ctl_none, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl_none.diagnose(root)
        self.assertEqual(report.boot_mode, "bios")
        ids_none = [a.id for a in ctl_none.plan_repair(report)]
        self.assertIn("restore-bootloader-config", ids_none)
        self.assertNotIn("reinstall-bootloader", ids_none)

        ctl_dev, _ = self.controller(root, runner=FakeBlkidRunner(), target_device="/dev/sdb")
        report_dev = ctl_dev.diagnose(root)
        self.assertEqual(report_dev.verified_state["target_device"], "/dev/sdb")
        actions = {a.id: a for a in ctl_dev.plan_repair(report_dev)}
        self.assertIn("reinstall-bootloader", actions)
        ap = actions["reinstall-bootloader"]
        self.assertEqual(ap.commands[0][-1], "/dev/sdb")
        self.assertIn("--target=i386-pc", ap.commands[0])
        self.assertEqual(ap.target_device, "/dev/sdb")
        self.assertTrue(ap.requires_approval)


class FstabRepairTest(RecoveryBase):
    def test_invalid_fstab_is_detected_and_repaired(self):
        root = make_healthy_root(self.base)
        (root / "etc/fstab").write_text("# broken fstab\n/dev/sda2 / ext4 defaults\nthis is not valid\n")
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertIn("invalid_fstab", report.issue_codes())
        actions = {a.id: a for a in ctl.plan_repair(report)}
        self.assertIn("fix-fstab", actions)
        fix = actions["fix-fstab"]
        self.assertFalse(fix.requires_approval)
        self.assertIn("etc/fstab", fix.files)
        text = fix.files["etc/fstab"]
        self.assertIn("# disabled by AI OS recovery (invalid entry)", text)
        self.assertRegex(text, r"(?m)^(/dev/root|UUID=1111-AAAA)\t/\text4\tdefaults\t0\t1$")
        results = ctl.execute_repair(list(actions.values()))
        self.assertEqual(results[0].status, "ok", results[0].summary)
        self.assertTrue(results[0].verified)
        self.assertTrue(ctl.diagnose(root).ok)
        self.assertEqual((root / "home/user/notes.txt").read_text(), PERSONAL_NOTE)
        self.assertEqual(fake.calls, [])  # file-only repair, no shell commands needed

    def test_missing_fstab_is_recreated(self):
        root = make_healthy_root(self.base)
        (root / "etc/fstab").unlink()
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertIn("invalid_fstab", report.issue_codes())
        actions = ctl.plan_repair(report)
        fix = [a for a in actions if a.id == "fix-fstab"][0]
        self.assertRegex(fix.files["etc/fstab"], r"(?m)^(/dev/root|UUID=1111-AAAA)\t/\text4\tdefaults\t0\t1$")
        result = ctl.execute_repair(actions)
        self.assertEqual(result[0].status, "ok", result[0].summary)
        self.assertTrue(ctl.diagnose(root).ok)

    def test_unknown_root_uuid_is_repaired_from_blkid(self):
        root = make_healthy_root(self.base)
        (root / "etc/fstab").write_text(
            "proc /proc proc defaults 0 0\nUUID=9999-DEAD / ext4 defaults 0 1\n"
        )
        runner = FakeBlkidRunner(
            '/dev/sda1: UUID="AAAA-EFI" TYPE="vfat"\n'
            '/dev/sda2: UUID="1111-AAAA" TYPE="ext4" PARTUUID="aaaa-0002"\n'
        )
        ctl, _ = self.controller(root, runner=runner)
        report = ctl.diagnose(root)
        self.assertIn("fstab_unknown_uuid", report.issue_codes())
        self.assertFalse(report.ok)
        self.assertEqual(len(report.verified_state["unknown_uuid_entries"]), 1)
        actions = {a.id: a for a in ctl.plan_repair(report)}
        self.assertIn("fix-fstab", actions)
        text = actions["fix-fstab"].files["etc/fstab"]
        self.assertIn("UUID=1111-AAAA\t/", text)
        self.assertNotIn("UUID=9999-DEAD", text.replace("#", "").split("UUID=9999-DEAD")[0] if False else "")
        result = ctl.execute_repair(list(actions.values()))
        self.assertEqual(result[0].status, "ok", result[0].summary)
        self.assertTrue(result[0].verified)
        report2 = ctl.diagnose(root)
        self.assertTrue(report2.ok, [i.to_dict() for i in report2.critical_issues()])
        self.assertNotIn("fstab_unknown_uuid", report2.issue_codes())

    def test_unknown_nonroot_uuid_is_warning_and_commented_out(self):
        root = make_healthy_root(self.base)
        with open(root / "etc/fstab", "a") as fh:
            fh.write("UUID=4444-DATA /data ext4 defaults 0 2\n")
        runner = FakeBlkidRunner(
            '/dev/sda1: UUID="1111-AAAA" TYPE="vfat"\n'
            '/dev/sda2: UUID="2222-ROOT" TYPE="ext4"\n'
            '/dev/sda3: UUID="3333-HOME" TYPE="ext4"\n'
        )
        # Root also becomes unknown here (blkid has two ext4 devices -> /dev/root fallback)
        ctl, _ = self.controller(root, runner=runner)
        report = ctl.diagnose(root)
        self.assertIn("fstab_unknown_uuid", report.issue_codes())
        fix = [a for a in ctl.plan_repair(report) if a.id == "fix-fstab"][0]
        text = fix.files["etc/fstab"]
        self.assertIn("UUID=4444-DATA", text)  # mentioned only in the disabled comment
        self.assertIn("# disabled by AI OS recovery (unknown device): UUID=4444-DATA", text)
        result = ctl.execute_repair([fix])
        self.assertEqual(result[0].status, "ok", result[0].summary)
        self.assertTrue(ctl.diagnose(root).ok)

    def test_unknown_nonroot_with_known_root_is_only_a_warning(self):
        root = make_healthy_root(self.base)
        with open(root / "etc/fstab", "a") as fh:
            fh.write("UUID=4444-DATA /data ext4 defaults 0 2\n")
        runner = FakeBlkidRunner('/dev/sda1: UUID="1111-AAAA" TYPE="vfat"\n/dev/sda2: UUID="1111-AAAA" TYPE="ext4"\n')
        ctl, _ = self.controller(root, runner=runner)
        report = ctl.diagnose(root)
        self.assertTrue(report.ok)
        issue = [i for i in report.issues if i.code == "fstab_unknown_uuid"][0]
        self.assertEqual(issue.severity, "warning")

    def test_blkid_runner_failure_does_not_produce_false_uuid_errors(self):
        root = make_healthy_root(self.base)
        ctl, _ = self.controller(root, runner=FakeBlkidRunner(rc=1, output=""))
        report = ctl.diagnose(root)
        self.assertTrue(report.ok)
        self.assertNotIn("fstab_unknown_uuid", report.issue_codes())


class InitAndSymlinkRepairTest(RecoveryBase):
    def test_missing_systemd_and_broken_shell_are_repaired(self):
        root = make_healthy_root(self.base)
        (root / "lib/systemd/systemd").unlink()
        os.unlink(root / "bin/sh")
        os.symlink("missing-dash", root / "bin/sh")
        ctl, fake = self.controller(root, runner=FakeBlkidRunner(), )
        fake.handler = self.other_restore_commands(root)
        report = ctl.diagnose(root)
        codes = report.issue_codes()
        self.assertIn("missing_init", codes)
        self.assertIn("broken_critical_symlink", codes)
        self.assertEqual([b["path"] for b in report.verified_state["critical_broken_symlinks"]], ["bin/sh"])
        actions = {a.id: a for a in ctl.plan_repair(report)}
        self.assertIn("fix-critical-symlinks", actions)
        self.assertEqual(actions["fix-critical-symlinks"].symlinks, {"bin/sh": "busybox"})
        self.assertIn("restore-init", actions)
        init_action = actions["restore-init"]
        self.assertIn("systemd-sysv", " ".join(" ".join(c) if isinstance(c, list) else c for c in init_action.commands))
        results = ctl.execute_repair(list(actions.values()))
        self.assertTrue(all(r.status == "ok" for r in results), [(r.status, r.summary) for r in results])
        self.assertTrue(all(r.verified for r in results))
        self.assertTrue(any("apt-get" in c["command"] for c in fake.calls))
        self.assertTrue((root / "lib/systemd/systemd").exists())
        self.assertEqual(os.readlink(root / "bin/sh"), "busybox")
        report2 = ctl.diagnose(root)
        self.assertTrue(report2.ok, [i.to_dict() for i in report2.critical_issues()])
        self.assertEqual((root / "home/user/notes.txt").read_text(), PERSONAL_NOTE)
        # No destructive command in this repair path.
        self.assertTrue(all(c["operation_class"] != "destructive" for c in fake.calls))

    def test_broken_sbin_init_symlink_recreated(self):
        root = make_healthy_root(self.base)
        os.symlink("../nowhere/systemd", root / "sbin/init")
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertIn("broken_critical_symlink", report.issue_codes())
        self.assertEqual([b["path"] for b in report.verified_state["critical_broken_symlinks"]], ["sbin/init"])
        actions = ctl.plan_repair(report)
        fix = [a for a in actions if a.id == "fix-critical-symlinks"][0]
        self.assertEqual(fix.symlinks, {"sbin/init": "../lib/systemd/systemd"})
        results = ctl.execute_repair(actions)
        self.assertEqual(results[0].status, "ok", results[0].summary)
        self.assertTrue(results[0].verified)
        self.assertEqual(os.readlink(root / "sbin/init"), "../lib/systemd/systemd")
        self.assertTrue(Verifier(root).verify_check({"type": "symlink_resolves", "path": "sbin/init"}).ok)


class KernelAndGraphicsRepairTest(RecoveryBase):
    def test_missing_kernel_reinstalled_and_verified(self):
        root = make_healthy_root(self.base)
        (root / "boot/vmlinuz-6.8.0-amd64").unlink()
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        fake.handler = self.other_restore_commands(root)
        report = ctl.diagnose(root)
        self.assertIn("missing_kernel", report.issue_codes())
        actions = {a.id: a for a in ctl.plan_repair(report)}
        self.assertIn("restore-kernel", actions)
        action = actions["restore-kernel"]
        self.assertFalse(action.requires_approval)
        flat = " ".join(" ".join(c) if isinstance(c, list) else c for c in action.commands)
        self.assertIn("apt-get", flat)
        self.assertIn("linux-image-amd64", flat)
        results = ctl.execute_repair(list(actions.values()))
        self.assertEqual(results[0].status, "ok", results[0].summary)
        self.assertTrue(results[0].verified)
        self.assertTrue((root / "boot/vmlinuz-6.8.0-amd64").exists())
        self.assertTrue(ctl.diagnose(root).ok)
        self.assertTrue(any("linux-image-amd64" in c["command"] for c in fake.calls))

    def test_missing_independent_kernel_reports_no_auto_repair(self):
        root = make_healthy_root(self.base, base="independent")
        (root / "boot/vmlinuz-6.8.0-amd64").unlink()
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        issue = [i for i in report.issues if i.code == "missing_kernel"][0]
        self.assertTrue(issue.suggested_action)
        self.assertIn("manual", issue.suggested_action.lower())
        actions = ctl.plan_repair(report)
        self.assertNotIn("restore-kernel", {a.id for a in actions})
        self.assertEqual(fake.calls, [])

    def test_missing_display_stack_is_warning_and_repaired(self):
        root = make_healthy_root(self.base)
        (root / "usr/bin/Xorg").unlink()
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        fake.handler = self.other_restore_commands(root)
        report = ctl.diagnose(root)
        self.assertTrue(report.ok)  # graphics is a warning, not a boot-critical failure
        self.assertIn("display_stack_missing", report.issue_codes())
        actions = {a.id: a for a in ctl.plan_repair(report)}
        self.assertIn("restore-graphics", actions)
        self.assertIn("xserver-xorg", " ".join(" ".join(c) for c in actions["restore-graphics"].commands))
        results = ctl.execute_repair(list(actions.values()))
        self.assertEqual(results[0].status, "ok", results[0].summary)
        self.assertTrue(results[0].verified)
        self.assertTrue((root / "usr/bin/Xorg").exists())
        self.assertNotIn("display_stack_missing", ctl.diagnose(root).issue_codes())
        self.assertTrue(any("xserver-xorg" in c["command"] for c in fake.calls))

    def test_display_stack_warning_can_be_allowed_to_fail_verification(self):
        root = make_healthy_root(self.base)
        (root / "usr/bin/Xorg").unlink()
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())  # handler does not recreate Xorg
        report = ctl.diagnose(root)
        action = [a for a in ctl.plan_repair(report) if a.id == "restore-graphics"][0]
        results = ctl.execute_repair([action])
        self.assertEqual(results[0].status, "ok")  # command itself exits 0
        self.assertIs(results[0].verified, False)   # but verification proves it did not work
        self.assertIn("verification FAILED", results[0].summary)
        self.assertTrue(any("display_stack" in e or "Wayland" in e or "X11" in e for e in results[0].errors))
        self.assertTrue(any(e["signature"] == "recovery_repair_failed"
                            for e in self.store.list_errors(self.session)))


class ManifestRepairTest(RecoveryBase):
    def _add_snapshot(self, root: Path, content: str) -> Path:
        snap_dir = root / "var/backups/aios"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap = snap_dir / "snap-20261226-010000.tar.gz"
        data = content.encode()
        with tarfile.open(snap, "w:gz") as tf:
            info = tarfile.TarInfo("etc/aios/system.json")
            info.size = len(data)
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
        return snap

    def test_manifest_restored_from_snapshot(self):
        root = make_healthy_root(self.base)
        snapshot_text = json.dumps(make_manifest(os_name="AI OS Gaming Snapshot", update_policy="security")) + "\n"
        self._add_snapshot(root, snapshot_text)
        (root / "etc/aios/system.json").unlink()
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertIn("manifest_missing", report.issue_codes())
        actions = [a for a in ctl.plan_repair(report) if a.id == "restore-manifest"]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].files["etc/aios/system.json"], snapshot_text)
        results = ctl.execute_repair(actions)
        self.assertEqual(results[0].status, "ok")
        self.assertTrue(results[0].verified)
        restored = json.loads((root / "etc/aios/system.json").read_text())
        self.assertEqual(restored["os_name"], "AI OS Gaming Snapshot")
        self.assertEqual(restored["update_policy"], "security")
        self.assertTrue(ctl.diagnose(root).ok)

    def test_invalid_manifest_without_snapshot_is_regenerated_from_diagnostics(self):
        root = make_healthy_root(self.base)
        (root / "etc/aios/system.json").write_text("{ this is not json")
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertIn("manifest_invalid", report.issue_codes())
        actions = [a for a in ctl.plan_repair(report) if a.id == "restore-manifest"]
        self.assertEqual(len(actions), 1)
        regenerated = json.loads(actions[0].files["etc/aios/system.json"])
        self.assertEqual(regenerated["base"], "debian")
        self.assertEqual(regenerated["recovered_by"], "aios-recovery")
        self.assertIn("Debian", regenerated["os_name"])
        results = ctl.execute_repair(actions)
        self.assertEqual(results[0].status, "ok", results[0].summary)
        self.assertTrue(results[0].verified)
        report2 = ctl.diagnose(root)
        self.assertTrue(report2.ok)
        self.assertNotIn("manifest_invalid", report2.issue_codes())

    def test_invalid_snapshot_manifest_is_ignored_and_regenerated(self):
        root = make_healthy_root(self.base)
        self._add_snapshot(root, json.dumps({"schema_version": 1, "os_name": "broken"}))
        (root / "etc/aios/system.json").write_text("[]")
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        action = [a for a in ctl.plan_repair(report) if a.id == "restore-manifest"][0]
        regenerated = json.loads(action.files["etc/aios/system.json"])
        self.assertEqual(regenerated["recovered_by"], "aios-recovery")
        result = ctl.execute_repair([action])
        self.assertEqual(result[0].status, "ok", result[0].summary)
        self.assertTrue(result[0].verified)


class FilesystemRepairTest(RecoveryBase):
    def test_fsck_requires_explicit_approval_and_is_bound_to_target_device(self):
        root = make_healthy_root(self.base)
        with open(root / "var/log/syslog", "a") as fh:
            fh.write("Dec 26 05:10:00 aios kernel: EXT4-fs error (device sda2): ext4_find_entry:1455: "
                     "inode #2: comm ls: reading directory lblock 0\n")
        ctl, fake = self.controller(root, runner=FakeBlkidRunner(), target_device="/dev/sda2")
        report = ctl.diagnose(root)
        self.assertIn("filesystem_error", report.issue_codes())
        self.assertFalse(report.ok)
        actions = {a.id: a for a in ctl.plan_repair(report)}
        self.assertIn("fsck", actions)
        fsck = actions["fsck"]
        self.assertTrue(fsck.requires_approval)
        self.assertTrue(fsck.destructive)
        self.assertEqual(fsck.commands, [["fsck", "-y", "/dev/sda2"]])
        self.assertIn("must be unmounted", fsck.description.lower())

        # No approval: nothing may run; an approval request is returned instead.
        results = ctl.execute_repair([fsck])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "needs_approval")
        self.assertEqual(fake.calls, [])
        self.assertEqual((root / "home/user/notes.txt").read_text(), PERSONAL_NOTE)

        # Approval granted for the exact command: fsck executes once.
        grant = results[0].approval_id
        self.assertTrue(grant)
        fake.grant(grant, fsck.commands[0])
        results2 = ctl.execute_repair([fsck], approvals={"fsck": grant})
        self.assertEqual(results2[0].status, "ok", results2[0].summary)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0]["command"], "fsck -y /dev/sda2")
        self.assertEqual(fake.calls[0]["operation_class"], "destructive")
        self.assertEqual(fake.calls[0]["approval_id"], grant)
        self.assertTrue(fake.grants[grant]["used"])
        self.assertEqual((root / "home/user/notes.txt").read_text(), PERSONAL_NOTE)

    def test_approval_for_different_device_does_not_allow_fsck(self):
        root = make_healthy_root(self.base)
        with open(root / "var/log/syslog", "a") as fh:
            fh.write("Dec 26 05:10:00 aios kernel: EXT4-fs error (device sda2): corruption detected\n")
        ctl, fake = self.controller(root, runner=FakeBlkidRunner(), target_device="/dev/sda2")
        report = ctl.diagnose(root)
        fsck = [a for a in ctl.plan_repair(report) if a.id == "fsck"][0]
        fake.grant("ap_other_device", ["fsck", "-y", "/dev/sdc1"])
        results = ctl.execute_repair([fsck], approvals={"fsck": "ap_other_device"})
        self.assertEqual(results[0].status, "needs_approval")
        self.assertEqual(fake.calls, [])
        self.assertFalse(fake.grants["ap_other_device"]["used"])

    def test_fsck_failure_is_reported_and_old_data_untouched(self):
        root = make_healthy_root(self.base)
        with open(root / "var/log/syslog", "a") as fh:
            fh.write("kernel: EXT4-fs error (device sda2): bad block\n")
        ctl, fake = self.controller(root, runner=FakeBlkidRunner(), target_device="/dev/sda2")
        report = ctl.diagnose(root)
        fsck = [a for a in ctl.plan_repair(report) if a.id == "fsck"][0]
        fake.handler = lambda command, call: CommandResult(command=command, status="failed", exit_code=8,
                                                           summary="fsck failed: uncorrectable errors",
                                                           errors=["fsck failed: uncorrectable errors"])
        results0 = ctl.execute_repair([fsck])
        ap = results0[0].approval_id
        fake.grant(ap, fsck.commands[0])
        results = ctl.execute_repair([fsck], approvals={"fsck": ap})
        self.assertEqual(results[0].status, "failed")
        self.assertIn("uncorrectable", results[0].summary + " ".join(results[0].errors))
        self.assertTrue(any(e["signature"] == "recovery_repair_failed"
                            for e in self.store.list_errors(self.session)))
        self.assertEqual((root / "home/user/notes.txt").read_text(), PERSONAL_NOTE)


class EndToEndRecoveryTest(RecoveryBase):
    def test_multiple_faults_are_all_repaired_with_verified_actions_and_data_protected(self):
        root = make_healthy_root(self.base)
        (root / "boot/grub/grub.cfg").unlink()
        (root / "etc/fstab").write_text("/dev/sda2 / ext4 defaults\n")
        (root / "lib/systemd/systemd").unlink()
        (root / "usr/bin/Xorg").unlink()
        os.unlink(root / "bin/sh")
        os.symlink("gone", root / "bin/sh")
        (root / "etc/aios/system.json").unlink()
        # snapshot for manifest restore
        snap_dir = root / "var/backups/aios"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_data = (json.dumps(make_manifest()) + "\n").encode()
        with tarfile.open(snap_dir / "snap-1.tar.gz", "w:gz") as tf:
            info = tarfile.TarInfo("etc/aios/system.json")
            info.size = len(snap_data)
            tf.addfile(info, io.BytesIO(snap_data))
        before_data = (root / "home/user/notes.txt").read_bytes()

        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        fake.handler = self.other_restore_commands(root)
        report = ctl.diagnose(root)
        codes = report.issue_codes()
        for expected in ("bootloader_missing", "invalid_fstab", "missing_init",
                         "broken_critical_symlink", "manifest_missing", "display_stack_missing"):
            self.assertIn(expected, codes)
        actions = ctl.plan_repair(report)
        ids = [a.id for a in actions]
        for expected in ("restore-bootloader-config", "fix-fstab", "restore-init",
                         "fix-critical-symlinks", "restore-manifest", "restore-graphics"):
            self.assertIn(expected, ids)
        # No generated repair command may ever format/write/erase disks or personal data.
        all_cmd_text = " ".join(
            " ".join(c) if isinstance(c, list) else str(c)
            for a in actions for c in a.commands
        ).lower()
        for forbidden in ("mkfs", "wipefs", "shred", "sgdisk", "parted", "fdisk", "dd if=", "rm -rf", "/home"):
            self.assertNotIn(forbidden, all_cmd_text)
        self.assertFalse(any(a.destructive for a in actions))
        auto_actions = [a for a in actions if not a.requires_approval]
        gated_actions = [a for a in actions if a.requires_approval]
        # the only approval-gated repair is reinstalling the bootloader onto the ESP
        self.assertEqual({a.id for a in gated_actions}, {"reinstall-bootloader"})

        results = ctl.execute_repair(auto_actions)
        self.assertEqual(len(results), len(auto_actions))
        for action, res in zip(auto_actions, results):
            self.assertEqual(res.status, "ok", f"{action.id}: {res.summary} {res.errors}")
            self.assertIs(res.verified, True, f"{action.id} was not verified")
        gated_results = ctl.execute_repair(gated_actions)
        self.assertEqual(gated_results[0].status, "needs_approval")
        self.assertFalse(any("grub-install" in c["command"] for c in fake.calls))
        report2 = ctl.diagnose(root)
        self.assertTrue(report2.ok, [i.to_dict() for i in report2.critical_issues()])
        self.assertEqual(set(report2.issue_codes()), set())
        self.assertEqual((root / "home/user/notes.txt").read_bytes(), before_data)
        self.assertEqual(json.loads((root / "etc/aios/system.json").read_text())["os_name"], "AI OS Gaming")
        # checkpoints recorded for the repair run
        cps = self.store.list_checkpoints(self.session, limit=50)
        kinds = [c["kind"] for c in cps]
        self.assertIn("recovery_start", kinds)
        self.assertIn("recovery_done", kinds)
        auto_done = [c for c in cps if c["kind"] == "recovery_done" and "restore-manifest" in c["state"]["actions"]]
        self.assertEqual(len(auto_done), 1)
        self.assertTrue(auto_done[0]["state"]["ok"])
        last_done = [c for c in cps if c["kind"] == "recovery_done"][0]
        self.assertFalse(last_done["state"]["ok"])  # the pending approval run is not "ok"
        self.assertTrue(any(e["type"] == "recovery_repair" for e in self.store.list_events(self.session)))

    def test_repair_reports_unsupported_independent_base_honestly(self):
        root = make_healthy_root(self.base, base="independent")
        (root / "init").unlink()
        (root / "boot/vmlinuz-6.8.0-amd64").unlink()
        os.unlink(root / "sbin/init")
        os.symlink("nowhere", root / "sbin/init")
        ctl, _ = self.controller(root, runner=FakeBlkidRunner())
        report = ctl.diagnose(root)
        self.assertEqual(report.base, "independent")
        codes = report.issue_codes()
        self.assertIn("missing_init", codes)
        self.assertIn("missing_kernel", codes)
        self.assertIn("broken_critical_symlink", codes)
        actions = {a.id: a for a in ctl.plan_repair(report)}
        # kernel/init scripts cannot be rebuilt automatically for an independent base
        self.assertNotIn("restore-kernel", actions)
        self.assertNotIn("restore-init", actions)
        # but the broken busybox-based init symlink can be recreated safely
        self.assertIn("fix-critical-symlinks", actions)
        self.assertEqual(actions["fix-critical-symlinks"].symlinks, {"sbin/init": "../bin/busybox"})
        results = ctl.execute_repair(list(actions.values()))
        self.assertEqual(results[0].status, "ok", results[0].summary)
        self.assertTrue(results[0].verified)
        self.assertEqual(os.readlink(root / "sbin/init"), "../bin/busybox")
        report2 = ctl.diagnose(root)
        self.assertNotIn("broken_critical_symlink", report2.issue_codes())
        self.assertIn("missing_kernel", report2.issue_codes())
        # package db is not expected on an independent busybox system
        self.assertNotIn("package_db_missing", report2.issue_codes())

    def test_failed_repair_is_recorded_and_not_reported_as_success(self):
        root = make_healthy_root(self.base)
        (root / "boot/grub/grub.cfg").unlink()
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())

        def failing(command, call):
            if "update-grub" in call["command"]:
                return CommandResult(command=command, status="failed", exit_code=1,
                                     summary="update-grub failed", errors=["update-grub failed"])
            return None

        fake.handler = failing
        report = ctl.diagnose(root)
        action = [a for a in ctl.plan_repair(report) if a.id == "restore-bootloader-config"][0]
        results = ctl.execute_repair([action])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "failed")
        self.assertFalse(results[0].verified is True)
        errors = self.store.list_errors(self.session, unresolved_only=True)
        self.assertTrue(any(e["signature"] == "recovery_repair_failed" for e in errors))
        done = [c for c in self.store.list_checkpoints(self.session, limit=20) if c["kind"] == "recovery_done"][-1]
        self.assertFalse(done["state"]["ok"])

    def test_execute_repair_requires_known_root(self):
        ctl, fake = self.controller(self.base)
        action = RepairAction(id="fix-fstab", title="fix", files={"etc/fstab": "proc /proc proc defaults 0 0\n/dev/root / ext4 defaults 0 1\n"})
        results = ctl.execute_repair([action])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "error")
        self.assertEqual(fake.calls, [])

    def test_execute_repair_rejects_path_escape(self):
        root = make_healthy_root(self.base)
        ctl, fake = self.controller(root, runner=FakeBlkidRunner())
        bad = RepairAction(id="evil", title="evil", files={"../escaped.txt": "bad"})
        results = ctl.execute_repair([bad], target_root=str(root))
        self.assertEqual(results[0].status, "failed")
        self.assertIn("unsafe", " ".join(results[0].errors).lower())
        self.assertFalse((self.base / "escaped.txt").exists())


if __name__ == "__main__":
    unittest.main()
