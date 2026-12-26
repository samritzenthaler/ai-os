"""Tests for the AI OS user interfaces (terminal, curses logic, local web)."""
from __future__ import annotations

import io
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace

from aios.ui import EMERGENCY_SHELL_HINT, BANNER, select_ui
from aios.ui import terminal as terminal_ui
from aios.ui import tui as tui_ui
from aios.ui.web import WebUI, create_server


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------
class MockAgent:
    """Minimal agent implementing the documented UI contract."""

    def __init__(self, runs=None, approval_results=None):
        self.runs_script = runs or []
        self.run_count = 0
        self.submitted: list[str] = []
        self.approval_calls: list[tuple[str, str]] = []
        self.approval_results = approval_results or {}
        self.calls: list[str] = []
        self.paused = False
        self.cancelled = False
        self.store = None
        self.session_id = "s_test"

    def submit_user_message(self, text):
        self.submitted.append(text)

    def run(self, on_event=None, stop_event=None):
        index = self.run_count
        self.run_count += 1
        events = self.runs_script[index] if index < len(self.runs_script) else []
        for event in events:
            if stop_event is not None and stop_event.is_set():
                break
            if on_event is not None:
                on_event(event)
            if event.get("type") == "done":
                break

    def resolve_approval(self, approval_id, text):
        self.approval_calls.append((approval_id, text))
        key = (approval_id, text.strip().lower())
        if key in self.approval_results:
            return self.approval_results[key]
        return self.approval_results.get("default", "granted")

    def pause(self):
        self.paused = True
        self.calls.append("pause")

    def resume(self):
        self.paused = False
        self.calls.append("resume")

    def cancel(self):
        self.cancelled = True
        self.calls.append("cancel")


class FakeStore:
    def __init__(self):
        self.rows = [
            {
                "id": "c_123",
                "status": "ok",
                "exit_code": 0,
                "command": "echo hello world",
                "summary": {"summary": "hello world"},
                "log_path": "/var/log/aios/c_123.log",
            }
        ]

    def list_commands(self, session_id=None, limit=100):
        return self.rows[:limit]


def _collect():
    chunks: list[str] = []
    return chunks, (lambda text="", *args, **kwargs: chunks.append(str(text)))


def _scripted_input(lines, delay_after_first=0.0):
    iterator = iter(lines)
    state = {"count": 0}

    def input_fn(prompt=""):
        if state["count"] > 0 and delay_after_first:
            time.sleep(delay_after_first)
        state["count"] += 1
        try:
            return next(iterator)
        except StopIteration:
            raise EOFError

    return input_fn


# ---------------------------------------------------------------------------
# Interface selection
# ---------------------------------------------------------------------------
class TestSelectUI(unittest.TestCase):
    def test_non_tty_is_terminal(self):
        self.assertEqual(
            select_ui(SimpleNamespace(ram_mb=16384), env={"DISPLAY": ":0"}, isatty=False),
            "terminal",
        )

    def test_no_graphics_is_tui(self):
        self.assertEqual(select_ui(SimpleNamespace(ram_mb=16384), env={}, isatty=True), "tui")

    def test_graphics_with_enough_ram_is_web(self):
        self.assertEqual(
            select_ui(SimpleNamespace(ram_mb=8192), env={"DISPLAY": ":0"}, isatty=True), "web"
        )
        self.assertEqual(
            select_ui(SimpleNamespace(ram_mb=4224), env={"WAYLAND_DISPLAY": "wayland-0"}, isatty=True),
            "web",
        )

    def test_graphics_with_low_ram_is_tui(self):
        self.assertEqual(select_ui(SimpleNamespace(ram_mb=2048), env={"DISPLAY": ":0"}, isatty=True), "tui")
        self.assertEqual(select_ui(None, env={"DISPLAY": ":0"}, isatty=True) in ("web", "tui"), True)

    def test_banner_and_hint(self):
        self.assertTrue(any("AI OS" in line for line in BANNER))
        self.assertIn("Emergency shell", EMERGENCY_SHELL_HINT)


