"""Context management: dynamic token budgeting and proactive context rotation.

Finite model context must not impose a finite agent session.  This module
builds a bounded prompt from persistent memory and decides when to rotate.
During a rotation the detailed conversation is archived (never deleted), a
durable checkpoint is stored, and a fresh context is reconstructed from
structured state: verbatim requirements, task graph, decisions, facts and
retrieved memories.  The inference backend stays loaded.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .memory import MemoryStore
from .prompts import build_system_prompt
from .tasks import TaskManager
from .tokenizer import TokenCounter
from .util import clip, canonical_json, sha256_text

RETRIEVAL_KINDS = ["decision", "fact", "attempt", "error", "command", "document", "source"]
HISTORY_KINDS = ["chat", "tool_call", "tool_result", "note"]


@dataclass
class ContextBundle:
    messages: list[dict] = field(default_factory=list)
    tokens: int = 0
    limits: dict = field(default_factory=dict)
    rotation_recommended: bool = False
    sections: list[str] = field(default_factory=list)
    retrieval_query: str = ""
    archived_dropped: int = 0


class ContextManager:
    def __init__(self, store: MemoryStore, session_id: str, tokenizer: TokenCounter | None = None,
                 context_size: int = 4096, reserve_output: int = 640, safety_margin: float = 0.08,
                 rotation_trigger: float = 0.72, max_recent_messages: int = 24,
                 max_retrieval: int = 5, max_message_chars: int = 2600):
        self.store = store
        self.session_id = session_id
        self.tokenizer = tokenizer or TokenCounter()
        self.context_size = max(512, int(context_size))
        self.reserve_output = max(64, int(reserve_output))
        self.safety_margin = min(0.4, max(0.0, float(safety_margin)))
        self.rotation_trigger = min(0.95, max(0.35, float(rotation_trigger)))
        self.max_recent_messages = max(1, int(max_recent_messages))
        self.max_retrieval = max(0, int(max_retrieval))
        self.max_message_chars = max(200, int(max_message_chars))
        self.tasks = TaskManager(store, session_id)

    # -- budget ------------------------------------------------------------
    def limits(self) -> dict:
        margin = int(self.context_size * self.safety_margin)
        usable = max(256, self.context_size - self.reserve_output - margin)
        trigger = max(200, int(usable * self.rotation_trigger))
        return {
            "context_size": self.context_size,
            "reserve_output": self.reserve_output,
            "safety_margin": self.safety_margin,
            "usable": usable,
            "trigger": trigger,
            "rotation_trigger": self.rotation_trigger,
        }

    def count(self, messages: list[dict]) -> int:
        return self.tokenizer.count_messages(messages)

    def should_rotate(self, messages: list[dict], output_tokens: int = 0) -> bool:
        lim = self.limits()
        return (self.count(messages) + max(0, output_tokens)) >= lim["trigger"]

    def rotation_count(self) -> int:
        value = self.store.get_fact(self.session_id, "context_rotations", 0)
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    # -- history -----------------------------------------------------------
    def _history(self) -> tuple[list[dict], int]:
        rows = self.store.recent_messages(self.session_id, limit=self.max_recent_messages,
                                          include_archived=False, kinds=HISTORY_KINDS)
        history: list[dict] = []
        for row in rows:
            role = row["role"]
            if role == "tool":
                role = "user"
            if role not in ("user", "assistant", "system"):
                role = "user"
            content = row["content"]
            if len(content) > self.max_message_chars:
                content = clip(content, self.max_message_chars)
            history.append({"role": role, "content": content, "_id": row["id"],
                            "_archived": bool(row.get("archived"))})
        archived_added = 0
        if len([m for m in history if m["_id"] > 0 and not m["_archived"]]) < 2:
            # After a rotation, keep a short recap of the last archived exchange.
            archived_rows = self.store.recent_messages(
                self.session_id, limit=4, include_archived=True, kinds=["chat"])
            recap: list[dict] = []
            for row in archived_rows:
                if row["role"] not in ("user", "assistant"):
                    continue
                if any(h["_id"] == row["id"] for h in history):
                    continue
                recap.append({"role": row["role"], "content": clip(row["content"], 900),
                              "_id": row["id"], "_archived": True})
            history = recap[-2:] + history
            archived_added = len(recap[-2:])
        return history, archived_added

    # -- state -------------------------------------------------------------
    def _format_requirements(self, max_chars: int = 4000) -> str:
        reqs = self.store.list_requirements(self.session_id, status="active")
        if not reqs:
            return "(none recorded yet)"
        lines = []
        used = 0
        for r in reqs:
            line = f"- (requirement #{r['id']}) {r['text']}"
            if used + len(line) > max_chars:
                lines.append(f"- ... and {len(reqs) - len(lines)} more requirements (see memory)")
                break
            lines.append(line)
            used += len(line)
        return "\n".join(lines)

    def _format_decisions(self, limit: int = 8) -> str:
        decs = self.store.list_decisions(self.session_id, limit=limit)
        if not decs:
            return ""
        lines = []
        for d in reversed(decs):
            text = f"{d['topic']}: {d['decision']}"
            if d.get("rationale"):
                text += f" ({d['rationale'][:100]})"
            lines.append("- " + text[:260])
        return "\n".join(lines)

    def _format_facts(self, limit_chars: int = 1000) -> str:
        facts = self.store.list_facts(self.session_id)
        lines = []
        used = 0
        skip = {"context_rotations", "user_request", "plan"}
        for key in sorted(facts):
            if key in skip:
                continue
            value = facts[key]
            text = value if isinstance(value, str) else canonical_json(value)
            line = f"- {key}: {clip(text, 180)}"
            if used + len(line) > limit_chars:
                break
            lines.append(line)
            used += len(line)
        return "\n".join(lines)

    def _format_commands(self, limit: int = 3, max_each: int = 220) -> str:
        cmds = self.store.list_commands(self.session_id, limit=limit)
        lines = []
        for c in cmds:
            summary = c.get("summary") or {}
            errs = summary.get("errors") or []
            detail = errs[0] if errs else summary.get("summary", "")
            line = f"- {c['id']} [{c['status']}] {clip(c['command'], 100)} -> {clip(str(detail), max_each)}"
            lines.append(line)
        return "\n".join(lines)

    def _format_errors(self, limit: int = 3) -> str:
        errs = self.store.list_errors(self.session_id, unresolved_only=True)[-limit:]
        if not errs:
            return ""
        return "\n".join(f"- {clip(e['signature'], 120)}: {clip(e['detail'], 160)}" for e in errs)

    def _retrieve(self, query: str) -> list[str]:
        if not query or self.max_retrieval <= 0:
            return []
        hits = self.store.search(self.session_id, query, kinds=RETRIEVAL_KINDS, limit=self.max_retrieval)
        lines = []
        seen = set()
        for hit in hits:
            snippet = (hit.get("snippet") or "").replace("<<", "").replace(">>", "").replace("\n", " ")
            snippet = " ".join(snippet.split())[:220]
            dedup = (hit["kind"], snippet[:80])
            if dedup in seen or not snippet:
                continue
            seen.add(dedup)
            lines.append(f"- [{hit['kind']}:{hit['ref_id']}] {snippet}")
        return lines

    def _state_text(self, *, goal: str, current_task: dict | None, plan_summary: str,
                    pending_approval: dict | None, extra_notes: list[str], retrieval: list[str],
                    compact: bool = False, rotation_count: int | None = None) -> str:
        sections: list[str] = []
        sections.append("== PERSISTENT STATE (maintained by the orchestrator; survives context rotation) ==")
        reqs = self._format_requirements(1800 if compact else 4000)
        sections.append("CONFIRMED USER REQUIREMENTS (verbatim, never discard):\n" + reqs)
        if goal:
            sections.append("PRIMARY GOAL: " + clip(goal, 500))
        if current_task:
            sections.append(
                "CURRENT TASK:\n"
                f"- id: {current_task['id']} | status: {current_task['status']} | title: {current_task['title']}\n"
                f"- objective: {clip(current_task.get('objective', ''), 500)}\n"
                f"- attempts so far: {len(self.store.list_attempts(current_task['id']))}"
            )
        tasks_text = self.tasks.summary(limit=8 if compact else 20, detailed=not compact)
        sections.append("TASK GRAPH:\n" + tasks_text)
        if plan_summary:
            sections.append("CURRENT PLAN:\n" + clip(plan_summary, 400 if compact else 1000))
        dec = self._format_decisions(3 if compact else 8)
        if dec:
            sections.append("RECENT DECISIONS:\n" + dec)
        if not compact:
            facts = self._format_facts(600 if compact else 1000)
            if facts:
                sections.append("VERIFIED FACTS:\n" + facts)
        cmds = self._format_commands(limit=2 if compact else 3, max_each=140 if compact else 220)
        if cmds:
            sections.append("RECENT COMMAND RESULTS (full logs are archived):\n" + cmds)
        errs = self._format_errors(limit=2 if compact else 3)
        if errs:
            sections.append("UNRESOLVED ERRORS:\n" + errs)
        if pending_approval:
            sections.append(
                "PENDING APPROVAL (waiting for explicit user answer):\n"
                f"- approval id: {pending_approval.get('id')}\n"
                f"- action: {clip(str(pending_approval.get('operation')), 300)}\n"
                f"- consequences: {clip(str(pending_approval.get('consequences', '')), 400)}"
            )
        if retrieval:
            sections.append("RELEVANT MEMORIES (retrieved from persistent memory):\n" + "\n".join(retrieval))
        if extra_notes:
            sections.append("ORCHESTRATOR NOTES:\n" + "\n".join("- " + n for n in extra_notes))
        rc = self.rotation_count() if rotation_count is None else rotation_count
        if rc:
            sections.append(
                f"CONTINUITY: {rc} context rotation(s) have occurred in this session. All earlier messages, "
                "requirements and command logs are preserved in persistent memory. Use memory_search or read_log "
                "when you need details. The conversation is ONE continuous session."
            )
        return "\n\n".join(sections)

    # -- build -------------------------------------------------------------
    def build_context(self, *, goal: str = "", current_task: dict | None = None,
                      plan_summary: str = "", tools_text: str = "",
                      pending_approval: dict | None = None,
                      extra_notes: list[str] | None = None,
                      retrieval_query: str = "", skip_retrieval: bool = False) -> ContextBundle:
        lim = self.limits()
        notes = list(extra_notes or [])
        system = {"role": "system", "content": build_system_prompt(tools_text, goal=goal)}
        system_tokens = self.tokenizer.count_messages([system])

        if not retrieval_query:
            query_parts = [goal]
            if current_task:
                query_parts.append(current_task.get("title", ""))
                query_parts.append(current_task.get("objective", ""))
            last_user = self.store.recent_messages(self.session_id, limit=1, include_archived=True,
                                                   kinds=["chat"])
            if last_user and last_user[0]["role"] == "user":
                query_parts.append(last_user[0]["content"][:400])
            retrieval_query = " ".join(p for p in query_parts if p).strip()
        retrieval = [] if skip_retrieval else self._retrieve(retrieval_query)

        # Build the state message, compacting if needed so that mandatory
        # content (requirements + tasks) always fits inside the trigger.
        state_text = ""
        compact = False
        for compact in (False, True):
            for retry in range(2):
                state = {"role": "user", "content": self._state_text(
                    goal=goal, current_task=current_task, plan_summary=plan_summary,
                    pending_approval=pending_approval, extra_notes=notes, retrieval=retrieval,
                    compact=compact)}
                mandatory = self.tokenizer.count_messages([system, state])
                if mandatory <= lim["trigger"]:
                    state_text = state["content"]
                    break
                if retrieval:
                    retrieval = []
                    continue
                compact = True
            if state_text:
                break
        if not state_text:
            # Extreme case: context window very small. Keep only requirements.
            reqs = self._format_requirements(900)
            state_text = ("== PERSISTENT STATE ==\nREQUIREMENTS:\n" + reqs)
            state = {"role": "user", "content": state_text}
        messages = [system, {"role": "user", "content": state_text}]

        remaining = max(0, lim["trigger"] - self.tokenizer.count_messages(messages))
        history, archived_recap = self._history()
        kept: list[dict] = []
        dropped_unarchived: list[int] = []
        for msg in reversed(history):
            item = {"role": msg["role"], "content": msg["content"]}
            cost = self.tokenizer.count_messages([item])
            if cost <= remaining and len(kept) < self.max_recent_messages:
                kept.append(item)
                remaining -= cost
            elif not msg["_archived"]:
                dropped_unarchived.append(msg["_id"])
        kept.reverse()
        messages.extend(kept)

        tokens = self.tokenizer.count_messages(messages)
        rot = bool(dropped_unarchived) or tokens >= lim["trigger"]
        if rot and dropped_unarchived:
            notes.append(f"{len(dropped_unarchived)} older messages archived before rotation")
        sections = ["system", "state"]
        if kept:
            sections.append("history")
        if retrieval:
            sections.append("retrieval")
        bundle = ContextBundle(
            messages=messages, tokens=tokens, limits=lim, rotation_recommended=rot,
            sections=sections, retrieval_query=retrieval_query,
            archived_dropped=len(dropped_unarchived),
        )
        bundle._dropped_ids = dropped_unarchived  # type: ignore[attr-defined]
        return bundle

    # -- rotation ----------------------------------------------------------
    def rotate(self, *, current_task: dict | None = None, plan_summary: str = "",
               reason: str = "context budget reached") -> dict:
        """Archive detailed context, checkpoint state, and prepare to rebuild."""
        lim = self.limits()
        count = self.rotation_count()
        reqs = self.store.list_requirements(self.session_id, status="active")
        last_messages = self.store.recent_messages(self.session_id, limit=6, include_archived=False)
        state = {
            "reason": reason,
            "limits": lim,
            "rotation_number": count + 1,
            "requirements": [{"id": r["id"], "text": r["text"]} for r in reqs],
            "tasks": self.tasks.state(),
            "current_task": current_task,
            "plan_summary": clip(plan_summary, 1500),
            "recent_message_ids": [m["id"] for m in last_messages],
            "recent_command_ids": [c["id"] for c in self.store.list_commands(self.session_id, limit=5)],
            "approvals_pending": [a["id"] for a in self.store.list_approvals(self.session_id, status="pending")],
            "archived_at": __import__("time").time(),
        }
        self.store.create_checkpoint(self.session_id, "rotation", state, label=f"context-rotation-{count + 1}")
        archived = self.store.archive_messages(self.session_id)
        self.store.set_fact(self.session_id, "context_rotations", count + 1, source="context_manager", verified=True)
        self.store.add_event(self.session_id, "rotation", {
            "count": count + 1, "reason": reason, "archived_messages": archived,
            "trigger_tokens": lim["trigger"], "context_size": lim["context_size"],
        })
        return {
            "count": count + 1,
            "archived_messages": archived,
            "estimate_tokens": self.tokenizer.count_messages(self.store_recent_for_estimate()),
            "fresh_capacity": lim["usable"],
            "requirements": len(reqs),
            "messages_before": last_messages,
        }

    def store_recent_for_estimate(self) -> list[dict]:
        rows = self.store.recent_messages(self.session_id, limit=2, include_archived=True)
        return [{"role": r["role"] if r["role"] != "tool" else "user", "content": clip(r["content"], 600)}
                for r in rows]

    def archive_dropped(self, bundle: ContextBundle) -> int:
        ids = list(getattr(bundle, "_dropped_ids", []) or [])
        if not ids:
            return 0
        count = 0
        for mid in ids:
            row = self.store.get_message(mid)
            if row and not row.get("archived"):
                self.store.mark_message(mid, archived=1)
                count += 1
        return count


# --------------------------------------------------------------------------
# Command output compression for model context
# --------------------------------------------------------------------------
def command_observation(result: Any, max_chars: int = 1800) -> str:
    """Compact, structured command result for the model context.

    The complete output stays in the archived log; only the summary enters the
    context window.
    """
    def get(name: str, default: Any = None) -> Any:
        if isinstance(result, dict):
            return result.get(name, default)
        return getattr(result, name, default)

    cmd = get("command", "")
    status = get("status", "error")
    exit_code = get("exit_code")
    duration = get("duration_s", 0) or 0
    log_path = get("log_path", "")
    errors = get("errors") or []
    warnings = get("warnings") or []
    stdout_exc = get("stdout_excerpt", "") or ""
    stderr_exc = get("stderr_excerpt", "") or ""
    summary = get("summary", "") or ""
    verified = get("verified", None)
    cid = get("id", "")
    lines = [f"[command result {cid}] status={status} exit={exit_code} duration={float(duration):.2f}s"]
    lines.append(f"command: {clip(canonical_json(cmd) if isinstance(cmd, (list, tuple)) else str(cmd), 300)}")
    if log_path:
        lines.append(f"full_log: {log_path}")
    if verified is not None:
        lines.append(f"verified: {verified}")
    if summary:
        lines.append(f"summary: {clip(str(summary), 300)}")
    if errors:
        lines.append("errors: " + " | ".join(clip(str(e), 160) for e in errors[:5]))
    if warnings:
        lines.append("warnings: " + " | ".join(clip(str(w), 120) for w in warnings[:4]))
    if stdout_exc:
        lines.append("stdout_excerpt: " + clip(stdout_exc, 600))
    if stderr_exc:
        lines.append("stderr_excerpt: " + clip(stderr_exc, 400))
    out = "\n".join(lines)
    return clip(out, max_chars)


def plan_summary_short(plan: Any, max_chars: int = 900) -> str:
    if not plan:
        return ""
    if isinstance(plan, str):
        return clip(plan, max_chars)
    if isinstance(plan, dict):
        stages = plan.get("stages") or []
        stage_names = [s.get("id", "?") if isinstance(s, dict) else str(s) for s in stages]
        parts = [
            f"os_name={plan.get('os_name', '')}",
            f"id={plan.get('id', '')}",
            f"strategy={plan.get('strategy', '')} base={plan.get('base', '')} mode={plan.get('mode', '')}",
            f"target={plan.get('target_device') or plan.get('target_root', '')}",
            f"components={', '.join(plan.get('components', [])[:25])}",
            f"stages={', '.join(stage_names)}",
        ]
        est = plan.get("estimates") or {}
        if est:
            parts.append(
                f"estimates(estimate only): download~{est.get('download_mb', '?')}MB, "
                f"installed~{est.get('installed_mb', '?')}MB, "
                f"time~{est.get('minutes_min', '?')}-{est.get('minutes_max', '?')}min"
            )
        return clip(" | ".join(parts), max_chars)
    text = json.dumps(plan, default=str)
    return clip(text, max_chars)
