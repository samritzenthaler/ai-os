"""High level service for the AI OS universal updater.

Runs without any AI model: it coordinates package manager adapters, tracked
source-built software, configuration migrations and snapshots/rollback.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..util import clip
from .adapters import (
    AdapterResult,
    UpdateInfo,
    UpdateList,
    detect_adapter,
    default_runner,
    Runner,
)
from .manifest import Manifest, ManifestError
from .migrations import MigrationManager, MigrationReport, MigrationResult
from .snapshots import SnapshotInfo, SnapshotManager, SnapshotResult

# Common dependency aliases used when deciding which source-built packages need a
# rebuild after a shared library or toolchain upgrade.
DEPENDENCY_ALIASES: dict[str, tuple[str, ...]] = {
    "glibc": ("libc6", "glibc", "lib32-glibc", "glibc-common"),
    "libc": ("libc6", "glibc", "musl", "libc6-i386"),
    "libc6": ("glibc", "libc"),
    "musl": ("libc", "musl"),
    "openssl": ("openssl", "libssl3", "libssl3t64", "libssl1.1", "openssl-libs", "libssl"),
    "libssl": ("openssl", "libssl3", "libssl3t64", "libssl1.1"),
    "zlib": ("zlib1g", "zlib", "zlib-ng"),
    "libstdc++": ("libstdc++6", "libstdc++", "gcc-libs"),
    "gcc": ("gcc", "gcc-libs", "gcc12", "gcc13", "gcc14"),
    "python": ("python3", "python", "python3-minimal"),
    "python3": ("python", "python3-minimal", "libpython3"),
    "systemd": ("systemd", "systemd-libs", "libsystemd0"),
    "pipewire": ("pipewire", "libpipewire", "pipewire-pulse"),
    "vulkan": ("libvulkan1", "vulkan-icd-loader", "vulkan-loader", "mesa-vulkan-drivers"),
    "mesa": ("libgl1-mesa-dri", "mesa", "mesa-libGL", "mesa-vulkan-drivers"),
    "freetype": ("libfreetype6", "freetype", "freetype2"),
    "ffmpeg": ("ffmpeg", "libavcodec", "libavcodec60", "libavcodec61"),
    "libdrm": ("libdrm2", "libdrm"),
    "wayland": ("libwayland-client0", "wayland", "libwayland-server0"),
    "xorg": ("xserver-xorg", "xorg-server", "xorg-xserver"),
    "sdl2": ("libsdl2-2.0-0", "sdl2", "SDL2"),
    "gtk": ("libgtk-3-0", "gtk3", "gtk3-devel", "libgtk-4-1"),
}


def _parse_dep_name(dep: str) -> str:
    raw = re.split(r"[<>=!~\s]", str(dep).strip().lower())[0]
    raw = raw.split("[")[0].split("(")[0]
    raw = raw.split(":")[0]
    return raw.strip()


def dependency_matches(dep: str, package: str) -> bool:
    """True when a changed package name (possibly versioned) satisfies dep."""
    dep_name = _parse_dep_name(dep)
    pkg = str(package).strip().lower()
    if not dep_name or not pkg:
        return False
    pkg_base = pkg.split(":")[0]
    pkg_no_arch = pkg_base
    for suffix in (".x86_64", ".noarch", ".i686", ".aarch64", ".amd64"):
        if pkg_no_arch.endswith(suffix):
            pkg_no_arch = pkg_no_arch[: -len(suffix)]
    candidates = {dep_name}
    for alias in DEPENDENCY_ALIASES.get(dep_name, ()):
        candidates.add(alias.lower())
    for cand in candidates:
        if pkg == cand or pkg_no_arch == cand or pkg_base == cand:
            return True
        if re.match(rf"^{re.escape(cand)}[-_.:]?\d", pkg_no_arch):
            return True
        if len(cand) >= 4 and re.match(rf"^{re.escape(cand)}[-_]", pkg_no_arch):
            return True
    return False


def build_source_plan(manifest: Manifest, changed_packages: list[str] | None = None) -> list[str]:
    """Return source-built packages that should be rebuilt."""
    changed = [str(p) for p in (changed_packages or []) if str(p).strip()]
    plan: list[str] = []
    for entry in manifest.source_built():
        strategy = entry.get("update_strategy", "rebuild")
        if strategy == "never":
            continue
        name = entry["name"]
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        latest = metadata.get("latest_version") or metadata.get("available_version")
        version_changed = bool(latest) and str(latest) != str(entry.get("version", ""))
        if strategy == "always":
            plan.append(name)
            continue
        if strategy == "manual":
            continue
        deps = [str(d) for d in (entry.get("dependencies") or [])]
        dep_changed = any(dependency_matches(dep, pkg) for dep in deps for pkg in changed)
        if dep_changed or version_changed:
            plan.append(name)
    return plan


@dataclass
class SourceRebuild:
    name: str
    ok: bool = False
    changed: bool = True
    version_before: str = ""
    version_after: str = ""
    detail: str = ""
    commands_run: list[dict] = field(default_factory=list)
    checksum: str = ""
    unsupported: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UpdateReport:
    checked: bool = False
    apply: bool = True
    supported: bool = True
    ok: bool = True
    policy: str = "notify"
    security_only: bool = False
    updates: list[UpdateInfo] = field(default_factory=list)
    update_list: UpdateList | None = None
    adapter_result: AdapterResult | None = None
    snapshot: SnapshotInfo | None = None
    source_rebuilds: list[SourceRebuild] = field(default_factory=list)
    migrations: MigrationReport | None = None
    upgraded: bool = False
    performed: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "checked": self.checked,
            "apply": self.apply,
            "supported": self.supported,
            "ok": self.ok,
            "policy": self.policy,
            "security_only": self.security_only,
            "updates": [u.to_dict() for u in self.updates],
            "update_list": self.update_list.to_dict() if self.update_list else None,
            "adapter_result": self.adapter_result.to_dict() if self.adapter_result else None,
            "snapshot": self.snapshot.to_dict() if self.snapshot else None,
            "source_rebuilds": [s.to_dict() for s in self.source_rebuilds],
            "migrations": self.migrations.to_dict() if self.migrations else None,
            "upgraded": self.upgraded,
            "performed": list(self.performed),
            "unsupported": list(self.unsupported),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "detail": self.detail,
        }


class Updater:
    """Universal maintenance utility.  Never requires an AI model."""

    def __init__(self, root: str | os.PathLike = "/", runner: Runner | None = None,
                 manifest: Manifest | None = None, echo: Any = None):
        self.root = Path(root)
        self.runner: Runner = runner or default_runner
        self.echo = echo
        self.manifest = manifest if manifest is not None else Manifest.load(self.root, required=False)
        self.adapter = detect_adapter(
            self.manifest if self.manifest.exists else None,
            runner=self.runner, root=self.root, probe=True,
        )
        self.snapshots = SnapshotManager(self.root, self.runner, strategy=self.manifest.snapshot_strategy)
        self.migrations = MigrationManager(self.root, self.runner)

    # -- helpers -----------------------------------------------------------
    def _emit(self, message: str) -> None:
        if callable(self.echo):
            self.echo(message)

    def _snapshot_caps(self) -> dict:
        try:
            return self.snapshots.capabilities()
        except Exception as exc:
            return {"kind": "auto", "snapshots": False, "rollback": False,
                    "detail": f"snapshot detection failed: {exc}"}

    def _safe_snapshot(self, label: str) -> SnapshotResult:
        try:
            return self.snapshots.create(label)
        except Exception as exc:
            return SnapshotResult(ok=False, supported=True, kind="tar",
                                  detail=f"snapshot failed: {type(exc).__name__}: {exc}",
                                  errors=[f"{type(exc).__name__}: {exc}"])

    def _changed_packages_from_updates(self, updates: list[UpdateInfo], security_only: bool) -> list[str]:
        selected = updates if not security_only else [u for u in updates if u.security]
        return [u.name for u in selected]

    # -- status ------------------------------------------------------------
    def status(self) -> dict:
        errors = self.manifest.validate() if self.manifest.exists else [
            f"manifest not found: {self.manifest.path}"
        ]
        try:
            adapter_caps = self.adapter.capabilities()
        except Exception as exc:
            adapter_caps = {"adapter": self.adapter.name, "available": False, "packages": False,
                            "kernel": False, "drivers": False, "firmware": False,
                            "snapshots": False, "rollback": False, "detail": str(exc)}
        snap_caps = self._snapshot_caps()
        capabilities = {
            **adapter_caps,
            "snapshots": bool(snap_caps.get("snapshots")),
            "rollback": bool(snap_caps.get("rollback")),
            "snapshot_kind": snap_caps.get("kind", "auto"),
        }
        if not adapter_caps.get("available", False):
            capabilities["detail"] = adapter_caps.get("detail", "package manager unavailable")
        sources = []
        for entry in self.manifest.source_built():
            sources.append({
                "name": entry["name"],
                "version": entry.get("version", ""),
                "update_strategy": entry.get("update_strategy", "rebuild"),
                "dependencies": entry.get("dependencies", []),
                "installed_files": entry.get("installed_files", []),
            })
        try:
            pending_migrations = self.migrations.list_pending(self.manifest)
        except Exception:
            pending_migrations = []
        detail = "; ".join(errors) if errors else "system manifest valid"
        return {
            "root": str(self.root),
            "manifest_path": str(self.manifest.path),
            "manifest_valid": not errors,
            "errors": errors,
            "os_name": self.manifest.os_name,
            "base": self.manifest.base,
            "strategy": self.manifest.strategy,
            "update_policy": self.manifest.update_policy,
            "policy": self.manifest.update_policy,
            "package_manager": self.adapter.name,
            "package_manager_name": getattr(self.adapter, "display_name", self.adapter.name),
            "adapter_capabilities": adapter_caps,
            "capabilities": capabilities,
            "snapshot": snap_caps,
            "up_to_date": None,
            "pending_updates": None,
            "source_built": sources,
            "source_built_count": len(sources),
            "pending_migrations": pending_migrations,
            "python_required": self.manifest.python_required,
            "detail": detail,
        }

    # -- checks ------------------------------------------------------------
    def check(self) -> UpdateList:
        try:
            return self.adapter.check_updates()
        except Exception as exc:
            return UpdateList(adapter=self.adapter.name, supported=False,
                              detail=f"update check failed: {type(exc).__name__}: {exc}",
                              error=f"{type(exc).__name__}: {exc}")

    # -- update ------------------------------------------------------------
    def update(self, apply: bool = True, security_only: bool = False,
               create_snapshot: bool = True) -> UpdateReport:
        report = UpdateReport(apply=apply, security_only=security_only)
        if not self.manifest.exists:
            report.ok = False
            report.supported = False
            report.errors.append(f"manifest not found: {self.manifest.path}")
            report.detail = "no AI OS system manifest found; this system is not managed by the AI OS updater"
            return report
        validation = self.manifest.validate()
        if validation:
            report.ok = False
            report.supported = False
            report.errors.extend(validation)
            report.detail = "system manifest is invalid: " + "; ".join(validation)
            return report
        report.policy = self.manifest.update_policy

        listing = self.check()
        report.checked = True
        report.update_list = listing
        report.updates = list(listing.updates)
        if not listing.supported:
            report.supported = False
            report.unsupported.append(f"package updates ({self.adapter.name})")
            if listing.detail:
                report.warnings.append(listing.detail)
        elif listing.error:
            report.warnings.append(listing.error)

        if not apply:
            if listing.supported:
                if security_only:
                    count = len([u for u in listing.updates if u.security])
                    report.detail = f"{count} security update(s) available"
                else:
                    report.detail = f"{listing.count} update(s) available"
            else:
                report.detail = "package update check is unsupported on this system"
            return report

        # Decide what work is needed.
        if listing.supported:
            if security_only:
                selected = [u for u in listing.updates if u.security]
                adapter_needed = bool(selected)
            else:
                selected = list(listing.updates)
                adapter_needed = bool(listing.updates)
            if listing.error and not listing.updates:
                # Metadata refresh or listing failed: attempt update so the real
                # package manager reports the error honestly.
                adapter_needed = True
        else:
            selected = []
            adapter_needed = False

        changed_names = self._changed_packages_from_updates(listing.updates, security_only) if adapter_needed else []
        source_plan = build_source_plan(self.manifest, changed_names)
        pending_migrations = self.migrations.list_pending(self.manifest)
        making_changes = adapter_needed or bool(source_plan) or bool(pending_migrations)

        if making_changes and create_snapshot:
            snap_res = self._safe_snapshot("pre-update")
            if not snap_res.supported:
                report.unsupported.append("snapshots")
                report.warnings.append(f"snapshot skipped: {snap_res.detail}")
            elif snap_res.ok and snap_res.snapshot is not None:
                report.snapshot = snap_res.snapshot
                report.performed.append(f"snapshot:{snap_res.snapshot_id}")
            else:
                report.warnings.append(f"snapshot failed: {snap_res.detail}")
                if snap_res.errors:
                    report.warnings.extend(f"snapshot error: {e}" for e in snap_res.errors[:2])

        adapter_failed = False
        if adapter_needed:
            try:
                adapter_result = self.adapter.update(security_only=security_only)
            except Exception as exc:
                adapter_result = AdapterResult(
                    adapter=self.adapter.name,
                    action="update-security" if security_only else "update",
                    supported=True, ok=False,
                    detail=f"package update failed: {type(exc).__name__}: {exc}",
                )
            report.adapter_result = adapter_result
            if not adapter_result.supported:
                report.unsupported.append(f"package update ({adapter_result.action})")
                if adapter_result.detail:
                    report.warnings.append(adapter_result.detail)
            elif adapter_result.ok:
                report.upgraded = True
                report.performed.append(f"packages:{adapter_result.action}")
            else:
                adapter_failed = True
                report.errors.append(adapter_result.detail or
                                     f"package update failed (exit {adapter_result.exit_code})")
        elif listing.supported and not security_only:
            report.performed.append("packages:no-op")

        # Rebuild source-built software whose dependencies changed.
        if source_plan and not adapter_failed:
            for name in source_plan:
                rebuild = self._rebuild_source(name)
                report.source_rebuilds.append(rebuild)
                if rebuild.unsupported:
                    report.unsupported.append(f"source rebuild: {name}")
                    report.warnings.append(f"source rebuild unsupported for {name}: {rebuild.detail}")
                elif rebuild.ok:
                    report.performed.append(f"source-rebuild:{name}")
                else:
                    report.errors.append(f"source rebuild failed for {name}: {rebuild.detail}")
        elif source_plan and adapter_failed:
            report.warnings.append(
                "source rebuilds skipped because the package update failed: "
                + ", ".join(source_plan)
            )

        # Apply configuration migrations.
        if pending_migrations and not adapter_failed:
            try:
                migration_report = self.migrations.migrate(manifest=self.manifest)
            except Exception as exc:
                failed_result = MigrationResult(
                    id="(runner)", ok=False, detail=f"migrations failed: {type(exc).__name__}: {exc}",
                )
                migration_report = MigrationReport(
                    ok=False, failed=[failed_result], results=[failed_result],
                    detail=failed_result.detail,
                )
            report.migrations = migration_report
            if migration_report.applied:
                report.performed.append(f"migrations:{len(migration_report.applied)}")
            if not migration_report.ok:
                report.errors.append(migration_report.detail or "configuration migration failed")
            for missing in migration_report.missing:
                report.warnings.append(f"migration script listed in manifest but missing: {missing}")
        elif pending_migrations and adapter_failed:
            report.warnings.append("configuration migrations skipped because the package update failed")

        # Persist migration records written into the manifest.
        if report.migrations is not None and report.migrations.applied and self.manifest.exists:
            try:
                self.manifest.save()
            except OSError as exc:
                report.errors.append(f"migrations applied but manifest could not be saved: {exc}")

        report.ok = not report.errors
        if report.errors:
            report.detail = "update completed with errors: " + "; ".join(report.errors[:3])
        elif report.performed:
            report.detail = "update finished: " + ", ".join(report.performed)
        else:
            report.detail = "nothing to do; the system is already up to date"
        return report

    def _rebuild_source(self, name: str) -> SourceRebuild:
        entry = self.manifest.get_source(name)
        if entry is None:
            return SourceRebuild(name=name, ok=False, changed=True, detail="source record not found in manifest")
        before = str(entry.get("version", ""))
        commands = [c for c in (entry.get("build_commands") or []) if c]
        if not commands:
            return SourceRebuild(
                name=name, ok=False, changed=True, version_before=before, version_after=before,
                detail="no recorded build commands; cannot rebuild this component",
                unsupported=True,
            )
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        build_dir = self.root / "var" / "tmp" / "aios-build" / f"{name}-{stamp}"
        try:
            build_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return SourceRebuild(name=name, ok=False, version_before=before, version_after=before,
                                 detail=f"cannot create build directory: {exc}")
        env = {
            "ROOT": str(self.root),
            "AIOS_ROOT": str(self.root),
            "DESTDIR": str(self.root),
            "PREFIX": "/usr/local",
            "SRCDIR": str(build_dir),
            "BUILDDIR": str(build_dir),
            "HOME": str(build_dir),
            "PATH": os.environ.get(
                "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            ),
        }
        commands_run: list[dict] = []
        for idx, command in enumerate(commands):
            argv = list(command) if isinstance(command, (list, tuple)) else ["sh", "-c", str(command)]
            try:
                rc, out, err = self.runner(argv, env=env, timeout=3600)
            except Exception as exc:
                return SourceRebuild(
                    name=name, ok=False, version_before=before, version_after=before,
                    detail=f"build command {idx + 1} raised {type(exc).__name__}: {exc}",
                    commands_run=commands_run,
                )
            commands_run.append({"command": argv, "exit_code": rc})
            if rc != 0:
                return SourceRebuild(
                    name=name, ok=False, version_before=before, version_after=before,
                    detail=f"build command {idx + 1} failed (exit {rc}): {clip((err or out).strip(), 400)}",
                    commands_run=commands_run,
                )
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        latest = metadata.get("latest_version") or metadata.get("available_version")
        after = str(latest or before or "rebuilt")
        installed_files = [str(p) for p in (entry.get("installed_files") or [])]
        digest = hashlib.sha256()
        found = 0
        for rel in installed_files:
            path = self.root / rel.lstrip("/")
            if path.is_file():
                digest.update(rel.encode("utf-8"))
                try:
                    digest.update(path.read_bytes())
                except OSError:
                    continue
                found += 1
        checksum = ""
        if installed_files and found:
            checksum = "sha256:" + digest.hexdigest()
        elif entry.get("checksum"):
            checksum = str(entry["checksum"])
        entry["version"] = after
        entry["last_rebuilt"] = time.time()
        entry["checksum"] = checksum
        if isinstance(entry.get("metadata"), dict):
            cleaned = {k: v for k, v in entry["metadata"].items()
                       if k not in ("latest_version", "available_version")}
            entry["metadata"] = cleaned
        # Drop the temporary build directory when empty.
        try:
            build_dir.rmdir()
        except OSError:
            pass
        self.manifest.upsert_source(entry)
        try:
            self.manifest.save()
        except OSError as exc:
            return SourceRebuild(
                name=name, ok=False, version_before=before, version_after=after,
                detail=f"rebuilt but could not save manifest: {exc}", commands_run=commands_run,
            )
        return SourceRebuild(
            name=name, ok=True, changed=True, version_before=before, version_after=after,
            detail="rebuilt " + (f"from {before or 'unknown'} to {after}" if before or latest else "successfully"),
            commands_run=commands_run, checksum=checksum,
        )

    # -- source-built software --------------------------------------------
    def source_rebuild(self, name: str | None = None) -> list[SourceRebuild]:
        if name:
            names = [name]
        else:
            changed: list[str] = []
            if self.manifest.exists and self.manifest.validate() == []:
                listing = self.check()
                if listing.supported:
                    changed = [u.name for u in listing.updates]
            names = build_source_plan(self.manifest, changed)
        results: list[SourceRebuild] = []
        for source_name in names:
            results.append(self._rebuild_source(source_name))
        return results

    def source_list(self) -> list[dict]:
        entries = self.manifest.source_built()
        needs: set[str] = set()
        try:
            listing = self.check() if entries and self.adapter.available else None
            if listing is not None and listing.supported:
                needs = set(build_source_plan(self.manifest, [u.name for u in listing.updates]))
        except Exception:
            needs = set()
        out = []
        for entry in entries:
            out.append({
                "name": entry["name"],
                "version": entry.get("version", ""),
                "source_url": entry.get("source_url", ""),
                "update_strategy": entry.get("update_strategy", "rebuild"),
                "dependencies": entry.get("dependencies", []),
                "installed_files": entry.get("installed_files", []),
                "checksum": entry.get("checksum", ""),
                "last_rebuilt": entry.get("last_rebuilt"),
                "rebuild_needed": entry["name"] in needs,
            })
        return out

    # -- snapshots / rollback / migrations --------------------------------
    def snapshot_create(self, label: str = "manual") -> SnapshotResult:
        return self._safe_snapshot(label)

    def snapshot_list(self) -> list[SnapshotInfo]:
        try:
            return self.snapshots.list()
        except Exception:
            return []

    def rollback(self, snapshot_id: str) -> SnapshotResult:
        try:
            return self.snapshots.restore(snapshot_id, create_safety=True)
        except Exception as exc:
            return SnapshotResult(ok=False, supported=True, action="restore", snapshot_id=snapshot_id,
                                  detail=f"rollback failed: {type(exc).__name__}: {exc}",
                                  errors=[f"{type(exc).__name__}: {exc}"])

    def migrate(self) -> MigrationReport:
        try:
            report = self.migrations.migrate(manifest=self.manifest)
        except Exception as exc:
            fail = MigrationReport(ok=False, detail=f"migrations failed: {type(exc).__name__}: {exc}")
            return fail
        if report.applied and self.manifest.exists:
            try:
                self.manifest.save()
            except OSError as exc:
                report.ok = False
                report.detail = f"migrations applied but manifest could not be saved: {exc}"
        return report

    # -- policy driven automatic updates ----------------------------------
    def auto_update(self) -> UpdateReport:
        policy = self.manifest.update_policy if self.manifest.exists else "notify"
        if not self.manifest.exists or self.manifest.validate():
            errors = self.manifest.validate() if self.manifest.exists else ["manifest not found"]
            return UpdateReport(
                apply=False, checked=False, supported=False, ok=False, policy=policy,
                errors=errors,
                detail="cannot run automatic updates: system manifest is missing or invalid",
            )
        if policy == "auto":
            return self.update(apply=True, security_only=False)
        if policy == "security":
            return self.update(apply=True, security_only=True)
        if policy == "notify":
            listing = self.check()
            report = UpdateReport(apply=False, checked=True, policy=policy,
                                  supported=listing.supported, update_list=listing,
                                  updates=list(listing.updates))
            if not listing.supported:
                report.supported = False
                report.unsupported.append(f"package updates ({self.adapter.name})")
                report.warnings.append(listing.detail)
            elif listing.error:
                report.warnings.append(listing.error)
            report.detail = (
                f"update policy 'notify': {listing.count} update(s) available; "
                "automatic installation is disabled"
                if listing.supported else
                "update policy 'notify': update check is unsupported on this system"
            )
            return report
        # manual
        report = UpdateReport(apply=False, checked=False, policy=policy, supported=True)
        report.detail = "update policy 'manual': automatic checks and updates are disabled"
        return report


# ---------------------------------------------------------------------------
# Human readable formatting (shared by CLI and text UI)
# ---------------------------------------------------------------------------
def format_status(status: dict) -> str:
    lines = [
        f"System:          {status.get('os_name') or '(unknown)'}  [root: {status.get('root')}]",
        f"Base/strategy:   {status.get('base') or '?'} / {status.get('strategy') or '?'}",
        f"Update policy:   {status.get('update_policy') or status.get('policy')}",
        f"Package manager: {status.get('package_manager')} ({status.get('package_manager_name', '')})",
    ]
    caps = status.get("capabilities", {})
    def yn(key: str) -> str:
        return "yes" if caps.get(key) else "no"
    lines.append(
        "Capabilities:    packages={} kernel={} drivers={} firmware={} snapshots={} ({}) rollback={} "
        "security-only={}".format(
            yn("packages"), yn("kernel"), yn("drivers"), yn("firmware"),
            yn("snapshots"), caps.get("snapshot_kind", "?"), yn("rollback"), yn("security_only"),
        )
    )
    if caps.get("detail"):
        lines.append(f"Note:            {caps.get('detail')}")
    sources = status.get("source_built") or []
    lines.append(f"Source-built:    {len(sources)} tracked")
    for src in sources:
        lines.append(f"  - {src['name']} {src.get('version', '')} ({src.get('update_strategy')})")
    pending = status.get("pending_migrations") or []
    lines.append(f"Migrations:      {len(pending)} pending" + (f" ({', '.join(pending)})" if pending else ""))
    if status.get("errors"):
        lines.append("Errors:          " + "; ".join(status["errors"]))
    return "\n".join(lines)


def format_update_list(listing: UpdateList) -> str:
    if not listing.supported:
        return f"Update check unsupported: {listing.detail or listing.error}"
    lines = [f"Adapter: {listing.adapter} - {listing.detail or str(listing.count) + ' update(s)'}"]
    if listing.error:
        lines.append(f"Warning: {listing.error}")
    for update in listing.updates:
        sec = " [security]" if update.security else ""
        cur = update.current_version or "?"
        lines.append(f"  - {update.name}: {cur} -> {update.new_version}{sec}")
    return "\n".join(lines)


def format_update_report(report: UpdateReport) -> str:
    lines: list[str] = []
    if report.detail:
        lines.append(report.detail)
    lines.append(f"Result: {'OK' if report.ok else 'FAILED'} | policy={report.policy} | "
                 f"upgraded={report.upgraded} | supported={report.supported}")
    if report.performed:
        lines.append("Performed: " + ", ".join(report.performed))
    if report.updates:
        lines.append(f"Updates seen ({len(report.updates)}): " +
                     ", ".join(u.name + (f"->{u.new_version}" if u.new_version else "") for u in report.updates))
    if report.snapshot:
        lines.append(f"Snapshot: {report.snapshot.id} ({report.snapshot.kind}) {report.snapshot.path}")
    for rebuild in report.source_rebuilds:
        lines.append(f"Source rebuild: {rebuild.name} -> {'ok' if rebuild.ok else 'FAILED'} "
                     f"{rebuild.version_before or '?'} -> {rebuild.version_after or '?'} ({rebuild.detail})")
    if report.migrations:
        mig = report.migrations
        lines.append(f"Migrations: applied={len(mig.applied)} failed={len(mig.failed)} "
                     f"remaining={len(mig.remaining)}")
    if report.unsupported:
        lines.append("Unsupported: " + "; ".join(report.unsupported))
    if report.warnings:
        lines.append("Warnings: " + "; ".join(report.warnings))
    if report.errors:
        lines.append("Errors: " + "; ".join(report.errors))
    return "\n".join(lines)


def format_snapshot_result(result: SnapshotResult) -> str:
    status = "OK" if result.ok else "FAILED"
    lines = [f"Snapshot {result.action} {status}: {result.detail}"]
    if result.snapshot_id:
        lines.append(f"  id: {result.snapshot_id}")
    if result.command:
        lines.append(f"  command: {result.command}")
    if result.restored_files:
        lines.append(f"  restored files: {result.restored_files}")
    if result.safety_snapshot:
        lines.append(f"  safety snapshot: {result.safety_snapshot}")
    if result.errors:
        lines.append("  errors: " + "; ".join(str(e) for e in result.errors if e))
    return "\n".join(lines)


def format_migration_report(report: MigrationReport) -> str:
    lines = [report.detail or ("migrations OK" if report.ok else "migrations FAILED")]
    for name in report.applied:
        lines.append(f"  applied: {name}")
    for result in report.results:
        if not result.ok:
            lines.append(f"  FAILED: {result.id}: {result.detail}")
    if report.remaining:
        lines.append("  remaining: " + ", ".join(report.remaining))
    if report.missing:
        lines.append("  missing scripts listed in manifest: " + ", ".join(report.missing))
    return "\n".join(lines)


def format_source_list(sources: list[dict]) -> str:
    if not sources:
        return "No source-built software is tracked in this system."
    lines = ["Tracked source-built software:"]
    for src in sources:
        flag = " [rebuild needed]" if src.get("rebuild_needed") else ""
        lines.append(f"  - {src['name']} {src.get('version', '')} "
                     f"(strategy={src.get('update_strategy')}){flag}")
        if src.get("dependencies"):
            lines.append(f"      dependencies: {', '.join(map(str, src['dependencies']))}")
        if src.get("installed_files"):
            lines.append(f"      files: {', '.join(map(str, src['installed_files']))}")
    return "\n".join(lines)


def format_snapshot_list(infos: list[SnapshotInfo]) -> str:
    if not infos:
        return "No snapshots found."
    lines = ["Snapshots (newest first):"]
    for info in infos:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info.created_at))
        lines.append(f"  {info.id}  kind={info.kind}  created={stamp}  label={info.label or '-'}  "
                     f"files={len(info.files)}")
    return "\n".join(lines)
