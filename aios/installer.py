"""Dynamic operating system construction engine for AI OS.

Executes an :class:`~aios.types.InstallPlan` stage by stage through the
controlled command executor.  Every stage is checkpointed, verified, and
recorded in persistent memory.  Interrupted installations can be recovered
without blindly repeating destructive operations.
"""
from __future__ import annotations

import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .memory import MemoryStore
from .types import CommandResult, InstallPlan, PlannedStage, VerificationResult
from .util import canonical_command, canonical_json
from .verifier import Verifier, safe_rel

STAGE_CHECKPOINT_KIND = "install_stage"


@dataclass
class InstallRunResult:
    status: str = "failed"  # completed | needs_approval | paused | failed
    plan_id: str = ""
    stages: list[dict] = field(default_factory=list)
    verification: VerificationResult | None = None
    pending_approval_id: str = ""
    pending_stage: str = ""
    pending_command: Any = ""
    pending_question: str = ""
    error: str = ""
    completed_stage_ids: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    def to_dict(self) -> dict:
        out = {
            "status": self.status,
            "plan_id": self.plan_id,
            "stages": self.stages,
            "verification": self.verification.to_dict() if self.verification is not None else None,
            "pending_approval_id": self.pending_approval_id,
            "pending_stage": self.pending_stage,
            "pending_command": self.pending_command,
            "pending_question": self.pending_question,
            "error": self.error,
            "completed_stage_ids": list(self.completed_stage_ids),
        }
        return out


