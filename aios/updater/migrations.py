"""Configuration migrations for generated AI OS systems.

Migrations are shell scripts in ``<root>/etc/aios/migrations/*.sh``.  They run
once, in lexical order, with ``ROOT`` and ``AIOS_ROOT`` set to the target root.
Applied migrations are recorded in ``<root>/var/lib/aios/migrations.json`` and
in the manifest when one is supplied.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..util import clip
from .adapters import Runner, default_runner


@dataclass
class MigrationResult:
    id: str
    script: str = ""
    ok: bool = False
    exit_code: int | None = None
    detail: str = ""
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class MigrationReport:
    ok: bool = True
    applied: list[str] = field(default_factory=list)
    failed: list[MigrationResult] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    results: list[MigrationResult] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict:
        data = asdict(self)
        data["failed"] = [f.to_dict() for f in self.failed]
        data["results"] = [r.to_dict() for r in self.results]
        return data


class MigrationManager:
    def __init__(self, root: str | os.PathLike = "/", runner: Runner | None = None):
        self.root = Path(root)
        self.runner: Runner = runner or default_runner
        self.dir = self.root / "etc" / "aios" / "migrations"
        self.state_file = self.root / "var" / "lib" / "aios" / "migrations.json"

    # -- discovery / state -------------------------------------------------
    def list_available(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(
            entry.name for entry in self.dir.iterdir()
            if entry.is_file() and entry.name.endswith(".sh")
        )

    def _read_state(self) -> dict:
        if not self.state_file.exists():
            return {"applied": [], "history": []}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"applied": [], "history": []}
        if not isinstance(data, dict):
            return {"applied": [], "history": []}
        data.setdefault("applied", [])
        data.setdefault("history", [])
        return data

    def applied(self) -> list[str]:
        state = self._read_state()
        applied = state.get("applied", [])
        return [str(a) for a in applied] if isinstance(applied, list) else []

    def _write_state(self, state: dict) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".migrations.", dir=str(self.state_file.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self.state_file)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def list_pending(self, manifest: Any = None) -> list[str]:
        applied = set(self.applied())
        available = self.list_available()
        pending = [name for name in available if name not in applied]
        if manifest is not None:
            for name in getattr(manifest, "config_migrations", []) or []:
                if name not in applied and name in available and name not in pending:
                    pending.append(name)
        return sorted(dict.fromkeys(pending))

    def _missing_from_manifest(self, manifest: Any) -> list[str]:
        if manifest is None:
            return []
        available = set(self.list_available())
        applied = set(self.applied())
        missing: list[str] = []
        for name in getattr(manifest, "config_migrations", []) or []:
            if name not in available and name not in applied and name not in missing:
                missing.append(name)
        return missing

    def _env(self) -> dict[str, str]:
        return {
            "ROOT": str(self.root),
            "AIOS_ROOT": str(self.root),
            "PATH": os.environ.get(
                "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            ),
        }

    # -- execution ---------------------------------------------------------
    def migrate(self, manifest: Any = None) -> MigrationReport:
        pending = self.list_pending(manifest)
        report = MigrationReport(missing=self._missing_from_manifest(manifest))
        if not pending:
            report.ok = True
            report.detail = "no pending configuration migrations"
            return report
        state = self._read_state()
        applied_list = state.get("applied", [])
        history = state.get("history", [])
        for index, name in enumerate(pending):
            script = self.dir / name
            result = MigrationResult(id=name, script=str(script))
            try:
                rc, out, err = self.runner(
                    ["sh", str(script)], env=self._env(), timeout=300
                )
            except Exception as exc:  # runner failure counts as failed migration
                result.ok = False
                result.detail = f"migration could not run: {type(exc).__name__}: {exc}"
                result.stderr_excerpt = clip(str(exc), 800)
                report.results.append(result)
                report.failed.append(result)
                report.remaining = pending[index + 1:]
                report.ok = False
                report.detail = f"migration {name} failed: {result.detail}"
                break
            result.exit_code = rc
            result.stdout_excerpt = clip(out, 1500)
            result.stderr_excerpt = clip(err, 1500)
            result.ok = rc == 0
            if result.ok:
                result.detail = f"applied {name}"
                report.applied.append(name)
                if name not in applied_list:
                    applied_list.append(name)
                history.append({"id": name, "applied_at": time.time(), "exit_code": rc})
                if manifest is not None:
                    manifest.record_migration(name, save=False)
            else:
                result.detail = f"migration {name} failed (exit {rc}): {clip((err or out).strip(), 300)}"
                report.failed.append(result)
                report.remaining = pending[index + 1:]
                report.ok = False
                report.detail = result.detail
            report.results.append(result)
            if not result.ok:
                break
        state["applied"] = applied_list
        state["history"] = history
        self._write_state(state)
        if report.ok:
            report.detail = f"applied {len(report.applied)} migration(s)"
        return report
