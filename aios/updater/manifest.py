"""Manifest handling for the AI OS universal updater.

The manifest lives at ``<root>/etc/aios/system.json`` on the generated system.
It records how the system was constructed, which source-built software is
tracked, the chosen update policy, and snapshot strategy.  The updater reads
and updates it without any AI model.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any

MANIFEST_REL = "etc/aios/system.json"
SCHEMA_VERSION = 1

VALID_BASES = ("debian", "arch", "fedora", "independent")
VALID_POLICIES = ("notify", "manual", "auto", "security")
VALID_SNAPSHOT = ("auto", "tar", "btrfs", "zfs", "none")
VALID_SOURCE_STRATEGIES = ("rebuild", "always", "manual", "never")
REQUIRED_KEYS = (
    "schema_version",
    "os_name",
    "base",
    "package_managers",
    "update_policy",
    "source_built",
    "config_migrations",
    "created_at",
)

SOURCE_DEFAULTS: dict[str, Any] = {
    "version": "",
    "source_url": "",
    "build_commands": [],
    "dependencies": [],
    "installed_files": [],
    "checksum": "",
    "update_strategy": "rebuild",
    "metadata": {},
}


class ManifestError(Exception):
    """Raised when the manifest is missing or cannot be parsed."""


def normalize_source_record(record: dict) -> dict:
    """Return a complete source-built software record."""
    out = copy.deepcopy(dict(record or {}))
    name = str(out.get("name", "")).strip()
    if not name:
        raise ManifestError("source record needs a non-empty 'name'")
    out["name"] = name
    for key, default in SOURCE_DEFAULTS.items():
        if key not in out or out[key] is None:
            out[key] = copy.deepcopy(default)
    for list_key in ("build_commands", "dependencies", "installed_files"):
        value = out.get(list_key)
        if not isinstance(value, list):
            out[list_key] = [value] if value else []
    if not isinstance(out.get("metadata"), dict):
        out["metadata"] = {}
    if out.get("update_strategy") not in VALID_SOURCE_STRATEGIES:
        out["update_strategy"] = "rebuild"
    return out


def validate_manifest(data: Any) -> list[str]:
    """Validate manifest data.  Returns a list of human readable errors."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["manifest is not a JSON object"]
    if not data:
        return ["manifest is empty"]
    for key in REQUIRED_KEYS:
        if key not in data:
            errors.append(f"missing required key: {key}")
    if "schema_version" in data and data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"unsupported schema_version: {data.get('schema_version')!r}")
    if "base" in data and data.get("base") not in VALID_BASES:
        errors.append(f"unsupported base: {data.get('base')!r}")
    if "update_policy" in data and data.get("update_policy") not in VALID_POLICIES:
        errors.append(f"unsupported update_policy: {data.get('update_policy')!r}")
    managers = data.get("package_managers")
    if "package_managers" in data and (not isinstance(managers, list) or not managers):
        errors.append("package_managers must be a non-empty list")
    sources = data.get("source_built")
    if "source_built" in data:
        if not isinstance(sources, list):
            errors.append("source_built must be a list")
        else:
            for idx, entry in enumerate(sources):
                if not isinstance(entry, dict) or not str(entry.get("name", "")).strip():
                    errors.append(f"source_built[{idx}] needs a non-empty 'name'")
                    continue
                for key in ("build_commands", "dependencies", "installed_files"):
                    if key in entry and not isinstance(entry[key], list):
                        errors.append(f"source_built[{idx}].{key} must be a list")
                strategy = entry.get("update_strategy")
                if strategy is not None and strategy not in VALID_SOURCE_STRATEGIES:
                    errors.append(f"source_built[{idx}].update_strategy is invalid: {strategy!r}")
    if "config_migrations" in data and not isinstance(data.get("config_migrations"), list):
        errors.append("config_migrations must be a list")
    snap = data.get("snapshot_strategy")
    if snap is not None and snap not in VALID_SNAPSHOT:
        errors.append(f"unsupported snapshot_strategy: {snap!r}")
    snap_obj = data.get("snapshot")
    if isinstance(snap_obj, dict):
        snap_value = snap_obj.get("strategy")
        if snap_value is not None and snap_value not in VALID_SNAPSHOT:
            errors.append(f"unsupported snapshot.strategy: {snap_value!r}")
    elif snap_obj is not None:
        errors.append("snapshot must be an object")
    return errors


