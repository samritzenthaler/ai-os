"""Persistent dependency-aware task graph for the continuous agent."""
from __future__ import annotations

from typing import Any

from .memory import MemoryStore
from .util import sha256_text

TERMINAL = {"done", "cancelled"}
ACTIVE = {"pending", "in_progress", "failed", "blocked", "needs_approval"}


class TaskManager:
    def __init__(self, store: MemoryStore, session_id: str, max_failures: int = 5,
                 max_same_error: int = 2):
        self.store = store
        self.session_id = session_id
        self.max_failures = max(1, int(max_failures))
        self.max_same_error = max(1, int(max_same_error))

    # -- creation ----------------------------------------------------------
    def add(self, title: str, objective: str = "", *, parent_id: str | None = None,
            requirements: list[Any] | None = None, priority: int = 5, deps: list[str] | None = None,
            verification: dict | list | None = None, status: str = "pending",
            plan: list | None = None) -> str:
        return self.store.add_task(
            self.session_id, title, objective, parent_id=parent_id, requirements=requirements,
            priority=priority, deps=deps, verification=verification, status=status, plan=plan,
        )

    def decompose(self, parent_id: str, subtasks: list[dict]) -> list[str]:
        """Create child tasks with dependencies.

        Each subtask: {title, objective?, priority?, verification?,
        depends_on?: [index | sibling title | existing task id]}.
        """
        parent = self.store.get_task(parent_id)
        if not parent:
            raise ValueError(f"unknown parent task {parent_id}")
        created: list[str] = []
        title_to_id: dict[str, str] = {}
        for spec in subtasks:
            title = str(spec.get("title", "")).strip()
            if not title:
                raise ValueError("subtask needs a title")
            tid = self.add(
                title, str(spec.get("objective", spec.get("description", ""))),
                parent_id=parent_id, requirements=spec.get("requirements", parent.get("requirements", [])),
                priority=int(spec.get("priority", parent.get("priority", 5))),
                verification=spec.get("verification"), plan=spec.get("plan"),
            )
            created.append(tid)
            title_to_id[title.lower()] = tid
        # Resolve dependencies after all siblings exist.
        for spec, tid in zip(subtasks, created):
            for dep in spec.get("depends_on", spec.get("deps", [])) or []:
                dep_id = None
                if isinstance(dep, int):
                    if 0 <= dep < len(created):
                        dep_id = created[dep]
                elif isinstance(dep, str):
                    if dep in created:
                        dep_id = dep
                    elif dep.lower() in title_to_id:
                        dep_id = title_to_id[dep.lower()]
                    elif self.store.get_task(dep):
                        dep_id = dep
                if dep_id and dep_id != tid:
                    self.store.add_dependency(tid, dep_id)
        self.store.update_task(parent_id, status="in_progress", plan=[s.get("title", "") for s in subtasks])
        return created

    # -- queries -----------------------------------------------------------
    def get(self, task_id: str) -> dict | None:
        return self.store.get_task(task_id)

    def all(self, status: str | None = None) -> list[dict]:
        return self.store.list_tasks(self.session_id, status=status)

    def children(self, parent_id: str) -> list[dict]:
        return self.store.task_children(parent_id)

    def ready(self) -> list[dict]:
        """Pending tasks whose dependencies are all done, best first."""
        tasks = self.all()
        by_id = {t["id"]: t for t in tasks}
        out = []
        for task in tasks:
            if task["status"] not in ("pending", "needs_approval"):
                continue
            if task.get("parent_id") and task["id"] not in by_id:
                continue
            deps_ok = True
            for dep in task.get("deps", []):
                dep_task = by_id.get(dep)
                if dep_task is None or dep_task["status"] != "done":
                    deps_ok = False
                    break
            if deps_ok:
                out.append(task)
        out.sort(key=lambda t: (-int(t.get("priority", 5)), int(t.get("depth", 0)), int(t.get("sort_order", 0))))
        return out

    def next_task(self) -> dict | None:
        ready = self.ready()
        return ready[0] if ready else None

    def start(self, task_id: str) -> dict:
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"unknown task {task_id}")
        self.store.update_task(task_id, status="in_progress", recovery_state={"started_at": True})
        return self.store.get_task(task_id) or task

    def ready_and_start(self) -> dict | None:
        task = self.next_task()
        if task:
            return self.start(task["id"])
        return None

    def has_open_tasks(self) -> bool:
        return any(t["status"] in ACTIVE for t in self.all())

    def open_tasks(self, limit: int = 20) -> list[dict]:
        return [t for t in self.all() if t["status"] in ACTIVE][:limit]

    def active_task(self) -> dict | None:
        for t in self.all():
            if t["status"] == "in_progress":
                return t
        return None

    def progress(self) -> dict:
        counts: dict[str, int] = {}
        for t in self.all():
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        total = sum(counts.values())
        return {"total": total, "counts": counts, "done": counts.get("done", 0),
                "open": sum(counts.get(s, 0) for s in ACTIVE)}

    # -- transitions -------------------------------------------------------
    def complete(self, task_id: str, result: str = "", verification: dict | None = None) -> None:
        fields: dict[str, Any] = {"status": "done", "result": str(result)[:4000],
                                  "recovery_state": {"completed_at": True}}
        if verification is not None:
            fields["verification"] = verification
        self.store.update_task(task_id, **fields)
        self.store.resolve_errors(self.session_id, task_id)
        self._maybe_complete_parent(task_id)

    def _maybe_complete_parent(self, task_id: str) -> None:
        task = self.store.get_task(task_id)
        if not task or not task.get("parent_id"):
            return
        parent = self.store.get_task(task["parent_id"])
        if not parent:
            return
        kids = self.store.task_children(parent["id"])
        if kids and all(k["status"] in TERMINAL for k in kids) and any(k["status"] == "done" for k in kids):
            if parent["status"] != "done":
                self.store.update_task(parent["id"], status="done", result="All subtasks finished")

    def fail(self, task_id: str, approach: str, error: str = "", *, error_signature: str = "",
             command_id: str = "", detail: str = "", repairable: bool = True) -> dict:
        """Record a failed attempt and decide whether to retry or block."""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"unknown task {task_id}")
        signature = error_signature or sha256_text((error or "unknown error").strip().lower())[:16]
        approach_hash = sha256_text((approach or "").strip().lower())
        attempts = self.store.list_attempts(task_id)
        same = [a for a in attempts if a.get("approach_hash") == approach_hash
                and a.get("error_signature") == signature and a.get("outcome") == "failed"]
        self.store.add_attempt(task_id, approach, outcome="failed", command_id=command_id,
                               error_signature=signature, detail=(detail or error)[:2000],
                               approach_hash=approach_hash)
        self.store.record_error(self.session_id, task_id, signature, (error or detail)[:2000])
        count = int(task.get("failure_count", 0)) + 1
        repeated = len(same) + 1 >= self.max_same_error
        blocked = repeated or count >= self.max_failures or not repairable
        new_status = "blocked" if blocked else "failed"
        recovery = dict(task.get("recovery_state") or {})
        recovery.update({"last_error": (error or "")[:500], "last_approach": approach[:500],
                         "blocked_reason": "repeated identical failure" if repeated else
                         ("max failures reached" if count >= self.max_failures else "")})
        self.store.update_task(task_id, status=new_status, failure_count=count, recovery_state=recovery)
        return {
            "status": new_status,
            "failure_count": count,
            "repeated": repeated,
            "blocked": blocked,
            "attempts": len(attempts) + 1,
            "prior_attempts": len(attempts),
            "error_signature": signature,
        }

    def retry(self, task_id: str) -> bool:
        task = self.store.get_task(task_id)
        if not task or task["status"] not in ("failed", "blocked", "needs_approval"):
            return False
        self.store.update_task(task_id, status="pending")
        return True

    def reopen(self, task_id: str, reason: str = "") -> None:
        task = self.store.get_task(task_id)
        if not task:
            return
        recovery = dict(task.get("recovery_state") or {})
        recovery["reopened_reason"] = reason[:500]
        self.store.update_task(task_id, status="pending", recovery_state=recovery)

    def set_status(self, task_id: str, status: str, **fields: Any) -> None:
        self.store.update_task(task_id, status=status, **fields)

    def cancel(self, task_id: str, cascade: bool = True) -> int:
        count = 0
        task = self.store.get_task(task_id)
        if not task:
            return 0
        if task["status"] not in TERMINAL:
            self.store.update_task(task_id, status="cancelled")
            count += 1
        if cascade:
            for child in self.store.task_children(task_id):
                count += self.cancel(child["id"], cascade=True)
        return count

    def cancel_all_open(self) -> int:
        count = 0
        for task in self.all():
            if task["status"] in ACTIVE:
                self.store.update_task(task["id"], status="cancelled")
                count += 1
        return count

    # -- context rendering -------------------------------------------------
    def summary(self, limit: int = 24, detailed: bool = False) -> str:
        tasks = self.all()
        if not tasks:
            return "(no tasks yet)"
        open_tasks = [t for t in tasks if t["status"] in ACTIVE]
        done_tasks = [t for t in tasks if t["status"] == "done"]
        lines: list[str] = []
        p = self.progress()
        lines.append(f"Tasks: {p['done']}/{p['total']} done, {p['open']} open.")
        rows = open_tasks + [t for t in done_tasks if t.get("parent_id") is None][:6]
        for t in rows[:limit]:
            deps = ",".join(t.get("deps", [])) or "-"
            line = f"- [{t['id']}] ({t['status']}) {t['title']}"
            if t.get("parent_id"):
                line += f" <child of {t['parent_id']}>"
            if detailed:
                if t.get("objective"):
                    line += f" | objective: {t['objective'][:300]}"
                if deps != "-":
                    line += f" | deps: {deps}"
                if t.get("result"):
                    line += f" | result: {str(t['result'])[:240]}"
                if int(t.get("failure_count", 0)) > 0:
                    line += f" | failures: {t['failure_count']}"
                attempts = self.store.list_attempts(t["id"])
                if t["status"] in ("failed", "blocked") and attempts:
                    last = attempts[-1]
                    line += f" | last failed approach: {last['approach'][:160]}"
            lines.append(line)
        return "\n".join(lines[:limit + 2])

    def state(self) -> dict:
        return {
            "session_id": self.session_id,
            "progress": self.progress(),
            "tasks": [
                {k: t.get(k) for k in ("id", "parent_id", "title", "status", "priority", "deps",
                                       "failure_count", "result")}
                for t in self.all()
            ],
        }
