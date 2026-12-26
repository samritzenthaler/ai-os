"""Minimal local web chat interface for AI OS (standard library only).

The page is a single self-contained HTML document (inline CSS and JavaScript,
no external assets).  It is served on localhost by a small threaded HTTP
server that bridges the browser to the agent through long-polled JSON events.

Endpoints
---------
GET  /                  single-page chat UI
GET  /api/state         full snapshot (transcript, status, plan, approvals, tasks)
GET  /api/events        long-poll: ``?since=<seq>&timeout=<seconds>``
POST /api/message       ``{"text": "..."}``
POST /api/approve       ``{"approval_id": "...", "text": "yes"}``
POST /api/pause | /api/resume | /api/cancel
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

MAX_BODY_BYTES = 1_000_000
MAX_EVENTS_KEPT = 5000

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI OS — Autonomous OS Constructor</title>
<style>
  :root {
    --bg: #0a0c0f;
    --panel: #11151a;
    --panel-2: #161b22;
    --border: #232a32;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #4cc2ff;
    --accent-dim: #1f6f99;
    --user-bg: #132b3a;
    --ok: #3fb950;
    --warn: #d29922;
    --danger: #f85149;
    --mono: ui-monospace, "SF Mono", "JetBrains Mono", "Cascadia Code", Menlo, Consolas, monospace;
    --sans: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body {
    background: var(--bg); color: var(--text); font-family: var(--sans);
    display: flex; flex-direction: column; min-height: 100vh;
  }
  header {
    display: flex; align-items: center; gap: 14px; padding: 12px 20px;
    border-bottom: 1px solid var(--border); background: rgba(10, 12, 15, 0.92);
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .dot {
    width: 10px; height: 10px; border-radius: 50%; background: var(--accent);
    box-shadow: 0 0 12px var(--accent);
  }
  h1 { font-size: 17px; margin: 0; letter-spacing: 0.04em; font-weight: 650; }
  .sub { color: var(--muted); font-size: 12px; }
  .spacer { flex: 1; }
  .actions { display: flex; gap: 8px; }
  button {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 13px; font-size: 13px; cursor: pointer;
    font-family: var(--sans); transition: border-color 0.15s, background 0.15s;
  }
  button:hover { border-color: var(--accent-dim); background: #1a222b; }
  button.primary { background: var(--accent-dim); border-color: var(--accent-dim); color: #fff; }
  button.primary:hover { background: #267fa8; }
  button.approve { background: #1f5f37; border-color: #2ea043; color: #fff; }
  button.decline { background: #5a1e1e; border-color: var(--danger); color: #fff; }
  button:disabled { opacity: 0.5; cursor: default; }
  .hidden { display: none !important; }
  main { flex: 1; overflow: hidden; display: flex; flex-direction: column; padding: 14px 20px 0; gap: 12px; }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 12px 16px; font-size: 13px; line-height: 1.55;
  }
  .cardhead { color: var(--accent); font-weight: 650; letter-spacing: 0.06em; margin-bottom: 6px; }
  .card div span { color: var(--muted); display: inline-block; min-width: 88px; }
  .estimate { color: var(--muted); margin-top: 6px; }
  .estimate strong { color: var(--text); }
  .warn { color: var(--warn); }
  .banner {
    background: #1d1a10; border: 1px solid var(--warn); border-radius: 10px;
    padding: 12px 16px; font-size: 13px;
  }
  .bhead { color: var(--warn); font-weight: 650; letter-spacing: 0.06em; margin-bottom: 6px; }
  .bq { white-space: pre-wrap; font-family: var(--mono); font-size: 12.5px; line-height: 1.5; }
  .bactions { display: flex; gap: 8px; margin-top: 10px; }
  .transcript { flex: 1; overflow-y: auto; padding: 4px 2px 18px; display: flex; flex-direction: column; gap: 12px; }
  .empty { color: var(--muted); text-align: center; margin: 12vh auto; max-width: 460px; line-height: 1.6; }
  .msg { display: flex; flex-direction: column; gap: 4px; max-width: 88%; }
  .msg.user { align-self: flex-end; align-items: flex-end; }
  .msg.assistant, .msg.approval, .msg.error, .msg.system { align-self: flex-start; }
  .who { font-size: 11px; color: var(--muted); letter-spacing: 0.08em; text-transform: uppercase; padding: 0 4px; }
  .bubble {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 10px 14px; white-space: pre-wrap; word-break: break-word;
    font-size: 14px; line-height: 1.55;
  }
  .msg.user .bubble { background: var(--user-bg); border-color: #1f4a63; border-bottom-right-radius: 4px; }
  .msg.approval .bubble { border-color: var(--warn); color: #f2d48a; font-family: var(--mono); font-size: 12.5px; }
  .msg.error .bubble { border-color: var(--danger); color: #ffb4ae; }
  .msg.system .bubble { border-style: dashed; color: var(--muted); font-size: 12.5px; }
  .cursor { color: var(--accent); animation: blink 1s steps(2, start) infinite; }
  @keyframes blink { to { visibility: hidden; } }
  footer { border-top: 1px solid var(--border); background: rgba(10, 12, 15, 0.96); padding: 8px 20px 12px; }
  #statusbar {
    font-family: var(--mono); font-size: 11.5px; color: var(--muted);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; padding: 2px 2px 8px;
  }
  details { margin-bottom: 8px; }
  summary { cursor: pointer; color: var(--muted); font-size: 12px; padding: 2px 0; }
  pre#logs {
    background: #050709; border: 1px solid var(--border); border-radius: 8px;
    padding: 8px 10px; margin: 6px 0 0; max-height: 150px; overflow: auto;
    font-family: var(--mono); font-size: 11px; line-height: 1.5; color: #9fb0c0; white-space: pre-wrap;
  }
  #composer { display: flex; gap: 10px; align-items: flex-end; }
  #input {
    flex: 1; resize: none; min-height: 46px; max-height: 180px; padding: 11px 13px;
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    border-radius: 10px; font-family: var(--sans); font-size: 14px; line-height: 1.45; outline: none;
  }
  #input:focus { border-color: var(--accent-dim); }
  #composer button { padding: 11px 20px; }
  .hint { color: var(--muted); font-size: 11px; margin-top: 7px; text-align: center; }
  @media (max-width: 720px) { .sub { display: none; } main { padding: 10px 10px 0; } footer { padding: 8px 10px 10px; } }
</style>
</head>
<body>
<header>
  <div class="brand"><span class="dot"></span><h1>AI OS</h1></div>
  <div class="sub">Autonomous OS Constructor · local AI</div>
  <div class="spacer"></div>
  <div class="actions">
    <button id="pauseBtn" title="Pause at the next safe checkpoint">Pause</button>
    <button id="resumeBtn" class="hidden" title="Resume a paused installation">Resume</button>
    <button id="cancelBtn" title="Cancel the current objective">Cancel</button>
  </div>
</header>
<main>
  <section id="planCard" class="card hidden"></section>
  <section id="approvalBanner" class="banner hidden"></section>
  <section id="transcript" class="transcript"><div class="empty">Describe the operating system you want to build.</div></section>
</main>
<footer>
  <details id="logsPanel">
    <summary>Technical logs</summary>
    <pre id="logs"></pre>
  </details>
  <div id="statusbar">Idle</div>
  <form id="composer">
    <textarea id="input" rows="2" placeholder="Describe the operating system you want to build…" autocomplete="off" spellcheck="false"></textarea>
    <button type="submit" class="primary">Send</button>
  </form>
  <div class="hint">All inference runs locally. Emergency shell: Ctrl+Alt+F2 console or <code>aios shell</code>.</div>
</footer>
<script>
const S = { transcript: [], streaming: "", status: {}, plan: null, pending: null, tasks: {},
            rotations: 0, last: 0, running: false, paused: false, done: false, error: "", logs: [] };
const $ = (id) => document.getElementById(id);
function esc(s) {
  return String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}
function who(role) {
  if (role === "user") return "You";
  if (role === "error") return "Error";
  if (role === "approval") return "Approval required";
  if (role === "system") return "System";
  return "AI OS";
}
function nearBottom() {
  const t = $("transcript");
  return t.scrollHeight - t.scrollTop - t.clientHeight < 90;
}
function renderTranscript() {
  const box = $("transcript");
  const stick = nearBottom() || !box.dataset.ready;
  let html = "";
  for (const m of S.transcript) {
    const role = esc(m.role || "assistant");
    html += '<div class="msg ' + role + '"><div class="who">' + esc(who(m.role)) +
            '</div><div class="bubble">' + esc(m.text) + "</div></div>";
  }
  if (S.streaming) {
    html += '<div class="msg assistant streaming"><div class="who">AI OS</div>' +
            '<div class="bubble">' + esc(S.streaming) + '<span class="cursor">▌</span></div></div>';
  }
  if (!html) html = '<div class="empty">Describe the operating system you want to build.</div>';
  box.innerHTML = html;
  box.dataset.ready = "1";
  if (stick) box.scrollTop = box.scrollHeight;
}
function estimateText(plan) {
  if (!plan) return "";
  const e = plan.estimates || {};
  const parts = [];
  if (e.download_mb !== undefined && e.download_mb !== null) parts.push("~" + e.download_mb + " MB download");
  if (e.installed_mb !== undefined && e.installed_mb !== null) parts.push("~" + e.installed_mb + " MB installed");
  if (e.minutes_min !== undefined && e.minutes_max !== undefined && e.minutes_min !== null && e.minutes_max !== null) {
    parts.push("~" + e.minutes_min + "–" + e.minutes_max + " min");
  }
  return parts.length ? "Estimate: " + parts.join(", ") : "";
}
function renderPlan() {
  const card = $("planCard");
  if (!S.plan) { card.classList.add("hidden"); card.innerHTML = ""; return; }
  const p = S.plan;
  let rows = "";
  if (p.base) rows += "<div><span>Base</span>" + esc(p.base) + " · " + esc(p.strategy || "") + "</div>";
  if (p.target_device) rows += "<div><span>Target</span>" + esc(p.target_device) + " → " + esc(p.target_root || "") + "</div>";
  if (p.display_server && p.display_server !== "none") {
    rows += "<div><span>Graphics</span>" + esc(p.display_server) + " " + esc(p.desktop || p.window_manager || "") + "</div>";
  }
  const comps = (p.components || []).join(", ");
  if (comps) rows += "<div><span>Components</span>" + esc(comps) + "</div>";
  const est = estimateText(p);
  let estHtml = "";
  if (est) estHtml = '<div class="estimate"><strong>Estimate</strong> (not a progress value): ' + esc(est.slice(9)) + "</div>";
  let warn = "";
  for (const w of (p.warnings || [])) warn += '<div class="warn">Warning: ' + esc(w) + "</div>";
  for (const w of (p.compromises || [])) warn += '<div class="warn">Compromise: ' + esc(w) + "</div>";
  const approvals = (p.approvals_required || []).length;
  if (approvals) warn += '<div class="warn">Approvals required: ' + approvals + " (the AI asks before each)</div>";
  card.innerHTML = '<div class="cardhead">PLAN · ' + esc(p.os_name || "AI OS System") + "</div>" + rows + estHtml + warn;
  card.classList.remove("hidden");
}
function renderApproval() {
  const b = $("approvalBanner");
  if (!S.pending) { b.classList.add("hidden"); b.innerHTML = ""; return; }
  const id = esc(S.pending.approval_id || "");
  b.innerHTML = '<div class="bhead">APPROVAL REQUIRED</div><div class="bq">' + esc(S.pending.question) +
    '</div><div class="bactions"><button class="approve" data-id="' + id + '" data-reply="yes">Approve</button>' +
    '<button class="decline" data-id="' + id + '" data-reply="no">Decline</button></div>';
  b.classList.remove("hidden");
  b.querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", () => decide(btn.dataset.id, btn.dataset.reply));
  });
}
function renderStatus() {
  const ids = Object.keys(S.tasks || {});
  const done = ids.filter((k) => S.tasks[k] === "done").length;
  const chunks = [];
  if (S.error) chunks.push("Error");
  else if (S.paused) chunks.push("PAUSED");
  else if (S.streaming || S.running) chunks.push("Working");
  else if (S.done) chunks.push("Ready");
  else chunks.push("Idle");
  if (S.status && S.status.operation) {
    chunks.push(S.status.operation + (S.status.detail ? " — " + S.status.detail : ""));
  }
  if (ids.length) chunks.push("Tasks " + done + "/" + ids.length + " done");
  if (S.rotations) chunks.push("Context rotations: " + S.rotations);
  const est = estimateText(S.plan);
  if (est) chunks.push(est);
  $("statusbar").textContent = chunks.join("  |  ");
  $("pauseBtn").classList.toggle("hidden", !!S.paused);
  $("resumeBtn").classList.toggle("hidden", !S.paused);
  $("logs").textContent = (S.logs || []).join("\n");
}
function renderAll() { renderTranscript(); renderPlan(); renderApproval(); renderStatus(); }
async function refresh() {
  try {
    const r = await fetch("/api/state", { cache: "no-store" });
    if (!r.ok) return;
    const s = await r.json();
    S.transcript = s.transcript || [];
    S.streaming = s.streaming || "";
    S.status = s.status || {};
    S.plan = s.plan || null;
    S.pending = s.pending_approval || null;
    S.tasks = s.tasks || {};
    S.rotations = s.rotations || 0;
    S.running = !!s.running;
    S.paused = !!s.paused;
    S.done = !!s.done;
    S.error = s.error || "";
    S.logs = s.logs || [];
    if ((s.last || 0) > S.last) S.last = s.last;
    renderAll();
  } catch (e) { /* server may be stopping; next poll retries */ }
}
async function post(path, body) {
  try {
    const r = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {})
    });
    return await r.json();
  } catch (e) { return { ok: false, error: String(e) }; }
}
function decide(id, text) {
  post("/api/approve", { approval_id: id, text: text }).then(refresh);
}
async function send() {
  const input = $("input");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  await post("/api/message", { text: text });
  await refresh();
}
async function poll() {
  for (;;) {
    try {
      const r = await fetch("/api/events?since=" + S.last + "&timeout=20", { cache: "no-store" });
      if (r.ok) {
        const d = await r.json();
        for (const ev of (d.events || [])) {
          S.last = Math.max(S.last, ev.seq || 0);
          if (ev.type === "assistant_delta") {
            S.streaming += ev.text || "";
            renderTranscript();
            renderStatus();
          } else if (ev.type === "user_message" && ev.source === "local") {
            S.transcript.push({ role: "user", text: ev.text });
            renderTranscript();
          } else {
            await refresh();
          }
        }
        if ((d.last || 0) > S.last) S.last = d.last;
      }
    } catch (e) {
      await new Promise((res) => setTimeout(res, 1200));
    }
  }
}
document.addEventListener("DOMContentLoaded", () => {
  $("composer").addEventListener("submit", (e) => { e.preventDefault(); send(); });
  $("input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
  });
  $("pauseBtn").addEventListener("click", () => post("/api/pause").then(refresh));
  $("resumeBtn").addEventListener("click", () => post("/api/resume").then(refresh));
  $("cancelBtn").addEventListener("click", () => post("/api/cancel").then(refresh));
  refresh().then(poll);
});
</script>
</body>
</html>
"""


