#!/usr/bin/env python3
"""Resolve, copy/download and verify the local AI model for the AI OS image.

Usage:
    fetch_model.py --model-id qwen2.5-3b-instruct-q4km --dest DIR
    fetch_model.py --model-file /path/model.gguf --model-id ID --dest DIR
    fetch_model.py --model-file /path/custom.gguf --model-sha256 HEX --dest DIR --allow-custom

Verification is mandatory: the default registry entry pins SHA-256 and size.
A model file that does not match is refused.  Air-gapped builds pass
--model-file; nothing is downloaded in that case.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_registry():
    sys.path.insert(0, str(REPO_ROOT))
    from aios import models  # noqa: WPS433
    return models


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_and_place(src: Path, dest_dir: Path, *, filename: str, sha256: str | None,
                     size: int | None, allow_unverified: bool = False) -> Path:
    """Verify ``src`` and atomically place it at ``dest_dir/filename``."""
    if not src.is_file():
        raise FileNotFoundError(f"model file not found: {src}")
    if not sha256 and not allow_unverified:
        raise ValueError(
            "no verification material: pass a registry model id, --model-sha256 HEX, "
            "or --allow-unverified-model (not recommended)"
        )
    actual_size = src.stat().st_size
    if size is not None and actual_size != size:
        raise ValueError(f"size mismatch: expected {size}, got {actual_size}")
    actual_sha = _sha256_file(src)
    if sha256 and actual_sha != sha256.lower():
        raise ValueError(f"sha256 mismatch: expected {sha256}, got {actual_sha}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    if dest.exists() and dest.stat().st_size == actual_size and _sha256_file(dest) == actual_sha:
        return dest
    part = dest.with_name(dest.name + ".part")
    shutil.copyfile(src, part)
    os.replace(part, dest)
    return dest


def resolve(args) -> dict:
    models = _load_registry()
    spec = None
    if args.model_id:
        try:
            spec = models.get_model(args.model_id)
        except KeyError as exc:
            raise SystemExit(f"error: {exc}")
    filename = args.filename or (spec.filename if spec else None)
    sha = args.model_sha256 or (spec.sha256 if spec else None)
    size = spec.size_bytes if spec else None
    dest_dir = Path(args.dest)
    if args.model_file:
        src = Path(args.model_file)
        if not filename:
            filename = src.name
        placed = verify_and_place(src, dest_dir, filename=filename, sha256=sha, size=size,
                                  allow_unverified=args.allow_unverified_model)
        method = "local-file"
    else:
        if spec is None:
            raise SystemExit("error: --model-id is required unless --model-file is given")
        if not sha:
            raise SystemExit(f"error: registry entry for {spec.id} has no pinned sha256")
        existing = dest_dir / spec.filename
        if existing.is_file():
            try:
                placed = verify_and_place(existing, dest_dir, filename=spec.filename, sha256=sha,
                                          size=spec.size_bytes)
                method = "cached"
            except ValueError:
                existing.unlink()
                placed = None
        else:
            placed = None
        if placed is None:
            part = dest_dir / (spec.filename + ".part")
            if part.exists():
                part.unlink()
            req = urllib.request.Request(spec.url, headers={"User-Agent": "AI-OS-ImageBuilder/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp, part.open("wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            placed = verify_and_place(part, dest_dir, filename=spec.filename, sha256=sha,
                                      size=spec.size_bytes)
            part.unlink(missing_ok=True)
            method = "downloaded"
    return {
        "path": str(placed),
        "filename": placed.name,
        "sha256": _sha256_file(placed),
        "size_bytes": placed.stat().st_size,
        "model_id": spec.id if spec else (args.model_id or "custom"),
        "license": spec.license if spec else "unspecified",
        "method": method,
        "verified": bool(sha),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Fetch/verify the AI OS local model")
    ap.add_argument("--model-id", help="model id from aios.models registry")
    ap.add_argument("--model-file", help="local model file (air-gapped build)")
    ap.add_argument("--model-sha256", help="expected sha256 for a custom model file")
    ap.add_argument("--filename", help="filename to use in the destination directory")
    ap.add_argument("--dest", required=True, help="destination directory (copied into the image)")
    ap.add_argument("--allow-unverified-model", action="store_true",
                    help="allow a custom model file with no sha256 (NOT recommended)")
    ap.add_argument("--json", action="store_true", help="print JSON result")
    args = ap.parse_args(argv)
    try:
        result = resolve(args)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"error: model fetch failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result["path"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
