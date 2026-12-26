"""Reader for GGUF model metadata (no external dependencies).

Only the header key/value table is parsed.  This gives context length, model
name, architecture, licence and quantisation type without loading the model.
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Any, BinaryIO

GGUF_MAGIC = b"GGUF"
# GGUF value types: 0..6 scalars, 7 bool, 8 string, 9 array, 10..12 wide scalars
_SCALAR_FORMATS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 10: "Q", 11: "q", 12: "d"}
_SCALAR_SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 10: 8, 11: 8, 12: 8}
_TYPE_NAMES = {
    0: "uint8", 1: "int8", 2: "uint16", 3: "int16", 4: "uint32", 5: "int32", 6: "float32",
    7: "bool", 8: "string", 9: "array", 10: "uint64", 11: "int64", 12: "float64",
}


class GGUFError(ValueError):
    pass


def _read_exact(fh: BinaryIO, n: int) -> bytes:
    data = fh.read(n)
    if len(data) != n:
        raise GGUFError("unexpected end of GGUF file")
    return data


def _read_string(fh: BinaryIO) -> str:
    length = struct.unpack("<Q", _read_exact(fh, 8))[0]
    if length > 64 * 1024 * 1024:
        raise GGUFError("string too large")
    return _read_exact(fh, length).decode("utf-8", "replace")


def _read_value(fh: BinaryIO, vtype: int, depth: int = 0) -> Any:
    if vtype in _SCALAR_FORMATS:
        fmt = "<" + _SCALAR_FORMATS[vtype]
        value = struct.unpack(fmt, _read_exact(fh, _SCALAR_SIZES[vtype]))[0]
        if vtype == 7:
            return bool(value)
        return value
    if vtype == 8:
        return _read_string(fh)
    if vtype == 9:
        if depth > 2:
            raise GGUFError("nesting too deep")
        item_type, count = struct.unpack("<IQ", _read_exact(fh, 12))
        if count > 5_000_000:
            raise GGUFError("array too large")
        return [_read_value(fh, item_type, depth + 1) for _ in range(count)]
    raise GGUFError(f"unknown GGUF value type {vtype}")


def read_metadata(path: str | Path, max_kv: int = 4096) -> dict[str, Any]:
    """Return the GGUF key/value metadata table."""
    path = Path(path)
    with path.open("rb") as fh:
        magic = _read_exact(fh, 4)
        if magic != GGUF_MAGIC:
            raise GGUFError("not a GGUF file")
        version, _tensor_count, kv_count = struct.unpack("<IQQ", _read_exact(fh, 20))
        if version not in (1, 2, 3):
            raise GGUFError(f"unsupported GGUF version {version}")
        meta: dict[str, Any] = {}
        for _ in range(min(kv_count, max_kv)):
            key = _read_string(fh)
            vtype = struct.unpack("<I", _read_exact(fh, 4))[0]
            try:
                meta[key] = _read_value(fh, vtype)
            except GGUFError:
                break
    return meta


def describe_model(path: str | Path) -> dict[str, Any]:
    """Return a compact description of a model file."""
    path = Path(path)
    info: dict[str, Any] = {
        "path": str(path),
        "file_size_bytes": path.stat().st_size if path.exists() else 0,
        "name": path.stem,
        "architecture": "",
        "context_length": None,
        "license": "",
        "quantization": "",
        "parameter_count": None,
        "chat_template": False,
    }
    try:
        meta = read_metadata(path)
    except (OSError, GGUFError) as exc:
        info["error"] = str(exc)
        return info
    arch = meta.get("general.architecture", "")
    info["architecture"] = arch
    info["name"] = meta.get("general.name", path.stem)
    info["license"] = meta.get("general.license", "")
    info["license_name"] = meta.get("general.license.name", "")
    info["chat_template"] = bool(meta.get("tokenizer.chat_template"))
    info["context_length"] = (
        meta.get(f"{arch}.context_length") or meta.get("general.context_length") or meta.get("llama.context_length")
    )
    info["embedding_length"] = meta.get(f"{arch}.embedding_length")
    info["block_count"] = meta.get(f"{arch}.block_count")
    info["head_count"] = meta.get(f"{arch}.attention.head_count")
    file_type = meta.get("general.file_type")
    if isinstance(file_type, int):
        # Standard llama.cpp file type enum (abridged).
        types = {
            0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 7: "Q8_0", 8: "Q5_0", 9: "Q5_1",
            10: "Q2_K", 11: "Q3_K_S", 12: "Q3_K_M", 13: "Q3_K_L", 14: "Q4_K_S", 15: "Q4_K_M",
            16: "Q5_K_S", 17: "Q5_K_M", 18: "Q6_K", 19: "IQ2_XXS", 20: "IQ2_XS", 23: "IQ3_S",
            24: "IQ3_M", 25: "IQ4_XS", 30: "BF16",
        }
        info["quantization"] = types.get(file_type, f"type-{file_type}")
    return info


def context_length_from_file(path: str | Path, default: int = 4096) -> int:
    try:
        info = describe_model(path)
        value = info.get("context_length")
        return int(value) if value else default
    except Exception:
        return default
