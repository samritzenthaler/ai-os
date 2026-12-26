"""Tests for the AI OS command line interface and real agent/web integration."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from aios.executor import CommandExecutor
from aios.inference import ScriptedBackend
from aios.memory import MemoryStore
from aios.orchestrator import Agent, AgentConfig
from aios.types import HardwareInventory
from aios.ui.web import create_server

ROOT = Path(__file__).resolve().parents[1]


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.models = os.path.join(self.tmp.name, "models")
        os.makedirs(self.models, exist_ok=True)
        self.env = dict(os.environ)
        self.env.update({
            "AIOS_STATE_DIR": self.state,
            "AIOS_MODELS_DIR": self.models,
            "PYTHONPATH": str(ROOT) + os.pathsep + self.env.get("PYTHONPATH", ""),
        })
        self.env.pop("AIOS_MODEL", None)
        self.env.pop("AIOS_LLAMA_URL", None)
        self.env.pop("AIOS_SESSION", None)

    def cli(self, *args, timeout=90, env=None):
        return subprocess.run(
            [sys.executable, "-m", "aios", *args],
            cwd=str(ROOT), env=env or self.env, capture_output=True, text=True, timeout=timeout,
        )

    def write_script(self, responses) -> str:
        path = os.path.join(self.tmp.name, "script.json")
        Path(path).write_text(json.dumps(responses), encoding="utf-8")
        return path

    def plan_only_script(self, root: str) -> str:
        return self.write_script([
            {"thought": "plan", "tool": "make_plan",
             "args": {"request": "Build a minimal command-line Linux system called MiniOS",
                      "mode": "rootfs", "base": "independent", "os_name": "MiniOS",
                      "target_root": root}},
            {"thought": "done", "action": "respond", "content": "Plan is ready for review."},
        ])


class BasicCliTests(CliTestBase):
    def test_version_and_help(self):
        res = self.cli("version")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertRegex(res.stdout, r"AI OS \d+\.\d+\.\d+")
        res = self.cli("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        for cmd in ("chat", "web", "run", "status", "sessions", "models", "scan", "plan",
                    "recover", "updater", "selfcheck", "benchmark", "shell", "version"):
            self.assertIn(cmd, res.stdout)

    def test_selfcheck_json_is_honest_about_sandbox(self):
        res = self.cli("selfcheck", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["sqlite_fts5"])
        self.assertIn("meets_installer_min_ram_8gb", data)
        self.assertIn("models_installed", data)
        self.assertIn("acceleration", data)
        self.assertEqual(data["meets_installer_min_ram_8gb"], data["ram_mb"] >= 8192)

    def test_scan_json(self):
        res = self.cli("scan", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertIn("arch", data)
        self.assertEqual(data["arch"], "x86_64")

    def test_models_list_and_select(self):
        res = self.cli("models", "list", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = json.loads(res.stdout)
        ids = {r["id"]: r for r in rows}
        self.assertIn("qwen2.5-3b-instruct-q4km", ids)
        self.assertTrue(ids["qwen2.5-3b-instruct-q4km"]["default_bundle"])
        self.assertFalse(ids["qwen2.5-3b-instruct-q4km"]["installed"])
        res = self.cli("models", "select", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertIn("selected", data)
        self.assertIn("stronger_if_ram", data)

    def test_models_verify_missing_is_failure_not_success(self):
        res = self.cli("models", "verify", "qwen2.5-3b-instruct-q4km")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("FAILED", res.stdout)

    def test_plan_json_rootfs_independent(self):
        res = self.cli("plan", "Build a minimal command-line system called MiniOS", "--mode", "rootfs",
                       "--base", "independent", "--os-name", "MiniOS", "--target-root",
                       os.path.join(self.tmp.name, "root"), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        plan = json.loads(res.stdout)
        self.assertEqual(plan["os_name"], "MiniOS")
        self.assertEqual(plan["base"], "independent")
        self.assertEqual(plan["mode"], "rootfs")
        self.assertTrue(plan["estimates"].get("labelled", False) or "estimates" in plan)
        self.assertTrue(plan["stages"])

    def test_shell_command_runs_in_emergency_shell(self):
        res = self.cli("shell", "-c", "printf emergency-ok")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "emergency-ok")
        self.assertIn("emergency shell", res.stderr.lower())

    def test_updater_help_passthrough_and_standalone(self):
        res = self.cli("updater", "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("updater", res.stdout.lower())
        res = subprocess.run([sys.executable, "-m", "aios.updater.cli", "--help"],
                             cwd=str(ROOT), env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_sessions_lists_created_session(self):
        # status creates the active session as a side effect
        res = self.cli("status")
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self.cli("sessions", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        sessions = json.loads(res.stdout)
        self.assertGreaterEqual(len(sessions), 1)
        self.assertTrue(any(s.get("active") for s in sessions))

    def test_run_scripted_response_persists_requirement_and_status(self):
        root = os.path.join(self.tmp.name, "target")
        script = self.write_script([
            {"thought": "greet", "action": "respond", "content": "Which Linux system do you want?"},
        ])
        res = self.cli("run", "Build a minimal command-line Linux system called MiniOS",
                       "--mode", "rootfs", "--target-root", root, "--script", script, "--no-research")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Which Linux system do you want?", res.stdout)
        res = self.cli("status", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        st = json.loads(res.stdout)
        self.assertEqual([r["text"] for r in st["requirements"]],
                         ["Build a minimal command-line Linux system called MiniOS"])
        self.assertIsNone(st["install_status"])
        self.assertEqual(st["rotations"], 0)

    def test_run_json_emits_machine_readable_result(self):
        root = os.path.join(self.tmp.name, "target")
        script = self.write_script([
            {"thought": "greet", "action": "respond", "content": "Which Linux system do you want?"},
        ])
        res = self.cli("run", "Hello", "--mode", "rootfs", "--target-root", root,
                       "--script", script, "--no-research", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["reason"], "waiting_user")
        types = [e["type"] for e in data["events"]]
        self.assertIn("assistant_message", types)
        self.assertIn("done", types)

    def test_run_without_model_reports_clear_error(self):
        res = self.cli("run", "Build an OS", "--no-research")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("cannot start inference", res.stderr.lower())

    def test_recover_json_on_empty_directory(self):
        target = os.path.join(self.tmp.name, "broken")
        os.makedirs(target)
        res = self.cli("recover", "--target-root", target, "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertIn("report", data)
        self.assertIn("issues", data["report"])
        self.assertTrue(data["report"]["issues"])

    def test_run_independent_install_end_to_end_if_busybox_available(self):
        deb = os.environ.get("AIOS_BUSYBOX") or "/tmp/busybox.deb"
        if not (os.path.isfile(deb) and os.access(deb, os.R_OK)):
            self.skipTest("no local busybox-static .deb (set AIOS_BUSYBOX) for offline rootfs install")
        root = os.path.join(self.tmp.name, "mini-root")
        script = self.write_script([
            {"tool": "make_plan", "args": {
                "request": "Build a minimal command-line Linux system called MiniOS",
                "mode": "rootfs", "base": "independent", "os_name": "MiniOS", "target_root": root}},
            {"tool": "install_os", "args": {}},
            {"action": "respond", "content": "MiniOS was built and verified."},
        ])
        env = dict(self.env)
        env["AIOS_BUSYBOX"] = deb
        res = self.cli("run", "Build a minimal command-line Linux system called MiniOS",
                       "--mode", "rootfs", "--target-root", root, "--script", script,
                       "--no-research", env=env, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("MiniOS was built and verified.", res.stdout)
        busybox = Path(root) / "bin" / "busybox"
        self.assertTrue(busybox.exists())
        self.assertTrue(os.access(busybox, os.X_OK))
        out = subprocess.run([str(busybox), "echo", "mini-ok"], capture_output=True, text=True, timeout=10)
        self.assertEqual(out.stdout.strip(), "mini-ok")
        st = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(st["install_status"]["status"], "completed")
        self.assertTrue(st["install_status"]["verified"])
        self.assertGreaterEqual(st["rotations"], 0)


class CliApprovalTests(CliTestBase):
    def test_destructive_run_exits_with_approval_id_and_accepts_natural_language(self):
        root = os.path.join(self.tmp.name, "target")
        os.makedirs(root)
        script = self.write_script([
            {"tool": "run_command",
             "args": {"command": "rm -rf /mnt/aios-other-data/backup", "operation_class": "delete_data"}},
            {"action": "respond", "content": "The deletion was approved and done."},
        ])
        res = self.cli("run", "Delete my target data", "--mode", "rootfs", "--target-root", root,
                       "--script", script, "--no-research", "--json")
        self.assertEqual(res.returncode, 3, res.stderr + res.stdout)
        data = json.loads(res.stdout)
        self.assertEqual(data["reason"], "approval_required")
        approval_id = data["approval_id"]
        self.assertTrue(approval_id)
        # Vague reply must not grant the destructive operation.
        res = self.cli("run", "--no-message", "--approve-reply", "ok whatever", "--mode", "rootfs",
                       "--target-root", root, "--script", self.write_script([
                           {"action": "respond", "content": "Not approved."}]), "--no-research", "--json")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not_granted", res.stderr.lower())
        self.assertEqual(json.loads(res.stdout)["reason"], "approval_required")
        st = json.loads(self.cli("status", "--json").stdout)
        self.assertTrue(any(a["id"] == approval_id for a in st["pending_approvals"]))
        self.assertFalse(os.path.exists("/mnt/aios-other-data"))
        # An explicit yes permits exactly this operation; the session continues.
        script2 = self.write_script([{"action": "respond", "content": "Deletion complete."}])
        res = self.cli("run", "--no-message", "--approve-reply", "yes, delete that backup",
                       "--mode", "rootfs", "--target-root", root, "--script", script2,
                       "--no-research")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("granted", res.stderr.lower())
        self.assertIn("Deletion complete.", res.stdout)
        st = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(st["pending_approvals"], [])


class WebAgentIntegrationTests(unittest.TestCase):
    """Run the real orchestrator behind the web UI with a scripted model."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MemoryStore(os.path.join(self.tmp.name, "memory.sqlite3"))
        self.addCleanup(self.store.close)
        self.sid = self.store.create_session("web-test")
        self.backend = ScriptedBackend([
            {"thought": "inspect", "tool": "inspect_system", "args": {}},
            {"thought": "answer", "action": "respond", "content": "I inspected this machine."},
        ], context_size=4096)
        cfg = AgentConfig(stream=True, enable_research=False, offer_upgrade=False,
                          install_mode="rootfs", target_root=os.path.join(self.tmp.name, "root"),
                          reserve_output=384, safety_margin=0.05, rotation_trigger=0.8,
                          max_tokens=256, retry_backoff_s=0.0, ram_mb=4096)
        inv = HardwareInventory(arch="x86_64", cpu_model="QEMU Virtual CPU", ram_mb=4096,
                                firmware="uefi", cpu_cores=2, cpu_threads=2)
        executor = CommandExecutor(self.store, session_id=self.sid,
                                   logs_dir=os.path.join(self.tmp.name, "logs"))
        self.agent = Agent(self.store, self.backend, self.sid, executor=executor, researcher=None,
                           config=cfg, inventory=inv)
        self.server = create_server(self.agent, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base = f"http://{host}:{port}"

    def tearDown(self):
        try:
            self.server.webui.close()
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass
        self.thread.join(timeout=3.0)

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _post(self, path, payload):
        req = urllib.request.Request(self.base + path, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_real_agent_turn_streams_through_web_api(self):
        status, html = (lambda r: (r.status, r.read().decode("utf-8")))(
            urllib.request.urlopen(self.base + "/", timeout=10))
        self.assertEqual(status, 200)
        self.assertIn("AI OS", html)

        status, res = self._post("/api/message", {"text": "Hello, inspect this machine."})
        self.assertEqual(status, 200, res)
        self.assertTrue(res.get("ok"))
        deadline = time.time() + 30.0
        state = None
        while time.time() < deadline:
            _, state = self._get("/api/state")
            if state.get("done"):
                break
            time.sleep(0.1)
        self.assertTrue(state and state.get("done"), state)
        users = [m["text"] for m in state["transcript"] if m["role"] == "user"]
        assistants = [m["text"] for m in state["transcript"] if m["role"] == "assistant"]
        self.assertEqual(users, ["Hello, inspect this machine."])
        self.assertIn("I inspected this machine.", assistants)
        self.assertIsNone(state.get("pending_approval"))
        # The tool result must exist in persistent memory and events.
        _, ev = self._get("/api/events?since=0&timeout=1")
        types = [e["type"] for e in ev["events"]]
        self.assertIn("assistant_message", types)
        self.assertIn("done", types)
        hw = self.store.get_fact(self.sid, "hardware")
        self.assertIsInstance(hw, dict)
        self.assertIn("arch", hw)
        reqs = self.store.list_requirements(self.sid)
        self.assertTrue(any("inspect this machine" in r["text"] for r in reqs))


if __name__ == "__main__":
    unittest.main()
