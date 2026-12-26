"""Plain streaming terminal interface (fallback and non-TTY mode)."""
from __future__ import annotations

import sys
import threading
from typing import Any, Callable

from . import BANNER, EMERGENCY_SHELL_HINT

HELP_TEXT = """Commands:
  /pause              Pause after the current safe checkpoint
  /resume             Resume a paused installation
  /cancel             Cancel the current objective
  /logs               Show recent commands and technical status lines
  /approve <id> <yes|no>  Answer a pending approval
  /shell              How to open the emergency recovery shell
  /help               Show this help
  /quit               Leave AI OS
Anything else is sent to the AI agent as natural language."""


def _format_plan(plan: dict) -> str:
    plan = plan or {}
    lines = [f"[plan] Install plan: {plan.get('os_name', 'AI OS System')}"]
    if plan.get("base") or plan.get("strategy"):
        lines.append(f"  Base: {plan.get('base', '?')} ({plan.get('strategy', '?')})")
    if plan.get("target_device"):
        lines.append(f"  Target: {plan.get('target_device')} -> {plan.get('target_root', '')}")
    if plan.get("display_server") and plan.get("display_server") != "none":
        desk = plan.get("desktop") or plan.get("window_manager") or ""
        lines.append(f"  Graphics: {plan.get('display_server')} {desk}".rstrip())
    comps = plan.get("components") or []
    if comps:
        lines.append("  Components: " + ", ".join(str(c) for c in comps))
    est = plan.get("estimates") or {}
    if est:
        parts = []
        if est.get("download_mb") is not None:
            parts.append(f"download ~{est['download_mb']} MB")
        if est.get("installed_mb") is not None:
            parts.append(f"installed ~{est['installed_mb']} MB")
        if est.get("minutes_min") is not None and est.get("minutes_max") is not None:
            parts.append(f"time ~{est['minutes_min']}-{est['minutes_max']} min")
        if parts:
            lines.append("  Estimate: " + ", ".join(parts) + " (estimate only)")
    for warning in (plan.get("warnings") or [])[:4]:
        lines.append(f"  Warning: {warning}")
    for compromise in (plan.get("compromises") or [])[:4]:
        lines.append(f"  Compromise: {compromise}")
    approvals = plan.get("approvals_required") or []
    if approvals:
        lines.append(f"  Approvals required: {len(approvals)} (the AI will ask before each)")
    return "\n".join(lines)


def _format_logs(agent: Any, renderer: "_TerminalRenderer", limit: int = 10) -> str:
    out: list[str] = []
    store = getattr(agent, "store", None)
    session_id = getattr(agent, "session_id", None) or getattr(agent, "session", None)
    if store is not None and hasattr(store, "list_commands"):
        try:
            rows = store.list_commands(session_id, limit=limit) if session_id else store.list_commands(limit=limit)
        except TypeError:
            rows = store.list_commands(limit=limit)
        if rows:
            out.append("Recent commands (newest first):")
            for row in rows:
                summary = row.get("summary") or {}
                cmd = str(row.get("command", ""))
                if len(cmd) > 100:
                    cmd = cmd[:97] + "..."
                exit_code = row.get("exit_code")
                out.append(
                    f"  [{row.get('id', '?')}] {row.get('status', '?')} "
                    f"exit={exit_code if exit_code is not None else '-'} :: {cmd}"
                )
                detail = summary.get("summary") if isinstance(summary, dict) else ""
                if detail:
                    out.append(f"      {str(detail)[:200]}")
                if row.get("log_path"):
                    out.append(f"      log: {row['log_path']}")
    if not out:
        out.append("No command records yet.")
    status_lines = renderer.log_lines[-limit:]
    if status_lines:
        out.append("Recent technical status:")
        out.extend("  " + line for line in status_lines)
    return "\n".join(out)


