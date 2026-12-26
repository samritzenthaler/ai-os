"""Local model registry, hardware fit, and verified model downloads.

Only openly redistributable models with a verified SHA-256 and licence are
listed.  All inference is local; nothing here requires a cloud provider.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from .paths import models_dir

HF = "https://huggingface.co"


@dataclass
class ModelSpec:
    id: str
    name: str
    family: str
    params_b: float
    quant: str
    filename: str
    url: str
    sha256: str
    size_bytes: int
    context_length: int
    license: str
    min_ram_mb: int
    recommended_ram_mb: int
    notes: str = ""
    default_bundle: bool = False

    @property
    def size_mb(self) -> float:
        return round(self.size_bytes / (1024 * 1024), 1)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["size_mb"] = self.size_mb
        return d


# Sizes and SHA-256 digests were read from the Hugging Face model API on
# 2026-12-26.  Update both together if a file is ever replaced upstream.
MODELS: dict[str, ModelSpec] = {
    "qwen2.5-0.5b-instruct-q4km": ModelSpec(
        id="qwen2.5-0.5b-instruct-q4km",
        name="Qwen2.5-0.5B-Instruct (Q4_K_M)",
        family="Qwen2.5",
        params_b=0.5,
        quant="Q4_K_M",
        filename="qwen2.5-0.5b-instruct-q4_k_m.gguf",
        url=f"{HF}/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf",
        sha256="74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db",
        size_bytes=491400032,
        context_length=32768,
        license="Apache-2.0",
        min_ram_mb=1024,
        recommended_ram_mb=2048,
        notes="Smallest tier.  For smoke tests and very low-memory machines only; weak multi-step reasoning.",
    ),
    "qwen2.5-1.5b-instruct-q4km": ModelSpec(
        id="qwen2.5-1.5b-instruct-q4km",
        name="Qwen2.5-1.5B-Instruct (Q4_K_M)",
        family="Qwen2.5",
        params_b=1.5,
        quant="Q4_K_M",
        filename="qwen2.5-1.5b-instruct-q4_k_m.gguf",
        url=f"{HF}/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf",
        sha256="6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e",
        size_bytes=1117320736,
        context_length=32768,
        license="Apache-2.0",
        min_ram_mb=2048,
        recommended_ram_mb=4096,
        notes="Fallback for 4-6 GB machines and quick automated checks.",
    ),
    "qwen2.5-3b-instruct-q4km": ModelSpec(
        id="qwen2.5-3b-instruct-q4km",
        name="Qwen2.5-3B-Instruct (Q4_K_M)",
        family="Qwen2.5",
        params_b=3.0,
        quant="Q4_K_M",
        filename="qwen2.5-3b-instruct-q4_k_m.gguf",
        url=f"{HF}/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/qwen2.5-3b-instruct-q4_k_m.gguf",
        sha256="626b4a6678b86442240e33df819e00132d3ba7dddfe1cdc4fbb18e0a9615c62d",
        size_bytes=2104932768,
        context_length=32768,
        license="Apache-2.0",
        min_ram_mb=4096,
        recommended_ram_mb=6144,
        notes="Default AI OS installer model.  Fits the 8 GB RAM target with room for the OS and KV cache.",
        default_bundle=True,
    ),
    "qwen2.5-7b-instruct-q4km": ModelSpec(
        id="qwen2.5-7b-instruct-q4km",
        name="Qwen2.5-7B-Instruct (Q4_K_M)",
        family="Qwen2.5",
        params_b=7.0,
        quant="Q4_K_M",
        filename="Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        url=f"{HF}/bartowski/Qwen2.5-7B-Instruct-GGUF/resolve/main/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        sha256="65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423",
        size_bytes=4683074240,
        context_length=32768,
        license="Apache-2.0",
        min_ram_mb=12288,
        recommended_ram_mb=16384,
        notes="Much stronger planning and tool use; offered as an upgrade on machines with 12 GB+ RAM.",
    ),
    "qwen2.5-14b-instruct-q4km": ModelSpec(
        id="qwen2.5-14b-instruct-q4km",
        name="Qwen2.5-14B-Instruct (Q4_K_M)",
        family="Qwen2.5",
        params_b=14.0,
        quant="Q4_K_M",
        filename="Qwen2.5-14B-Instruct-Q4_K_M.gguf",
        url=f"{HF}/bartowski/Qwen2.5-14B-Instruct-GGUF/resolve/main/Qwen2.5-14B-Instruct-Q4_K_M.gguf",
        sha256="e47ad95dad6ff848b431053b375adb5d39321290ea2c638682577dafca87c008",
        size_bytes=8988110976,
        context_length=32768,
        license="Apache-2.0",
        min_ram_mb=16384,
        recommended_ram_mb=24576,
        notes="Strongest listed tier; requires 16 GB+ RAM (24 GB recommended).",
    ),
}

DEFAULT_MODEL_ID = "qwen2.5-3b-instruct-q4km"


def list_models() -> list[ModelSpec]:
    return list(MODELS.values())


def get_model(model_id: str) -> ModelSpec:
    if model_id in MODELS:
        return MODELS[model_id]
    for spec in MODELS.values():
        if spec.filename == model_id or spec.id == model_id.lower():
            return spec
    raise KeyError(f"unknown model: {model_id}")


def model_path(spec: ModelSpec, directory: str | Path | None = None) -> Path:
    return Path(directory or models_dir()) / spec.filename


def is_installed(spec: ModelSpec, directory: str | Path | None = None) -> bool:
    path = model_path(spec, directory)
    return path.is_file() and path.stat().st_size == spec.size_bytes


def verify_model_file(spec: ModelSpec, path: str | Path) -> tuple[bool, str]:
    path = Path(path)
    if not path.is_file():
        return False, "file does not exist"
    size = path.stat().st_size
    if size != spec.size_bytes:
        return False, f"size mismatch: expected {spec.size_bytes}, got {size}"
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != spec.sha256:
        return False, "sha256 mismatch"
    return True, "sha256 verified"


def runtime_context_for(spec: ModelSpec, ram_mb: int | None = None) -> int:
    """Context window to use at runtime, bounded by RAM and the model limit."""
    cap = spec.context_length
    if ram_mb is None:
        return min(cap, 8192 if spec.params_b >= 2 else 4096)
    if ram_mb < 6144:
        return min(cap, 4096)
    if ram_mb < 12288:
        return min(cap, 8192)
    return min(cap, 16384)


def select_model(ram_mb: int) -> ModelSpec:
    """Strongest listed model that fits the machine's RAM."""
    tiers = sorted(MODELS.values(), key=lambda s: s.params_b, reverse=True)
    for spec in tiers:
        if ram_mb >= spec.recommended_ram_mb:
            return spec
    for spec in tiers:
        if ram_mb >= spec.min_ram_mb:
            return spec
    return MODELS["qwen2.5-0.5b-instruct-q4km"]


