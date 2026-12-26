"""Tests for aios.executor: execution, compression, approvals, recovery."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aios.executor import CommandExecutor, SubprocessRunner, build_approval_question
from aios.memory import MemoryStore
from aios.policy import PolicyEngine, is_affirmative, resolve_user_approval


class FakeRunner:
    """Deterministic runner that records invocations and writes canned output."""

    def __init__(self, rc=0, stdout=b"", stderr=b"", timed_out=False, exc=None):
        self.rc = rc
        self.stdout = stdout if isinstance(stdout, bytes) else stdout.encode()
        self.stderr = stderr if isinstance(stderr, bytes) else stderr.encode()
        self.timed_out = timed_out
        self.exc = exc
        self.calls = []

    def run(self, command, *, shell=False, cwd=None, env=None, timeout=None,
            stdout_path=None, stderr_path=None):
        self.calls.append({
            "command": command, "shell": shell, "cwd": cwd, "env": env,
            "timeout": timeout, "stdout_path": stdout_path, "stderr_path": stderr_path,
        })
        if self.exc:
            raise self.exc
        if stdout_path:
            Path(stdout_path).write_bytes(self.stdout)
        if stderr_path:
            Path(stderr_path).write_bytes(self.stderr)
        return self.rc, self.timed_out


class ExecutorTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = MemoryStore(self.root / "memory.db")
        self.sid = self.store.create_session("executor-tests")
        self.logs = self.root / "logs"
        self.target = self.root / "target"
        self.target.mkdir()
        self.policy = PolicyEngine(protected_devices=["/dev/sda"], live_device="/dev/sda",
                                   target_root="/mnt/aios-target")
        self.exe = CommandExecutor(self.store, session_id=self.sid, logs_dir=self.logs,
                                   policy=self.policy, default_timeout=10)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class RealExecutionTests(ExecutorTestBase):
    def test_basic_success_and_records(self):
        r = self.exe.execute("echo hello-aios")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.exit_code, 0)
        self.assertEqual(r.stdout_excerpt.strip(), "hello-aios")
        self.assertIn("hello-aios", r.stdout_excerpt)
        self.assertEqual(r.operation_class, "readonly")
        self.assertTrue(Path(r.log_path).exists())
        row = self.store.get_command(r.id)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["exit_code"], 0)
        self.assertEqual(row["summary"]["summary"], r.summary)
        self.assertIn("hello-aios", row["summary"]["stdout_excerpt"])
        self.assertLess(len(str(row["summary"])), 12000)

    def test_argv_form_avoids_shell_interpretation(self):
        r = self.exe.execute(["echo", "a;echo injected"])
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.stdout_excerpt.strip(), "a;echo injected")

    def test_cwd_and_env_are_honoured(self):
        r = self.exe.execute(["python3", "-c", "import os;print(os.getcwd());print(os.environ['AIOS_TEST_VAR'])"],
                             cwd=str(self.root), env={**os.environ, "AIOS_TEST_VAR": "value-42"})
        self.assertEqual(r.status, "ok", r.stderr_excerpt)
        lines = r.stdout_excerpt.strip().splitlines()
        self.assertEqual(lines[0], str(self.root))
        self.assertEqual(lines[1], "value-42")

    def test_failed_command_records_exit_status(self):
        r = self.exe.execute(["sh", "-c", "echo 'E: something broke' >&2; exit 3"])
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.exit_code, 3)
        self.assertTrue(any("something broke" in e for e in r.errors), r.errors)
        self.assertEqual(self.store.get_command(r.id)["status"], "failed")

    def test_oversized_output_is_archived_and_compressed(self):
        script = (
            "import sys\n"
            "print('first-line-marker')\n"
            "print('W: minor warning here', file=sys.stderr)\n"
            "print('E: critical failure line', file=sys.stderr)\n"
            "sys.stdout.write('A' * 2500000)\n"
            "sys.stdout.write('\\nlast-line-marker\\n')\n"
        )
        r = self.exe.execute(["python3", "-c", script])
        self.assertEqual(r.status, "ok")
        self.assertGreater(r.bytes_out, 2_400_000)
        # Context-safe result: small excerpts, small errors/warnings, no raw blob.
        self.assertLess(len(r.stdout_excerpt), 2600)
        self.assertLess(len(r.errors), 16)
        self.assertLess(len(r.summary), 400)
        self.assertIn("E: critical failure line", "\n".join(r.errors))
        self.assertIn("W: minor warning here", "\n".join(r.warnings))
        self.assertNotIn("A" * 5000, r.stdout_excerpt)
        # Full output archived externally.
        log = Path(r.log_path)
        self.assertTrue(log.exists())
        self.assertGreater(log.stat().st_size, 2_400_000)
        self.assertIn("first-line-marker", self.exe.read_log(r.id, 0, 2000))
        tail = self.exe.read_log(r.id, log.stat().st_size - 2000, 4000)
        self.assertIn("last-line-marker", tail)
        # Stored summary is compact too.
        row = self.store.get_command(r.id)
        self.assertLess(len(str(row["summary"])), 20000)
        self.assertTrue(row["summary"]["truncated"])

    def test_timeout_kills_process_and_returns_timeout(self):
        t0 = time.monotonic()
        r = self.exe.execute(["sh", "-c", "sleep 30"], timeout=0.5)
        elapsed = time.monotonic() - t0
        self.assertEqual(r.status, "timeout")
        self.assertIsNone(r.exit_code)
        self.assertLess(elapsed, 8.0)
        self.assertTrue(any("timed out" in e.lower() for e in r.errors), r.errors)
        self.assertEqual(self.store.get_command(r.id)["status"], "timeout")

    def test_exit_zero_alone_is_not_verification(self):
        r = self.exe.execute("echo done", verifier=lambda res: (False, {"reason": "file missing"}))
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.exit_code, 0)
        self.assertIs(r.verified, False)
        self.assertEqual(r.verification.get("reason"), "file missing")
        self.assertIn("verification FAILED", r.summary)
        self.assertTrue(any("Verification failed" in e for e in r.errors))
        self.assertEqual(self.store.get_command(r.id)["status"], "ok")
        self.assertIs(self.store.get_command(r.id)["summary"]["verified"], False)

    def test_verifier_success_and_exception(self):
        r = self.exe.execute("echo done", verifier=lambda res: (True, {"checked": "marker"}))
        self.assertIs(r.verified, True)
        self.assertEqual(r.verification.get("checked"), "marker")
        self.assertIn("verified", r.summary)

        def boom(res):
            raise RuntimeError("verifier exploded")

        r2 = self.exe.execute("echo done", verifier=boom)
        self.assertEqual(r2.status, "ok")
        self.assertIs(r2.verified, False)
        self.assertIn("Verifier error", " ".join(r2.errors))

    def test_log_reading_is_bounded(self):
        r = self.exe.execute(["python3", "-c", "print('0123456789' * 1000)"])
        first = self.exe.read_log(r.id, 0, 100)
        self.assertTrue(first.startswith("AI OS command log"))
        self.assertEqual(len(first), 100)
        self.assertEqual(self.exe.read_log("c_missing"), "")


class ApprovalEnforcementTests(ExecutorTestBase):
    def make_exec(self, runner):
        return CommandExecutor(self.store, session_id=self.sid, logs_dir=self.logs,
                               policy=self.policy, runner=runner, default_timeout=10)

    def test_mkfs_requires_approval_and_does_not_execute(self):
        runner = FakeRunner()
        ex = self.make_exec(runner)
        r = ex.execute(["mkfs.ext4", "-F", "/dev/sdb1"], target_device="/dev/sdb")
        self.assertEqual(r.status, "needs_approval")
        self.assertEqual(r.operation_class, "destructive")
        self.assertEqual(r.target_device, "/dev/sdb")
        self.assertEqual(runner.calls, [])
        self.assertEqual(len(self.store.list_approvals(self.sid, status="pending")), 1)
        ap = self.store.get_approval(r.approval_id)
        self.assertEqual(ap["status"], "pending")
        self.assertEqual(ap["target_device"], "/dev/sdb")
        self.assertEqual(ap["operation_hash"], r.operation_hash)
        question = r.summary
        self.assertIn("APPROVAL REQUIRED", question)
        self.assertIn("mkfs.ext4", question)
        self.assertIn("/dev/sdb", question)
        self.assertIn("erased", question.lower())
        self.assertIn("Reply 'yes'", question)
        row = self.store.get_command(r.id)
        self.assertEqual(row["status"], "needs_approval")
        # Subsequent identical call reuses the same pending approval instead of
        # spamming the user.
        r2 = ex.execute(["mkfs.ext4", "-F", "/dev/sdb1"], target_device="/dev/sdb")
        self.assertEqual(r2.status, "needs_approval")
        self.assertEqual(r2.approval_id, r.approval_id)
        self.assertEqual(len(self.store.list_approvals(self.sid, status="pending")), 1)

    def test_approval_is_bound_to_exact_command_device_and_class(self):
        runner = FakeRunner(stdout=b"ran\n")
        ex = self.make_exec(runner)
        # Create a pending approval for a harmless command forced to destructive.
        r = ex.execute("echo harmless-action", operation_class="destructive", target_device="/dev/sdb")
        self.assertEqual(r.status, "needs_approval")
        aid = r.approval_id
        self.assertEqual(resolve_user_approval(self.store, aid, "yes, I approve"), "granted")
        # A different command cannot use that approval.
        other = ex.execute("echo a-different-command", operation_class="destructive",
                           target_device="/dev/sdb", approval_id=aid)
        self.assertEqual(other.status, "needs_approval")
        self.assertNotEqual(other.approval_id, aid)
        self.assertEqual(runner.calls, [])
        # Same command on a different device cannot use it.
        other_dev = ex.execute("echo harmless-action", operation_class="destructive",
                               target_device="/dev/sdc", approval_id=aid)
        self.assertEqual(other_dev.status, "needs_approval")
        self.assertEqual(runner.calls, [])
        # Same command under a different classification cannot use it.
        other_cls = ex.execute("echo harmless-action", operation_class="proprietary",
                               target_device="/dev/sdb", approval_id=aid)
        self.assertEqual(other_cls.status, "needs_approval")
        self.assertEqual(runner.calls, [])
        # The exact approved operation runs.
        ok = ex.execute("echo harmless-action", operation_class="destructive",
                        target_device="/dev/sdb", approval_id=aid)
        self.assertEqual(ok.status, "ok", ok.summary)
        self.assertEqual(ok.exit_code, 0)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(ok.approval_id, aid)
        self.assertIsNotNone(self.store.get_approval(aid)["used_at"])

    def test_approval_is_single_use(self):
        runner = FakeRunner(stdout=b"ran\n")
        ex = self.make_exec(runner)
        r = ex.execute("echo once", operation_class="destructive", target_device="/dev/sdb")
        self.assertEqual(resolve_user_approval(self.store, r.approval_id, "yes"), "granted")
        first = ex.execute("echo once", operation_class="destructive", target_device="/dev/sdb",
                           approval_id=r.approval_id)
        self.assertEqual(first.status, "ok")
        second = ex.execute("echo once", operation_class="destructive", target_device="/dev/sdb",
                            approval_id=r.approval_id)
        self.assertEqual(second.status, "needs_approval")
        self.assertEqual(len(runner.calls), 1)

    def test_vague_reply_does_not_grant_or_run(self):
        runner = FakeRunner(stdout=b"should not run\n")
        ex = self.make_exec(runner)
        r = ex.execute("echo fragile", operation_class="destructive", target_device="/dev/sdb")
        for vague in ["ok whatever", "sure do something", "fine", "maybe", "yes?", "wait, explain"]:
            self.assertFalse(is_affirmative(vague))
            self.assertEqual(resolve_user_approval(self.store, r.approval_id, vague), "not_granted")
            self.assertEqual(self.store.get_approval(r.approval_id)["status"], "pending")
            again = ex.execute("echo fragile", operation_class="destructive", target_device="/dev/sdb",
                               approval_id=r.approval_id)
            self.assertEqual(again.status, "needs_approval", vague)
            self.assertEqual(runner.calls, [])
        # Explicit denial is recorded and does not run.
        self.assertEqual(resolve_user_approval(self.store, r.approval_id, "no, cancel that"), "denied")
        denied = ex.execute("echo fragile", operation_class="destructive", target_device="/dev/sdb",
                            approval_id=r.approval_id)
        self.assertEqual(denied.status, "needs_approval")
        self.assertNotEqual(denied.approval_id, r.approval_id)
        self.assertEqual(runner.calls, [])

    def test_full_natural_language_approval_flow_with_real_command(self):
        r = self.exe.execute("echo approved-action-output", operation_class="destructive",
                             target_device="/dev/sdb")
        self.assertEqual(r.status, "needs_approval")
        self.assertEqual(resolve_user_approval(self.store, r.approval_id, "Yes, go ahead."), "granted")
        r2 = self.exe.execute("echo approved-action-output", operation_class="destructive",
                              target_device="/dev/sdb", approval_id=r.approval_id)
        self.assertEqual(r2.status, "ok")
        self.assertEqual(r2.stdout_excerpt.strip(), "approved-action-output")
        # Running without the approval id again must not silently reuse the used one.
        r3 = self.exe.execute("echo approved-action-output", operation_class="destructive",
                              target_device="/dev/sdb")
        self.assertEqual(r3.status, "needs_approval")

    def test_proprietary_installation_requires_approval(self):
        runner = FakeRunner(stdout=b"installed\n")
        ex = self.make_exec(runner)
        r = ex.execute(["apt-get", "install", "-y", "nvidia-driver"], target_device="/dev/sdb")
        self.assertEqual(r.status, "needs_approval")
        self.assertEqual(r.operation_class, "proprietary")
        self.assertIn("proprietary", r.summary.lower())
        self.assertIn("nvidia-driver", r.summary)
        self.assertEqual(runner.calls, [])
        self.assertEqual(resolve_user_approval(self.store, r.approval_id, "approved"), "granted")
        ok = ex.execute(["apt-get", "install", "-y", "nvidia-driver"], target_device="/dev/sdb",
                        approval_id=r.approval_id)
        self.assertEqual(ok.status, "ok", ok.summary)
        self.assertEqual(len(runner.calls), 1)

    def test_protected_and_out_of_scope_devices_are_denied_outright(self):
        runner = FakeRunner()
        ex = self.make_exec(runner)
        for cmd, target in [
            (["mkfs.ext4", "-F", "/dev/sda1"], "/dev/sdb"),   # protected existing OS
            (["mkfs.ext4", "-F", "/dev/sdc1"], "/dev/sdb"),   # unrelated drive
            (["mkfs.ext4", "-F", "/dev/sda1"], "/dev/sda"),   # live media as target
            (["dd", "if=/dev/zero", "of=/dev/sdc"], "/dev/sdb"),
        ]:
            with self.subTest(cmd=cmd, target=target):
                r = ex.execute(cmd, target_device=target)
                self.assertEqual(r.status, "denied", r.summary)
                self.assertEqual(r.operation_class, "destructive")
                self.assertTrue(r.errors)
                self.assertEqual(self.store.list_approvals(self.sid, status="pending"), [])
        self.assertEqual(runner.calls, [])
        self.assertEqual(len(self.store.list_commands(self.sid, status="denied")), 4)

    def test_target_scoped_install_writes_do_not_need_approval(self):
        runner = FakeRunner()
        ex = self.make_exec(runner)
        r = ex.execute(["debootstrap", "--arch=amd64", "bookworm", "/mnt/aios-target",
                        "http://deb.debian.org/debian"], target_device="/dev/sdb")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.operation_class, "system_change")
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(self.store.list_approvals(self.sid), [])

    def test_privileged_commands_are_prefixed_with_sudo_when_not_root(self):
        runner = FakeRunner(stdout=b"ok\n")
        ex = self.make_exec(runner)
        with mock.patch("aios.executor.os.geteuid", return_value=1000):
            r = ex.execute(["systemctl", "restart", "sshd"], privileged=True)
            self.assertEqual(r.status, "ok")
            self.assertEqual(runner.calls[-1]["command"], ["sudo", "-n", "systemctl", "restart", "sshd"])
            self.assertFalse(runner.calls[-1]["shell"])
            r2 = ex.execute("echo 'a b'", privileged=True)
            self.assertEqual(r2.status, "ok")
            self.assertEqual(runner.calls[-1]["command"], ["sudo", "-n", "/bin/sh", "-c", "echo 'a b'"])
            self.assertFalse(runner.calls[-1]["shell"])
        # Destructive privileged operations still need approval before elevation.
        runner2 = FakeRunner()
        ex2 = self.make_exec(runner2)
        r3 = ex2.execute("mkfs.ext4 /dev/sdb1", privileged=True, target_device="/dev/sdb")
        self.assertEqual(r3.status, "needs_approval")
        self.assertEqual(runner2.calls, [])

    def test_runner_exception_is_reported_as_error(self):
        runner = FakeRunner(exc=FileNotFoundError("no such runner binary"))
        ex = self.make_exec(runner)
        r = ex.execute("echo hi")
        self.assertEqual(r.status, "error")
        self.assertIsNone(r.exit_code)
        self.assertTrue(any("Execution controller error" in e for e in r.errors))


class IdempotencyAndRecoveryTests(ExecutorTestBase):
    def test_idempotent_key_prevents_rerun(self):
        runner = FakeRunner(stdout=b"built once\n")
        ex = CommandExecutor(self.store, session_id=self.sid, logs_dir=self.logs,
                             policy=self.policy, runner=runner)
        r1 = ex.execute(["echo", "build"], idempotency_key="build-step-1")
        r2 = ex.execute(["echo", "build"], idempotency_key="build-step-1")
        self.assertEqual(r1.status, "ok")
        self.assertEqual(r2.status, "ok")
        self.assertEqual(len(runner.calls), 1)
        self.assertTrue(getattr(r2, "cached", False))
        self.assertEqual(r2.id, r1.id)
        self.assertEqual(r2.stdout_excerpt, "built once\n")

    def test_idempotent_key_does_not_reuse_failures_or_unverified_results(self):
        runner = FakeRunner(rc=1, stderr=b"error: nope\n")
        ex = CommandExecutor(self.store, session_id=self.sid, logs_dir=self.logs,
                             policy=self.policy, runner=runner)
        r1 = ex.execute(["false"], idempotency_key="step-fail")
        self.assertEqual(r1.status, "failed")
        runner.rc = 0
        runner.stderr = b""
        r2 = ex.execute(["false"], idempotency_key="step-fail")
        self.assertEqual(r2.status, "ok")
        self.assertEqual(len(runner.calls), 2)
        # A "successful" command whose verifier failed is not treated as done.
        runner3 = FakeRunner(stdout=b"x\n")
        ex3 = CommandExecutor(self.store, session_id=self.sid, logs_dir=self.logs,
                              policy=self.policy, runner=runner3)
        v1 = ex3.execute(["do-thing"], idempotency_key="step-verify",
                         verifier=lambda res: (False, {"reason": "not there"}))
        self.assertIs(v1.verified, False)
        v2 = ex3.execute(["do-thing"], idempotency_key="step-verify",
                         verifier=lambda res: (True, {"reason": "checked"}))
        self.assertEqual(len(runner3.calls), 2)
        self.assertIs(v2.verified, True)
        v3 = ex3.execute(["do-thing"], idempotency_key="step-verify",
                         verifier=lambda res: (True, {"reason": "checked"}))
        self.assertEqual(len(runner3.calls), 2)
        self.assertTrue(getattr(v3, "cached", False))

    def test_recover_interrupted_never_reruns_destructive_commands(self):
        runner = FakeRunner()
        ex = CommandExecutor(self.store, session_id=self.sid, logs_dir=self.logs,
                             policy=self.policy, runner=runner)
        cid = self.store.start_command(
            self.sid, "mkfs.ext4 /dev/sdb1", task_id="t1", operation_class="destructive",
            target_device="/dev/sdb", idempotency_key="format-root",
        )
        cid2 = self.store.start_command(self.sid, "echo harmless", task_id="t2")
        recovered = ex.recover_interrupted(self.sid)
        ids = {r["id"]: r for r in recovered}
        self.assertEqual(set(ids), {cid, cid2})
        self.assertEqual(runner.calls, [])
        row = self.store.get_command(cid)
        self.assertEqual(row["status"], "interrupted")
        self.assertTrue(row["summary"]["needs_inspection"])
        self.assertTrue(row["summary"]["recoverable"])
        self.assertIn("inspect", row["summary"]["summary"].lower())
        self.assertEqual(ex.recover_interrupted(self.sid), [])
        # Re-running with the same idempotency key is not skipped automatically:
        # no verified 'ok' record exists, so policy applies again.
        r = ex.execute(["mkfs.ext4", "/dev/sdb1"], target_device="/dev/sdb",
                       idempotency_key="format-root")
        self.assertEqual(r.status, "needs_approval")
        self.assertEqual(runner.calls, [])

    def test_interrupted_command_log_is_preserved(self):
        cid = self.store.start_command(self.sid, "echo partial")
        log = self.logs / f"{cid}.log"
        log.write_text("partial output\n")
        self.store._exec("UPDATE commands SET log_path=? WHERE id=?", (str(log), cid))
        self.store.finish_command(cid, "interrupted", summary={"needs_inspection": True}, log_path=str(log))
        ex = CommandExecutor(self.store, session_id=self.sid, logs_dir=self.logs, policy=self.policy)
        self.assertIn("partial output", ex.read_log(cid))


class BuildApprovalQuestionTests(unittest.TestCase):
    def test_question_contains_all_decision_facts(self):
        ap = {
            "id": "ap_123",
            "status": "pending",
            "target_device": "/dev/nvme0n1",
            "consequences": "Erases the partition table and all data on /dev/nvme0n1.",
            "operation": {
                "command": ["sgdisk", "--zap-all", "/dev/nvme0n1"],
                "command_text": "sgdisk --zap-all /dev/nvme0n1",
                "operation_class": "destructive",
            },
        }
        q = build_approval_question(ap)
        self.assertIn("ap_123", q)
        self.assertIn("sgdisk --zap-all /dev/nvme0n1", q)
        self.assertIn("/dev/nvme0n1", q)
        self.assertIn("destructive", q)
        self.assertIn("Erases the partition table", q)
        self.assertIn("yes", q)
        self.assertIn("no", q)
        self.assertIn("APPROVAL REQUIRED", build_approval_question(None))


if __name__ == "__main__":
    unittest.main()