# ---------------------------------------------------------------------------
# Plain terminal interface
# ---------------------------------------------------------------------------
class TestTerminalUI(unittest.TestCase):
    def test_once_streams_response_and_plan(self):
        plan = {
            "os_name": "AI OS Gaming",
            "base": "debian",
            "strategy": "existing_distro",
            "components": ["i3", "steam", "nvidia-driver"],
            "estimates": {"download_mb": 800, "installed_mb": 2400, "minutes_min": 8, "minutes_max": 20},
            "warnings": ["Proprietary NVIDIA driver requires approval"],
            "approvals_required": [{"kind": "proprietary_driver"}],
        }
        agent = MockAgent(runs=[[
            {"type": "status", "operation": "plan", "detail": "analysing request"},
            {"type": "assistant_delta", "text": "I will build "},
            {"type": "assistant_delta", "text": "a lightweight gaming system."},
            {"type": "assistant_message", "text": "I will build a lightweight gaming system."},
            {"type": "plan", "plan": plan},
            {"type": "done"},
        ]])
        chunks, print_fn = _collect()
        rc = terminal_ui.run_terminal(
            agent, input_fn=_scripted_input(["Build a gaming OS"]), print_fn=print_fn,
            once=True, initial_prompt="Build a gaming OS", show_banner=False,
        )
        out = "".join(chunks)
        self.assertEqual(rc, 0)
        self.assertEqual(agent.submitted, ["Build a gaming OS"])
        # streamed text appears exactly once (not duplicated by assistant_message)
        self.assertEqual(out.count("I will build a lightweight gaming system."), 1)
        self.assertIn("[status] plan: analysing request", out)
        self.assertIn("Install plan: AI OS Gaming", out)
        self.assertIn("Estimate:", out)
        self.assertIn("download ~800 MB", out)
        self.assertIn("8-20 min", out)
        self.assertIn("Warning: Proprietary NVIDIA driver requires approval", out)
        self.assertIn("Approvals required: 1", out)

    def test_assistant_message_without_streaming(self):
        agent = MockAgent(runs=[[
            {"type": "assistant_message", "text": "Plain response."},
            {"type": "done"},
        ]])
        chunks, print_fn = _collect()
        terminal_ui.run_terminal(
            agent, input_fn=_scripted_input(["hello"]), print_fn=print_fn,
            once=True, initial_prompt="hello", show_banner=False,
        )
        out = "".join(chunks)
        self.assertIn("AI OS> Plain response.", out)
        self.assertEqual(out.count("Plain response."), 1)

    def test_interactive_commands_and_eof(self):
        agent = MockAgent(runs=[[
            {"type": "assistant_delta", "text": "Working on it."},
            {"type": "assistant_message", "text": "Working on it."},
            {"type": "done"},
        ]])
        agent.store = FakeStore()
        chunks, print_fn = _collect()
        rc = terminal_ui.run_terminal(
            agent, input_fn=_scripted_input(["Build a minimal OS", "/help", "/logs", "/shell", "/pause", "/resume"]),
            print_fn=print_fn, show_banner=False,
        )
        out = "".join(chunks)
        self.assertEqual(rc, 0)
        self.assertEqual(agent.submitted, ["Build a minimal OS"])
        self.assertIn("Commands:", out)  # /help
        self.assertIn("c_123", out)  # /logs
        self.assertIn("echo hello world", out)
        self.assertIn("/var/log/aios/c_123.log", out)
        self.assertIn(EMERGENCY_SHELL_HINT, out)
        self.assertEqual(agent.calls, ["pause", "resume"])

    def test_quit_stops_loop_and_cancels_active_agent(self):
        agent = MockAgent(runs=[[{"type": "assistant_message", "text": "done"}, {"type": "done"}]])
        chunks, print_fn = _collect()
        rc = terminal_ui.run_terminal(agent, input_fn=_scripted_input(["hello", "/quit"]), print_fn=print_fn, show_banner=False)
        self.assertEqual(rc, 0)

    def test_approval_flow_grants_and_restarts_agent(self):
        agent = MockAgent(
            runs=[
                [{"type": "approval_required", "approval_id": "ap_1",
                  "question": "Format /dev/sdb1? All data on it will be erased."}],
                [{"type": "assistant_delta", "text": "Continuing after approval."},
                 {"type": "assistant_message", "text": "Continuing after approval."},
                 {"type": "done"}],
            ],
            approval_results={("ap_1", "yes"): "granted"},
        )
        chunks, print_fn = _collect()
        rc = terminal_ui.run_terminal(
            agent,
            input_fn=_scripted_input(["Build it", "yes", "/quit"], delay_after_first=0.2),
            print_fn=print_fn, show_banner=False,
        )
        out = "".join(chunks)
        self.assertEqual(rc, 0)
        self.assertIn("APPROVAL REQUIRED", out)
        self.assertIn("Format /dev/sdb1? All data on it will be erased.", out)
        self.assertEqual(agent.approval_calls, [("ap_1", "yes")])
        self.assertIn("[approval] granted.", out)
        self.assertGreaterEqual(agent.run_count, 2)
        self.assertIn("Continuing after approval.", out)

    def test_vague_approval_reply_is_not_accepted(self):
        agent = MockAgent(
            runs=[
                [{"type": "approval_required", "approval_id": "ap_1", "question": "Erase /dev/sdb?"}],
                [{"type": "assistant_message", "text": "Approved and continuing."}, {"type": "done"}],
            ],
            approval_results={("ap_1", "sure whatever"): "not_granted", ("ap_1", "yes"): "granted"},
        )
        chunks, print_fn = _collect()
        rc = terminal_ui.run_terminal(
            agent,
            input_fn=_scripted_input(["Build it", "sure whatever", "yes", "/quit"], delay_after_first=0.2),
            print_fn=print_fn, show_banner=False,
        )
        out = "".join(chunks)
        self.assertEqual(rc, 0)
        self.assertIn("Not granted", out)
        self.assertEqual(agent.approval_calls, [("ap_1", "sure whatever"), ("ap_1", "yes")])
        self.assertEqual(agent.submitted, ["Build it"])
        self.assertIn("Approved and continuing.", out)

    def test_error_event_is_reported(self):
        agent = MockAgent(runs=[[{"type": "error", "message": "model failed to load"}, {"type": "done"}]])
        chunks, print_fn = _collect()
        terminal_ui.run_terminal(agent, input_fn=_scripted_input(["hi"]), print_fn=print_fn, once=True,
                                 initial_prompt="hi", show_banner=False)
        self.assertIn("[error] model failed to load", "".join(chunks))

    def test_rotation_event_is_shown(self):
        agent = MockAgent(runs=[[{"type": "rotation", "count": 3},
                                 {"type": "assistant_message", "text": "Still going."},
                                 {"type": "done"}]])
        chunks, print_fn = _collect()
        terminal_ui.run_terminal(agent, input_fn=_scripted_input(["go"]), print_fn=print_fn, once=True,
                                 initial_prompt="go", show_banner=False)
        out = "".join(chunks)
        self.assertIn("Context rotated (count 3)", out)
        self.assertIn("Still going.", out)