class _TerminalRenderer:
    """Turns agent events into terminal output.  Thread-safe."""

    def __init__(self, print_fn: Callable[..., Any]):
        self.print_fn = print_fn
        self._lock = threading.RLock()
        self._stream_buf = ""
        self._streamed_any = False
        self.pending_approval: dict | None = None
        self.log_lines: list[str] = []
        self.error = ""

    def write(self, text: str, end: str = "\n", flush: bool = True) -> None:
        with self._lock:
            self.print_fn(text, end=end, flush=flush)

    def _log(self, line: str) -> None:
        self.log_lines.append(line)
        if len(self.log_lines) > 200:
            del self.log_lines[:-200]

    def _close_stream(self) -> None:
        if self._streamed_any:
            self.print_fn("\n", end="", flush=True)
            self._streamed_any = False
            self._stream_buf = ""

    def handle_event(self, event: dict) -> None:
        event = event or {}
        kind = event.get("type", "")
        with self._lock:
            if kind == "assistant_delta":
                text = str(event.get("text", ""))
                if text:
                    self._stream_buf += text
                    self._streamed_any = True
                    self.print_fn(text, end="", flush=True)
            elif kind == "assistant_message":
                text = str(event.get("text", ""))
                if self._streamed_any:
                    streamed = self._stream_buf
                    if not streamed.endswith("\n"):
                        self.print_fn("\n", end="", flush=True)
                    if text and text != streamed and text.startswith(streamed):
                        rest = text[len(streamed):]
                        if rest:
                            self.print_fn(rest + ("" if rest.endswith("\n") else "\n"), end="", flush=True)
                    elif text and text != streamed and not streamed.startswith(text):
                        self.print_fn(text + ("" if text.endswith("\n") else "\n"), end="", flush=True)
                    self._streamed_any = False
                    self._stream_buf = ""
                elif text:
                    self.print_fn(f"AI OS> {text}" + ("" if text.endswith("\n") else "\n"), end="", flush=True)
            elif kind == "user_message":
                # The interface echoes user input itself; never double-print.
                pass
            elif kind == "status":
                operation = str(event.get("operation", "") or "")
                detail = str(event.get("detail", "") or "")
                if operation or detail:
                    line = f"[status] {operation}: {detail}" if operation and detail else f"[status] {operation or detail}"
                    self._log(line)
                    self._close_stream()
                    self.print_fn(line + "\n", end="", flush=True)
            elif kind == "plan":
                self._close_stream()
                text = _format_plan(event.get("plan") or {})
                self._log("[plan] " + str((event.get("plan") or {}).get("os_name", "plan")))
                self.print_fn(text + "\n", end="", flush=True)
            elif kind == "task_update":
                task = event.get("task") or {}
                if task.get("title"):
                    line = f"[task] {task.get('title')}: {task.get('status', '?')}"
                    self._log(line)
                    self.print_fn(line + "\n", end="", flush=True)
            elif kind == "rotation":
                count = event.get("count", "?")
                line = f"[context] Context rotated (count {count}). Continuing automatically."
                self._log(line)
                self._close_stream()
                self.print_fn(line + "\n", end="", flush=True)
            elif kind == "approval_required":
                self._close_stream()
                approval_id = str(event.get("approval_id", "") or "")
                question = str(event.get("question", "") or "Approval required.")
                self.pending_approval = {"approval_id": approval_id, "question": question}
                line = "=" * 64 + "\n" + "APPROVAL REQUIRED\n" + question + "\n" + \
                       "Reply 'yes' to approve or 'no' to decline." + "\n" + "=" * 64
                self._log(f"[approval] required id={approval_id}")
                self.print_fn(line + "\n", end="", flush=True)
            elif kind == "done":
                self._close_stream()
                self._log("[done] Agent reported the current turn complete.")
            elif kind == "error":
                self._close_stream()
                message = str(event.get("message", "") or "Unknown error")
                self.error = message
                self._log(f"[error] {message}")
                self.print_fn(f"[error] {message}\n", end="", flush=True)
            else:
                # Unknown events are still shown as technical status when useful.
                if kind:
                    self._log(f"[{kind}] {event}")


