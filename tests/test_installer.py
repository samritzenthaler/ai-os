"""Tests for aios.installer (InstallEngine)."""
from __future__ import annotations

import copy
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path

from aios import compat, planner
from aios.installer import InstallEngine, InstallRunResult
from aios.memory import MemoryStore
from aios.types import (
    CommandResult, Disk, GPU, HardwareInventory, InstallPlan, PlannedStage, Resolution,
)
from aios.util import canonical_command
from aios.verifier import Verifier

GAMING_REQUEST = (
    "Build me a lightweight Linux gaming system using i3, NVIDIA drivers, "
    "Steam, Proton, and minimal background services."
)


def set_exec(path: Path, mode: int = 0o755) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    path.chmod(mode)


class SimulatedCrash(BaseException):
    """Simulates the agent process dying mid-command (not an ordinary exception)."""


class FakeExecutor:
    """Deterministic executor for installer tests.

    * replays successful idempotent commands from the persistent store (like the
      real executor does after a crash),
    * demands operation-bound approvals for destructive commands,
    * records running/ok/failed command rows in the store.
    """

    def __init__(self, store: MemoryStore, session_id: str, root: str | Path, handler=None,
                 crash_on=None, approval_required=None):
        self.store = store
        self.session_id = session_id
        self.root = Path(root)
        self.handler = handler
        self.crash_on = crash_on
        self.approval_required = approval_required or (lambda command, oc: oc == "destructive")
        self.calls: list[dict] = []
        self.replays = 0
        self.grants: dict[str, dict] = {}
        self._ap_counter = 0
        self._idem: dict[str, CommandResult] = {}

    def grant(self, approval_id: str, command) -> None:
        self.grants[approval_id] = {"command": canonical_command(command), "used": False}

    def recover_interrupted(self, session_id=None):
        sid = session_id or self.session_id
        out = []
        for row in self.store.list_commands(session_id=sid, status="running", limit=1000):
            self.store.finish_command(row["id"], "interrupted", summary={"status": "interrupted"})
            r = dict(row)
            r["status"] = "interrupted"
            out.append(r)
        return out

    def execute(self, command, *, task_id="", idempotency_key="", operation_class=None,
                target_device=None, approval_id=None, **kwargs) -> CommandResult:
        key = idempotency_key
        if key and key in self._idem:
            self.replays += 1
            return copy.deepcopy(self._idem[key])
        if key:
            row = self.store.find_idempotent(self.session_id, key, status="ok")
            if row:
                self.replays += 1
                res = CommandResult(id=row["id"], command=command, status="ok", exit_code=0,
                                    summary="replayed from persistent record", verified=None)
                self._idem[key] = res
                return copy.deepcopy(res)
        if self.approval_required(command, operation_class or ""):
            grant = self.grants.get(approval_id or "")
            if not (grant and not grant["used"] and grant["command"] == canonical_command(command)):
                self._ap_counter += 1
                ap_id = f"ap_fake_{self._ap_counter}"
                question = f"Approve running: {canonical_command(command)}"
                res = CommandResult(command=command, status="needs_approval", approval_id=ap_id,
                                    operation_class=operation_class or "destructive",
                                    target_device=target_device or "",
                                    summary=question, verification={"question": question})
                res.approval_question = question
                return res
            grant["used"] = True
        cmd_id = self.store.start_command(
            self.session_id, command, task_id=task_id, idempotency_key=key,
            operation_class=operation_class or "readonly", target_device=target_device or "",
        )
        if self.crash_on and self.crash_on(command, key, len(self.calls)):
            raise SimulatedCrash("simulated crash")
        call = {"command": canonical_command(command), "key": key, "task_id": task_id,
                "operation_class": operation_class, "approval_id": approval_id, "command_id": cmd_id}
        self.calls.append(call)
        result = self.handler(command, call, self.root) if self.handler else None
        if result is None:
            result = CommandResult(status="ok", command=command)
        result.id = cmd_id
        if result.status == "ok":
            if result.exit_code is None:
                result.exit_code = 0
            self.store.finish_command(cmd_id, "ok", exit_code=result.exit_code,
                                      summary={"status": "ok", "summary": result.summary},
                                      approval_id=approval_id or "")
            if key:
                self._idem[key] = copy.deepcopy(result)
        else:
            self.store.finish_command(cmd_id, result.status, exit_code=result.exit_code,
                                      summary={"status": result.status, "summary": result.summary},
                                      approval_id=approval_id or "")
        return result


def _append_dpkg(root: Path, packages: list[str]) -> None:
    status = root / "var/lib/dpkg/status"
    status.parent.mkdir(parents=True, exist_ok=True)
    text = status.read_text() if status.is_file() else ""
    for pkg in packages:
        if ":" in pkg:
            base, _, arch = pkg.partition(":")
        else:
            base, arch = pkg, "amd64"
        block = f"Package: {base}\nArchitecture: {arch}\nStatus: install ok installed\n\n"
        marker = f"Package: {base}\nArchitecture: {arch}\nStatus: install ok installed"
        if marker not in text:
            text += block
    status.write_text(text)