# ---------------------------------------------------------------------------
# Curses state/rendering logic (pure functions)
# ---------------------------------------------------------------------------
class TestTuiLogic(unittest.TestCase):
    def test_theme_is_dark(self):
        self.assertEqual(tui_ui.THEME["background"], "black")
        self.assertIn("cyan", tui_ui.THEME.values())
        self.assertIn("/pause", tui_ui.build_help_text())
        self.assertIn("Emergency shell", tui_ui.build_help_text())

    def test_streaming_delta_then_message_not_duplicated(self):
        state = tui_ui.new_state()
        tui_ui.apply_event(state, {"type": "assistant_delta", "text": "Hello "})
        tui_ui.apply_event(state, {"type": "assistant_delta", "text": "world"})
        self.assertEqual(state["streaming"], "Hello world")
        lines = "\n".join(tui_ui.layout_lines(state, 60, 12))
        self.assertIn("Hello world", lines)
        tui_ui.apply_event(state, {"type": "assistant_message", "text": "Hello world"})
        self.assertEqual(state["streaming"], "")
        self.assertEqual(len(state["messages"]), 1)
        self.assertEqual(state["messages"][0]["text"], "Hello world")
        text = "\n".join(tui_ui.layout_lines(state, 60, 12))
        self.assertEqual(text.count("Hello world"), 1)

    def test_assistant_message_extending_stream_uses_full_text(self):
        state = tui_ui.new_state()
        tui_ui.apply_event(state, {"type": "assistant_delta", "text": "Hello"})
        tui_ui.apply_event(state, {"type": "assistant_message", "text": "Hello world"})
        self.assertEqual(len(state["messages"]), 1)
        self.assertEqual(state["messages"][0]["text"], "Hello world")

    def test_user_message_deduplicated(self):
        state = tui_ui.new_state()
        state["messages"].append({"role": "user", "text": "Build X"})
        tui_ui.apply_event(state, {"type": "user_message", "text": "Build X"})
        self.assertEqual([m for m in state["messages"] if m["role"] == "user"], [{"role": "user", "text": "Build X"}])
        tui_ui.apply_event(state, {"type": "user_message", "text": "Add Steam"})
        self.assertEqual(len([m for m in state["messages"] if m["role"] == "user"]), 2)

    def test_plan_tasks_status_and_estimates(self):
        state = tui_ui.new_state()
        plan = {
            "os_name": "TestOS",
            "base": "arch",
            "strategy": "existing_distro",
            "components": ["i3", "steam"],
            "estimates": {"download_mb": 450, "installed_mb": 1300, "minutes_min": 6, "minutes_max": 14},
            "warnings": ["Proton needs multilib"],
        }
        tui_ui.apply_event(state, {"type": "plan", "plan": plan})
        tui_ui.apply_event(state, {"type": "task_update", "task": {"id": "t1", "title": "Research", "status": "done"}})
        tui_ui.apply_event(state, {"type": "task_update", "task": {"id": "t2", "title": "Install", "status": "in_progress"}})
        tui_ui.apply_event(state, {"type": "rotation", "count": 2})
        tui_ui.apply_event(state, {"type": "status", "operation": "install", "detail": "installing packages"})

        status = tui_ui.status_line(state, width=300)
        self.assertIn("Tasks 1/2 done", status)
        self.assertIn("Context rotations: 2", status)
        self.assertIn("install", status)
        self.assertIn("Estimate:", status)
        self.assertIn("~450 MB download", status)
        self.assertIn("~6-14 min", status)

        card = "\n".join(tui_ui.plan_card_lines(state, 80))
        self.assertIn("PLAN: TestOS", card)
        self.assertIn("i3, steam", card)
        self.assertIn("Estimate:", card)
        self.assertIn("(estimate only", card)
        self.assertIn("Proton needs multilib", card)

        view = "\n".join(tui_ui.layout_lines(state, 80, 18))
        self.assertIn("PLAN: TestOS", view)

    def test_approval_pause_error_and_done_states(self):
        state = tui_ui.new_state()
        self.assertIn("Idle", tui_ui.status_line(state))
        tui_ui.apply_event(state, {"type": "approval_required", "approval_id": "ap_7", "question": "Format /dev/sdb?"})
        self.assertEqual(state["pending_approval"]["approval_id"], "ap_7")
        self.assertIn("APPROVAL NEEDED", tui_ui.status_line(state))
        view = "\n".join(tui_ui.layout_lines(state, 70, 10))
        self.assertIn("APPROVAL REQUIRED>", view)
        self.assertIn("Format /dev/sdb?", view)
        state["paused"] = True
        self.assertIn("PAUSED", tui_ui.status_line(state))
        state["pending_approval"] = None
        tui_ui.apply_event(state, {"type": "error", "message": "disk full"})
        self.assertIn("ERROR", tui_ui.status_line(state))
        self.assertIn("Error> disk full", "\n".join(tui_ui.layout_lines(state, 70, 10)))

        state2 = tui_ui.new_state()
        tui_ui.apply_event(state2, {"type": "assistant_message", "text": "All done."})
        tui_ui.apply_event(state2, {"type": "done"})
        self.assertIn("Ready", tui_ui.status_line(state2))

    def test_wrapping_scrolling_and_logs_panel(self):
        state = tui_ui.new_state()
        long_line = "word " * 60
        tui_ui.apply_event(state, {"type": "assistant_message", "text": long_line})
        for i in range(12):
            tui_ui.apply_event(state, {"type": "user_message", "text": f"message {i:02d}"})
        view = tui_ui.layout_lines(state, 32, 10)
        self.assertEqual(len(view), 10)
        for line in view:
            self.assertLessEqual(len(line), 32)
        self.assertIn("message 11", "\n".join(view))
        state["scroll"] = 3
        scrolled = tui_ui.layout_lines(state, 32, 10)
        self.assertNotEqual(view, scrolled)
        state["scroll"] = 0

        tui_ui.apply_event(state, {"type": "status", "operation": "research", "detail": "fetching docs"})
        without_logs = "\n".join(tui_ui.layout_lines(state, 80, 16, show_logs=False))
        self.assertNotIn("fetching docs", without_logs)
        with_logs = "\n".join(tui_ui.layout_lines(state, 80, 16, show_logs=True))
        self.assertEqual(len(tui_ui.layout_lines(state, 80, 16, show_logs=True)), 16)
        self.assertIn("fetching docs", with_logs)
        self.assertIn("─" * 20, with_logs)

    def test_tui_app_state_helpers(self):
        state = tui_ui.new_state(welcome=True)
        self.assertEqual(len(state["messages"]), 1)
        self.assertIn("What operating system", state["messages"][0]["text"])
        self.assertEqual(tui_ui.layout_lines(tui_ui.new_state(), 80, 5)[-1], "")


# ---------------------------------------------------------------------------
# Local web interface
# ---------------------------------------------------------------------------
def _http_get(url, timeout=5.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), dict(exc.headers)


def _http_post(url, payload, timeout=5.0):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"raw": body}


class TestWebUI(unittest.TestCase):
    def setUp(self):
        self._servers = []

    def tearDown(self):
        for server, thread in self._servers:
            try:
                server.webui.close()
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            thread.join(timeout=3.0)

    def _start(self, agent):
        server = create_server(agent, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self._servers.append((server, thread))
        host, port = server.server_address[:2]
        return server, f"http://{host}:{port}"

    def _state(self, base):
        status, body, _ = _http_get(base + "/api/state")
        self.assertEqual(status, 200)
        return json.loads(body)

    def _wait(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.03)
        return predicate()

    def test_index_page_is_self_contained_dark_ui(self):
        agent = MockAgent()
        _, base = self._start(agent)
        status, html, headers = _http_get(base + "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        for needle in ["AI OS", "Autonomous OS Constructor", "Technical logs", "Estimate",
                       "Emergency shell", "/api/events", "/api/approve", "--bg: #0a0c0f"]:
            self.assertIn(needle, html)
        # no external assets or remote calls
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("cdn.", html)
        # no fabricated percentage progress
        self.assertNotIn("progress =", html)
        self.assertNotIn("width: 0", html)

    def test_message_streaming_plan_and_events(self):
        plan = {
            "os_name": "WebTest OS",
            "base": "debian",
            "strategy": "existing_distro",
            "components": ["i3", "steam"],
            "target_device": "/dev/sdb",
            "estimates": {"download_mb": 300, "installed_mb": 1100, "minutes_min": 5, "minutes_max": 12},
        }
        agent = MockAgent(runs=[[
            {"type": "status", "operation": "plan", "detail": "analysing request"},
            {"type": "assistant_delta", "text": "Hello "},
            {"type": "assistant_delta", "text": "world"},
            {"type": "assistant_message", "text": "Hello world"},
            {"type": "plan", "plan": plan},
            {"type": "task_update", "task": {"id": "t1", "title": "Plan", "status": "done"}},
            {"type": "rotation", "count": 1},
            {"type": "done"},
        ]])
        _, base = self._start(agent)
        status, result = _http_post(base + "/api/message", {"text": "Build WebTest OS"})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertTrue(self._wait(lambda: self._state(base)["done"]))

        state = self._state(base)
        self.assertEqual(agent.submitted, ["Build WebTest OS"])
        user_msgs = [m for m in state["transcript"] if m["role"] == "user"]
        self.assertEqual(user_msgs, [{"role": "user", "text": "Build WebTest OS"}])
        assistant_msgs = [m for m in state["transcript"] if m["role"] == "assistant"]
        self.assertEqual([m["text"] for m in assistant_msgs], ["Hello world"])
        self.assertEqual(state["streaming"], "")
        self.assertEqual(state["status"]["operation"], "plan")
        self.assertEqual(state["status"]["detail"], "analysing request")
        self.assertEqual(state["plan"]["os_name"], "WebTest OS")
        self.assertEqual(state["plan"]["estimates"]["download_mb"], 300)
        self.assertEqual(state["tasks"], {"t1": "done"})
        self.assertEqual(state["rotations"], 1)
        self.assertIsNone(state["pending_approval"])
        self.assertNotIn("progress", state)
        self.assertTrue(any("[plan]" in line for line in state["logs"]))

        status, body, _ = _http_get(base + "/api/events?since=0&timeout=1")
        self.assertEqual(status, 200)
        data = json.loads(body)
        types = [ev["type"] for ev in data["events"]]
        for expected in ["user_message", "status", "assistant_delta", "assistant_message", "plan", "task_update", "rotation", "done"]:
            self.assertIn(expected, types)
        seqs = [ev["seq"] for ev in data["events"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(data["last"], seqs[-1])
        deltas = [ev["text"] for ev in data["events"] if ev["type"] == "assistant_delta"]
        self.assertEqual(deltas, ["Hello ", "world"])

        # incremental events after a later cursor
        status, body, _ = _http_get(base + f"/api/events?since={seqs[-1]}&timeout=0.1")
        self.assertEqual(json.loads(body)["events"], [])

    def test_approval_flow_and_vague_rejection(self):
        agent = MockAgent(
            runs=[
                [{"type": "approval_required", "approval_id": "ap_9",
                  "question": "Format /dev/sdb1? This erases all data on that partition."}],
                [{"type": "assistant_delta", "text": "Continuing"},
                 {"type": "assistant_message", "text": "Continuing after approval."},
                 {"type": "done"}],
            ],
            approval_results={
                ("ap_9", "ok whatever"): "not_granted",
                ("ap_9", "yes"): "granted",
                ("ap_9", "no"): "denied",
            },
        )
        _, base = self._start(agent)
        _http_post(base + "/api/message", {"text": "Build it"})
        self.assertTrue(self._wait(lambda: self._state(base)["pending_approval"] is not None))
        state = self._state(base)
        self.assertEqual(state["pending_approval"]["approval_id"], "ap_9")
        self.assertIn("Format /dev/sdb1?", state["pending_approval"]["question"])

        events = json.loads(_http_get(base + "/api/events?since=0&timeout=1")[1])["events"]
        approval_events = [ev for ev in events if ev["type"] == "approval_required"]
        self.assertEqual(len(approval_events), 1)
        self.assertEqual(approval_events[0]["question"], state["pending_approval"]["question"])

        status, result = _http_post(base + "/api/approve", {"approval_id": "ap_9", "text": "ok whatever"})
        self.assertEqual(status, 409)
        self.assertFalse(result["ok"])
        self.assertEqual(agent.approval_calls, [("ap_9", "ok whatever")])
        self.assertIsNotNone(self._state(base)["pending_approval"])
        self.assertEqual(agent.run_count, 1)

        status, result = _http_post(base + "/api/approve", {"approval_id": "ap_9", "text": "yes"})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outcome"], "granted")
        self.assertTrue(self._wait(lambda: self._state(base)["done"]))
        self.assertTrue(self._wait(lambda: self._state(base)["pending_approval"] is None))
        state = self._state(base)
        self.assertIsNone(state["pending_approval"])
        self.assertEqual(agent.run_count, 2)
        self.assertIn({"role": "assistant", "text": "Continuing after approval."}, state["transcript"])

        status, result = _http_post(base + "/api/approve", {"approval_id": "ap_9", "text": "yes"})
        self.assertEqual(status, 409)
        self.assertFalse(result["ok"])

    def test_mismatched_approval_id_is_rejected(self):
        agent = MockAgent(runs=[[{"type": "approval_required", "approval_id": "ap_1", "question": "Erase?"}]],
                          approval_results={"default": "granted"})
        _, base = self._start(agent)
        _http_post(base + "/api/message", {"text": "go"})
        self.assertTrue(self._wait(lambda: self._state(base)["pending_approval"] is not None))
        status, result = _http_post(base + "/api/approve", {"approval_id": "ap_OTHER", "text": "yes"})
        self.assertEqual(status, 409)
        self.assertIn("does not match", result["error"])
        self.assertEqual(agent.approval_calls, [])
        self.assertIsNotNone(self._state(base)["pending_approval"])

    def test_pause_resume_cancel_endpoints(self):
        agent = MockAgent()
        _, base = self._start(agent)
        status, result = _http_post(base + "/api/pause", {})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertTrue(agent.paused)
        self.assertTrue(self._state(base)["paused"])

        status, result = _http_post(base + "/api/resume", {})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertFalse(agent.paused)
        self.assertFalse(self._state(base)["paused"])

        status, result = _http_post(base + "/api/cancel", {})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertTrue(agent.cancelled)
        self.assertEqual(agent.calls, ["pause", "resume", "cancel"])

    def test_bad_requests_and_not_found(self):
        agent = MockAgent()
        _, base = self._start(agent)
        status, _, _ = _http_get(base + "/does-not-exist")
        self.assertEqual(status, 404)
        status, body = _http_post(base + "/api/message", {"text": "   "})
        self.assertEqual(status, 400)
        self.assertIn("text is required", body["error"])

        # Malformed JSON body
        req = urllib.request.Request(base + "/api/message", data=b"{not json",
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("expected HTTP 400")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            self.assertFalse(json.loads(exc.read().decode("utf-8"))["ok"])

        status, body = _http_post(base + "/api/unknown", {})
        self.assertEqual(status, 404)
        self.assertEqual(agent.submitted, [])

    def test_long_poll_returns_on_timeout(self):
        agent = MockAgent()
        _, base = self._start(agent)
        started = time.time()
        status, body, _ = _http_get(base + "/api/events?since=0&timeout=0.2")
        elapsed = time.time() - started
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["events"], [])
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertLess(elapsed, 3.0)

    def test_error_event_is_shown_in_state(self):
        agent = MockAgent(runs=[[{"type": "error", "message": "disk on fire"}, {"type": "done"}]])
        _, base = self._start(agent)
        _http_post(base + "/api/message", {"text": "go"})
        self.assertTrue(self._wait(lambda: self._state(base)["error"] == "disk on fire"))
        state = self._state(base)
        self.assertIn({"role": "error", "text": "disk on fire"}, state["transcript"])

    def test_webui_direct_api(self):
        agent = MockAgent(runs=[[{"type": "assistant_message", "text": "Direct."}, {"type": "done"}]])
        ui = WebUI(agent)
        self.assertEqual(ui.resolve_approval("ap_x", "yes")["ok"], False)
        ui.submit_message("  ")
        self.assertEqual(agent.submitted, [])
        ui.submit_message("hello")
        self.assertTrue(self._wait(lambda: ui.state_snapshot()["done"]))
        snap = ui.state_snapshot()
        self.assertEqual(snap["transcript"][-1], {"role": "assistant", "text": "Direct."})
        ui.close()
        self.assertEqual(ui.wait_events(0, timeout=0.1)["events"][0]["type"], "user_message")


if __name__ == "__main__":
    unittest.main(verbosity=2)
