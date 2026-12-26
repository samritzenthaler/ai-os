"""Text and optional graphical user interface for the AI OS updater.

The UI never requires an AI model.  ``text_ui`` is scriptable for tests through
``input_fn`` and ``print_fn``.
"""
from __future__ import annotations

import os
import shutil
from typing import Any, Callable

from .adapters import UnsupportedOperation, default_runner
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

MENU = """\
 1) Status
 2) Check for updates
 3) Apply updates
 4) Create snapshot
 5) List snapshots
 6) Roll back to a snapshot
 7) Source-built software
 8) Run configuration migrations
 9) Quit"""


def text_ui(updater: Updater, input_fn: Callable[[str], str] = input,
            print_fn: Callable[[str], None] = print) -> int:
    """Interactive text menu.  Returns 0 on normal exit."""
    name = updater.manifest.os_name or "unmanaged system"
    while True:
        print_fn(f"\nAI OS Updater - {name}")
        print_fn(MENU)
        try:
            choice = input_fn("Select [1-9]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print_fn("")
            return 0
        if choice in ("9", "q", "quit", "exit"):
            return 0
        if choice in ("1", "status"):
            print_fn(format_status(updater.status()))
        elif choice in ("2", "check"):
            print_fn(format_update_list(updater.check()))
        elif choice in ("3", "update"):
            print_fn("Applying updates; this can take a while...")
            print_fn(format_update_report(updater.update()))
        elif choice in ("4", "snapshot"):
            try:
                label = input_fn("Snapshot label [manual]: ").strip() or "manual"
            except (EOFError, KeyboardInterrupt):
                print_fn("")
                return 0
            print_fn(format_snapshot_result(updater.snapshot_create(label)))
        elif choice in ("5", "list"):
            print_fn(format_snapshot_list(updater.snapshot_list()))
        elif choice in ("6", "rollback"):
            snapshots = updater.snapshot_list()
            print_fn(format_snapshot_list(snapshots))
            if not snapshots:
                continue
            try:
                snapshot_id = input_fn("Snapshot id to roll back: ").strip()
            except (EOFError, KeyboardInterrupt):
                print_fn("")
                return 0
            if not snapshot_id:
                print_fn("No snapshot id given; nothing done.")
                continue
            print_fn(format_snapshot_result(updater.rollback(snapshot_id)))
        elif choice in ("7", "source"):
            print_fn(format_source_list(updater.source_list()))
            try:
                answer = input_fn("Rebuild tracked source-built software now? [y/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print_fn("")
                return 0
            if answer in ("y", "yes"):
                results = updater.source_rebuild()
                if not results:
                    print_fn("Nothing needs a rebuild.")
                for result in results:
                    print_fn(f"  {result.name}: {'ok' if result.ok else 'FAILED'} - {result.detail}")
        elif choice in ("8", "migrate"):
            print_fn(format_migration_report(updater.migrate()))
        else:
            print_fn("Invalid choice. Enter a number from 1 to 9.")


def gui_available(environ: dict | None = None) -> bool:
    env = os.environ if environ is None else environ
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        return False
    return bool(shutil.which("zenity") or shutil.which("kdialog"))


def gui_update(updater: Updater, runner: Any = None) -> Any:
    """Simple zenity front-end.  Returns the UpdateReport, or None if cancelled."""
    if not gui_available():
        raise UnsupportedOperation(
            "gui", "no graphical display (DISPLAY/WAYLAND_DISPLAY) or zenity/kdialog available"
        )
    run = runner or default_runner
    rc, _, _ = run(
        ["zenity", "--question", "--title", "AI OS Updater",
         "--text", "Check for and install updates now?"],
        timeout=300,
    )
    if rc != 0:
        return None
    report = updater.update()
    text = format_update_report(report)[:4000]
    run(["zenity", "--info", "--title", "AI OS Updater", "--no-wrap", "--text", text], timeout=300)
    return report
