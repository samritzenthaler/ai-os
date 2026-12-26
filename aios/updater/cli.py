"""Command line interface for the AI OS universal updater.

Examples:
    aios-updater status
    aios-updater check
    aios-updater update
    aios-updater --json update --security-only
    aios-updater --root /mnt/target status
    aios-updater snapshot create --label pre-tweak
    aios-updater snapshot list
    aios-updater snapshot rollback snap-20260101-120000-ab12
    aios-updater source list
    aios-updater source rebuild
    aios-updater migrate
    aios-updater auto
    aios-updater ui

Exit codes: 0 success, 1 failure/unsupported operation, 2 usage error.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from .adapters import Runner
from .manifest import ManifestError
from .service import (
    Updater,
    format_migration_report,
    format_snapshot_list,
    format_snapshot_result,
    format_source_list,
    format_status,
    format_update_list,
    format_update_report,
)
from .ui import gui_available, gui_update, text_ui


def _jsonable(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _jsonable(obj.to_dict())
    if is_dataclass(obj):
        return _jsonable(asdict(obj))
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aios-updater",
        description="AI OS universal maintenance utility (runs without any AI model)",
    )
    parser.add_argument("--root", default="/", help="target system root (default: /)")
    parser.add_argument("--json", action="store_true", help="machine readable JSON output")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="show system and capability information")
    sub.add_parser("check", help="check for available updates")

    p_update = sub.add_parser("update", help="check for and apply updates")
    p_update.add_argument("--security-only", action="store_true",
                          help="apply security updates only (if the package manager supports it)")
    p_update.add_argument("--no-snapshot", action="store_true",
                          help="do not create a pre-update snapshot")
    p_update.add_argument("--check-only", action="store_true",
                          help="only check and report; change nothing")

    p_snap = sub.add_parser("snapshot", help="manage system snapshots")
    snap_sub = p_snap.add_subparsers(dest="snapshot_cmd", required=True)
    p_sc = snap_sub.add_parser("create", help="create a snapshot")
    p_sc.add_argument("--label", default="manual")
    snap_sub.add_parser("list", help="list snapshots")
    p_sr = snap_sub.add_parser("rollback", help="restore a snapshot")
    p_sr.add_argument("snapshot_id")

    p_src = sub.add_parser("source", help="manage source-built software")
    src_sub = p_src.add_subparsers(dest="source_cmd", required=True)
    src_sub.add_parser("list", help="list tracked source-built software")
    p_sb = src_sub.add_parser("rebuild", help="rebuild source-built software")
    p_sb.add_argument("name", nargs="?", default=None,
                      help="rebuild only this component (default: those needing a rebuild)")

    sub.add_parser("migrate", help="apply pending configuration migrations")
    sub.add_parser("auto", help="run policy-driven automatic update (auto/security/notify/manual)")
    sub.add_parser("ui", help="text user interface")
    sub.add_parser("gui", help="graphical updater (zenity/kdialog) if available")
    return parser


def _print(payload: Any, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(_jsonable(payload), indent=2, sort_keys=True, default=str))
    else:
        print(text)


def main(argv: list[str] | None = None, runner: Runner | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(args.json)
    try:
        updater = Updater(root=args.root, runner=runner)
    except ManifestError as exc:
        if as_json:
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # pragma: no cover - defensive
        if as_json:
            print(json.dumps({"ok": False, "errors": [f"{type(exc).__name__}: {exc}"]}, indent=2))
        else:
            print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    command = args.command
    try:
        if command == "status":
            status = updater.status()
            _print(status, as_json, format_status(status))
            return 0 if status.get("manifest_valid") else 1

        if command == "check":
            listing = updater.check()
            _print(listing, as_json, format_update_list(listing))
            return 0 if (listing.supported and not listing.error) else 1

        if command == "update":
            if args.check_only:
                listing = updater.check()
                _print(listing, as_json, format_update_list(listing))
                return 0 if (listing.supported and not listing.error) else 1
            report = updater.update(apply=True, security_only=args.security_only,
                                    create_snapshot=not args.no_snapshot)
            _print(report, as_json, format_update_report(report))
            if report.errors:
                return 1
            if not report.supported and not report.performed:
                return 1
            return 0

        if command == "snapshot":
            if args.snapshot_cmd == "create":
                result = updater.snapshot_create(args.label)
                _print(result, as_json, format_snapshot_result(result))
                return 0 if result.ok else 1
            if args.snapshot_cmd == "list":
                infos = updater.snapshot_list()
                payload = {"snapshots": [info.to_dict() for info in infos]}
                _print(payload, as_json, format_snapshot_list(infos))
                return 0
            if args.snapshot_cmd == "rollback":
                result = updater.rollback(args.snapshot_id)
                _print(result, as_json, format_snapshot_result(result))
                return 0 if result.ok else 1

        if command == "source":
            if args.source_cmd == "list":
                sources = updater.source_list()
                payload = {"source_built": sources}
                _print(payload, as_json, format_source_list(sources))
                return 0
            if args.source_cmd == "rebuild":
                results = updater.source_rebuild(args.name)
                payload = {
                    "ok": all(r.ok for r in results),
                    "results": [r.to_dict() for r in results],
                    "detail": ("nothing to rebuild" if not results else
                               f"{sum(1 for r in results if r.ok)}/{len(results)} rebuilt"),
                }
                text = payload["detail"]
                if results:
                    text += "\n" + "\n".join(
                        f"  {r.name}: {'ok' if r.ok else 'FAILED'} - {r.detail}" for r in results
                    )
                _print(payload, as_json, text)
                return 0 if payload["ok"] else 1

        if command == "migrate":
            report = updater.migrate()
            _print(report, as_json, format_migration_report(report))
            return 0 if report.ok else 1

        if command == "auto":
            report = updater.auto_update()
            _print(report, as_json, format_update_report(report))
            return 0 if report.ok else 1

        if command == "ui":
            return text_ui(updater)

        if command == "gui":
            if not gui_available():
                if as_json:
                    print(json.dumps({
                        "ok": False, "supported": False,
                        "detail": "graphical updater unavailable: no DISPLAY/WAYLAND_DISPLAY or zenity/kdialog",
                    }, indent=2))
                else:
                    print("Graphical updater unavailable: no DISPLAY/WAYLAND_DISPLAY or "
                          "zenity/kdialog. Use 'aios-updater ui' for the text interface.")
                return 1
            if runner is None:
                report = gui_update(updater)
            else:
                report = gui_update(updater, runner=runner)
            if report is None:
                _print({"ok": True, "detail": "cancelled"}, as_json, "Cancelled.")
                return 0
            _print(report, as_json, format_update_report(report))
            return 0 if report.ok else 1

        parser.error(f"unknown command: {command}")
        return 2
    except ManifestError as exc:
        if as_json:
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "errors": [f"{type(exc).__name__}: {exc}"]}, indent=2))
        else:
            print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