def simulate_debian(command, call: dict, root: Path) -> CommandResult | None:
    """Simulate a Debian/gaming installation command's filesystem effects."""
    parts = [str(c) for c in command] if isinstance(command, (list, tuple)) else shlex.split(str(command))
    text = canonical_command(command)
    root_s = str(root)
    if parts and parts[0] == "mkdir" and "-p" in parts:
        for p in parts[parts.index("-p") + 1:]:
            os.makedirs(p, exist_ok=True)
        return None
    if parts and parts[0] == "test":
        return None
    if "debootstrap" in parts:
        for d in ("boot", "bin", "sbin", "lib/systemd", "usr/bin", "lib/x86_64-linux-gnu",
                  "etc/systemd/system/multi-user.target.wants", "var/lib/dpkg",
                  "etc/X11/xorg.conf.d", "etc/skel/.config/i3", "var/log", "root"):
            (root / d).mkdir(parents=True, exist_ok=True)
        (root / "boot/vmlinuz-6.8.0-amd64").write_bytes(b"\x7fELFkernel")
        (root / "boot/initrd.img-6.8.0-amd64").write_bytes(b"initrd")
        for name in ("dash", "bash"):
            set_exec(root / "bin" / name)
        if not os.path.lexists(root / "bin/sh"):
            os.symlink("dash", root / "bin/sh")
        set_exec(root / "lib/systemd/systemd")
        set_exec(root / "usr/bin/Xorg")
        set_exec(root / "usr/bin/i3")
        _append_dpkg(root, ["base-files", "base-passwd", "bash", "coreutils", "dash", "dpkg", "apt", "sed", "grep"])
        return None
    if "apt-get" in parts and "install" in parts:
        idx = parts.index("install")
        packages = []
        for tok in parts[idx + 1:]:
            if tok.startswith("-") or "=" in tok or tok in ("env", "sh", "-c"):
                continue
            packages.append(tok)
        _append_dpkg(root, packages)
        if "xserver-xorg" in packages or "xserver-xorg-core" in packages:
            set_exec(root / "usr/bin/Xorg")
        if "i3" in packages or "i3-wm" in packages:
            set_exec(root / "usr/bin/i3")
        return None
    if "systemctl" in parts and "enable" in parts:
        unit = parts[-1]
        (root / "etc/systemd/system").mkdir(parents=True, exist_ok=True)
        (root / "etc/systemd/system" / unit).write_text("[Unit]\n")
        wants = root / "etc/systemd/system/multi-user.target.wants"
        wants.mkdir(parents=True, exist_ok=True)
        link = wants / unit
        if not os.path.lexists(link):
            os.symlink(f"../{unit}", link)
        return None
    if parts and parts[0] == "chmod":
        for arg in parts[1:]:
            if arg.startswith("-"):
                continue
            p = Path(arg)
            if not p.is_absolute():
                p = root / arg
            if p.exists() and p.is_file():
                p.chmod(0o755)
        return None
    if parts and parts[0] == "rm":
        targets = [p for p in parts[1:] if not p.startswith("-")]
        for arg in targets:
            p = Path(arg) if os.path.isabs(arg) else root / arg
            if p.is_file() or p.is_symlink():
                p.unlink()
        return None
    if "update-initramfs" in parts:
        boot = root / "boot"
        boot.mkdir(parents=True, exist_ok=True)
        (boot / "initrd.img-6.8.0-amd64").write_bytes(b"initrd")
        return None
    # sgdisk, partprobe, mkfs.*, mount, grub-install, grub-mkconfig, useradd, sync...
    return None


class InstallerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.store = MemoryStore(self.base / "memory.sqlite3")
        self.addCleanup(self.store.close)
        self.session = self.store.create_session("installer test")

    def inventory(self, *, with_os: bool = False) -> HardwareInventory:
        disk = Disk(name="sdb", path="/dev/sdb", size_bytes=128 * 1024 ** 3, transport="nvme")
        return HardwareInventory(arch="x86_64", ram_mb=16384, firmware="uefi",
                                 gpus=[GPU(vendor="nvidia", model="RTX 4070")], disks=[disk])

    def gaming_plan(self, mode: str = "rootfs", root: Path | None = None) -> tuple[InstallPlan, Path]:
        root = root or (self.base / "rootfs")
        inv = self.inventory()
        res = compat.resolve(GAMING_REQUEST, inv)
        plan = planner.build_plan(GAMING_REQUEST, inv, mode=mode, target_root=str(root),
                                  target_device="/dev/sdb" if mode == "disk" else None,
                                  resolution=res)
        return plan, root

    def custom_plan(self, stages: list[PlannedStage], verify_checks=None, root: Path | None = None) -> tuple[InstallPlan, Path]:
        root = root or (self.base / "custom-root")
        plan = InstallPlan(
            id="plan_custom_" + os.urandom(4).hex(), os_name="Custom Test", request="custom test",
            base="debian", mode="rootfs", target_root=str(root), strategy="existing_distro",
            stages=stages, verify_checks=verify_checks or [], generated_files={},
        )
        return plan, root

    def engine(self, plan: InstallPlan, fake: FakeExecutor, events: list | None = None, **kw) -> InstallEngine:
        def on_event(ev):
            if events is not None:
                events.append(ev)
        eng = InstallEngine(self.store, fake, self.session, on_event=on_event, **kw)
        return eng


