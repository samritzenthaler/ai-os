"""Snapshots and rollback for the AI OS universal updater.

Strategy is selected from the requested policy and detected filesystem:

- ``tar``: portable archive of ``etc`` and ``var/lib/aios`` stored under
  ``<root>/var/backups/aios``.  Works everywhere, including unprivileged.
- ``btrfs``: read-only subvolume snapshots through ``btrfs``.
- ``zfs``: dataset snapshots through ``zfs``.
- ``none``: snapshots are unsupported.

Operations that cannot be performed are reported honestly.
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .adapters import Runner, default_runner

SNAPSHOT_COVERAGE = ("etc", "var/lib/aios")


@dataclass
class SnapshotInfo:
    id: str
    kind: str = "tar"
    path: str = ""
    label: str = ""
    created_at: float = 0.0
    files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SnapshotResult:
    ok: bool
    supported: bool = True
    action: str = "create"
    kind: str = "tar"
    snapshot_id: str = ""
    detail: str = ""
    command: Any = None
    restored_files: int = 0
    safety_snapshot: str = ""
    errors: list[str] = field(default_factory=list)
    snapshot: SnapshotInfo | None = None

    @property
    def id(self) -> str:
        return self.snapshot_id

    def to_dict(self) -> dict:
        data = asdict(self)
        data["snapshot"] = self.snapshot.to_dict() if self.snapshot else None
        return data


class SnapshotManager:
    def __init__(self, root: str | os.PathLike = "/", runner: Runner | None = None,
                 strategy: str = "auto", state_dir: str | os.PathLike | None = None):
        self.root = Path(root)
        self.runner: Runner = runner or default_runner
        self.strategy = strategy if strategy in ("auto", "tar", "btrfs", "zfs", "none") else "auto"
        self.backups_dir = Path(state_dir) if state_dir else self.root / "var" / "backups" / "aios"
        self._index_path = self.backups_dir / "index.json"
        self._kind_cache: str | None = None

    # -- helpers -----------------------------------------------------------
    def _run(self, argv: list[str], timeout: float = 600) -> tuple[int, str, str]:
        return self.runner(argv, env=None, timeout=timeout)

    def _which(self, binary: str) -> bool:
        try:
            rc, _, _ = self._run(["sh", "-c", f"command -v {shlex.quote(binary)} >/dev/null 2>&1"], timeout=30)
        except Exception:
            return False
        return rc == 0

    def _detect_fs(self) -> str:
        try:
            rc, out, _ = self._run(
                ["sh", "-c", f"stat -f -c %T {shlex.quote(str(self.root))} 2>/dev/null"], timeout=30
            )
        except Exception:
            return ""
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0].strip()
        return ""

    def detect_kind(self, force: bool = False) -> str:
        if self._kind_cache and not force:
            return self._kind_cache
        if self.strategy in ("tar", "btrfs", "zfs", "none"):
            kind = self.strategy
        else:
            kind = "tar"
            fs = self._detect_fs()
            if fs == "btrfs" and self._which("btrfs"):
                kind = "btrfs"
            elif fs == "zfs" and self._which("zfs"):
                kind = "zfs"
        self._kind_cache = kind
        return kind

    def capabilities(self) -> dict:
        try:
            kind = self.detect_kind()
        except Exception:
            kind = "tar"
        supported = kind != "none"
        details = {
            "tar": "portable archive rollback of etc and var/lib/aios",
            "btrfs": "btrfs subvolume snapshots (rollback requires offline target)",
            "zfs": "zfs dataset snapshots",
            "none": "snapshots disabled by policy",
        }
        return {
            "kind": kind,
            "snapshots": supported,
            "rollback": supported,
            "detail": details.get(kind, ""),
        }

    def _new_id(self, prefix: str = "snap") -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        return f"{prefix}-{stamp}-{secrets.token_hex(2)}"

    # -- index -------------------------------------------------------------
    def _read_index(self) -> list[dict]:
        if not self._index_path.exists():
            return []
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        records = data.get("snapshots", []) if isinstance(data, dict) else data
        return [r for r in records if isinstance(r, dict) and r.get("id")]

    def _write_index(self, records: list[dict]) -> None:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".index.", dir=str(self.backups_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"snapshots": records}, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self._index_path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _record(self, info: SnapshotInfo) -> None:
        records = [r for r in self._read_index() if r.get("id") != info.id]
        records.append({
            "id": info.id, "kind": info.kind, "path": info.path,
            "label": info.label, "created_at": info.created_at,
        })
        self._write_index(records)

    # -- create ------------------------------------------------------------
    def create(self, label: str = "pre-update") -> SnapshotResult:
        try:
            kind = self.detect_kind()
        except Exception as exc:
            return SnapshotResult(ok=False, supported=True, kind="tar",
                                  detail=f"snapshot detection failed: {exc}", errors=[str(exc)])
        try:
            if kind == "none":
                return SnapshotResult(
                    ok=False, supported=False, kind=kind,
                    detail="snapshots are disabled by the configured snapshot strategy",
                )
            if kind == "tar":
                info = self._create_tar(label)
                return SnapshotResult(ok=True, supported=True, kind="tar", snapshot_id=info.id,
                                      detail=f"created tar snapshot {info.id} ({len(info.files)} files)",
                                      snapshot=info)
            if kind == "btrfs":
                return self._create_btrfs(label)
            if kind == "zfs":
                return self._create_zfs(label)
            return SnapshotResult(ok=False, supported=False, kind=kind,
                                  detail=f"unsupported snapshot strategy: {kind}")
        except Exception as exc:
            return SnapshotResult(ok=False, supported=True, kind=kind,
                                  detail=f"snapshot failed: {type(exc).__name__}: {exc}",
                                  errors=[f"{type(exc).__name__}: {exc}"])

    def _create_tar(self, label: str) -> SnapshotInfo:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        snap_id = self._new_id("snap")
        archive = self.backups_dir / f"{snap_id}.tar.gz"
        tmp = self.backups_dir / f".{snap_id}.tar.gz.tmp"
        try:
            with tarfile.open(tmp, "w:gz", dereference=False) as tar:
                added = False
                for rel in SNAPSHOT_COVERAGE:
                    source = self.root / rel
                    if source.exists() or source.is_symlink():
                        tar.add(str(source), arcname=rel, recursive=True)
                        added = True
                if not added:
                    # Create a valid empty archive so rollback still succeeds.
                    info = tarfile.TarInfo(".aios-empty-snapshot")
                    payload = b""
                    info.size = 0
                    import io
                    tar.addfile(info, io.BytesIO(payload))
            os.replace(tmp, archive)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        with tarfile.open(archive, "r:gz") as tar:
            files = tar.getnames()
        info = SnapshotInfo(id=snap_id, kind="tar", path=str(archive), label=label,
                            created_at=time.time(), files=files)
        self._record(info)
        return info

    def _create_btrfs(self, label: str) -> SnapshotResult:
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        snap_id = self._new_id("snap")
        target = self.backups_dir / snap_id
        argv = ["btrfs", "subvolume", "snapshot", "-r", str(self.root), str(target)]
        rc, out, err = self._run(argv, timeout=600)
        if rc != 0:
            return SnapshotResult(
                ok=False, supported=True, action="create", kind="btrfs", snapshot_id=snap_id,
                detail=f"btrfs snapshot failed (exit {rc}): {(err or out).strip()[:300]}",
                command=argv, errors=[(err or out).strip()[:500]],
            )
        info = SnapshotInfo(id=snap_id, kind="btrfs", path=str(target), label=label,
                            created_at=time.time(), files=[])
        self._record(info)
        return SnapshotResult(ok=True, supported=True, kind="btrfs", snapshot_id=snap_id,
                              detail=f"created btrfs snapshot {snap_id}", command=argv, snapshot=info)

    def _zfs_dataset(self) -> str:
        rc, out, _ = self._run(["zfs", "list", "-H", "-o", "name", str(self.root)], timeout=60)
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0].strip()
        return str(self.root)

    def _create_zfs(self, label: str) -> SnapshotResult:
        snap_id = self._new_id("snap")
        dataset = self._zfs_dataset()
        snap_name = f"{dataset}@{snap_id}"
        argv = ["zfs", "snapshot", snap_name]
        rc, out, err = self._run(argv, timeout=600)
        if rc != 0:
            return SnapshotResult(
                ok=False, supported=True, action="create", kind="zfs", snapshot_id=snap_id,
                detail=f"zfs snapshot failed (exit {rc}): {(err or out).strip()[:300]}",
                command=argv, errors=[(err or out).strip()[:500]],
            )
        info = SnapshotInfo(id=snap_id, kind="zfs", path=snap_name, label=label,
                            created_at=time.time(), files=[])
        self._record(info)
        return SnapshotResult(ok=True, supported=True, kind="zfs", snapshot_id=snap_id,
                              detail=f"created zfs snapshot {snap_name}", command=argv, snapshot=info)

    # -- list --------------------------------------------------------------
    def list(self) -> list[SnapshotInfo]:
        records = self._read_index()
        by_id: dict[str, SnapshotInfo] = {}
        for rec in records:
            info = SnapshotInfo(
                id=str(rec["id"]), kind=str(rec.get("kind", "tar")),
                path=str(rec.get("path", "")), label=str(rec.get("label", "")),
                created_at=float(rec.get("created_at", 0.0) or 0.0), files=[],
            )
            if info.kind == "tar":
                if not info.path or not Path(info.path).exists():
                    continue
                try:
                    with tarfile.open(info.path, "r:gz") as tar:
                        info.files = tar.getnames()
                except (OSError, tarfile.TarError):
                    continue
            by_id[info.id] = info
        # Include tar archives that are not yet in the index (e.g. copied backups).
        if self.backups_dir.exists():
            for archive in self.backups_dir.glob("snap-*.tar.gz"):
                snap_id = archive.name[:-len(".tar.gz")]
                if snap_id in by_id:
                    continue
                info = SnapshotInfo(id=snap_id, kind="tar", path=str(archive), label="",
                                    created_at=archive.stat().st_mtime, files=[])
                try:
                    with tarfile.open(archive, "r:gz") as tar:
                        info.files = tar.getnames()
                except (OSError, tarfile.TarError):
                    continue
                by_id[snap_id] = info
        return sorted(by_id.values(), key=lambda s: (s.created_at, s.id), reverse=True)

    def get(self, snapshot_id: str) -> SnapshotInfo | None:
        for info in self.list():
            if info.id == snapshot_id:
                return info
        return None

    # -- restore -----------------------------------------------------------
    def restore(self, snapshot_id: str, create_safety: bool = True) -> SnapshotResult:
        info = self.get(snapshot_id)
        if info is None:
            return SnapshotResult(ok=False, supported=True, action="restore", snapshot_id=snapshot_id,
                                  detail=f"unknown snapshot: {snapshot_id}",
                                  errors=[f"unknown snapshot: {snapshot_id}"])
        safety = ""
        if create_safety:
            safety_res = self.create(label=f"pre-rollback:{snapshot_id}")
            if safety_res.ok:
                safety = safety_res.snapshot_id
        try:
            if info.kind == "tar":
                result = self._restore_tar(info)
            elif info.kind == "btrfs":
                result = self._restore_btrfs(info, safety)
            elif info.kind == "zfs":
                result = self._restore_zfs(info, safety)
            else:
                return SnapshotResult(ok=False, supported=False, action="restore", kind=info.kind,
                                      snapshot_id=snapshot_id,
                                      detail=f"unsupported snapshot kind: {info.kind}")
            result.safety_snapshot = safety
            if safety and result.ok and "safety" not in result.detail:
                result.detail = f"{result.detail}; safety snapshot {safety}"
            return result
        except Exception as exc:
            return SnapshotResult(ok=False, supported=True, action="restore", kind=info.kind,
                                  snapshot_id=snapshot_id, safety_snapshot=safety,
                                  detail=f"rollback failed: {type(exc).__name__}: {exc}",
                                  errors=[f"{type(exc).__name__}: {exc}"])

    def _restore_tar(self, info: SnapshotInfo) -> SnapshotResult:
        archive = Path(info.path)
        if not archive.exists():
            return SnapshotResult(ok=False, supported=True, action="restore", kind="tar",
                                  snapshot_id=info.id, detail=f"snapshot archive missing: {archive}",
                                  errors=[f"snapshot archive missing: {archive}"])
        root_resolved = self.root.resolve()
        restored = 0
        covered_etc: set[str] = set()
        covered_state: set[str] = set()
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            for member in members:
                rel = self._safe_member_name(member.name)
                if rel is None:
                    continue
                if rel.startswith("etc/") or rel == "etc":
                    covered_etc.add(rel)
                elif rel.startswith("var/lib/aios/") or rel == "var/lib/aios":
                    covered_state.add(rel)
                target = self.root / rel
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                parent_real = target.parent.resolve() if target.parent.exists() else None
                if parent_real is not None and not self._is_within(parent_real, root_resolved):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if member.issym():
                    link = member.linkname
                    if target.is_symlink() or target.exists():
                        if target.is_dir() and not target.is_symlink():
                            continue
                        target.unlink()
                    os.symlink(link, target)
                    restored += 1
                    continue
                if not (member.isfile() or member.islnk()):
                    continue
                if target.is_symlink():
                    target.unlink()
                if member.islnk():
                    rel_link = self._safe_member_name(member.linkname or "")
                    if rel_link is None:
                        continue
                    source = self.root / rel_link
                    data = source.read_bytes() if source.exists() else b""
                else:
                    extracted = tar.extractfile(member)
                    data = extracted.read() if extracted is not None else b""
                with open(target, "wb") as fh:
                    fh.write(data)
                try:
                    os.chmod(target, member.mode & 0o777)
                    os.utime(target, (member.mtime, member.mtime))
                except OSError:
                    pass
                restored += 1
        # Remove files that were created after the snapshot (inside covered areas).
        if covered_etc:
            self._prune_stale(self.root / "etc", covered_etc, self.root / "etc")
        if covered_state:
            self._prune_stale(self.root / "var" / "lib" / "aios", covered_state, self.root / "var" / "lib" / "aios")
        marker = self.root / "var" / "lib" / "aios" / "last-rollback.json"
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({
                "snapshot_id": info.id, "restored_at": time.time(),
                "restored_files": restored, "kind": "tar",
            }, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        return SnapshotResult(
            ok=True, supported=True, action="restore", kind="tar", snapshot_id=info.id,
            restored_files=restored,
            detail=f"restored {restored} file(s) from tar snapshot {info.id}",
        )

    @staticmethod
    def _safe_member_name(name: str) -> str | None:
        if not name:
            return None
        pure = PurePosixPath(name)
        if pure.is_absolute():
            return None
        parts = [p for p in pure.parts if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            return None
        rel = "/".join(parts)
        if rel == ".aios-empty-snapshot":
            return None
        if rel.startswith("etc") or rel.startswith("var/lib/aios"):
            return rel
        return rel  # still allow extraction of other safe relative members

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def _prune_stale(self, base: Path, covered_names: set[str], root_base: Path) -> None:
        if not base.exists():
            return
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            current = Path(dirpath)
            rel_dir = current.relative_to(root_base).as_posix()
            for name in list(dirnames):
                full = current / name
                rel = f"{rel_dir}/{name}" if rel_dir != "." else name
                if base.name == "etc":
                    rel = "etc/" + rel
                else:
                    rel = "var/lib/aios/" + rel
                if full.is_symlink():
                    # symlinked directory: treat as file entry
                    dirnames.remove(name)
                    if rel not in covered_names:
                        try:
                            full.unlink()
                        except OSError:
                            pass
            for name in filenames:
                full = current / name
                if base.name == "etc":
                    rel = "etc/" + (f"{rel_dir}/{name}" if rel_dir != "." else name)
                else:
                    rel = "var/lib/aios/" + (f"{rel_dir}/{name}" if rel_dir != "." else name)
                if rel not in covered_names:
                    try:
                        full.unlink()
                    except OSError:
                        pass

    def _restore_btrfs(self, info: SnapshotInfo, safety: str) -> SnapshotResult:
        # Live rollback requires the target root to be offline.  The command plan is
        # executed through the injected runner; capability reporting states this.
        argv = ["btrfs", "subvolume", "snapshot", info.path, str(self.root)]
        rc, out, err = self._run(argv, timeout=600)
        ok = rc == 0
        detail = (
            f"restored btrfs snapshot {info.id} ({info.path} -> {self.root})"
            if ok else f"btrfs rollback failed (exit {rc}): {(err or out).strip()[:300]}"
        )
        if ok:
            detail += "; btrfs rollback replaces the target root and is normally run offline"
        return SnapshotResult(ok=ok, supported=True, action="restore", kind="btrfs",
                              snapshot_id=info.id, detail=detail, command=argv,
                              errors=[] if ok else [(err or out).strip()[:500]])

    def _restore_zfs(self, info: SnapshotInfo, safety: str) -> SnapshotResult:
        argv = ["zfs", "rollback", "-r", info.path]
        rc, out, err = self._run(argv, timeout=600)
        ok = rc == 0
        detail = (
            f"rolled back zfs snapshot {info.path}"
            if ok else f"zfs rollback failed (exit {rc}): {(err or out).strip()[:300]}"
        )
        return SnapshotResult(ok=ok, supported=True, action="restore", kind="zfs",
                              snapshot_id=info.id, detail=detail, command=argv,
                              errors=[] if ok else [(err or out).strip()[:500]])