class InstallEngine:
    """Execute, verify, pause, and recover installation plans."""

    def __init__(self, store: MemoryStore, executor: Any, session_id: str, verifier: Any = None,
                 on_event: Callable[[dict], Any] | None = None, task_id: str = "",
                 approval_map: dict | None = None):
        self.store = store
        self.executor = executor
        self.session_id = session_id
        self.verifier = verifier
        self.on_event = on_event
        self.task_id = task_id
        self._paused = False
        self._approval_map: dict[str, str] = dict(approval_map or {})
        # Per-stage idempotency suffix used when recovery must re-run a stage
        # whose commands were recorded ok but whose verification now fails.
        self._key_suffix_by_stage: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Controls
    # ------------------------------------------------------------------
    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    @property
    def paused(self) -> bool:
        return self._paused

    def add_approval(self, command: str | list, approval_id: str) -> None:
        self._approval_map[canonical_command(command)] = approval_id

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def _emit(self, event_type: str, **data: Any) -> None:
        event = {"type": event_type, **data}
        try:
            self.store.add_event(self.session_id, event_type, data)
        except Exception:
            pass
        if callable(self.on_event):
            try:
                self.on_event(event)
            except Exception:
                pass

    def _emit_status(self, operation: str, detail: str, **data: Any) -> None:
        self._emit("status", operation=operation, detail=detail, **data)

    # ------------------------------------------------------------------
    # Verifier / paths
    # ------------------------------------------------------------------
    def _verifier(self, plan: InstallPlan) -> Verifier:
        if self.verifier is None:
            return Verifier(plan.target_root)
        if callable(self.verifier) and not hasattr(self.verifier, "verify"):
            return self.verifier(Path(plan.target_root))
        return self.verifier

    @staticmethod
    def _write_files(root: Path, files: dict[str, str]) -> list[str]:
        """Write generated files under target root.  Idempotent."""
        written: list[str] = []
        for rel, content in files.items():
            target = safe_rel(root, str(rel))
            if target is None:
                raise ValueError(f"refusing unsafe generated file path: {rel!r}")
            content_s = content if isinstance(content, str) else str(content)
            exists = target.is_file() and not target.is_symlink()
            if exists:
                try:
                    if target.read_text(encoding="utf-8", errors="replace") == content_s:
                        # Still make sure scripts are executable.
                        if content_s.startswith("#!") and not (target.stat().st_mode & 0o111):
                            os.chmod(target, target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                        continue
                except OSError:
                    pass
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content_s, encoding="utf-8")
            if content_s.startswith("#!"):
                os.chmod(target, target.stat().st_mode | 0o111)
            written.append(str(rel))
        return written

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    def _parent_task_id(self, plan: InstallPlan) -> str:
        return f"t_{plan.id}"

    def _stage_task_id(self, plan: InstallPlan, stage: PlannedStage) -> str:
        safe_stage = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in stage.id)
        return f"t_{plan.id}_{safe_stage}"

    def _ensure_tasks(self, plan: InstallPlan) -> tuple[str, dict[str, str]]:
        parent_id = self._parent_task_id(plan)
        parent = self.store.get_task(parent_id)
        plan_summary = [f"{s.id}: {s.title}" for s in plan.stages]
        if parent is None:
            self.store.add_task(
                self.session_id, title=f"Install {plan.os_name}",
                objective=plan.request or plan.os_name, requirements=[plan.request] if plan.request else [],
                priority=8, verification=plan.verify_checks, task_id=parent_id, status="in_progress",
                plan=plan_summary,
            )
        elif parent["status"] in ("done",):
            pass
        else:
            self.store.update_task(parent_id, status="in_progress", plan=plan_summary)
        stage_ids: dict[str, str] = {}
        previous: str | None = None
        for stage in plan.stages:
            tid = self._stage_task_id(plan, stage)
            stage_ids[stage.id] = tid
            deps = [previous] if previous else []
            existing = self.store.get_task(tid)
            if existing is None:
                self.store.add_task(
                    self.session_id, title=f"Stage: {stage.title}",
                    objective=stage.description or stage.title, parent_id=parent_id,
                    requirements=[plan.request] if plan.request else [], priority=7,
                    deps=deps, verification=stage.verify_checks, task_id=tid,
                    status="pending", plan=[canonical_command(c) for c in stage.commands],
                )
            else:
                # Keep dependency chain correct, never disturb a done stage.
                for dep in deps:
                    if dep not in (existing.get("deps") or []):
                        self.store.add_dependency(tid, dep)
            previous = tid
        return parent_id, stage_ids

    # ------------------------------------------------------------------
    # Checkpoints
    # ------------------------------------------------------------------
    def _latest_stage_checkpoints(self, plan: InstallPlan) -> dict[str, dict]:
        latest: dict[str, dict] = {}
        for cp in self.store.list_checkpoints(self.session_id, limit=1000):
            if cp.get("kind") != STAGE_CHECKPOINT_KIND:
                continue
            state = cp.get("state") or {}
            if state.get("plan_id") != plan.id:
                continue
            sid = state.get("stage_id")
            if sid and sid not in latest:
                latest[sid] = {**state, "checkpoint_id": cp.get("id"), "checkpoint_at": cp.get("created_at")}
        return latest

    def _save_stage_checkpoint(self, plan: InstallPlan, stage: PlannedStage, status: str, **extra: Any) -> dict:
        state = {
            "plan_id": plan.id,
            "stage_id": stage.id,
            "stage_title": stage.title,
            "status": status,
            "destructive": bool(stage.destructive),
            "root": plan.target_root,
            "updated_at": time.time(),
            **extra,
        }
        self.store.create_checkpoint(self.session_id, STAGE_CHECKPOINT_KIND, state,
                                     label=f"{plan.id}:{stage.id}:{status}")
        return state

    def _is_stage_done(self, latest: dict[str, dict], plan: InstallPlan, stage: PlannedStage) -> bool:
        state = latest.get(stage.id)
        if not state or state.get("status") != "done":
            return False
        if stage.verify_checks:
            vspec = stage.verify_checks
            v = self._verifier(plan).verify(vspec)
            if not v.ok:
                return False
        return True

    # ------------------------------------------------------------------
    # Result helpers
    # ------------------------------------------------------------------
    def _result(self, status: str, plan: InstallPlan, stage_reports: list[dict], completed: list[str],
                *, error: str = "", verification: VerificationResult | None = None,
                pending_approval_id: str = "", pending_stage: str = "", pending_command: Any = "",
                pending_question: str = "") -> InstallRunResult:
        return InstallRunResult(
            status=status, plan_id=plan.id, stages=stage_reports, verification=verification,
            pending_approval_id=pending_approval_id, pending_stage=pending_stage,
            pending_command=pending_command, pending_question=pending_question, error=error,
            completed_stage_ids=list(completed),
        )

    @staticmethod
    def _approval_question(result: CommandResult) -> str:
        q = getattr(result, "approval_question", "") or ""
        if not q:
            ver = result.verification if isinstance(result.verification, dict) else {}
            q = ver.get("question", "") or ""
        if not q:
            q = result.summary or "Approval is required to continue."
        return str(q)

    # ------------------------------------------------------------------
    # Main execution
    # ------------------------------------------------------------------
    def execute_plan(self, plan: InstallPlan, approval_id: str | None = None,
                     approval_command: str | None = None) -> InstallRunResult:
        """Run the plan from its first incomplete stage.

        If a destructive command needs approval, the run stops at a durable
        checkpoint and returns ``needs_approval``.  After the user approves,
        call ``execute_plan(plan, approval_id=<id>)`` again to continue.
        """
        root = Path(plan.target_root)
        self._emit_status("install_start", f"Starting installation of {plan.os_name}", plan_id=plan.id)
        parent_id, stage_task_ids = self._ensure_tasks(plan)
        self._emit("task_update", task=self.store.get_task(parent_id))
        latest = self._latest_stage_checkpoints(plan)
        completed: list[str] = [s.id for s in plan.stages if self._is_stage_done(latest, plan, s)]
        has_configure = any(s.id == "configure" for s in plan.stages)
        stage_reports: list[dict] = []

        for index, stage in enumerate(plan.stages):
            tid = stage_task_ids[stage.id]
            if stage.id in completed:
                stage_reports.append({"id": stage.id, "title": stage.title, "status": "skipped",
                                      "already_completed": True, "commands": []})
                continue

            # Pause at a safe boundary (before starting a stage).
            if self._paused:
                self._save_stage_checkpoint(plan, stage, "paused", reason="user paused before stage")
                self._emit_status("paused", f"Installation paused before stage '{stage.title}'", plan_id=plan.id, stage=stage.id)
                return self._result("paused", plan, stage_reports, completed)

            # Durable checkpoint before the stage.
            prev_state = latest.get(stage.id) or {}
            key_suffix = self._key_suffix_by_stage.get(stage.id) or str(prev_state.get("key_suffix") or "")
            self._save_stage_checkpoint(plan, stage, "started", completed_stage_ids=list(completed),
                                        key_suffix=key_suffix)
            if stage.destructive:
                self.store.create_checkpoint(
                    self.session_id, "destructive",
                    {"plan_id": plan.id, "stage_id": stage.id, "target_device": plan.target_device,
                     "root": str(root), "commands": [canonical_command(c) for c in stage.commands],
                     "started_at": time.time()},
                    label=f"{plan.id}:{stage.id}:destructive_start",
                )
            self.store.update_task(tid, status="in_progress", result="")
            self._emit("task_update", task=self.store.get_task(tid))
            self._emit_status("install_stage", f"Stage '{stage.title}' started", plan_id=plan.id, stage=stage.id)

            # Write stage and generated configuration files first (idempotent).
            files: dict[str, str] = dict(stage.files or {})
            if stage.id == "configure" or (not has_configure and index == len(plan.stages) - 1):
                for k, v in (plan.generated_files or {}).items():
                    files.setdefault(k, v)
            write_error = ""
            try:
                if files:
                    self._write_files(root, files)
            except (OSError, ValueError) as exc:
                write_error = f"could not write generated files: {exc}"

            # Which command was awaiting approval when this stage stopped?
            pending_index: int | None = None
            if approval_id:
                st = latest.get(stage.id) or {}
                if st.get("status") == "needs_approval":
                    pending_index = st.get("command_index")
            pending_cmd_text = canonical_command(approval_command) if approval_command else None

            cmd_reports: list[dict] = []
            stage_ok = not write_error
            failure: CommandResult | None = None
            failure_text = write_error
            if write_error:
                stage_ok = False

            if stage_ok:
                for ci, command in enumerate(stage.commands):
                    key = f"{plan.id}:{stage.id}:{ci}{key_suffix}"
                    cmd_text = canonical_command(command)
                    approval_for_cmd: str | None = None
                    if approval_id:
                        if pending_index is not None and ci == pending_index:
                            approval_for_cmd = approval_id
                        elif pending_command_match(pending_cmd_text, cmd_text):
                            approval_for_cmd = approval_id
                    if approval_for_cmd is None:
                        approval_for_cmd = self._approval_map.get(key) or self._approval_map.get(cmd_text)
                    kwargs: dict[str, Any] = {
                        "task_id": tid, "idempotency_key": key,
                        "target_device": plan.target_device or None,
                    }
                    if stage.destructive:
                        kwargs["operation_class"] = "destructive"
                    if approval_for_cmd:
                        kwargs["approval_id"] = approval_for_cmd
                    try:
                        result = self.executor.execute(command, **kwargs)
                    except Exception as exc:  # controller failure must not look like success
                        result = CommandResult(command=command, status="error",
                                               errors=[f"executor error: {type(exc).__name__}: {exc}"],
                                               summary=f"executor error: {type(exc).__name__}: {exc}")
                    cmd_reports.append({
                        "index": ci, "command": cmd_text, "status": result.status,
                        "command_id": result.id, "exit_code": result.exit_code,
                        "summary": result.summary, "errors": list(result.errors),
                        "warnings": list(result.warnings), "approval_id": result.approval_id,
                    })
                    if result.status == "needs_approval":
                        question = self._approval_question(result)
                        ap_id = result.approval_id
                        self._save_stage_checkpoint(
                            plan, stage, "needs_approval", approval_id=ap_id, command_index=ci,
                            command=cmd_text, question=question, completed_stage_ids=list(completed),
                            key_suffix=key_suffix,
                        )
                        self.store.update_task(tid, status="needs_approval")
                        self._emit("task_update", task=self.store.get_task(tid))
                        self._emit("approval_required", approval_id=ap_id, question=question,
                                   stage=stage.id, command=cmd_text, plan_id=plan.id,
                                   target_device=result.target_device or plan.target_device or "")
                        self._emit_status("awaiting_approval",
                                          f"Approval required before stage '{stage.title}' can continue",
                                          plan_id=plan.id, stage=stage.id, approval_id=ap_id)
                        stage_reports.append({"id": stage.id, "title": stage.title,
                                              "status": "needs_approval", "commands": cmd_reports})
                        return self._result(
                            "needs_approval", plan, stage_reports, completed,
                            pending_approval_id=ap_id, pending_stage=stage.id,
                            pending_command=cmd_text, pending_question=question,
                        )
                    if result.status != "ok":
                        stage_ok = False
                        failure = result
                        failure_text = result.summary or result.stderr_excerpt or f"command failed ({result.status})"
                        break

            # Independent verification of the stage.
            stage_verification: VerificationResult | None = None
            if stage_ok and stage.verify_checks:
                stage_verification = self._verifier(plan).verify(stage.verify_checks)
                if not stage_verification.ok:
                    stage_ok = False
                    failure_text = f"stage verification failed: {stage_verification.summary}"

            if not stage_ok:
                err_text = str(failure_text or "stage failed")
                self.store.add_attempt(
                    tid, approach=f"execute stage {stage.id}: " + "; ".join(canonical_command(c) for c in stage.commands)[:300],
                    outcome="failed", command_id=(failure.id if failure is not None else None),
                    error_signature="stage_failed", detail=err_text[:800],
                )
                self.store.record_error(self.session_id, tid, "stage_failed", err_text[:1500])
                task_result = canonical_json({
                    "stage": stage.id, "error": err_text[:500], "commands": cmd_reports,
                    "verification": stage_verification.to_dict() if stage_verification else None,
                })
                self.store.update_task(tid, status="failed", result=task_result)
                self.store.update_task(parent_id, status="failed", result=canonical_json({
                    "stage": stage.id, "error": err_text[:500],
                }))
                self._save_stage_checkpoint(plan, stage, "failed", error=err_text[:500],
                                            command_results=cmd_reports, key_suffix=key_suffix,
                                            verification=stage_verification.to_dict() if stage_verification else None)
                self._emit("task_update", task=self.store.get_task(tid))
                self._emit("task_update", task=self.store.get_task(parent_id))
                self._emit_status("stage_failed", f"Stage '{stage.title}' failed: {err_text[:300]}",
                                  plan_id=plan.id, stage=stage.id, error=err_text[:500])
                stage_reports.append({
                    "id": stage.id, "title": stage.title, "status": "failed", "commands": cmd_reports,
                    "verification": stage_verification.to_dict() if stage_verification else None,
                    "error": err_text,
                })
                return self._result("failed", plan, stage_reports, completed, error=err_text,
                                    verification=stage_verification)

            # Stage success: checkpoint and task update.
            completed.append(stage.id)
            latest[stage.id] = self._save_stage_checkpoint(
                plan, stage, "done",
                command_results=[{"index": c["index"], "status": c["status"], "command_id": c["command_id"]}
                                 for c in cmd_reports],
                verification=stage_verification.to_dict() if stage_verification else None,
                key_suffix=key_suffix,
            )
            self.store.update_task(
                tid, status="done",
                result=canonical_json({
                    "stage": stage.id, "commands_ok": len(cmd_reports),
                    "verification": stage_verification.summary if stage_verification else "no stage checks",
                }),
                verification=stage_verification.to_dict() if stage_verification else {},
            )
            self._emit("task_update", task=self.store.get_task(tid))
            stage_reports.append({
                "id": stage.id, "title": stage.title, "status": "done", "commands": cmd_reports,
                "verification": stage_verification.to_dict() if stage_verification else None,
            })
            self._emit_status("stage_done", f"Stage '{stage.title}' completed", plan_id=plan.id,
                              stage=stage.id, completed_stages=len(completed), total_stages=len(plan.stages))

        # Final installation verification.
        final_v = self._verifier(plan).verify(plan.verify_checks)
        self._emit("verification", verification=final_v.to_dict(), plan_id=plan.id)
        if final_v.ok:
            self.store.update_task(parent_id, status="done", result=final_v.summary,
                                   verification=final_v.to_dict())
            self.store.create_checkpoint(
                self.session_id, "install_complete",
                {"plan_id": plan.id, "os_name": plan.os_name, "root": str(root),
                 "completed_stage_ids": completed, "verification": final_v.summary},
                label=f"{plan.id}:complete",
            )
            self._emit("task_update", task=self.store.get_task(parent_id))
            self._emit_status("install_complete",
                              f"Installation of {plan.os_name} completed and verified ({final_v.summary})",
                              plan_id=plan.id, os_name=plan.os_name, verification=final_v.to_dict())
            return self._result("completed", plan, stage_reports, completed, verification=final_v)

        failed_names = [c.name for c in final_v.checks if c.critical and not c.ok]
        err_text = f"final verification failed: {final_v.summary}"
        self.store.update_task(parent_id, status="failed", result=err_text[:500],
                               verification=final_v.to_dict())
        self.store.record_error(self.session_id, parent_id, "install_verification_failed",
                                "; ".join(f"{c.name}: {c.detail}" for c in final_v.checks if c.critical and not c.ok)[:1500])
        self.store.create_checkpoint(
            self.session_id, "install_verification_failed",
            {"plan_id": plan.id, "verification": final_v.summary, "failed_checks": failed_names},
            label=f"{plan.id}:verify_failed",
        )
        self._emit("task_update", task=self.store.get_task(parent_id))
        self._emit_status("install_failed", f"Final verification failed: {final_v.summary}",
                          plan_id=plan.id, failed_checks=failed_names)
        return self._result("failed", plan, stage_reports, completed, error=err_text, verification=final_v)

    # ------------------------------------------------------------------
    # Crash / interruption recovery
    # ------------------------------------------------------------------
    def recover(self, plan: InstallPlan, approval_id: str | None = None) -> InstallRunResult:
        """Inspect actual state after a crash and continue safely.

        * Completed stages are skipped only when their verification passes.
        * Non-destructive interrupted commands are safely retried (idempotent
          keys replay commands that already succeeded).
        * Destructive stages with interrupted commands are never retried
          blindly: the run stops and asks for inspection / fresh approval.
        """
        root = Path(plan.target_root)
        self._emit_status("recovery", f"Inspecting installation state for {plan.os_name}", plan_id=plan.id)

        interrupted: list[dict] = []
        if hasattr(self.executor, "recover_interrupted"):
            try:
                interrupted = self.executor.recover_interrupted(self.session_id) or []
            except Exception:
                interrupted = []

        parent_id, stage_task_ids = self._ensure_tasks(plan)
        latest = self._latest_stage_checkpoints(plan)
        completed: list[str] = []
        blockers: list[str] = []
        inspected: dict[str, dict] = {}
        root_exists = root.exists()
        recovery_seq = 1 + sum(
            1 for cp in self.store.list_checkpoints(self.session_id, limit=1000)
            if cp.get("kind") == "recovery" and (cp.get("state") or {}).get("plan_id") == plan.id
        )

        if not root_exists and latest:
            done_before = [sid for sid, st in latest.items() if st.get("status") == "done"]
            destructive_before = [sid for sid, st in latest.items()
                                  if st.get("destructive") and st.get("status") not in (None, "pending")]
            if done_before or destructive_before:
                blockers.append(
                    f"target root {root} does not exist (is the target filesystem mounted?); "
                    "mount it, inspect the installation, then retry recovery"
                )

        if root_exists:
            for stage in plan.stages:
                tid = stage_task_ids[stage.id]
                st = latest.get(stage.id) or {}
                status = st.get("status")
                stage_done = status == "done"
                verify_detail: str | None = None
                if stage_done:
                    if stage.verify_checks:
                        v = self._verifier(plan).verify(stage.verify_checks)
                        verify_detail = v.summary
                        if not v.ok:
                            stage_done = False
                            if stage.destructive:
                                blockers.append(
                                    f"destructive stage '{stage.id}' is recorded done but verification fails: {v.summary}"
                                )
                            else:
                                suffix = f":rr{recovery_seq}"
                                self._key_suffix_by_stage[stage.id] = suffix
                                latest[stage.id] = self._save_stage_checkpoint(
                                    plan, stage, "needs_rerun",
                                    reason="verification failed during recovery: " + v.summary,
                                    key_suffix=suffix,
                                )
                    else:
                        # No stage checks: confirm the root still looks like a target.
                        verify_detail = "no stage checks; checkpoint accepted"
                inspected[stage.id] = {"checkpoint_status": status, "verified_done": stage_done,
                                       "verification": verify_detail}
                if stage_done:
                    completed.append(stage.id)
                    continue
                # Commands of this stage that were left running/interrupted/unknown.
                cmds = self.store.list_commands(session_id=self.session_id, task_id=tid, limit=1000)
                open_cmds = [c for c in cmds if c.get("status") in ("running", "interrupted", "unknown", "needs_inspection")]
                if open_cmds:
                    inspected[stage.id]["interrupted_commands"] = [c["id"] for c in open_cmds]
                    if stage.destructive:
                        blockers.append(
                            f"destructive stage '{stage.id}' has interrupted or unverified commands "
                            f"({', '.join(c['id'] for c in open_cmds[:3])}); inspect the device before retrying"
                        )
                        latest[stage.id] = self._save_stage_checkpoint(
                            plan, stage, "needs_inspection",
                            interrupted_commands=[c["id"] for c in open_cmds],
                            reason="interrupted destructive command; not retried automatically",
                        )
                        self.store.update_task(tid, status="blocked",
                                               result="needs inspection after interruption")
                        self._emit("task_update", task=self.store.get_task(tid))
                # non-destructive interrupted commands are retried by execute_plan;
                # idempotency replays commands that already completed successfully.

        self.store.create_checkpoint(
            self.session_id, "recovery",
            {"plan_id": plan.id, "root_exists": root_exists, "completed_stage_ids": list(completed),
             "inspected": inspected, "blockers": list(blockers),
             "interrupted_commands": [c.get("id") for c in interrupted]},
            label=f"{plan.id}:recovery",
        )

        if blockers:
            self.store.update_task(parent_id, status="failed",
                                   result=("recovery blocked: " + "; ".join(blockers))[:500])
            self._emit("task_update", task=self.store.get_task(parent_id))
            self._emit_status("recovery_blocked", "; ".join(blockers), plan_id=plan.id,
                              completed_stage_ids=list(completed))
            stage_reports = [
                {"id": sid, "status": "needs_inspection"} for sid in sorted(latest)
                if (latest[sid] or {}).get("status") == "needs_inspection"
            ]
            return self._result("failed", plan, stage_reports, completed,
                                error="; ".join(blockers))

        self._emit_status("recovery_complete",
                          f"Recovery inspection finished: {len(completed)}/{len(plan.stages)} stages verified complete; continuing",
                          plan_id=plan.id, completed_stages=len(completed), total_stages=len(plan.stages))
        return self.execute_plan(plan, approval_id=approval_id)


def pending_command_match(pending_text: str | None, command_text: str) -> bool:
    """True when a caller-supplied approval target matches this command."""
    if not pending_text:
        return False
    return " ".join(pending_text.split()) == " ".join(command_text.split())


__all__ = ["InstallEngine", "InstallRunResult", "pending_command_match", "STAGE_CHECKPOINT_KIND"]