def stronger_model(current_id: str, ram_mb: int) -> ModelSpec | None:
    """Next stronger tier above the current model that fits in RAM, or None.

    Upgrades are offered one tier at a time so the download stays as small as
    possible while still materially improving reasoning.
    """
    try:
        current = get_model(current_id)
    except KeyError:
        current = None
    tiers = sorted(MODELS.values(), key=lambda s: s.params_b)
    for spec in tiers:
        if current is not None and spec.params_b <= current.params_b:
            continue
        if ram_mb >= spec.min_ram_mb:
            return spec
    return None


def hardware_fit(spec: ModelSpec, ram_mb: int) -> dict:
    if ram_mb >= spec.recommended_ram_mb:
        verdict = "excellent"
    elif ram_mb >= spec.min_ram_mb:
        verdict = "tight"
    else:
        verdict = "insufficient"
    return {
        "model": spec.id,
        "ram_mb": ram_mb,
        "min_ram_mb": spec.min_ram_mb,
        "recommended_ram_mb": spec.recommended_ram_mb,
        "verdict": verdict,
        "fits": ram_mb >= spec.min_ram_mb,
    }


def download_model(spec: ModelSpec, directory: str | Path | None = None,
                   progress_cb: Callable[[int, int], None] | None = None,
                   timeout: int = 60) -> Path:
    """Download a model and verify its SHA-256 before making it visible."""
    dest_dir = Path(directory or models_dir())
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = model_path(spec, dest_dir)
    if is_installed(spec, dest_dir):
        ok, _ = verify_model_file(spec, dest)
        if ok:
            return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(spec.url, headers={"User-Agent": "AI-OS-ModelManager/1.0"})
    digest = hashlib.sha256()
    done = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress_cb:
                    try:
                        progress_cb(done, spec.size_bytes)
                    except Exception:
                        pass
        if done != spec.size_bytes:
            raise ValueError(f"unexpected size {done}, expected {spec.size_bytes}")
        if digest.hexdigest() != spec.sha256:
            raise ValueError("sha256 verification failed")
        os.replace(tmp, dest)
        return dest
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def installed_models(directory: str | Path | None = None) -> list[ModelSpec]:
    return [s for s in MODELS.values() if is_installed(s, directory)]


def write_registry(directory: str | Path | None = None) -> Path:
    """Write a machine-readable model manifest next to downloaded models."""
    dest_dir = Path(directory or models_dir())
    path = dest_dir / "models.json"
    data = {
        "default": DEFAULT_MODEL_ID,
        "models": [s.to_dict() for s in MODELS.values()],
        "updated_at": time.time(),
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path