class FullInstallTest(InstallerTestBase):
    def test_rootfs_gaming_install_completes_and_verifies(self):
        plan, root = self.gaming_plan("rootfs")
        fake = FakeExecutor(self.store, self.session, root, handler=simulate_debian)
        events: list[dict] = []
        engine = self.engine(plan, fake, events)
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue(result.ok)
        self.assertIsNotNone(result.verification)
        self.assertTrue(result.verification.ok, result.verification.summary)
        self.assertEqual(result.completed_stage_ids, [s.id for s in plan.stages])
        self.assertTrue(all(s["status"] == "done" for s in result.stages))
        # all plan commands executed exactly once
        total_cmds = sum(len(s.commands) for s in plan.stages)
        self.assertEqual(len(fake.calls), total_cmds)
        self.assertEqual(len({c["key"] for c in fake.calls}), total_cmds)
        # generated configuration exists in the target
        self.assertTrue((root / "etc/aios/system.json").is_file())
        manifest = json.loads((root / "etc/aios/system.json").read_text())
        self.assertEqual(manifest["os_name"], plan.os_name)
        self.assertIn("nvidia-driver", manifest["components"])
        self.assertTrue((root / "etc/skel/.config/i3/config").is_file())
        self.assertTrue((root / "etc/X11/xorg.conf.d/20-nvidia.conf").is_file())
        self.assertTrue((root / "boot/grub/grub.cfg").is_file())
        updater = root / "usr/local/sbin/aios-updater"
        self.assertTrue(updater.is_file())
        self.assertTrue(updater.stat().st_mode & 0o111)
        dpkg = (root / "var/lib/dpkg/status").read_text()
        for pkg in ("nvidia-driver", "steam-installer", "xserver-xorg", "i3-wm"):
            self.assertIn(f"Package: {pkg}\n", dpkg)
        # tasks form a verified dependency graph
        parent_id = f"t_{plan.id}"
        parent = self.store.get_task(parent_id)
        self.assertIsNotNone(parent)
        self.assertEqual(parent["status"], "done")
        stage_tasks = [self.store.get_task(f"t_{plan.id}_{s.id}") for s in plan.stages]
        self.assertTrue(all(t is not None and t["status"] == "done" for t in stage_tasks))
        for prev, cur in zip(stage_tasks, stage_tasks[1:]):
            self.assertIn(prev["id"], cur["deps"])
        # checkpoints: one done per stage + install_complete
        cps = self.store.list_checkpoints(self.session, limit=500)
        done_ids = {cp["state"].get("stage_id") for cp in cps
                    if cp["kind"] == "install_stage" and cp["state"].get("status") == "done"
                    and cp["state"].get("plan_id") == plan.id}
        self.assertEqual(done_ids, {s.id for s in plan.stages})
        complete = [cp for cp in cps if cp["kind"] == "install_complete" and cp["state"].get("plan_id") == plan.id]
        self.assertEqual(len(complete), 1)
        self.assertFalse(any(cp["kind"] == "destructive" for cp in cps))
        # events emitted and persisted
        kinds = {e["type"] for e in events}
        self.assertIn("status", kinds)
        self.assertIn("task_update", kinds)
        self.assertIn("verification", kinds)
        self.assertTrue(any(e["type"] == "status" and e.get("operation") == "stage_done" for e in events))
        self.assertTrue(any(e["type"] == "status" and e.get("operation") == "install_complete" for e in events))
        stored_events = self.store.list_events(self.session)
        self.assertTrue(any(e["type"] == "status" and e["data"].get("operation") == "install_complete"
                            for e in stored_events))
        # re-running an already completed plan skips all stages and re-verifies
        fake.calls.clear()
        again = engine.execute_plan(plan)
        self.assertEqual(again.status, "completed")
        self.assertTrue(all(s.get("already_completed") for s in again.stages))
        self.assertEqual(fake.calls, [])
        self.assertEqual(len(again.completed_stage_ids), len(plan.stages))

    def test_independent_rootfs_plan_executes_real_script_stage_files(self):
        inv = HardwareInventory(arch="x86_64", ram_mb=4096, firmware="bios")
        res = compat.resolve("Build a minimal independent Linux system from scratch with busybox", inv)
        root = self.base / "indep"
        plan = planner.build_plan("minimal independent linux from scratch", inv, mode="rootfs",
                                  target_root=str(root), resolution=res)

        def handler(command, call, rootp):
            parts = [str(c) for c in command] if isinstance(command, (list, tuple)) else shlex.split(str(command))
            if parts and parts[0] == "sh" and any("aios-build-rootfs.sh" in p for p in parts):
                # emulate the real builder script's output (script is tested by planner tests)
                for d in ("bin", "sbin", "etc/init.d", "proc", "sys", "dev", "tmp", "var/log"):
                    (rootp / d).mkdir(parents=True, exist_ok=True)
                busybox = rootp / "bin/busybox"
                busybox.write_bytes(b"\x7fELFbusybox")
                busybox.chmod(0o755)
                os.symlink("busybox", rootp / "bin/sh")
                os.symlink("../bin/busybox", rootp / "sbin/init")
            if parts and parts[0] == "chmod":
                for arg in parts[1:]:
                    if arg.startswith("-"):
                        continue
                    p = Path(arg)
                    if p.exists() and p.is_file():
                        p.chmod(0o755)
            if parts and parts[0] == "rm":
                for arg in parts[1:]:
                    if arg.startswith("-"):
                        continue
                    p = Path(arg)
                    if p.is_file():
                        p.unlink()
            return None

        fake = FakeExecutor(self.store, self.session, root, handler=handler,
                            approval_required=lambda command, oc: False)
        engine = self.engine(plan, fake)
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue(result.verification.ok, result.verification.summary)
        self.assertTrue((root / "init").is_file())
        self.assertTrue((root / "bin/busybox").is_file())
        self.assertTrue((root / "etc/inittab").is_file())
        self.assertFalse((root / "root/aios-build-rootfs.sh").exists())
        self.assertEqual(json.loads((root / "etc/aios/system.json").read_text())["base"], "independent")


