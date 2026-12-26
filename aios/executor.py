"""Controlled command execution for AI OS.

The executor separates AI reasoning from privileged execution.  It captures
and archives complete command output, gives the agent compact structured
summaries, enforces approvals bound to exact operations, records every
command in persistent memory, and supports crash recovery without blindly
repeating dangerous operations.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .memory import MemoryStore
from .paths import logs_dir as default_logs_dir
from .policy import PolicyEngine, compute_operation_hash, resolve_user_approval  # noqa: F401
from .types import CommandResult
from .util import canonical_command, canonical_json, clip, sha256_text

DEFAULT_TIMEOUT = 300
MAX_EXCERPT_CHARS = 1800
MAX_SUMMARY_EXCERPT = 3500
MAX_SCAN_BYTES = 16 * 1024 * 1024
MAX_ERRORS = 8
MAX_WARNINGS = 8
MAX_ERROR_CHARS = 240

_ERROR_PATTERNS = [re.compile(p, re.IGNORECASE) for p in (
    r"\berror\b",
    r"\bfailed\b",
    r"\bfailure\b",
    r"\bfatal\b",
    r"^E: ",
    r"\bcannot\b",
    r"\bcan't\b",
    r"\bcan not\b",
    r"no such file",
    r"permission denied",
    r"operation not permitted",
    r"Traceback \(most recent call last\)",
    r"\bunable to\b",
    r"\bdenied\b",
    r"not found",
    r"unrecognized",
    r"invalid option",
    r"segmentation fault",
    r"out of memory",
    r"read-only file system",
    r"no space left",
    r"\bconflict\b",
    r"\bdependency problems\b",
    r"could not",
    r"cannot open",
    r"\b404\b",
    r"\b500\b",
    r"connection refused",
    r"timed out",
)]
_WARNING_PATTERNS = [re.compile(p, re.IGNORECASE) for p in (
    r"\bwarning\b",
    r"^W: ",
    r"\bdeprecat",
    r"\bobsolete\b",
    r"\bnot recommended\b",
)]


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
class SubprocessRunner:
    """Run a command as a real subprocess with its own process group."""

    def run(self, command: Any, *, shell: bool = False, cwd: str | None = None,
            env: dict | None = None, timeout: float | None = None,
            stdout_path: str | None = None, stderr_path: str | None = None,
            stdin_data: bytes | None = None) -> tuple[int | None, bool]:
        if shell:
            if isinstance(command, (list, tuple)):
                argv: Any = ["/bin/sh", "-c", shlex.join(str(c) for c in command)]
            else:
                argv = ["/bin/sh", "-c", str(command)]
        elif isinstance(command, str):
            argv = shlex.split(command)
        else:
            argv = [str(c) for c in command]
        if not argv:
            return 127, False
        out_fh = open(stdout_path, "wb") if stdout_path else subprocess.PIPE
        err_fh = open(stderr_path, "wb") if stderr_path else subprocess.PIPE
        proc = None
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd or None,
                env=env,
                stdin=subprocess.DEVNULL if stdin_data is None else subprocess.PIPE,
                stdout=out_fh,
                stderr=err_fh,
                start_new_session=(os.name == "posix"),
            )
            if stdin_data is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_data)
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
            try:
                rc = proc.wait(timeout=timeout)
                if out_fh is subprocess.PIPE or err_fh is subprocess.PIPE:
                    proc.communicate()
                return rc, False
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    if os.name == "posix":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                return None, timed_out
        finally:
            for fh in (out_fh, err_fh):
                if hasattr(fh, "close"):
                    try:
                        fh.close()
                    except OSError:
                        pass


# ---------------------------------------------------------------------------
# Output handling helpers
# ---------------------------------------------------------------------------
def _normalize_command(command: Any, shell: bool | None) -> tuple[Any, bool]:
    if isinstance(command, (list, tuple)):
        argv = [str(c) for c in command]
        if shell:
            return shlex.join(argv), True
        return argv, False
    text = str(command)
    if shell is False:
        try:
            return shlex.split(text), False
        except ValueError:
            return text, True
    return text, True


def _read_excerpt(path: Path, limit: int = MAX_EXCERPT_CHARS) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size <= limit:
        try:
            return path.read_bytes().decode("utf-8", "replace")
        except OSError:
            return ""
    head_len = limit * 2 // 3
    tail_len = limit - head_len
    try:
        with open(path, "rb") as fh:
            head = fh.read(head_len)
            fh.seek(max(0, size - tail_len))
            tail = fh.read(tail_len)
    except OSError:
        return ""
    omitted = max(0, size - len(head) - len(tail))
    return (
        head.decode("utf-8", "replace")
        + f"\n...[{omitted} bytes omitted; full output in log]...\n"
        + tail.decode("utf-8", "replace")
    )


def _count_lines_bytes(path: Path) -> tuple[int, int]:
    try:
        size = path.stat().st_size
    except OSError:
        return 0, 0
    lines = 0
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                lines += chunk.count(b"\n")
    except OSError:
        return 0, size
    return lines, size


def _iter_lines(path: Path, cap_bytes: int = MAX_SCAN_BYTES):
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size == 0:
        return
    try:
        with open(path, "rb") as fh:
            if size <= cap_bytes:
                data = fh.read()
            else:
                half = cap_bytes // 2
                head = fh.read(half)
                fh.seek(size - half)
                tail = fh.read(half)
                data = head + b"\n...\n" + tail
    except OSError:
        return
    for line in data.decode("utf-8", "replace").splitlines():
        yield line


def _scan_output(paths: list[Path]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    for path in paths:
        if len(errors) >= MAX_ERRORS and len(warnings) >= MAX_WARNINGS:
            break
        for raw in _iter_lines(path):
            line = raw.strip()
            if not line:
                continue
            short = line[:MAX_ERROR_CHARS]
            if any(p.search(line) for p in _ERROR_PATTERNS):
                if len(errors) < MAX_ERRORS and short not in errors:
                    errors.append(short)
            elif any(p.search(line) for p in _WARNING_PATTERNS):
                if len(warnings) < MAX_WARNINGS and short not in warnings:
                    warnings.append(short)
    return errors, warnings


def _compose_log(log_path: Path, stdout_path: Path, stderr_path: Path, header: str) -> None:
    with open(log_path, "wb") as out:
        out.write((header.rstrip("\n") + "\n").encode("utf-8", "replace"))
        out.write(b"\n===== stdout =====\n")
        if stdout_path.exists():
            with open(stdout_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
        out.write(b"\n===== stderr =====\n")
        if stderr_path.exists():
            with open(stderr_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
        out.write(b"\n===== end =====\n")


def _summary_line(command_any: Any, status: str, exit_code: int | None, duration: float,
                  errors: list[str], warnings: list[str]) -> str:
    cmd_text = canonical_command(command_any)
    if len(cmd_text) > 100:
        cmd_text = cmd_text[:97] + "..."
    parts = [f"{cmd_text} -> {status}"]
    if exit_code is not None:
        parts.append(f"exit {exit_code}")
    parts.append(f"{duration:.2f}s")
    if errors:
        parts.append(f"error: {errors[0][:140]}")
    elif warnings:
        parts.append(f"warning: {warnings[0][:140]}")
    return ", ".join(parts)


def build_approval_question(approval: dict | None) -> str:
    """Build the natural-language confirmation shown to the user."""
    if not approval:
        return "APPROVAL REQUIRED for a sensitive operation. Reply 'yes' to approve or 'no' to cancel."
    op = approval.get("operation") or {}
    if isinstance(op, str):
        try:
            op = json.loads(op)
        except (ValueError, TypeError):
            op = {"command": op}
    cmd = op.get("command_text") or op.get("command") or "(unknown command)"
    if not isinstance(cmd, str):
        cmd = canonical_command(cmd)
    target = approval.get("target_device") or op.get("target_device") or "not a block device"
    cls = op.get("operation_class") or op.get("class") or "sensitive"
    consequences = approval.get("consequences") or "This action may be irreversible."
    lines = [
        f"APPROVAL REQUIRED [{approval.get('id', '?')}]",
        f"Action: {cmd}",
        f"Target: {target}",
        f"Type: {cls}",
        f"What happens: {consequences}",
        "This cannot be undone. Reply 'yes' to approve this exact action, or 'no' to cancel.",
    ]
    return "\n".join(lines)


def _public_approval(ap: dict | None) -> dict:
    if not ap:
        return {}
    return {
        "id": ap.get("id"),
        "status": ap.get("status"),
        "target_device": ap.get("target_device", ""),
        "operation_hash": ap.get("operation_hash", ""),
        "consequences": ap.get("consequences", ""),
        "operation": ap.get("operation", {}),
        "created_at": ap.get("created_at"),
        "expires_at": ap.get("expires_at"),
    }


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------
class CommandExecutor:
    def __init__(self, store: MemoryStore, session_id: str = "", logs_dir: str | Path | None = None,
                 policy: PolicyEngine | None = None, runner: Any = None,
                 default_timeout: float = DEFAULT_TIMEOUT, approval_ttl: float = 3600.0,
                 max_output_summary_bytes: int = 24000):
        self.store = store
        self.session_id = session_id
        self.logs_dir = Path(logs_dir) if logs_dir else default_logs_dir()
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.policy = policy or PolicyEngine()
        self.runner = runner or SubprocessRunner()
        self.default_timeout = default_timeout
        self.approval_ttl = approval_ttl
        self.max_output_summary_bytes = max_output_summary_bytes

    # -- internals ----------------------------------------------------------
    def _invoke_runner(self, command: Any, shell: bool, cwd: str | None, env: dict | None,
                       timeout: float, out_path: Path, err_path: Path) -> tuple[int | None, bool]:
        kwargs = dict(shell=shell, cwd=cwd, env=env, timeout=timeout,
                      stdout_path=str(out_path), stderr_path=str(err_path))
        if hasattr(self.runner, "run"):
            return self.runner.run(command, **kwargs)
        return self.runner(command, **kwargs)

    def _approval_valid(self, ap: dict | None, decision) -> bool:
        if not ap:
            return False
        if ap.get("status") != "granted":
            return False
        if ap.get("used_at"):
            return False
        if ap.get("session_id") != self.session_id:
            return False
        if ap.get("operation_hash") != decision.operation_hash:
            return False
        if (ap.get("target_device") or "") != (decision.target_device or ""):
            return False
        exp = ap.get("expires_at")
        if exp and float(exp) < time.time():
            return False
        return True

    def _pending_approval(self, decision, command: Any, task_id: str) -> dict:
        ap = self.store.find_approval(self.session_id, decision.operation_hash, status="pending")
        if ap and ap.get("expires_at") and float(ap["expires_at"]) < time.time():
            self.store.set_approval_status(ap["id"], "expired", "")
            ap = None
        if not ap:
            cmd_text = command if isinstance(command, (list, tuple)) else str(command)
            operation = {
                "command": cmd_text,
                "command_text": canonical_command(command),
                "operation_class": decision.operation_class,
                "target_device": decision.target_device,
                "risk": decision.risk,
            }
            aid = self.store.create_approval(
                self.session_id,
                decision.operation_hash,
                operation,
                task_id=task_id,
                target_device=decision.target_device,
                consequences=decision.consequences or decision.reason,
                expires_at=time.time() + self.approval_ttl,
            )
            ap = self.store.get_approval(aid)
        return ap

    def _finish_without_run(self, command: Any, decision, status: str, summary_text: str,
                            errors: list[str], task_id: str, cwd: str, approval_id: str = "",
                            idempotency_key: str = "", extra_verification: dict | None = None) -> CommandResult:
        started = time.time()
        cid = self.store.start_command(
            self.session_id, command, cwd=cwd or "", task_id=task_id or "",
            idempotency_key=idempotency_key or "", operation_class=decision.operation_class,
            target_device=decision.target_device,
        )
        summary = {
            "command_id": cid,
            "command": canonical_command(command),
            "status": status,
            "exit_code": None,
            "duration_s": 0.0,
            "summary": summary_text,
            "errors": errors[:MAX_ERRORS],
            "warnings": [],
            "approval_id": approval_id,
            "operation_class": decision.operation_class,
            "target_device": decision.target_device,
            "operation_hash": decision.operation_hash,
            "log_path": "",
        }
        if extra_verification:
            summary["approval"] = extra_verification
        self.store.finish_command(cid, status, exit_code=None, summary=summary, log_path="",
                                  duration=0.0, result_hash=sha256_text(canonical_json(summary)),
                                  approval_id=approval_id)
        res = CommandResult(
            id=cid,
            command=command,
            status=status,
            exit_code=None,
            duration_s=0.0,
            log_path="",
            errors=errors[:MAX_ERRORS],
            summary=summary_text,
            approval_id=approval_id,
            operation_class=decision.operation_class,
            target_device=decision.target_device,
            verification=dict(extra_verification or {}),
            started_at=started,
            ended_at=time.time(),
        )
        res.operation_hash = decision.operation_hash  # type: ignore[attr-defined]
        return res

    def _result_from_row(self, row: dict) -> CommandResult:
        summary = row.get("summary")
        if isinstance(summary, str):
            try:
                summary = json.loads(summary or "{}")
            except (ValueError, TypeError):
                summary = {}
        summary = summary or {}
        res = CommandResult(
            id=row.get("id", ""),
            command=row.get("command", ""),
            status=row.get("status", "ok"),
            exit_code=row.get("exit_code"),
            duration_s=row.get("duration") or summary.get("duration_s", 0.0),
            log_path=row.get("log_path", ""),
            bytes_out=summary.get("bytes_out", 0),
            lines_out=summary.get("lines_out", 0),
            stdout_excerpt=summary.get("stdout_excerpt", ""),
            stderr_excerpt=summary.get("stderr_excerpt", ""),
            errors=list(summary.get("errors", [])),
            warnings=list(summary.get("warnings", [])),
            summary=summary.get("summary", ""),
            approval_id=row.get("approval_id", "") or summary.get("approval_id", ""),
            operation_class=row.get("operation_class", "readonly"),
            target_device=row.get("target_device", ""),
            verified=summary.get("verified"),
            verification=summary.get("verification", {}) or {},
            result_hash=row.get("result_hash", ""),
        )
        res.cached = True  # type: ignore[attr-defined]
        return res

    # -- public API ---------------------------------------------------------
    def execute(self, command: Any, *, task_id: str = "", cwd: str | None = None,
                env: dict | None = None, timeout: float | None = None,
                privileged: bool = False, operation_class: str | None = None,
                target_device: str | None = None, approval_id: str | None = None,
                idempotency_key: str = "", verifier: Callable | None = None,
                shell: bool | None = None) -> CommandResult:
        """Classify, approve if needed, run and record one command."""
        session_id = self.session_id
        timeout_val = float(timeout if timeout is not None else self.default_timeout)

        # 1. Idempotent replay: a verified successful command with the same key
        # is not executed again (build engines retry safely after crashes).
        if idempotency_key:
            prior = self.store.find_idempotent(session_id, idempotency_key, status="ok")
            if prior:
                prior_summary = prior.get("summary")
                if isinstance(prior_summary, str):
                    try:
                        prior_summary = json.loads(prior_summary or "{}")
                    except (ValueError, TypeError):
                        prior_summary = {}
                if (prior_summary or {}).get("verified") is not False:
                    return self._result_from_row(prior)

        # 2. Policy classification and scope checks.
        decision = self.policy.classify(
            command, cwd=cwd or "", privileged=privileged, operation_class=operation_class,
            target_device=target_device,
        )

        if decision.blocked:
            return self._finish_without_run(
                command, decision, "denied", decision.reason, [decision.reason],
                task_id, cwd or "", idempotency_key=idempotency_key,
                extra_verification={"blocked": True, "checks": [decision.reason]},
            )

        used_approval_id = ""
        if decision.requires_approval:
            approved: dict | None = None
            if approval_id:
                candidate = self.store.get_approval(approval_id)
                if self._approval_valid(candidate, decision):
                    approved = candidate
            if approved is None and not approval_id:
                candidate = self.store.find_approval(session_id, decision.operation_hash, status="granted")
                if self._approval_valid(candidate, decision):
                    approved = candidate
            if approved is None:
                ap = self._pending_approval(decision, command, task_id)
                question = build_approval_question(ap)
                res = self._finish_without_run(
                    command, decision, "needs_approval", question, [],
                    task_id, cwd or "", approval_id=ap["id"], idempotency_key=idempotency_key,
                    extra_verification={"approval": _public_approval(ap), "question": question},
                )
                res.approval_question = question  # type: ignore[attr-defined]
                return res
            # Valid, granted, unused approval bound to this exact operation.
            used_approval_id = approved["id"]
            self.store.mark_approval_used(used_approval_id)

        # 3. Build the real invocation (privilege elevation after approval).
        exec_command, use_shell = _normalize_command(command, shell)
        if privileged and hasattr(os, "geteuid") and os.geteuid() != 0:
            if use_shell:
                text_cmd = exec_command if isinstance(exec_command, str) else shlex.join(exec_command)
                exec_command = ["sudo", "-n", "/bin/sh", "-c", text_cmd]
                use_shell = False
            else:
                exec_command = ["sudo", "-n", *list(exec_command)]

        # 4. Record and execute.
        started_wall = time.time()
        cmd_id = self.store.start_command(
            session_id, command, cwd=cwd or "", task_id=task_id or "",
            idempotency_key=idempotency_key or "",
            operation_class=decision.operation_class, target_device=decision.target_device,
        )
        out_path = self.logs_dir / f"{cmd_id}.stdout.tmp"
        err_path = self.logs_dir / f"{cmd_id}.stderr.tmp"
        log_path = self.logs_dir / f"{cmd_id}.log"
        t0 = time.monotonic()
        timed_out = False
        exit_code: int | None = None
        runner_error = ""
        try:
            exit_code, timed_out = self._invoke_runner(
                exec_command, use_shell, cwd, env, timeout_val, out_path, err_path,
            )
        except Exception as exc:  # runner itself failed
            runner_error = f"{type(exc).__name__}: {exc}"
        duration = time.monotonic() - t0

        # 5. Summarize, archive, compress.
        errors, warnings = _scan_output([err_path, out_path])
        if timed_out:
            status = "timeout"
            errors = [f"Command timed out after {timeout_val:g}s and was terminated"] + errors[: MAX_ERRORS - 1]
        elif runner_error:
            status = "error"
            errors = [f"Execution controller error: {runner_error}"] + errors[: MAX_ERRORS - 1]
        elif exit_code == 0:
            status = "ok"
        else:
            status = "failed"
            if not errors:
                errors = [f"Command exited with status {exit_code}"]

        out_lines, out_bytes = _count_lines_bytes(out_path)
        err_lines, err_bytes = _count_lines_bytes(err_path)
        bytes_out = out_bytes + err_bytes
        lines_out = out_lines + err_lines
        stdout_excerpt = _read_excerpt(out_path, MAX_EXCERPT_CHARS)
        stderr_excerpt = _read_excerpt(err_path, MAX_EXCERPT_CHARS)
        combined_excerpt = clip(
            (stdout_excerpt + ("\n" + stderr_excerpt if stderr_excerpt else "")).strip(),
            MAX_SUMMARY_EXCERPT,
        )
        header = (
            f"AI OS command log\ncommand: {canonical_command(command)}\n"
            f"executed: {canonical_command(exec_command)}\ncwd: {cwd or os.getcwd()}\n"
            f"id: {cmd_id}\noperation_class: {decision.operation_class}\n"
            f"target_device: {decision.target_device or '-'}\n"
            f"status: {status}\nexit_code: {exit_code}\ntimed_out: {timed_out}\n"
            f"duration_s: {duration:.3f}\napproval_id: {used_approval_id or '-'}\n"
        )
        log_written = ""
        try:
            _compose_log(log_path, out_path, err_path, header)
            for tmp in (out_path, err_path):
                try:
                    tmp.unlink()
                except OSError:
                    pass
            log_written = str(log_path)
        except OSError as exc:
            warnings.append(f"Could not archive full log: {exc}")
            if not log_written:
                log_written = str(log_path)

        ended_wall = time.time()
        result = CommandResult(
            id=cmd_id,
            command=command,
            status=status,
            exit_code=exit_code,
            duration_s=duration,
            log_path=log_written,
            bytes_out=bytes_out,
            lines_out=lines_out,
            stdout_excerpt=stdout_excerpt,
            stderr_excerpt=stderr_excerpt,
            errors=errors[:MAX_ERRORS],
            warnings=warnings[:MAX_WARNINGS],
            approval_id=used_approval_id,
            operation_class=decision.operation_class,
            target_device=decision.target_device,
            verified=None,
            started_at=started_wall,
            ended_at=ended_wall,
        )
        result.summary = _summary_line(command, status, exit_code, duration, errors, warnings)

        # 6. Optional independent verification: exit status alone is not proof.
        if verifier is not None and status in ("ok", "failed", "timeout"):
            try:
                outcome = verifier(result)
                if isinstance(outcome, tuple):
                    verified_ok = bool(outcome[0])
                    detail = outcome[1] if len(outcome) > 1 else {}
                elif isinstance(outcome, dict):
                    verified_ok = bool(outcome.get("ok", False))
                    detail = outcome
                else:
                    verified_ok = bool(outcome)
                    detail = {}
                result.verified = verified_ok
                result.verification = detail if isinstance(detail, dict) else {"detail": detail}
                if not verified_ok:
                    note = "Verification failed: command exit status did not prove the objective"
                    if note not in result.errors and len(result.errors) < MAX_ERRORS:
                        result.errors.append(note)
                    result.summary += " [verification FAILED]"
                else:
                    result.summary += " [verified]"
            except Exception as exc:
                result.verified = False
                result.verification = {"error": f"Verifier raised {type(exc).__name__}: {exc}"}
                result.errors = (result.errors + [f"Verifier error: {exc}"])[:MAX_ERRORS]
                result.summary += " [verification ERROR]"

        # 7. Persist the compact summary and return.
        summary = {
            "command_id": cmd_id,
            "command": canonical_command(command),
            "executed": canonical_command(exec_command),
            "status": status,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_s": round(duration, 3),
            "log_path": log_written,
            "bytes_out": bytes_out,
            "lines_out": lines_out,
            "truncated": bytes_out > len(stdout_excerpt) + len(stderr_excerpt),
            "stdout_excerpt": stdout_excerpt,
            "stderr_excerpt": stderr_excerpt,
            "excerpt": combined_excerpt,
            "errors": result.errors,
            "warnings": result.warnings,
            "summary": result.summary,
            "approval_id": used_approval_id,
            "operation_class": decision.operation_class,
            "target_device": decision.target_device,
            "verified": result.verified,
            "verification": result.verification,
        }
        result.result_hash = sha256_text(canonical_json(summary))
        summary["result_hash"] = result.result_hash
        try:
            self.store.finish_command(cmd_id, status, exit_code=exit_code, summary=summary,
                                      log_path=log_written, duration=duration,
                                      result_hash=result.result_hash, approval_id=used_approval_id)
        except Exception as exc:  # never lose the execution result if persistence fails
            result.warnings.append(f"Failed to persist command record: {exc}")
        return result

    def recover_interrupted(self, session_id: str | None = None) -> list[dict]:
        """Mark commands left 'running' by a crash.  Never re-runs them."""
        sid = session_id if session_id is not None else self.session_id
        rows = self.store.list_commands(session_id=sid or None, status="running", limit=1000)
        recovered: list[dict] = []
        for row in rows:
            summary = {
                "command_id": row["id"],
                "command": row.get("command", ""),
                "status": "interrupted",
                "exit_code": None,
                "operation_class": row.get("operation_class", "readonly"),
                "target_device": row.get("target_device", ""),
                "recoverable": True,
                "needs_inspection": True,
                "errors": [],
                "warnings": [],
                "summary": (
                    "Command was interrupted by a crash or restart. Its outcome is unknown; "
                    "inspect the actual system state before retrying, especially for destructive commands."
                ),
                "log_path": row.get("log_path", ""),
            }
            self.store.finish_command(row["id"], "interrupted", exit_code=None, summary=summary,
                                      log_path=row.get("log_path", ""))
            rec = self.store.get_command(row["id"]) or dict(row)
            rec["status"] = "interrupted"
            recovered.append(rec)
        return recovered

    def read_log(self, command_id: str, offset: int = 0, limit: int = 4000) -> str:
        """Retrieve archived output for a command only when it is needed."""
        row = self.store.get_command(command_id)
        if not row:
            return ""
        path = row.get("log_path") or ""
        if not path:
            return ""
        p = Path(path)
        if not p.exists() or not p.is_file():
            return ""
        try:
            with open(p, "rb") as fh:
                fh.seek(max(0, int(offset)))
                data = fh.read(max(1, int(limit)))
            return data.decode("utf-8", "replace")
        except OSError:
            return ""

    def approval_question(self, approval_id: str) -> str:
        return build_approval_question(self.store.get_approval(approval_id))


__all__ = [
    "CommandExecutor", "SubprocessRunner", "build_approval_question",
    "resolve_user_approval", "compute_operation_hash", "PolicyEngine",
    "DEFAULT_TIMEOUT",
]