class WebUI:
    """Bridges an agent to the web interface.  Thread-safe."""

    def __init__(self, agent: Any):
        self.agent = agent
        self._lock = threading.RLock()
        self.cond = threading.Condition(self._lock)
        self.events: list[dict] = []
        self.seq = 0
        self.transcript: list[dict] = []
        self.streaming = ""
        self.status: dict[str, Any] = {"operation": "", "detail": ""}
        self.plan: dict | None = None
        self.pending_approval: dict | None = None
        self.tasks: dict[str, str] = {}
        self.rotations = 0
        self.logs: list[str] = []
        self.error = ""
        self.paused = bool(getattr(agent, "paused", False))
        self.done = False
        self.running = False
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._closed = False

    # -- internals -----------------------------------------------------------
    def _log(self, line: str) -> None:
        self.logs.append(line)
        if len(self.logs) > 500:
            del self.logs[:-500]

    def _append_event(self, event: dict) -> dict:
        self.seq += 1
        stored = dict(event)
        stored["seq"] = self.seq
        self.events.append(stored)
        if len(self.events) > MAX_EVENTS_KEPT:
            del self.events[:-MAX_EVENTS_KEPT]
        self.cond.notify_all()
        return stored

    def _worker_alive(self) -> bool:
        worker = self._worker
        return worker is not None and worker.is_alive()

    def _ensure_worker(self) -> None:
        with self.cond:
            if self._worker_alive():
                return
            if self._closed:
                return
            self._stop.clear()
            self.running = True
            self._worker = threading.Thread(target=self._run_worker, name="aios-web-agent", daemon=True)
            self._worker.start()

    def _run_worker(self) -> None:
        try:
            self.agent.run(on_event=self._handle_event, stop_event=self._stop)
        except Exception as exc:  # pragma: no cover - defensive
            self._handle_event({"type": "error", "message": f"agent failure: {exc}"})
        finally:
            with self.cond:
                self.running = False
                self.cond.notify_all()

    # -- events --------------------------------------------------------------
    def _handle_event(self, event: dict | None) -> None:
        event = event or {}
        kind = event.get("type", "")
        with self.cond:
            if kind == "user_message":
                # The UI records user input itself when it is submitted.
                return
            if kind == "assistant_delta":
                self.streaming += str(event.get("text", ""))
            elif kind == "assistant_message":
                text = str(event.get("text", ""))
                stream = self.streaming
                if stream:
                    if text and text.startswith(stream) and text != stream:
                        self.transcript.append({"role": "assistant", "text": text})
                    else:
                        self.transcript.append({"role": "assistant", "text": stream})
                        if text and text != stream and not stream.startswith(text):
                            self.transcript.append({"role": "assistant", "text": text})
                    self.streaming = ""
                elif text:
                    self.transcript.append({"role": "assistant", "text": text})
            elif kind == "status":
                operation = str(event.get("operation", "") or "")
                detail = str(event.get("detail", "") or "")
                if operation:
                    self.status["operation"] = operation
                self.status["detail"] = detail
                if operation:
                    self.running = True
                line = f"[status] {operation}: {detail}" if operation and detail else f"[status] {operation or detail}"
                self._log(line)
            elif kind == "plan":
                self.plan = event.get("plan") or {}
                self._log(f"[plan] {self.plan.get('os_name', 'Install plan')}")
            elif kind == "task_update":
                task = event.get("task") or {}
                tid = task.get("id")
                if tid:
                    self.tasks[str(tid)] = str(task.get("status", "unknown"))
                self._log(f"[task] {task.get('title', tid or '?')}: {task.get('status', '?')}")
            elif kind == "rotation":
                try:
                    count = int(event.get("count", self.rotations + 1))
                except (TypeError, ValueError):
                    count = self.rotations + 1
                self.rotations = max(self.rotations, count)
                self._log(f"[context] rotated (count {self.rotations})")
            elif kind == "approval_required":
                self.pending_approval = {
                    "approval_id": str(event.get("approval_id", "") or ""),
                    "question": str(event.get("question", "") or "Approval required."),
                }
                self._log(f"[approval] required id={self.pending_approval['approval_id']}")
            elif kind == "paused":
                self.paused = True
            elif kind == "resumed":
                self.paused = False
            elif kind == "done":
                if self.streaming:
                    self.transcript.append({"role": "assistant", "text": self.streaming})
                    self.streaming = ""
                self.done = True
                self._log("[done] turn complete")
            elif kind == "error":
                if self.streaming:
                    self.transcript.append({"role": "assistant", "text": self.streaming})
                    self.streaming = ""
                message = str(event.get("message", "") or "Unknown error")
                self.error = message
                self.transcript.append({"role": "error", "text": message})
                self._log(f"[error] {message}")
            self._append_event(event)

    # -- public API ------------------------------------------------------------
    def submit_message(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        with self.cond:
            self.transcript.append({"role": "user", "text": text})
            self._append_event({"type": "user_message", "text": text, "source": "local"})
            self.done = False
            self.error = ""
        try:
            self.agent.submit_user_message(text)
        except Exception as exc:
            self._handle_event({"type": "error", "message": f"could not submit message: {exc}"})
            return
        self._ensure_worker()

    def resolve_approval(self, approval_id: str, text: str) -> dict:
        with self.cond:
            pending = self.pending_approval
        if not pending:
            return {"ok": False, "error": "no pending approval"}
        if approval_id and approval_id != pending["approval_id"]:
            return {"ok": False, "error": "approval id does not match the pending request"}
        try:
            result = self.agent.resolve_approval(pending["approval_id"], text)
        except Exception as exc:
            with self.cond:
                self._log(f"[error] could not resolve approval: {exc}")
            return {"ok": False, "error": str(exc)}
        outcome = result if isinstance(result, str) and result else (
            "resolved" if result is None else str(result)
        )
        if outcome in ("not_granted", "pending"):
            with self.cond:
                self._log("[approval] response was not explicit; approval is still pending")
            return {"ok": False, "outcome": outcome, "pending": True}
        with self.cond:
            self.pending_approval = None
            self._log(f"[approval] {outcome}")
        # The agent loop returns while waiting for an approval; continue it.
        self._ensure_worker()
        return {"ok": True, "outcome": outcome}

    def pause(self) -> dict:
        try:
            self.agent.pause()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        with self.cond:
            self.paused = True
            self._log("[status] pause requested")
            self._append_event({"type": "status", "operation": "pause",
                                "detail": "Pause requested. The agent stops at the next safe checkpoint."})
        return {"ok": True, "paused": True}

    def resume(self) -> dict:
        try:
            self.agent.resume()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        with self.cond:
            self.paused = False
            self._log("[status] resumed")
            self._append_event({"type": "status", "operation": "resume", "detail": "Resumed."})
        return {"ok": True, "paused": False}

    def cancel(self) -> dict:
        try:
            self.agent.cancel()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self._stop.set()
        with self.cond:
            self.running = False
            self.pending_approval = None
            self._log("[status] cancelled")
            self._append_event({"type": "status", "operation": "cancel", "detail": "Cancelled."})
        return {"ok": True}

    def wait_events(self, since: int = 0, timeout: float = 20.0) -> dict:
        timeout = max(0.0, min(25.0, float(timeout)))
        deadline = time.monotonic() + timeout
        with self.cond:
            while not self._closed and self.seq <= since:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(remaining)
            events = [ev for ev in self.events if (ev.get("seq") or 0) > since]
            return {"events": events[:500], "last": self.seq}

    def state_snapshot(self) -> dict:
        with self.cond:
            return {
                "transcript": [dict(m) for m in self.transcript],
                "streaming": self.streaming,
                "status": dict(self.status),
                "plan": self.plan,
                "pending_approval": dict(self.pending_approval) if self.pending_approval else None,
                "tasks": dict(self.tasks),
                "rotations": self.rotations,
                "paused": bool(self.paused or getattr(self.agent, "paused", False)),
                "running": bool(self.running or self._worker_alive()),
                "done": self.done,
                "error": self.error,
                "last": self.seq,
                "logs": list(self.logs[-80:]),
            }

    def close(self) -> None:
        with self.cond:
            self._closed = True
            self.cond.notify_all()


class AIOSHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], webui: WebUI):
        super().__init__(address, _Handler)
        self.webui = webui