class ApprovalTest(InstallerTestBase):
    def test_disk_plan_requires_bound_approval_for_each_destructive_command(self):
        plan, root = self.gaming_plan("disk")
        root.mkdir(parents=True, exist_ok=True)
        fake = FakeExecutor(self.store, self.session, root, handler=simulate_debian)
        events: list[dict] = []
        engine = self.engine(plan, fake, events)
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "needs_approval")
        self.assertEqual(result.pending_stage, "partition")
        self.assertIn("sgdisk", result.pending_command)
        self.assertTrue(result.pending_approval_id)
        self.assertIn("sgdisk", result.pending_question)
        self.assertEqual(result.completed_stage_ids, ["preflight"])
        # Nothing destructive ran before approval.
        self.assertFalse(any("sgdisk" in c["command"] or "mkfs" in c["command"] for c in fake.calls))
        self.assertTrue(any(e["type"] == "approval_required" for e in events))
        approval_event = [e for e in events if e["type"] == "approval_required"][-1]
        self.assertEqual(approval_event["approval_id"], result.pending_approval_id)
        cp = self.store.latest_checkpoint(self.session)  # noqa: F841 - just ensure store works
        needs = [c for c in self.store.list_checkpoints(self.session, limit=200)
                 if c["kind"] == "install_stage" and c["state"].get("stage_id") == "partition"]
        self.assertEqual(needs[0]["state"]["status"], "needs_approval")
        self.assertEqual(self.store.get_task(f"t_{plan.id}_partition")["status"], "needs_approval")
        partition_task = self.store.get_task(f"t_{plan.id}_partition")
        parent = self.store.get_task(f"t_{plan.id}")
        self.assertEqual(parent["status"], "in_progress")
        self.assertIsNotNone(partition_task)

        # An approval granted for a DIFFERENT command must not permit this one.
        fake.grant("ap_wrong_command", "sgdisk --zap-all /dev/sdc")
        wrong = engine.execute_plan(plan, approval_id="ap_wrong_command")
        self.assertEqual(wrong.status, "needs_approval")
        self.assertEqual(wrong.pending_stage, "partition")
        self.assertFalse(any("sgdisk" in c["command"] for c in fake.calls))

        # Approve each destructive command in turn until the install completes.
        result = wrong
        approvals = 0
        for _ in range(30):
            if result.status != "needs_approval":
                break
            ap_id = result.pending_approval_id
            fake.grant(ap_id, result.pending_command)
            approvals += 1
            result = engine.execute_plan(plan, approval_id=ap_id)
            self.assertNotEqual(result.status, "failed", result.error)
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue(result.verification.ok, result.verification.summary)
        # 4 partition commands + 2 format commands each needed their own approval
        self.assertEqual(approvals, 6)
        destructive = [c for c in fake.calls if c["operation_class"] == "destructive"]
        self.assertEqual(len(destructive), 6)
        self.assertTrue(any("partprobe" in c["command"] for c in destructive))
        self.assertEqual(len([c for c in destructive if "sgdisk" in c["command"]]), 3)
        self.assertEqual(len([c for c in destructive if "mkfs" in c["command"]]), 2)
        for c in destructive:
            self.assertTrue(c["approval_id"])
            self.assertEqual(c["operation_class"], "destructive")
        # each grant for an actual command was used once; the mismatched grant stayed unused
        self.assertFalse(fake.grants["ap_wrong_command"]["used"])
        real_grants = [g for ap, g in fake.grants.items() if ap != "ap_wrong_command"]
        self.assertEqual(len(real_grants), 6)
        self.assertTrue(all(g["used"] for g in real_grants))
        # target got installed and verified
        self.assertTrue((root / "etc/aios/system.json").is_file())
        self.assertEqual(result.completed_stage_ids, [s.id for s in plan.stages])

    def test_approval_map_by_command(self):
        # check approval_map plumbing with a custom destructive stage
        sp = self.base / "map-root"
        sp.mkdir()
        dcmd = ["mkfs.ext4", "/dev/sdb9"]
        plan2, _ = self.custom_plan([PlannedStage(id="s1", title="fmt", commands=[dcmd], destructive=True)], root=sp)
        fake2 = FakeExecutor(self.store, self.session, sp, handler=None)
        fake2.grant("ap_map_1", dcmd)
        engine = self.engine(plan2, fake2, approval_map={"mkfs.ext4 /dev/sdb9": "ap_map_1"})
        result = engine.execute_plan(plan2)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(fake2.calls[0]["approval_id"], "ap_map_1")