class Manifest:
    """Editable view of ``<root>/etc/aios/system.json``."""

    def __init__(self, root: str | Path = "/", data: dict | None = None,
                 path: str | Path | None = None, exists: bool = True):
        self.root = Path(root)
        self.path = Path(path) if path else self.root / MANIFEST_REL
        self.data: dict[str, Any] = copy.deepcopy(data) if data is not None else {}
        self.exists = bool(exists)

    # -- construction ------------------------------------------------------
    @classmethod
    def load(cls, root: str | Path = "/", path: str | Path | None = None,
             required: bool = False) -> "Manifest":
        target = Path(path) if path else Path(root) / MANIFEST_REL
        if not target.exists():
            if required:
                raise ManifestError(f"manifest not found: {target}")
            return cls(root=root, data={}, path=target, exists=False)
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ManifestError(f"cannot parse manifest {target}: {exc}") from exc
        if not isinstance(data, dict):
            raise ManifestError(f"manifest {target} is not a JSON object")
        return cls(root=root, data=data, path=target, exists=True)

    @classmethod
    def default(cls, root: str | Path = "/", *, os_name: str = "AI OS",
                base: str = "debian", policy: str = "notify",
                snapshot_strategy: str = "tar") -> "Manifest":
        import time

        managers = {"debian": ["apt"], "arch": ["pacman"], "fedora": ["dnf"],
                    "independent": ["busybox"]}
        data = {
            "schema_version": SCHEMA_VERSION,
            "os_name": os_name,
            "base": base,
            "strategy": "independent" if base == "independent" else "existing_distro",
            "package_managers": managers.get(base, ["apt"]),
            "components": [],
            "update_policy": policy,
            "source_built": [],
            "config_migrations": [],
            "snapshot": {"strategy": snapshot_strategy},
            "services": [],
            "updater": {"command": "aios-updater", "python_required": base != "independent"},
            "created_at": time.time(),
        }
        return cls(root=root, data=data, path=Path(root) / MANIFEST_REL, exists=True)

    # -- validation / persistence -----------------------------------------
    def validate(self) -> list[str]:
        if not self.exists:
            return [f"manifest not found: {self.path}"]
        return validate_manifest(self.data)

    @property
    def valid(self) -> bool:
        return self.exists and not self.validate()

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path else self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.data, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".system.json.", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        self.exists = True
        return target

    def to_dict(self) -> dict:
        return copy.deepcopy(self.data)

    # -- properties --------------------------------------------------------
    @property
    def os_name(self) -> str:
        return str(self.data.get("os_name", ""))

    @property
    def base(self) -> str:
        return str(self.data.get("base", ""))

    @property
    def strategy(self) -> str:
        return str(self.data.get("strategy", ""))

    @property
    def package_managers(self) -> list[str]:
        value = self.data.get("package_managers")
        return list(value) if isinstance(value, list) else []

    @property
    def update_policy(self) -> str:
        policy = self.data.get("update_policy")
        return policy if policy in VALID_POLICIES else "notify"

    @property
    def components(self) -> list[str]:
        value = self.data.get("components")
        return list(value) if isinstance(value, list) else []

    @property
    def snapshot_strategy(self) -> str:
        snap_obj = self.data.get("snapshot")
        if isinstance(snap_obj, dict) and snap_obj.get("strategy") in VALID_SNAPSHOT:
            return str(snap_obj["strategy"])
        direct = self.data.get("snapshot_strategy")
        if direct in VALID_SNAPSHOT:
            return str(direct)
        return "auto"

    @property
    def python_required(self) -> bool:
        updater = self.data.get("updater")
        if isinstance(updater, dict) and "python_required" in updater:
            return bool(updater["python_required"])
        if "python_required" in self.data:
            return bool(self.data["python_required"])
        return self.base != "independent"

    @property
    def config_migrations(self) -> list[str]:
        value = self.data.get("config_migrations")
        return [str(v) for v in value] if isinstance(value, list) else []

    # -- sources -----------------------------------------------------------
    def source_built(self) -> list[dict]:
        entries = self.data.get("source_built")
        if not isinstance(entries, list):
            return []
        out = []
        for entry in entries:
            if isinstance(entry, dict) and entry.get("name"):
                out.append(normalize_source_record(entry))
        return out

    def get_source(self, name: str) -> dict | None:
        for entry in self.source_built():
            if entry["name"] == name:
                return entry
        return None

    def upsert_source(self, record: dict) -> dict:
        record = normalize_source_record(record)
        entries = self.data.setdefault("source_built", [])
        if not isinstance(entries, list):
            entries = []
            self.data["source_built"] = entries
        for idx, existing in enumerate(entries):
            if isinstance(existing, dict) and existing.get("name") == record["name"]:
                entries[idx] = record
                return record
        entries.append(record)
        return record

    def remove_source(self, name: str) -> bool:
        entries = self.data.get("source_built")
        if not isinstance(entries, list):
            return False
        kept = [e for e in entries if not (isinstance(e, dict) and e.get("name") == name)]
        if len(kept) == len(entries):
            return False
        self.data["source_built"] = kept
        return True

    # -- policies / migrations --------------------------------------------
    def set_update_policy(self, policy: str) -> None:
        if policy not in VALID_POLICIES:
            raise ManifestError(f"unsupported update policy: {policy!r}")
        self.data["update_policy"] = policy

    def applied_migrations(self) -> list[str]:
        value = self.data.get("config_migrations_applied")
        return [str(v) for v in value] if isinstance(value, list) else []

    def record_migration(self, migration_id: str, save: bool = False) -> None:
        applied = self.data.setdefault("config_migrations_applied", [])
        if not isinstance(applied, list):
            applied = []
            self.data["config_migrations_applied"] = applied
        if migration_id not in applied:
            applied.append(migration_id)
        if save and self.exists:
            self.save()

    def mark_migration_applied(self, migration_id: str) -> None:
        self.record_migration(migration_id, save=True)

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return f"Manifest(path={self.path!r}, exists={self.exists}, os_name={self.os_name!r})"
