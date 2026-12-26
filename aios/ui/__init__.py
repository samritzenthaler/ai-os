"""User-interface selection and entry points for AI OS.

AI OS picks a minimalist dark chat interface based on graphics support and
available memory:

* ``web``      - minimal local web chat (browser graphics available, >= 4 GB RAM)
* ``tui``      - full-screen curses terminal chat (no graphics, or low RAM)
* ``terminal`` - plain streaming terminal chat (no interactive terminal)

A conventional shell is always available as an emergency recovery feature
(Ctrl+Alt+F2 console, or ``aios shell``).
"""
from __future__ import annotations

import os
import sys

BANNER = [
    "AI OS — Autonomous OS Constructor",
    "Local AI agent. Describe the operating system you want to build.",
    "Emergency shell: switch to a console with Ctrl+Alt+F2.",
]

EMERGENCY_SHELL_HINT = "Emergency shell: Ctrl+Alt+F2 (console login) or run 'aios shell'."


def _total_ram_mb() -> int:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def select_ui(hardware=None, *, env=None, isatty=None) -> str:
    """Choose the interface: 'web', 'tui' or 'terminal'.

    Rules:
      * not an interactive terminal -> 'terminal'
      * no graphics (DISPLAY / WAYLAND_DISPLAY) -> 'tui'
      * graphics + >= 4096 MB RAM -> 'web'
      * graphics + < 4096 MB RAM -> 'tui' (saves resources)
    """
    env = os.environ if env is None else env
    tty = sys.stdout.isatty() if isatty is None else bool(isatty)
    if not tty:
        return "terminal"
    graphics = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    if not graphics:
        return "tui"
    if hardware is not None:
        try:
            ram_mb = int(getattr(hardware, "ram_mb", 0) or 0)
        except (TypeError, ValueError):
            ram_mb = 0
    else:
        ram_mb = _total_ram_mb()
    return "web" if ram_mb >= 4096 else "tui"


def run_terminal(*args, **kwargs):
    from .terminal import run_terminal as _run

    return _run(*args, **kwargs)


def run_tui(*args, **kwargs):
    from .tui import run_tui as _run

    return _run(*args, **kwargs)


def create_server(*args, **kwargs):
    from .web import create_server as _create

    return _create(*args, **kwargs)


def serve(*args, **kwargs):
    from .web import serve as _serve

    return _serve(*args, **kwargs)


__all__ = [
    "BANNER",
    "EMERGENCY_SHELL_HINT",
    "select_ui",
    "run_terminal",
    "run_tui",
    "create_server",
    "serve",
]