class FailureAndPauseTest(InstallerTestBase):
    def test_stage_failure_stops_installation_and_records_attempt(self):
        plan, root = self.gaming_plan("rootfs")

        def handler(command, call, rootp):
            parts = [str(c) for c in command] if isinstance(command, (list, tuple)) else shlex.split(str(command))
            if "debootstrap" in parts:
                return CommandResult(command=command, status="failed", exit_code=100,
                                     errors=["E: simulated debootstrap failure"],
                                     stderr_excerpt="E: simulated debootstrap failure",
                                     summary="debootstrap failed")
            return simulate_debian(command, call, rootp)

        fake = FakeExecutor(self.store, self.session, root, handler=handler)
        events: list[dict] = []
        engine = self.engine(plan, fake, events)
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "failed")
        self.assertIn("debootstrap failed", result.error)
        failed_stage = [s for s in result.stages if s["status"] == "failed"]
        self.assertEqual([s["id"] for s in failed_stage], ["base"])
        base_report = failed_stage[0]
        self.assertEqual(base_report["commands"][-1]["status"], "failed")
        self.assertEqual(base_report["commands"][-1]["exit_code"], 100)
        # later stages never started
        self.assertFalse(any(c["command"].startswith("chroot") and "systemctl" in c["command"] for c in fake.calls))
        self.assertFalse(any("grub-install" in c["command"] for c in fake.calls))
        self.assertFalse((root / "etc/aios/system.json").exists())
        # attempts and errors persisted
        attempts = self.store.list_attempts(f"t_{plan.id}_base")
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["outcome"], "failed")
        self.assertEqual(attempts[0]["error_signature"], "stage_failed")
        errors = self.store.list_errors(self.session, unresolved_only=True)
        self.assertTrue(any(e["signature"] == "stage_failed" for e in errors))
        self.assertEqual(self.store.get_task(f"t_{plan.id}_base")["status"], "failed")
        self.assertEqual(self.store.get_task(f"t_{plan.id}")["status"], "failed")
        self.assertTrue(any(e["type"] == "status" and e.get("operation") == "stage_failed" for e in events))
        self.assertFalse(any(cp["kind"] == "install_complete" for cp in self.store.list_checkpoints(self.session)))
        # A failed plan can be retried: completed stages stay done, and the failed stage runs again.
        fake.calls.clear()
        engine.execute_plan(plan)
        self.assertFalse(any(c["command"].startswith("mkdir -p") for c in fake.calls))
        self.assertTrue(any("debootstrap" in c["command"] for c in fake.calls))

    def test_stage_verification_failure_is_detected(self):
        root = self.base / "verifyfail"
        root.mkdir()

        def handler(command, call, rootp):
            (rootp / "etc").mkdir(exist_ok=True)
            (rootp / "etc/ran").write_text("1")
            return None

        plan, _ = self.custom_plan(
            [PlannedStage(id="s1", title="Make expected file", commands=["run-step"],
                          verify_checks=[{"type": "file_exists", "path": "etc/expected", "critical": True}])],
            root=root,
        )
        fake = FakeExecutor(self.store, self.session, root, handler=handler)
        engine = self.engine(plan, fake)
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "failed")
        self.assertIn("stage verification failed", result.error)
        rep = result.stages[0]
        self.assertEqual(rep["status"], "failed")
        self.assertFalse(rep["verification"]["ok"])
        self.assertFalse(rep["verification"]["checks"][0]["ok"])
        self.assertTrue((root / "etc/ran").exists())  # command really ran
        self.assertEqual(self.store.get_task(f"t_{plan.id}_s1")["status"], "failed")
        attempts = self.store.list_attempts(f"t_{plan.id}_s1")
        self.assertEqual(attempts[0]["error_signature"], "stage_failed")

    def test_pause_between_stages_and_resume(self):
        root = self.base / "pause-root"
        root.mkdir()

        def handler(command, call, rootp):
            name = canonical_command(command)
            (rootp / "etc").mkdir(exist_ok=True)
            (rootp / "etc" / f"{name}.ok").write_text("ok")
            return None

        stages = [
            PlannedStage(id="s1", title="One", commands=["step-one"],
                         verify_checks=[{"type": "file_exists", "path": "etc/step-one.ok", "critical": True}]),
            PlannedStage(id="s2", title="Two", commands=["step-two"]),
            PlannedStage(id="s3", title="Three", commands=["step-three"]),
        ]
        plan, _ = self.custom_plan(stages, root=root,
                                   verify_checks=[{"type": "file_exists", "path": "etc/step-three.ok"}])
        fake = FakeExecutor(self.store, self.session, root, handler=handler)
        events: list[dict] = []
        engine = self.engine(plan, fake, events)

        def pause_after_first(ev):
            events.append(ev)
            if ev.get("type") == "status" and ev.get("operation") == "stage_done" and ev.get("stage") == "s1":
                engine.pause()
        engine.on_event = pause_after_first
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "paused")
        self.assertEqual(result.completed_stage_ids, ["s1"])
        self.assertEqual([c["command"] for c in fake.calls], ["step-one"])
        self.assertFalse((root / "etc/step-two.ok").exists())
        paused_cp = [c for c in self.store.list_checkpoints(self.session, limit=100)
                     if c["kind"] == "install_stage" and c["state"].get("stage_id") == "s2"]
        self.assertEqual(paused_cp[0]["state"]["status"], "paused")
        self.assertTrue(any(e["type"] == "status" and e.get("operation") == "paused" for e in events))

        engine.resume()
        result2 = engine.execute_plan(plan)
        self.assertEqual(result2.status, "completed", result2.error)
        self.assertEqual([c["command"] for c in fake.calls], ["step-one", "step-two", "step-three"])
        self.assertEqual(result2.completed_stage_ids, ["s1", "s2", "s3"])

    def test_pause_before_start(self):
        root = self.base / "pause0"
        root.mkdir()
        plan, _ = self.custom_plan([PlannedStage(id="s1", title="One", commands=["echo-1"])], root=root)
        fake = FakeExecutor(self.store, self.session, root)
        engine = self.engine(plan, fake)
        engine.pause()
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "paused")
        self.assertEqual(fake.calls, [])
        self.assertEqual(result.completed_stage_ids, [])
        engine.resume()
        self.assertEqual(engine.execute_plan(plan).status, "completed")

    def test_final_verification_failure_is_not_success(self):
        root = self.base / "finalfail"
        root.mkdir()

        def handler(command, call, rootp):
            (rootp / "etc").mkdir(exist_ok=True)
            (rootp / "etc/target.ok").write_text("ok")
            return None

        plan, _ = self.custom_plan([PlannedStage(id="s1", title="One", commands=["mk-target"])], root=root,
                                   verify_checks=[{"type": "file_exists", "path": "etc/missing-final", "critical": True}])
        fake = FakeExecutor(self.store, self.session, root, handler=handler)
        engine = self.engine(plan, fake)
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "failed")
        self.assertIn("final verification failed", result.error)
        self.assertIsNotNone(result.verification)
        self.assertFalse(result.verification.ok)
        self.assertEqual(result.stages[0]["status"], "done")
        self.assertEqual(self.store.get_task(f"t_{plan.id}_s1")["status"], "done")
        self.assertEqual(self.store.get_task(f"t_{plan.id}")["status"], "failed")
        failed_cps = [c for c in self.store.list_checkpoints(self.session, limit=100)
                      if c["kind"] == "install_verification_failed"]
        self.assertEqual(len(failed_cps), 1)
        self.assertIn("etc/missing-final", " ".join(failed_cps[0]["state"]["failed_checks"]) or "")
        self.assertTrue(any(e["signature"] == "install_verification_failed"
                            for e in self.store.list_errors(self.session)))


class RecoveryTest(InstallerTestBase):
    def test_recover_after_crash_continues_without_redoing_completed_stages(self):
        plan, root = self.gaming_plan("rootfs")
        crashed = {"done": False}

        def crash_once(command, key, idx):
            if key.endswith(":configure:1") and not crashed["done"]:
                crashed["done"] = True
                return True
            return False

        fake = FakeExecutor(self.store, self.session, root, handler=simulate_debian, crash_on=crash_once)
        engine = self.engine(plan, fake)
        with self.assertRaises(SimulatedCrash):
            engine.execute_plan(plan)
        self.assertTrue(crashed["done"])
        # one command record was left running
        running = self.store.list_commands(session_id=self.session, status="running")
        self.assertEqual(len(running), 1)
        interrupted_id = running[0]["id"]
        self.assertTrue(running[0]["idempotency_key"].endswith(":configure:1"))
        # the crash happened after configure command 0 succeeded and command 1 started;
        # generated config files were already written, but later configure commands never ran.
        executed_before = [c["command"] for c in fake.calls]
        self.assertFalse(any("systemctl enable NetworkManager" in c for c in executed_before))
        wants = root / "etc/systemd/system/multi-user.target.wants"
        self.assertFalse((wants / "pipewire.service").exists())
        self.assertFalse(any("grub-install" in c for c in executed_before))
        configure_cps = [c for c in self.store.list_checkpoints(self.session, limit=200)
                         if c["kind"] == "install_stage" and c["state"].get("stage_id") == "configure"]
        self.assertNotEqual(configure_cps[0]["state"]["status"], "done")

        # New process: new engine, fresh executor state (no in-memory idempotency cache).
        fake2 = FakeExecutor(self.store, self.session, root, handler=simulate_debian)
        engine2 = self.engine(plan, fake2)
        self.assertIsNotNone(engine2)
        result = engine2.recover(plan)
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue(result.verification.ok, result.verification.summary)
        new_cmds = [c["command"] for c in fake2.calls]
        # completed stages (preflight, prepare, base) never ran again
        self.assertFalse(any("debootstrap" in c for c in new_cmds))
        self.assertFalse(any(c.startswith("mkdir -p") for c in new_cmds))
        # the previously-successful configure:0 replayed from the durable log
        self.assertGreaterEqual(fake2.replays, 1)
        # remaining configure commands, bootloader and finalize ran
        self.assertTrue(any("systemctl enable NetworkManager" in c for c in new_cmds))
        self.assertTrue(any(c.startswith("chmod 0755") for c in new_cmds))
        self.assertTrue(any(c == "sync" for c in new_cmds))
        self.assertFalse(any(c.startswith("chmod 0755") for c in executed_before))
        boot_cp = [c for c in self.store.list_checkpoints(self.session, limit=500)
                   if c["kind"] == "install_stage" and c["state"].get("stage_id") == "bootloader"]
        self.assertEqual(boot_cp[0]["state"]["status"], "done")
        # the interrupted record was marked interrupted and was re-run under a new record
        old = self.store.get_command(interrupted_id)
        self.assertEqual(old["status"], "interrupted")
        self.assertEqual(self.store.get_task(f"t_{plan.id}")["status"], "done")
        recovery_cps = [c for c in self.store.list_checkpoints(self.session, limit=500) if c["kind"] == "recovery"]
        self.assertEqual(len(recovery_cps), 1)
        self.assertEqual(recovery_cps[0]["state"]["blockers"], [])
        self.assertEqual(set(recovery_cps[0]["state"]["completed_stage_ids"]), {"preflight", "prepare", "base"})
        self.assertEqual(result.completed_stage_ids, [s.id for s in plan.stages])

    def test_recover_does_not_rerun_interrupted_destructive_command(self):
        plan, root = self.gaming_plan("disk")
        root.mkdir(parents=True, exist_ok=True)  # represents the mounted target root
        crashed = {"done": False}

        def crash_mkfs_ext4(command, key, idx):
            text = canonical_command(command)
            if "mkfs.ext4" in text and not crashed["done"]:
                crashed["done"] = True
                return True
            return False

        fake = FakeExecutor(self.store, self.session, root, handler=simulate_debian, crash_on=crash_mkfs_ext4)
        engine = self.engine(plan, fake)
        result = engine.execute_plan(plan)
        for _ in range(30):
            if result.status != "needs_approval":
                break
            ap = result.pending_approval_id
            fake.grant(ap, result.pending_command)
            try:
                result = engine.execute_plan(plan, approval_id=ap)
            except SimulatedCrash:
                break
        self.assertTrue(crashed["done"], "crash was not reached")
        self.assertEqual(self.store.list_commands(session_id=self.session, status="running")[0]["status"], "running")

        # New process attempts recovery. The interrupted mkfs command is destructive,
        # so the engine must NOT blindly repeat it.
        fake2 = FakeExecutor(self.store, self.session, root, handler=simulate_debian)
        engine2 = self.engine(plan, fake2)
        result2 = engine2.recover(plan)
        self.assertEqual(result2.status, "failed")
        self.assertIn("inspect", result2.error.lower())
        self.assertIn("format", result2.error)
        self.assertEqual(fake2.calls, [])
        self.assertFalse(any("mkfs" in c["command"] for c in fake2.calls))
        format_checkpoint = [c for c in self.store.list_checkpoints(self.session, limit=500)
                             if c["kind"] == "install_stage" and c["state"].get("stage_id") == "format"]
        self.assertEqual(format_checkpoint[0]["state"]["status"], "needs_inspection")
        self.assertEqual(self.store.get_task(f"t_{plan.id}_format")["status"], "blocked")
        rec = [c for c in self.store.list_checkpoints(self.session, limit=500) if c["kind"] == "recovery"][-1]
        self.assertTrue(rec["state"]["blockers"])
        self.assertEqual(set(rec["state"]["completed_stage_ids"]), {"preflight", "partition"})
        # no install completed
        self.assertFalse(any(c["kind"] == "install_complete" for c in self.store.list_checkpoints(self.session)))
        # recovery run again (e.g. after operator inspection) still blocks until resolved
        result3 = engine2.recover(plan)
        self.assertEqual(result3.status, "failed")

    def test_recover_reruns_done_stage_when_verification_now_fails(self):
        root = self.base / "rerun-root"
        root.mkdir()

        def handler(command, call, rootp):
            name = canonical_command(command)
            (rootp / "etc").mkdir(exist_ok=True)
            (rootp / f"etc/{name}.ok").write_text("ok")
            return None

        stages = [
            PlannedStage(id="s1", title="One", commands=["make-s1"],
                         verify_checks=[{"type": "file_exists", "path": "etc/make-s1.ok", "critical": True}]),
            PlannedStage(id="s2", title="Two", commands=["make-s2"],
                         verify_checks=[{"type": "file_exists", "path": "etc/make-s2.ok", "critical": True}]),
        ]
        plan, _ = self.custom_plan(stages, root=root,
                                   verify_checks=[{"type": "file_exists", "path": "etc/make-s2.ok"}])
        fake = FakeExecutor(self.store, self.session, root, handler=handler)
        engine = self.engine(plan, fake)
        self.assertEqual(engine.execute_plan(plan).status, "completed")
        self.assertEqual([c["command"] for c in fake.calls], ["make-s1", "make-s2"])

        # Someone removed a stage artefact after it was recorded done.
        (root / "etc/make-s1.ok").unlink()
        fake2 = FakeExecutor(self.store, self.session, root, handler=handler)
        engine2 = self.engine(plan, fake2)
        result = engine2.recover(plan)
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue(result.verification.ok, result.verification.summary)
        # s1 had to really run again (new idempotency suffix), s2 stayed done
        self.assertEqual([c["command"] for c in fake2.calls], ["make-s1"])
        self.assertFalse(any(":s2:" in c["key"] for c in fake2.calls))
        self.assertTrue((root / "etc/make-s1.ok").exists())
        self.assertTrue((root / "etc/make-s2.ok").exists())
        reset_cps = [c for c in self.store.list_checkpoints(self.session, limit=500)
                     if c["kind"] == "install_stage" and c["state"].get("status") == "needs_rerun"]
        self.assertTrue(reset_cps)
        self.assertEqual(reset_cps[0]["state"]["stage_id"], "s1")

    def test_recover_with_no_progress_starts_plan(self):
        plan, root = self.gaming_plan("rootfs")
        # target root does not exist yet
        self.assertFalse(root.exists())
        fake = FakeExecutor(self.store, self.session, root, handler=simulate_debian)
        engine = self.engine(plan, fake)
        result = engine.recover(plan)
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue(root.is_dir())

    def test_recover_blocks_when_installed_root_is_missing(self):
        plan, root = self.gaming_plan("rootfs")
        fake = FakeExecutor(self.store, self.session, root, handler=simulate_debian)
        engine = self.engine(plan, fake)
        self.assertEqual(engine.execute_plan(plan).status, "completed")
        moved = root.with_name(root.name + ".unmounted")
        root.rename(moved)
        fake2 = FakeExecutor(self.store, self.session, root, handler=simulate_debian)
        engine2 = self.engine(plan, fake2)
        result = engine2.recover(plan)
        self.assertEqual(result.status, "failed")
        self.assertIn("does not exist", result.error)
        self.assertEqual(fake2.calls, [])
        self.assertFalse((root / "etc/aios/system.json").exists())
        rec = [c for c in self.store.list_checkpoints(self.session, limit=500) if c["kind"] == "recovery"][-1]
        self.assertTrue(rec["state"]["blockers"])
        self.assertEqual(rec["state"]["completed_stage_ids"], [])


