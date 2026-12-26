"""AI OS universal maintenance utility.

Runs on the generated operating system without any AI model or network service.
Coordinates package managers, source-built software, configuration migrations
and snapshots/rollback through architecture-specific adapters.
"""
from __future__ import annotations

__version__ = "1.0.0"

from .manifest import Manifest, ManifestError, validate_manifest
from .service import Updater, build_source_plan
from .snapshots import SnapshotManager

__all__ = [
    "Updater",
    "Manifest",
    "ManifestError",
    "SnapshotManager",
    "build_source_plan",
    "validate_manifest",
    "__version__",
]