def run_terminal(
    agent: Any,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[..., Any] = print,
    prompt: str = "You> ",
    initial_prompt: str | None = None,
    once: bool = False,
    show_banner: bool = True,
) -> int:
    """Run the plain terminal chat loop against ``agent``.

    Returns 0 on normal exit.  ``once=True`` submits a single prompt (or
    ``initial_prompt``) and returns when the agent finishes the turn or asks
    for approval.
    """
    renderer = _TerminalRenderer(print_fn)
    stop_event = threading.Event()
    state_lock = threading.Lock()
    worker: dict[str, threading.Thread | None] = {"thread": None}

    # Echo only when the input function is not a real interactive terminal.
    try:
        echo_input = not (input_fn is input and sys.stdin.isatty())
    except Exception:
        echo_input = True

    def echo(text: str) -> None:
        if echo_input:
            renderer.write(f"{prompt}{text}")

    def worker_entry() -> None:
        try:
            agent.run(on_event=renderer.handle_event, stop_event=stop_event)
        except Exception as exc:  # pragma: no cover - exercised only on agent bugs
            renderer.write(f"[error] agent failure: {exc}")
            renderer.error = str(exc)

    def start_worker() -> None:
        with state_lock:
            thread = worker["thread"]
            if thread is not None and thread.is_alive():
                return
            thread = threading.Thread(target=worker_entry, name="aios-terminal-agent", daemon=True)
            worker["thread"] = thread
            thread.start()

    def worker_alive() -> bool:
        thread = worker["thread"]
        return thread is not None and thread.is_alive()

    def resolve_pending(reply: str) -> None:
        pending = renderer.pending_approval
        if not pending:
            return
        try:
            result = agent.resolve_approval(pending["approval_id"], reply)
        except Exception as exc:
            renderer.write(f"[error] could not resolve approval: {exc}")
            return
        if result in ("not_granted", "pending"):
            renderer.write("[approval] Not granted. Please reply with a clear 'yes' or 'no'.")
            return
        renderer.pending_approval = None
        outcome = result or ("granted" if reply.strip().lower().startswith(("y", "approve")) else "denied")
        renderer.write(f"[approval] {outcome}.")
        if not worker_alive():
            start_worker()

    if show_banner:
        for line in BANNER:
            renderer.write(line)
        renderer.write("What operating system do you want to build?")

    if once:
        text = initial_prompt if initial_prompt is not None else input_fn(prompt)
        text = (text or "").strip()
        if text:
            echo(text)
            agent.submit_user_message(text)
            start_worker()
            thread = worker["thread"]
            while thread is not None and thread.is_alive() and renderer.pending_approval is None:
                thread.join(0.05)
        return 0

    while True:
        try:
            line = input_fn(prompt)
        except EOFError:
            if worker_alive():
                stop_event.set()
                thread = worker["thread"]
                if thread is not None:
                    thread.join(timeout=5.0)
            return 0
        except KeyboardInterrupt:
            renderer.write("")
            if worker_alive():
                try:
                    agent.cancel()
                except Exception:
                    pass
                stop_event.set()
            return 130

        text = (line or "").strip()
        if not text:
            continue

        if text.startswith("/"):
            parts = text.split(None, 1)
            cmd = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""
            if cmd in ("/quit", "/exit"):
                if worker_alive():
                    try:
                        agent.cancel()
                    except Exception:
                        pass
                    stop_event.set()
                    thread = worker["thread"]
                    if thread is not None:
                        thread.join(timeout=2.0)
                return 0
            if cmd == "/help":
                renderer.write(HELP_TEXT)
                continue
            if cmd == "/pause":
                echo(text)
                try:
                    agent.pause()
                    renderer.write("[status] Pause requested. The agent will stop at the next safe checkpoint.")
                except Exception as exc:
                    renderer.write(f"[error] {exc}")
                continue
            if cmd == "/resume":
                echo(text)
                try:
                    agent.resume()
                    renderer.write("[status] Resumed.")
                except Exception as exc:
                    renderer.write(f"[error] {exc}")
                continue
            if cmd == "/cancel":
                echo(text)
                try:
                    agent.cancel()
                    stop_event.set()
                    renderer.pending_approval = None
                    renderer.write("[status] Cancelled.")
                except Exception as exc:
                    renderer.write(f"[error] {exc}")
                continue
            if cmd == "/logs":
                echo(text)
                renderer.write(_format_logs(agent, renderer))
                continue
            if cmd == "/shell":
                echo(text)
                renderer.write(EMERGENCY_SHELL_HINT)
                continue
            if cmd == "/approve":
                echo(text)
                sub = arg.split(None, 1)
                if not sub:
                    renderer.write("Usage: /approve <approval-id> <yes|no>")
                    continue
                approval_id = sub[0]
                reply = sub[1] if len(sub) > 1 else "yes"
                try:
                    result = agent.resolve_approval(approval_id, reply)
                except Exception as exc:
                    renderer.write(f"[error] could not resolve approval: {exc}")
                    continue
                if result in ("not_granted", "pending"):
                    renderer.write("[approval] Not granted. Reply with a clear 'yes' or 'no'.")
                    continue
                if renderer.pending_approval and renderer.pending_approval.get("approval_id") == approval_id:
                    renderer.pending_approval = None
                renderer.write(f"[approval] {result or 'resolved'}.")
                if not worker_alive():
                    start_worker()
                continue
            renderer.write(f"Unknown command '{cmd}'. Type /help for commands.")
            continue

        echo(text)
        if renderer.pending_approval:
            resolve_pending(text)
            continue
        try:
            agent.submit_user_message(text)
        except Exception as exc:
            renderer.write(f"[error] could not submit message: {exc}")
            continue
        start_worker()
