"""Filesystem locations used by AI OS. All can be overridden by environment."""
from __future__ import annotations

import os
from pathlib import Path


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def state_dir() -> Path:
    default = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "aios"
    path = _env_path("AIOS_STATE_DIR", default)
    path.mkdir(parents=True, exist_ok=True)
    return path


def logs_dir() -> Path:
    path = state_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def memory_db() -> Path:
    return state_dir() / "memory.sqlite3"


def models_dir() -> Path:
    default = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "aios" / "models"
    path = _env_path("AIOS_MODELS_DIR", default)
    path.mkdir(parents=True, exist_ok=True)
    return path


def cache_dir() -> Path:
    default = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "aios"
    path = _env_path("AIOS_CACHE_DIR", default)
    path.mkdir(parents=True, exist_ok=True)
    return path


def is_live_environment() -> bool:
    """True when running from the AI OS installation media (read-only root)."""
    return Path("/etc/aios-live").exists()
