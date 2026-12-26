"""Small helpers shared across AI OS modules."""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import time
from typing import Any, Iterable


def now() -> float:
    return time.time()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_command(command: Any) -> str:
    """Canonical text form of a command, used to bind approvals."""
    if isinstance(command, (list, tuple)):
        return shlex.join(str(c) for c in command)
    return " ".join(str(command).split())


_SECRET_PATTERNS = [
    re.compile(r"(?i)(password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key)\s*[=:]\s*\S+"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"),
]


def redact_secrets(text: str) -> str:
    """Remove credentials and private-key material from text."""
    out = text or ""
    for pat in _SECRET_PATTERNS:
        if pat.groups and pat.groups >= 1 and pat.pattern.startswith("(?i)(https?://)"):
            out = pat.sub(r"\1***@", out)
        else:
            out = pat.sub("[redacted]", out)
    return out


def clip(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    return text[:head] + f"\n...[{len(text) - limit} chars omitted]...\n" + text[-tail:]


def chunks(items: Iterable, size: int):
    batch = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch
