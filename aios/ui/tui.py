"""Full-screen terminal chat interface (curses).

The rendering logic is split into pure functions (``new_state``,
``apply_event``, ``render_transcript``, ``layout_lines``, ``status_line``) so it
can be tested without a terminal.  ``TuiApp`` is the thin curses shell around
them.  When curses or a TTY is unavailable, control falls back to
:func:`aios.ui.terminal.run_terminal`.
"""
from __future__ import annotations

import queue
import sys
import textwrap
import threading
from typing import Any, Callable

from . import BANNER, EMERGENCY_SHELL_HINT

# Dark, minimalist palette.  Names are mapped to curses colour pairs in TuiApp.
THEME = {
    "background": "black",
    "foreground": "white",
    "accent": "cyan",
    "user": "green",
    "assistant": "white",
    "system": "blue",
    "approval": "yellow",
    "error": "red",
    "muted": "blue",
}

_ROLE_PREFIX = {
    "user": "You> ",
    "assistant": "AI OS> ",
    "approval": "APPROVAL REQUIRED> ",
    "system": "System> ",
    "error": "Error> ",
}


def new_state(welcome: bool = False) -> dict:
    """Create a fresh UI state record."""
    state: dict[str, Any] = {
        "messages": [],
        "streaming": "",
        "operation": "",
        "status_detail": "",
        "tasks": {},
        "rotations": 0,
        "paused": False,
        "plan": None,
        "pending_approval": None,
        "logs": [],
        "done": False,
        "running": False,
        "error": "",
        "scroll": 0,
        "show_logs": False,
    }
    if welcome:
        state["messages"].append({
            "role": "assistant",
            "text": "AI OS — Autonomous OS Constructor\nWhat operating system do you want to build?",
        })
    return state


def _append_log(state: dict, line: str) -> None:
    logs = state.setdefault("logs", [])
    logs.append(line)
    if len(logs) > 500:
        del logs[:-500]


def _flush_streaming(state: dict) -> None:
    stream = state.get("streaming") or ""
    if stream:
        state["messages"].append({"role": "assistant", "text": stream})
    state["streaming"] = ""


def apply_event(state: dict, event: dict) -> dict:
    """Apply one agent event to the UI state (mutates and returns ``state``)."""
    event = event or {}
    kind = event.get("type", "")
    if kind == "assistant_delta":
        state["streaming"] = (state.get("streaming") or "") + str(event.get("text", ""))
    elif kind == "assistant_message":
        text = str(event.get("text", ""))
        stream = state.get("streaming") or ""
        if stream:
            if text and text.startswith(stream) and text != stream:
                state["messages"].append({"role": "assistant", "text": text})
            else:
                state["messages"].append({"role": "assistant", "text": stream})
                if text and text != stream and not stream.startswith(text):
                    state["messages"].append({"role": "assistant", "text": text})
            state["streaming"] = ""
        elif text:
            state["messages"].append({"role": "assistant", "text": text})
    elif kind == "user_message":
        text = str(event.get("text", ""))
        msgs = state["messages"]
        if not (msgs and msgs[-1].get("role") == "user" and msgs[-1].get("text") == text):
            _flush_streaming(state)
            msgs.append({"role": "user", "text": text})
    elif kind == "status":
        operation = str(event.get("operation", "") or "")
        detail = str(event.get("detail", "") or "")
        if operation:
            state["operation"] = operation
        state["status_detail"] = detail
        if operation:
            state["running"] = True
        line = f"[status] {operation}: {detail}" if operation and detail else f"[status] {operation or detail}"
        _append_log(state, line)
    elif kind == "plan":
        plan = event.get("plan") or {}
        state["plan"] = plan
        _append_log(state, f"[plan] {plan.get('os_name', 'Install plan')} "
                           f"({plan.get('base', '?')}, {plan.get('strategy', '?')})")
    elif kind == "task_update":
        task = event.get("task") or {}
        tid = task.get("id")
        if tid:
            state["tasks"][str(tid)] = task.get("status", "unknown")
        _append_log(state, f"[task] {task.get('title', tid or '?')}: {task.get('status', '?')}")
        state["running"] = True
    elif kind == "rotation":
        try:
            count = int(event.get("count", state.get("rotations", 0) + 1))
        except (TypeError, ValueError):
            count = state.get("rotations", 0) + 1
        state["rotations"] = max(state.get("rotations", 0), count)
        _append_log(state, f"[context] rotated (count {state['rotations']})")
    elif kind == "approval_required":
        pending = {
            "approval_id": str(event.get("approval_id", "") or ""),
            "question": str(event.get("question", "") or "Approval required."),
        }
        state["pending_approval"] = pending
        _flush_streaming(state)
        state["messages"].append({"role": "approval", "text": pending["question"]})
        _append_log(state, f"[approval] required id={pending['approval_id']}")
    elif kind == "paused":
        state["paused"] = True
    elif kind == "resumed":
        state["paused"] = False
    elif kind == "done":
        _flush_streaming(state)
        state["done"] = True
        state["running"] = False
        _append_log(state, "[done] turn complete")
    elif kind == "error":
        _flush_streaming(state)
        message = str(event.get("message", "") or "Unknown error")
        state["error"] = message
        state["messages"].append({"role": "error", "text": message})
        state["running"] = False
        _append_log(state, f"[error] {message}")
    elif kind:
        _append_log(state, f"[{kind}] {event}")
    return state


def render_transcript(state: dict, width: int = 80) -> list[str]:
    """Render all transcript lines (unwrapped height), styled only by text."""
    width = max(20, int(width))
    lines: list[str] = []
    for msg in state.get("messages", []):
        role = msg.get("role", "assistant")
        prefix = _ROLE_PREFIX.get(role, "AI OS> ")
        text = str(msg.get("text", ""))
        wrapped = _wrap_block(prefix, text, width)
        lines.extend(wrapped)
        lines.append("")
    streaming = state.get("streaming") or ""
    if streaming:
        lines.extend(_wrap_block(_ROLE_PREFIX["assistant"], streaming, width))
        lines.append("")
    if not lines:
        lines.append("")
    return lines


def _wrap_block(prefix: str, text: str, width: int) -> list[str]:
    out: list[str] = []
    first = True
    paragraphs = text.split("\n")
    for paragraph in paragraphs:
        initial = prefix if first else " " * len(prefix)
        subsequent = " " * len(prefix)
        if paragraph == "":
            out.append("")
        else:
            out.extend(
                textwrap.wrap(
                    paragraph,
                    width=max(10, width),
                    initial_indent=initial,
                    subsequent_indent=subsequent,
                    break_long_words=True,
                    break_on_hyphens=False,
                    replace_whitespace=False,
                    drop_whitespace=True,
                ) or [""]
            )
        first = False
    return out or [prefix.rstrip()]


def estimate_line(plan: dict | None) -> str:
    """Human estimate text from a plan.  Always labelled as an estimate."""
    if not plan:
        return ""
    est = plan.get("estimates") or {}
    parts: list[str] = []
    if est.get("download_mb") is not None:
        parts.append(f"~{est['download_mb']} MB download")
    if est.get("installed_mb") is not None:
        parts.append(f"~{est['installed_mb']} MB installed")
    if est.get("minutes_min") is not None and est.get("minutes_max") is not None:
        parts.append(f"~{est['minutes_min']}-{est['minutes_max']} min")
    if not parts:
        return ""
    return "Estimate: " + ", ".join(parts)


def plan_card_lines(state: dict, width: int = 80) -> list[str]:
    """Short plan summary lines, or [] when no plan is known yet."""
    plan = state.get("plan")
    if not plan:
        return []
    lines = [f"PLAN: {plan.get('os_name', 'AI OS System')}  [{plan.get('base', '?')} / {plan.get('strategy', '?')}]"]
    comps = plan.get("components") or []
    if comps:
        lines.append("Components: " + ", ".join(str(c) for c in comps))
    if plan.get("target_device"):
        lines.append(f"Target: {plan['target_device']} -> {plan.get('target_root', '')}")
    est = estimate_line(plan)
    if est:
        lines.append(est + " (estimate only; actual values update from execution)")
    for warning in (plan.get("warnings") or [])[:3]:
        lines.append(f"Warning: {warning}")
    for compromise in (plan.get("compromises") or [])[:3]:
        lines.append(f"Compromise: {compromise}")
    approvals = plan.get("approvals_required") or []
    if approvals:
        lines.append(f"Approvals required: {len(approvals)}")
    return lines


def status_line(state: dict, width: int = 100) -> str:
    """Single-line status bar text derived from real event state."""
    parts: list[str] = []
    if state.get("pending_approval"):
        parts.append("APPROVAL NEEDED")
    if state.get("error"):
        parts.append("ERROR")
    elif state.get("paused"):
        parts.append("PAUSED")
    elif state.get("done") and not state.get("streaming"):
        parts.append("Ready")
    elif state.get("running") or state.get("streaming"):
        parts.append("Working")
    else:
        parts.append("Idle")
    if state.get("operation"):
        parts.append(state["operation"])
    tasks = state.get("tasks") or {}
    if tasks:
        done = sum(1 for v in tasks.values() if v == "done")
        parts.append(f"Tasks {done}/{len(tasks)} done")
    if state.get("rotations"):
        parts.append(f"Context rotations: {state['rotations']}")
    est = estimate_line(state.get("plan"))
    if est:
        parts.append(est)
    line = " | ".join(parts)
    if width > 0 and len(line) > width:
        line = line[: max(0, width - 1)] + "…"
    return line


def layout_lines(state: dict, width: int, height: int, show_logs: bool | None = None) -> list[str]:
    """Visible transcript (and optional logs) lines for a given viewport."""
    width = max(20, int(width))
    height = max(1, int(height))
    logs_visible = state.get("show_logs", False) if show_logs is None else show_logs
    transcript = render_transcript(state, width)
    card = plan_card_lines(state, width)
    if card:
        card_wrapped: list[str] = []
        for line in card:
            card_wrapped.extend(textwrap.wrap(line, width=width) or [""])
        transcript = transcript + [""] + card_wrapped

    if logs_visible and height >= 6:
        top_height = max(1, int(height * 0.55))
        log_height = max(1, height - top_height - 1)
        log_lines: list[str] = []
        for entry in (state.get("logs") or [])[-200:]:
            log_lines.extend(textwrap.wrap(entry, width=width) or [""])
        log_lines = log_lines[-log_height:]
        while len(log_lines) < log_height:
            log_lines.insert(0, "")
        scroll = max(0, int(state.get("scroll", 0)))
        visible = _tail(transcript, top_height, scroll)
        separator = "─" * min(width, 100)
        return visible + [separator] + log_lines

    scroll = max(0, int(state.get("scroll", 0)))
    return _tail(transcript, height, scroll)


def _tail(lines: list[str], height: int, scroll: int) -> list[str]:
    end = len(lines) - scroll
    end = max(0, min(len(lines), end))
    start = max(0, end - height)
    visible = lines[start:end]
    if len(visible) < height:
        visible = [""] * (height - len(visible)) + visible
    return visible


def build_help_text() -> str:
    return (
        "Commands: /pause /resume /cancel /logs /help /quit  ·  "
        "F5 or Ctrl+L toggles technical logs  ·  PgUp/PgDn scrolls.  "
        + EMERGENCY_SHELL_HINT
    )