class UtilityTest(InstallerTestBase):
    def test_write_files_idempotent_exec_bit_and_safe_paths(self):
        root = self.base / "writer"
        root.mkdir()
        files = {"etc/a.conf": "hello\n", "usr/local/sbin/tool": "#!/bin/sh\necho hi\n"}
        written = InstallEngine._write_files(root, files)
        self.assertEqual(sorted(written), sorted(files))
        self.assertTrue((root / "usr/local/sbin/tool").stat().st_mode & 0o111)
        self.assertFalse((root / "etc/a.conf").stat().st_mode & 0o111)
        # second write: identical content is not rewritten
        self.assertEqual(InstallEngine._write_files(root, files), [])
        # changed content is rewritten
        self.assertEqual(InstallEngine._write_files(root, {"etc/a.conf": "changed\n"}), ["etc/a.conf"])
        self.assertEqual((root / "etc/a.conf").read_text(), "changed\n")
        with self.assertRaises(ValueError):
            InstallEngine._write_files(root, {"../escape": "x"})
        with self.assertRaises(ValueError):
            InstallEngine._write_files(root, {"/etc/absolute": "x"})
        self.assertFalse((self.base / "escape").exists())

    def test_run_result_to_dict_is_json_serialisable(self):
        res = InstallRunResult(status="completed", plan_id="plan_x", completed_stage_ids=["a"])
        self.assertEqual(res.to_dict()["status"], "completed")
        self.assertTrue(res.ok)
        json.dumps(res.to_dict())
        self.assertFalse(InstallRunResult(status="failed").ok)

    def test_approval_question_extracted_from_result_variants(self):
        r = CommandResult(status="needs_approval", summary="plain summary")
        self.assertEqual(InstallEngine._approval_question(r), "plain summary")
        r2 = CommandResult(status="needs_approval", summary="", verification={"question": "verification question"})
        r2.approval_question = "attribute question"
        self.assertEqual(InstallEngine._approval_question(r2), "attribute question")
        r3 = CommandResult(status="needs_approval", summary="", verification={"question": "verification question"})
        self.assertEqual(InstallEngine._approval_question(r3), "verification question")
        r4 = CommandResult(status="needs_approval", summary="")
        self.assertTrue(InstallEngine._approval_question(r4))

    def test_engine_with_explicit_resolution_and_unknown_verifier(self):
        # verifier as callable factory is accepted
        root = self.base / "vroot"
        root.mkdir()
        plan, _ = self.custom_plan([PlannedStage(id="s1", title="One", commands=["touch"])], root=root)
        fake = FakeExecutor(self.store, self.session, root)
        calls = []
        engine = InstallEngine(self.store, fake, self.session,
                               verifier=lambda r: (calls.append(r), Verifier(r))[1])
        result = engine.execute_plan(plan)
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue(calls)
        self.assertTrue(plan.generated_files == {})


if __name__ == "__main__":
    unittest.main()
