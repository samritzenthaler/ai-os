#!/usr/bin/env python3
"""Create and validate the AI OS image build manifest (JSON).

Reads artifact metadata from CLI arguments, computes SHA-256 digests and sizes,
and writes a deterministic manifest describing exactly what was built.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import socket
import subprocess
import sys
import time
from pathlib import Path

MANIFEST_SCHEMA = 1
REQUIRED_KEYS = (
    "schema_version", "product", "version", "build_time", "artifacts", "model",
    "secure_boot", "boot", "runtime", "build_host",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def artifact_entry(path: Path, kind: str) -> dict:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"artifact not found: {path}")
    return {
        "kind": kind,
        "path": str(path),
        "name": path.name,
        "size_bytes": path.stat().st_size,
        "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
        "sha256": sha256_file(path),
    }


def _git_revision() -> str:
    try:
        out = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent.parent),
                              "rev-parse", "--short=12", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def build_manifest(*, version: str, output_iso: Path | None = None,
                   artifacts: list[tuple[str, str]] | None = None,
                   model: dict | None = None, secure_boot: str = "none",
                   secboot_verified: bool = False, build_time: float | None = None,
                   packages_file: Path | None = None, llama_source: str = "",
                   extra: dict | None = None) -> dict:
    art_entries = []
    if output_iso is not None:
        art_entries.append(artifact_entry(Path(output_iso), "iso"))
    for kind, path in (artifacts or []):
        art_entries.append(artifact_entry(Path(path), kind))
    manifest = {
        "schema_version": MANIFEST_SCHEMA,
        "product": "AI OS",
        "version": version,
        "build_time": build_time if build_time is not None else time.time(),
        "build_time_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
            build_time if build_time is not None else time.time())),
        "artifacts": art_entries,
        "model": model or {},
        "secure_boot": {"mode": secure_boot, "verified_in_this_build": bool(secboot_verified)},
        "boot": {"bios": "grub2 eltorito", "uefi": "grub2 efiboot (FAT image)",
                 "cmdline": "boot=casper iso-scan/filename=/live/aios.squashfs"},
        "runtime": {"aios": version, "python": "system python3", "llama_cpp": llama_source,
                    "state_dir": "/var/lib/aios (mounted from AIOSDATA when present)"},
        "build_host": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "hostname": socket.gethostname(),
            "python": platform.python_version(),
            "git_revision": _git_revision(),
        },
        "total_size_bytes": sum(a["size_bytes"] for a in art_entries),
        "packages": [],
    }
    if packages_file and Path(packages_file).is_file():
        manifest["packages"] = [l.strip() for l in Path(packages_file).read_text(encoding="utf-8").splitlines() if l.strip()]
    if extra:
        manifest["extra"] = extra
    return manifest


def validate_manifest(data: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["manifest is not a JSON object"]
    for key in REQUIRED_KEYS:
        if key not in data:
            errors.append(f"missing required key: {key}")
    if data.get("schema_version") != MANIFEST_SCHEMA:
        errors.append(f"schema_version must be {MANIFEST_SCHEMA}")
    if not isinstance(data.get("artifacts"), list) or not data.get("artifacts"):
        errors.append("artifacts must be a non-empty list")
    else:
        for i, art in enumerate(data["artifacts"]):
            for key in ("kind", "name", "size_bytes", "sha256"):
                if key not in art:
                    errors.append(f"artifact[{i}] missing {key}")
            digest = art.get("sha256", "")
            if not isinstance(digest, str) or len(digest) != 64:
                errors.append(f"artifact[{i}] has invalid sha256")
    sb = data.get("secure_boot")
    if not isinstance(sb, dict) or sb.get("mode") not in ("none", "signed", "custom"):
        errors.append("secure_boot.mode must be none, signed or custom")
    model = data.get("model")
    if not isinstance(model, dict) or not model.get("sha256") or not model.get("filename"):
        errors.append("model must include filename and sha256")
    if "packages" in data and not isinstance(data["packages"], list):
        errors.append("packages must be a list")
    return errors


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Write the AI OS image build manifest")
    ap.add_argument("--version", required=True)
    ap.add_argument("--output", required=True, help="manifest JSON path")
    ap.add_argument("--iso", help="built ISO path")
    ap.add_argument("--artifact", action="append", default=[], metavar="KIND=PATH",
                    help="extra artifact, repeatable")
    ap.add_argument("--model-json", help="JSON file with model metadata")
    ap.add_argument("--model-id")
    ap.add_argument("--model-file")
    ap.add_argument("--model-sha256")
    ap.add_argument("--model-size", type=int)
    ap.add_argument("--model-license")
    ap.add_argument("--model-method")
    ap.add_argument("--secure-boot", choices=["none", "signed", "custom"], default="none")
    ap.add_argument("--secboot-verified", action="store_true")
    ap.add_argument("--packages-file")
    ap.add_argument("--llama-source", default="")
    args = ap.parse_args(argv)
    artifacts = []
    for item in args.artifact:
        if "=" not in item:
            print(f"error: --artifact expects KIND=PATH, got {item}", file=sys.stderr)
            return 2
        kind, path = item.split("=", 1)
        artifacts.append((kind, path))
    model = {}
    if args.model_json and Path(args.model_json).is_file():
        model = json.loads(Path(args.model_json).read_text(encoding="utf-8"))
    if args.model_id:
        model["model_id"] = args.model_id
    if args.model_file:
        p = Path(args.model_file)
        model["filename"] = p.name
        model["path"] = str(p)
        model["size_bytes"] = args.model_size if args.model_size is not None else p.stat().st_size
        model["sha256"] = args.model_sha256 or sha256_file(p)
    if args.model_license:
        model["license"] = args.model_license
    if args.model_method:
        model["method"] = args.model_method
    manifest = build_manifest(
        version=args.version, output_iso=Path(args.iso) if args.iso else None,
        artifacts=artifacts, model=model, secure_boot=args.secure_boot,
        secboot_verified=args.secboot_verified, packages_file=Path(args.packages_file) if args.packages_file else None,
        llama_source=args.llama_source,
    )
    errors = validate_manifest(manifest)
    if errors:
        print("manifest validation failed:\n  " + "\n  ".join(errors), file=sys.stderr)
        return 1
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"manifest written: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
