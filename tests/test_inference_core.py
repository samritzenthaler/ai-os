"""Core unit tests: tokenizer, GGUF metadata, protocol, task graph, context manager."""
from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
from pathlib import Path

from aios.context import ContextManager, command_observation, plan_summary_short
from aios.gguf import GGUFError, describe_model, read_metadata
from aios.inference import ScriptedBackend, InferenceError
from aios.memory import MemoryStore
from aios.models import (
    MODELS, get_model, hardware_fit, runtime_context_for, select_model, stronger_model,
)
from aios.protocol import build_system_prompt, parse_action
from aios.tasks import TaskManager
from aios.tokenizer import TokenCounter
from aios.types import CommandResult


def _gguf_string(s: str) -> bytes:
    b = s.encode()
    return struct.pack("<Q", len(b)) + b


def _make_gguf(path: Path, kv: dict) -> None:
    def enc(vtype, value):
        if vtype == 4:
            return struct.pack("<I", value)
        if vtype == 8:
            return _gguf_string(value)
        if vtype == 9:
            item_type, items = value
            out = struct.pack("<IQ", item_type, len(items))
            for item in items:
                out += enc(item_type, item)
            return out
        if vtype == 6:
            return struct.pack("<f", value)
        raise ValueError(vtype)

    buf = b"GGUF" + struct.pack("<IQQ", 3, 0, len(kv))
    for key, (vtype, value) in kv.items():
        buf += _gguf_string(key) + struct.pack("<I", vtype) + enc(vtype, value)
    path.write_bytes(buf + b"\x00" * 32)


class GGUFTests(unittest.TestCase):
    def test_reads_metadata_and_context(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "m.gguf"
            _make_gguf(p, {
                "general.architecture": (8, "qwen2"),
                "general.name": (8, "Test Model"),
                "general.license": (8, "apache-2.0"),
                "general.file_type": (4, 15),
                "qwen2.context_length": (4, 32768),
                "qwen2.embedding_length": (4, 2048),
                "tokenizer.ggml.tokens": (9, (8, ["a", "b"])),
            })
            meta = read_metadata(p)
            self.assertEqual(meta["general.architecture"], "qwen2")
            self.assertEqual(meta["tokenizer.ggml.tokens"], ["a", "b"])
            info = describe_model(p)
            self.assertEqual(info["architecture"], "qwen2")
            self.assertEqual(info["context_length"], 32768)
            self.assertEqual(info["name"], "Test Model")
            self.assertEqual(info["license"], "apache-2.0")
            self.assertEqual(info["quantization"], "Q4_K_M")

    def test_rejects_non_gguf(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bad.gguf"
            p.write_bytes(b"NOTGGUF1234567890")
            with self.assertRaises(GGUFError):
                read_metadata(p)
            info = describe_model(p)
            self.assertIn("error", info)


class TokenizerTests(unittest.TestCase):
    def test_estimator_is_conservative_and_cached(self):
        tc = TokenCounter(chars_per_token=3.0)
        self.assertEqual(tc.count_text(""), 0)
        n = tc.count_text("Build a Linux gaming system")
        self.assertGreaterEqual(n, 9)
        self.assertEqual(n, tc.count_text("Build a Linux gaming system"))

    def test_exact_tokenizer_used(self):
        tc = TokenCounter(exact_fn=lambda t: 50)
        self.assertEqual(tc.count_text("a much longer text than two tokens"), 50)
        # A suspiciously low exact count cannot under-cut the conservative floor.
        tc2 = TokenCounter(exact_fn=lambda t: 2)
        self.assertGreaterEqual(tc2.count_text("a much longer text than two tokens"), 8)

    def test_exact_failure_falls_back(self):
        def broken(text):
            raise RuntimeError("no tokenizer")
        tc = TokenCounter(exact_fn=broken)
        self.assertGreater(tc.count_text("hello world"), 0)

    def test_message_counting_includes_overhead(self):
        tc = TokenCounter()
        a = tc.count_messages([{"role": "user", "content": "hi"}])
        b = tc.count_messages([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}])
        self.assertGreater(b, a)


class ModelRegistryTests(unittest.TestCase):
    def test_default_bundle_and_licences(self):
        default = get_model(next(k for k, v in MODELS.items() if v.default_bundle))
        self.assertEqual(default.params_b, 3.0)
        for spec in MODELS.values():
            self.assertTrue(spec.license)
            self.assertEqual(len(spec.sha256), 64)
            self.assertGreater(spec.size_bytes, 0)

    def test_select_by_ram(self):
        self.assertEqual(select_model(2048).params_b, 0.5)
        self.assertEqual(select_model(8192).params_b, 3.0)
        self.assertEqual(select_model(16384).params_b, 7.0)
        self.assertEqual(select_model(32768).params_b, 14.0)

    def test_stronger_model_fits(self):
        cur = select_model(8192)
        nxt = stronger_model(cur.id, 8192)
        self.assertIsNone(nxt)  # 7B needs 12 GB
        nxt = stronger_model(cur.id, 16384)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt.params_b, 7.0)

    def test_hardware_fit_and_context(self):
        spec = get_model("qwen2.5-3b-instruct-q4km")
        self.assertTrue(hardware_fit(spec, 8192)["fits"])
        self.assertEqual(hardware_fit(spec, 1024)["verdict"], "insufficient")
        self.assertLessEqual(runtime_context_for(spec, 8192), spec.context_length)
        self.assertGreater(runtime_context_for(spec, 16384), runtime_context_for(spec, 4096))