class _Handler(BaseHTTPRequestHandler):
    server_version = "AIOSWeb/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def ui(self) -> WebUI:
        return self.server.webui  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the terminal clean
        return

    # -- helpers ---------------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            raise ValueError("request body too large")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"invalid JSON: {exc}")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    # -- GET ----------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._send_json(self.ui.state_snapshot())
        elif path == "/api/events":
            try:
                since = int(query.get("since", ["0"])[0] or 0)
            except ValueError:
                since = 0
            try:
                timeout = float(query.get("timeout", ["20"])[0] or 20)
            except ValueError:
                timeout = 20.0
            self._send_json(self.ui.wait_events(since, timeout))
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send_json({"error": "not found"}, status=404)

    # -- POST ---------------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            payload = self._read_json()
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return

        if path == "/api/message":
            text = str(payload.get("text", "") or "")
            if not text.strip():
                self._send_json({"ok": False, "error": "text is required"}, status=400)
                return
            self.ui.submit_message(text)
            self._send_json({"ok": True})
        elif path == "/api/approve":
            result = self.ui.resolve_approval(
                str(payload.get("approval_id", "") or ""),
                str(payload.get("text", "") or ""),
            )
            self._send_json(result, status=200 if result.get("ok") else 409)
        elif path == "/api/pause":
            self._send_json(self.ui.pause())
        elif path == "/api/resume":
            self._send_json(self.ui.resume())
        elif path == "/api/cancel":
            self._send_json(self.ui.cancel())
        else:
            self._send_json({"error": "not found"}, status=404)


def create_server(agent: Any, host: str = "127.0.0.1", port: int = 8080) -> AIOSHTTPServer:
    """Create (but do not start) a web server for ``agent``.

    Pass ``port=0`` to bind an ephemeral port.  The returned server exposes
    ``.webui`` and ``.server_address``.
    """
    ui = WebUI(agent)
    return AIOSHTTPServer((host, port), ui)


def serve(agent: Any, host: str = "127.0.0.1", port: int = 8080) -> int:
    """Serve the web chat on ``host:port`` until interrupted."""
    server = create_server(agent, host, port)
    actual_host, actual_port = server.server_address[:2]
    print(f"AI OS web chat: http://{actual_host}:{actual_port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.webui.close()
        server.server_close()
    return 0


__all__ = ["INDEX_HTML", "WebUI", "AIOSHTTPServer", "create_server", "serve"]