class TuiApp:
    """Curses application.  Requires a real terminal."""

    PAIR_DEFAULT = 0
    PAIR_TITLE = 1
    PAIR_STATUS = 2
    PAIR_USER = 3
    PAIR_ASSISTANT = 4
    PAIR_APPROVAL = 5
    PAIR_ERROR = 6
    PAIR_INPUT = 7
    PAIR_LOGS = 8

    def __init__(self, stdscr: Any, agent: Any):
        self.stdscr = stdscr
        self.agent = agent
        self.state = new_state(welcome=True)
        self.buffer = ""
        self.quit = False
        self.events: "queue.Queue[dict]" = queue.Queue()
        self.stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self._curses: Any = None

    # -- setup ---------------------------------------------------------------
    def _setup(self) -> None:
        import curses

        self._curses = curses
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            if curses.has_colors():
                curses.start_color()
                try:
                    curses.use_default_colors()
                    bg = -1
                except curses.error:
                    bg = curses.COLOR_BLACK
                curses.init_pair(self.PAIR_DEFAULT, curses.COLOR_WHITE, bg)
                curses.init_pair(self.PAIR_TITLE, curses.COLOR_CYAN, bg)
                curses.init_pair(self.PAIR_STATUS, curses.COLOR_BLACK, curses.COLOR_CYAN)
                curses.init_pair(self.PAIR_USER, curses.COLOR_GREEN, bg)
                curses.init_pair(self.PAIR_ASSISTANT, curses.COLOR_WHITE, bg)
                curses.init_pair(self.PAIR_APPROVAL, curses.COLOR_YELLOW, bg)
                curses.init_pair(self.PAIR_ERROR, curses.COLOR_RED, bg)
                curses.init_pair(self.PAIR_INPUT, curses.COLOR_WHITE, bg)
                curses.init_pair(self.PAIR_LOGS, curses.COLOR_BLUE, bg)
        except curses.error:
            pass
        # Minimalist dark background.
        try:
            self.stdscr.bkgd(" ", curses.color_pair(self.PAIR_DEFAULT))
        except curses.error:
            pass
        try:
            self.stdscr.timeout(60)
            self.stdscr.keypad(True)
        except curses.error:
            pass

    # -- agent worker ----------------------------------------------------------
    def _on_event(self, event: dict) -> None:
        self.events.put(event or {})

    def _worker_entry(self) -> None:
        try:
            self.agent.run(on_event=self._on_event, stop_event=self.stop_event)
        except Exception as exc:  # pragma: no cover - defensive
            self.events.put({"type": "error", "message": f"agent failure: {exc}"})
        finally:
            self.events.put({"type": "__worker_exit__"})

    def _worker_alive(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def _start_worker(self) -> None:
        if self._worker_alive():
            return
        self.stop_event.clear()
        self._worker = threading.Thread(target=self._worker_entry, name="aios-tui-agent", daemon=True)
        self._worker.start()

    def _pump_events(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event.get("type") == "__worker_exit__":
                continue
            apply_event(self.state, event)
            if self.state.get("pending_approval"):
                self.state["running"] = False

    # -- user actions ------------------------------------------------------------
    def _submit(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        if text.startswith("/"):
            self._command(text)
            return
        pending = self.state.get("pending_approval")
        if pending:
            self._resolve(pending["approval_id"], text)
            return
        self.state["messages"].append({"role": "user", "text": text})
        self.state["scroll"] = 0
        self.state["done"] = False
        try:
            self.agent.submit_user_message(text)
        except Exception as exc:
            apply_event(self.state, {"type": "error", "message": f"could not submit message: {exc}"})
            return
        self._start_worker()

    def _resolve(self, approval_id: str, reply: str) -> None:
        self.state["messages"].append({"role": "user", "text": reply})
        try:
            result = self.agent.resolve_approval(approval_id, reply)
        except Exception as exc:
            apply_event(self.state, {"type": "error", "message": f"could not resolve approval: {exc}"})
            return
        if result in ("not_granted", "pending"):
            self.state["messages"].append({
                "role": "system",
                "text": "Approval not granted. Reply with a clear 'yes' or 'no'.",
            })
            return
        pending = self.state.get("pending_approval")
        if pending and pending.get("approval_id") == approval_id:
            self.state["pending_approval"] = None
        outcome = result or ("granted" if reply.strip().lower().startswith(("y", "approve")) else "denied")
        self.state["messages"].append({"role": "system", "text": f"Approval {outcome}."})
        _append_log(self.state, f"[approval] {outcome}")
        if not self._worker_alive():
            self._start_worker()

    def _command(self, text: str) -> None:
        parts = text.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("/quit", "/exit"):
            self._cancel_agent()
            self.quit = True
        elif cmd == "/help":
            self.state["messages"].append({"role": "system", "text": build_help_text()})
        elif cmd == "/pause":
            try:
                self.agent.pause()
                self.state["paused"] = True
                self.state["messages"].append({
                    "role": "system",
                    "text": "Pause requested. The agent will stop at the next safe checkpoint.",
                })
            except Exception as exc:
                apply_event(self.state, {"type": "error", "message": str(exc)})
        elif cmd == "/resume":
            try:
                self.agent.resume()
                self.state["paused"] = False
                self.state["messages"].append({"role": "system", "text": "Resumed."})
            except Exception as exc:
                apply_event(self.state, {"type": "error", "message": str(exc)})
        elif cmd == "/cancel":
            try:
                self.agent.cancel()
            except Exception:
                pass
            self.stop_event.set()
            self.state["pending_approval"] = None
            self.state["running"] = False
            self.state["messages"].append({"role": "system", "text": "Cancelled."})
        elif cmd == "/logs":
            self.state["show_logs"] = not self.state.get("show_logs", False)
        elif cmd == "/approve":
            sub = arg.split(None, 1)
            if not sub:
                self.state["messages"].append({"role": "system", "text": "Usage: /approve <approval-id> <yes|no>"})
                return
            self._resolve(sub[0], sub[1] if len(sub) > 1 else "yes")
        elif cmd == "/shell":
            self.state["messages"].append({"role": "system", "text": EMERGENCY_SHELL_HINT})
        else:
            self.state["messages"].append({"role": "system", "text": f"Unknown command '{cmd}'. Type /help."})

    def _cancel_agent(self) -> None:
        try:
            self.agent.cancel()
        except Exception:
            pass
        self.stop_event.set()

    # -- input ---------------------------------------------------------------------
    def _handle_key(self, ch: Any) -> None:
        curses = self._curses
        if isinstance(ch, str):
            if ch in ("\n", "\r"):
                text, self.buffer = self.buffer, ""
                self._submit(text)
            elif ch in ("\x7f", "\b"):
                self.buffer = self.buffer[:-1]
            elif ch == "\x0c":  # Ctrl+L
                self.state["show_logs"] = not self.state.get("show_logs", False)
            elif ch == "\x03":  # Ctrl+C
                self._cancel_agent()
                self.quit = True
            elif ch == "\x1b":
                self.state["scroll"] = 0
            elif ch.isprintable():
                if len(self.buffer) < 2000:
                    self.buffer += ch
        elif isinstance(ch, int):
            if ch in (curses.KEY_BACKSPACE, curses.KEY_DC):
                self.buffer = self.buffer[:-1]
            elif ch == curses.KEY_ENTER:
                text, self.buffer = self.buffer, ""
                self._submit(text)
            elif ch == curses.KEY_UP:
                self.state["scroll"] = int(self.state.get("scroll", 0)) + 1
            elif ch == curses.KEY_DOWN:
                self.state["scroll"] = max(0, int(self.state.get("scroll", 0)) - 1)
            elif ch == curses.KEY_PPAGE:
                self.state["scroll"] = int(self.state.get("scroll", 0)) + 10
            elif ch == curses.KEY_NPAGE:
                self.state["scroll"] = max(0, int(self.state.get("scroll", 0)) - 10)
            elif ch == curses.KEY_F5:
                self.state["show_logs"] = not self.state.get("show_logs", False)
            elif ch == curses.KEY_RESIZE:
                self.state["scroll"] = 0

    # -- drawing ---------------------------------------------------------------------
    def _safe_add(self, y: int, x: int, text: str, attr: int = 0) -> None:
        curses = self._curses
        height, width = self.stdscr.getmaxyx()
        if y < 0 or y >= height or x < 0 or x >= width:
            return
        available = width - x
        if available <= 0:
            return
        clip = text[: max(0, available - 1)]
        try:
            self.stdscr.addstr(y, x, clip, attr)
        except curses.error:
            pass

    def _draw(self) -> None:
        curses = self._curses
        try:
            height, width = self.stdscr.getmaxyx()
        except curses.error:
            return
        if height < 6 or width < 20:
            return
        try:
            self.stdscr.erase()
        except curses.error:
            return

        title_attr = curses.color_pair(self.PAIR_TITLE) | curses.A_BOLD
        self._safe_add(0, 1, "AI OS — Autonomous OS Constructor", title_attr)
        hint = "/help · /pause · /resume · /logs · /quit"
        if width > len(hint) + 8:
            self._safe_add(0, width - len(hint) - 2, hint, curses.color_pair(self.PAIR_LOGS))

        body_height = height - 3
        lines = layout_lines(self.state, width - 2, body_height, self.state.get("show_logs", False))
        for idx, line in enumerate(lines):
            attr = curses.color_pair(self.PAIR_ASSISTANT)
            stripped = line.lstrip()
            if stripped.startswith("You>"):
                attr = curses.color_pair(self.PAIR_USER)
            elif stripped.startswith("APPROVAL REQUIRED>"):
                attr = curses.color_pair(self.PAIR_APPROVAL) | curses.A_BOLD
            elif stripped.startswith("Error>"):
                attr = curses.color_pair(self.PAIR_ERROR)
            elif stripped.startswith("PLAN:") or stripped.startswith("Estimate:"):
                attr = curses.color_pair(self.PAIR_TITLE)
            elif idx >= body_height * 0.55 and self.state.get("show_logs", False) and stripped.startswith("["):
                attr = curses.color_pair(self.PAIR_LOGS)
            self._safe_add(1 + idx, 1, line, attr)

        status_attr = curses.color_pair(self.PAIR_STATUS) | curses.A_BOLD
        status = status_line(self.state, width - 2)
        self._safe_add(height - 2, 0, " " * (width - 1), status_attr)
        self._safe_add(height - 2, 1, status, status_attr)

        pending = self.state.get("pending_approval")
        prompt = "Approve (yes/no)> " if pending else "You> "
        input_attr = curses.color_pair(self.PAIR_APPROVAL if pending else self.PAIR_INPUT)
        self._safe_add(height - 1, 1, prompt + self.buffer, input_attr | curses.A_BOLD)
        try:
            curses.curs_set(1)
            self.stdscr.move(height - 1, min(width - 2, 1 + len(prompt) + len(self.buffer)))
        except curses.error:
            pass
        try:
            self.stdscr.refresh()
        except curses.error:
            pass

    def run(self) -> int:
        self._setup()
        self._pump_events()
        self._draw()
        while not self.quit:
            self._pump_events()
            try:
                ch = self.stdscr.get_wch()
            except self._curses.error:
                ch = None
            except KeyboardInterrupt:
                ch = "\x03"
            if ch is not None:
                self._handle_key(ch)
            self._draw()
        self._cancel_agent()
        return 0


def run_tui(agent: Any, stdscr: Any = None) -> int:
    """Launch the full-screen terminal UI, falling back to plain terminal mode."""
    if stdscr is None:
        try:
            interactive = sys.stdout.isatty() and sys.stdin.isatty()
        except Exception:
            interactive = False
        if not interactive:
            from .terminal import run_terminal

            return run_terminal(agent)
        try:
            import curses
        except ImportError:
            from .terminal import run_terminal

            return run_terminal(agent)

        def _wrapped(screen: Any) -> int:
            return TuiApp(screen, agent).run()

        try:
            return curses.wrapper(_wrapped)
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            from .terminal import run_terminal

            print(f"[ui] Full-screen interface failed ({exc}); using terminal mode.", file=sys.stderr)
            return run_terminal(agent)
    return TuiApp(stdscr, agent).run()


__all__ = [
    "THEME",
    "new_state",
    "apply_event",
    "render_transcript",
    "plan_card_lines",
    "estimate_line",
    "status_line",
    "layout_lines",
    "TuiApp",
    "run_tui",
]