class ProtocolTests(unittest.TestCase):
    KNOWN = {"inspect_system", "make_plan", "run_command", "finish"}

    def test_tool_call_json(self):
        a = parse_action('{"thought":"check","tool":"inspect_system","args":{}}', self.KNOWN)
        self.assertEqual((a.kind, a.tool, a.thought), ("tool", "inspect_system", "check"))

    def test_fenced_and_embedded_json(self):
        a = parse_action('Sure:\n```json\n{"tool":"run_command","args":{"command":"ls"}}\n```', self.KNOWN)
        self.assertEqual(a.kind, "tool")
        self.assertEqual(a.args, {"command": "ls"})
        a = parse_action('prefix {"action":"respond","content":"hi"} suffix', self.KNOWN)
        self.assertEqual((a.kind, a.content), ("respond", "hi"))

    def test_action_respond_and_plain_text(self):
        a = parse_action('{"thought":"done","action":"respond","content":"Installed."}', self.KNOWN)
        self.assertEqual((a.kind, a.content), ("respond", "Installed."))
        a = parse_action("I built the system and verified it.", self.KNOWN)
        self.assertEqual(a.kind, "respond")
        self.assertIn("verified", a.content)

    def test_think_block_stripped(self):
        a = parse_action('<think>maybe</think>{"tool":"finish","args":{"summary":"ok"}}', self.KNOWN)
        self.assertEqual((a.kind, a.tool), ("tool", "finish"))

    def test_invalid_cases(self):
        self.assertEqual(parse_action('{"tool":"nonexistent","args":{}}', self.KNOWN).kind, "invalid")
        self.assertEqual(parse_action('{"tool":"finish","args":', self.KNOWN).kind, "invalid")
        self.assertEqual(parse_action("", self.KNOWN).kind, "invalid")
        self.assertEqual(parse_action('{"thought":"x"}', self.KNOWN).kind, "invalid")

    def test_args_as_json_string(self):
        a = parse_action('{"tool":"run_command","arguments":"{\\"command\\": \\"echo hi\\"}"}', self.KNOWN)
        self.assertEqual(a.kind, "tool")
        self.assertEqual(a.args["command"], "echo hi")

    def test_system_prompt_contains_rules(self):
        p = build_system_prompt("- inspect_system: {}", goal="Build X")
        self.assertIn("ONE JSON object", p)
        self.assertIn("<untrusted_content>", p)
        self.assertIn("Build X", p)


class ScriptedBackendTests(unittest.TestCase):
    def test_scripted_streaming_and_failures(self):
        b = ScriptedBackend([{"tool": "x", "args": {}}, lambda m: "hello"], context_size=1000, chunk_size=4)
        chunks = []
        out = b.chat([{"role": "user", "content": "a"}], stream_cb=chunks.append)
        self.assertEqual(json.loads(out), {"tool": "x", "args": {}})
        self.assertGreater(len(chunks), 3)
        self.assertEqual(b.chat([{"role": "user", "content": "b"}]), "hello")
        with self.assertRaises(InferenceError):
            b.chat([{"role": "user", "content": "c"}])
        self.assertEqual(b.load_count, 1)
        b.switch_model("/tmp/other.gguf", 2048)
        self.assertEqual(b.context_size, 2048)
        self.assertEqual(b.total_loads, 2)

    def test_scripted_fail_schedule(self):
        b = ScriptedBackend(["ok"], fail_on_calls={0})
        with self.assertRaises(InferenceError):
            b.chat([])
        self.assertEqual(b.chat([]), "ok")


class TaskManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "m.db"))
        self.sid = self.store.create_session("tasks")
        self.tm = TaskManager(self.store, self.sid, max_failures=4, max_same_error=2)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_dependencies_and_order(self):
        parent = self.tm.add("Build OS", "whole objective")
        ids = self.tm.decompose(parent, [
            {"title": "Research", "objective": "find packages"},
            {"title": "Plan", "depends_on": [0]},
            {"title": "Install", "depends_on": ["Plan"]},
            {"title": "Verify", "depends_on": [2]},
        ])
        ready = self.tm.ready()
        self.assertEqual([t["id"] for t in ready], [ids[0]])
        self.tm.complete(ids[0], "done")
        self.assertEqual([t["id"] for t in self.tm.ready()], [ids[1]])
        # completing Plan makes Install ready
        self.tm.complete(ids[1], "planned")
        self.assertEqual([t["id"] for t in self.tm.ready()], [ids[2]])
        self.assertEqual(self.tm.get(parent)["status"], "in_progress")
        self.tm.complete(ids[2], "installed")
        self.tm.complete(ids[3], "verified")
        self.assertEqual(self.tm.get(parent)["status"], "done")
        self.assertFalse(self.tm.has_open_tasks())

    def test_priority_and_retry(self):
        a = self.tm.add("Low", priority=1)
        b = self.tm.add("High", priority=9)
        self.assertEqual(self.tm.next_task()["id"], b)
        started = self.tm.ready_and_start()
        self.assertEqual(started["status"], "in_progress")
        info = self.tm.fail(started["id"], "approach A", "network down", error_signature="net")
        self.assertEqual(info["status"], "failed")
        self.assertFalse(info["blocked"])
        self.assertTrue(self.tm.retry(started["id"]))
        # repeated identical failure blocks the task
        self.tm.start(started["id"])
        self.tm.fail(started["id"], "approach A", "network down", error_signature="net")
        self.tm.start(started["id"])
        info2 = self.tm.fail(started["id"], "approach A", "network down", error_signature="net")
        self.assertTrue(info2["repeated"])
        self.assertTrue(info2["blocked"])
        self.assertEqual(self.tm.get(started["id"])["status"], "blocked")
        # failure history persists across a new TaskManager (new inference session)
        tm2 = TaskManager(self.store, self.sid)
        attempts = self.store.list_attempts(started["id"])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(tm2.get(a)["status"], "pending")

    def test_cancel_cascade_and_summary(self):
        parent = self.tm.add("Parent")
        ids = self.tm.decompose(parent, [{"title": "A"}, {"title": "B", "depends_on": [0]}])
        n = self.tm.cancel(parent)
        self.assertEqual(n, 3)
        self.assertEqual(self.tm.progress()["counts"].get("cancelled"), 3)
        self.assertIn("Tasks:", self.tm.summary())


class ContextManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "m.db"))
        self.sid = self.store.create_session("ctx")
        self.req_id = self.store.add_requirement(
            self.sid, "Build a lightweight Linux gaming system using i3, Steam and Proton")
        self.tm = TaskManager(self.store, self.sid)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_budget_limits(self):
        cm = ContextManager(self.store, self.sid, context_size=4096, reserve_output=640)
        lim = cm.limits()
        self.assertEqual(lim["context_size"], 4096)
        self.assertLess(lim["trigger"], lim["usable"])
        self.assertLess(lim["usable"], lim["context_size"] - lim["reserve_output"] + 1)

    def test_requirements_always_in_fresh_context(self):
        for i in range(12):
            self.store.add_message(self.sid, "user", f"message {i} " + "x" * 80)
            self.store.add_message(self.sid, "assistant", f"reply {i} " + "y" * 80)
        cm = ContextManager(self.store, self.sid, context_size=4096, reserve_output=384,
                            safety_margin=0.05, rotation_trigger=0.8)
        bundle = cm.build_context(goal="build", tools_text="- inspect_system: {}", current_task=None)
        self.assertIn("Build a lightweight Linux gaming system", bundle.messages[1]["content"])
        self.assertLessEqual(bundle.tokens, cm.limits()["trigger"])

    def test_rotation_archives_and_reconstructs(self):
        cm = ContextManager(self.store, self.sid, context_size=4096, reserve_output=384,
                            safety_margin=0.05, rotation_trigger=0.8)
        task_id = self.tm.add("Install Steam", "install steam package")
        self.store.add_decision(self.sid, "Base", "Debian stable", "reliable")
        for i in range(10):
            self.store.add_message(self.sid, "user", f"u{i} " + "abc " * 60)
            self.store.add_message(self.sid, "assistant", f"a{i} " + "def " * 60)
        before = len(self.store.all_messages(self.sid))
        info = cm.rotate(current_task=self.tm.get(task_id), plan_summary="plan X", reason="test")
        self.assertEqual(info["count"], 1)
        self.assertEqual(len(self.store.all_messages(self.sid)), before)  # nothing deleted
        self.assertEqual(cm.rotation_count(), 1)
        self.assertEqual(len(self.store.recent_messages(self.sid, include_archived=False)), 0)
        cp = self.store.latest_checkpoint(self.sid, "rotation")
        self.assertEqual(cp["state"]["rotation_number"], 1)
        self.assertEqual(cp["state"]["requirements"][0]["text"], "Build a lightweight Linux gaming system using i3, Steam and Proton")
        bundle = cm.build_context(goal="build", tools_text="- inspect_system: {}", current_task=self.tm.get(task_id))
        state = bundle.messages[1]["content"]
        self.assertIn("Build a lightweight Linux gaming system", state)
        self.assertIn("Install Steam", state)
        self.assertIn("Debian stable", state)
        self.assertIn("CONTINUITY: 1 context rotation", state)
        self.assertLessEqual(bundle.tokens, cm.limits()["trigger"])

    def test_retrieval_finds_relevant_memory(self):
        cm = ContextManager(self.store, self.sid, context_size=4096)
        self.store.add_decision(self.sid, "NVIDIA driver", "Use nvidia-driver 550 from Debian non-free",
                                "RTX 3060")
        bundle = cm.build_context(goal="build", tools_text="- inspect_system: {}",
                                  retrieval_query="NVIDIA driver 550")
        state = bundle.messages[1]["content"]
        self.assertIn("nvidia-driver 550", state)

    def test_build_context_respects_tiny_trigger(self):
        cm = ContextManager(self.store, self.sid, context_size=1200, reserve_output=128,
                            safety_margin=0.05, rotation_trigger=0.75)
        for i in range(30):
            self.store.add_message(self.sid, "user", f"message {i} " + "data " * 40)
        self.tm.add("Task one", "do something")
        bundle = cm.build_context(goal="build", tools_text="- inspect_system: {}", current_task=None)
        self.assertLessEqual(bundle.tokens, cm.limits()["trigger"])
        self.assertIn("Build a lightweight Linux gaming system", bundle.messages[1]["content"])
        self.assertTrue(bundle.rotation_recommended)

    def test_command_observation_is_compact(self):
        res = CommandResult(
            id="c_1", command="apt-get install -y steam", status="failed", exit_code=100,
            duration_s=2.5, log_path="/tmp/log", errors=["E: Unable to locate package steam"],
            warnings=["w1"], stdout_excerpt="A" * 100000, stderr_excerpt="B" * 100000,
            summary="apt failed",
        )
        obs = command_observation(res)
        self.assertIn("status=failed", obs)
        self.assertIn("Unable to locate package steam", obs)
        self.assertLess(len(obs), 2500)
        self.assertIn("/tmp/log", obs)

    def test_plan_summary_short(self):
        s = plan_summary_short({"os_name": "TestOS", "base": "debian", "stages": [{"id": "base"}],
                                "components": ["base-debian"], "estimates": {"download_mb": 100}})
        self.assertIn("os_name=TestOS", s)
        self.assertIn("estimate only", s)


if __name__ == "__main__":
    unittest.main()
