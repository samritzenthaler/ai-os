"""Package manager adapters for the AI OS universal updater.

Every adapter reports honest capabilities.  Operations a package manager does
not support are reported as unsupported instead of being silently ignored.

A runner is a callable ``runner(argv, env=None, timeout=600) -> (rc, stdout,
stderr)``.  This makes the adapters testable without touching the host.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from ..util import clip

Runner = Callable[..., tuple[int, str, str]]


def default_runner(argv, env: dict | None = None, timeout: float = 600) -> tuple[int, str, str]:
    """Run an argv list (never a shell unless the caller passed ``sh -c``)."""
    full_env = os.environ.copy()
    if env:
        full_env.update({str(k): str(v) for k, v in env.items()})
    try:
        proc = subprocess.run(
            [str(a) for a in argv],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=full_env,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (
            exc.stdout.decode("utf-8", "replace") if exc.stdout else "")
        return 124, out or "", f"timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except OSError as exc:
        return 126, "", str(exc)


class UnsupportedOperation(Exception):
    """Raised when an adapter or the updater cannot perform an operation."""

    def __init__(self, operation: str, detail: str = ""):
        super().__init__(f"{operation}: {detail}" if detail else operation)
        self.operation = operation
        self.detail = detail


@dataclass
class UpdateInfo:
    name: str
    current_version: str = ""
    new_version: str = ""
    repo: str = ""
    security: bool = False
    size: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UpdateList:
    adapter: str = ""
    supported: bool = True
    updates: list[UpdateInfo] = field(default_factory=list)
    detail: str = ""
    error: str = ""
    raw: str = ""
    exit_code: int | None = None

    @property
    def count(self) -> int:
        return len(self.updates)

    def security_names(self) -> list[str]:
        return [u.name for u in self.updates if u.security]

    def to_dict(self) -> dict:
        return {
            "adapter": self.adapter,
            "supported": self.supported,
            "count": self.count,
            "updates": [u.to_dict() for u in self.updates],
            "detail": self.detail,
            "error": self.error,
            "exit_code": self.exit_code,
        }


@dataclass
class AdapterResult:
    adapter: str = ""
    action: str = ""
    supported: bool = True
    ok: bool = False
    upgraded: bool = False
    exit_code: int | None = None
    detail: str = ""
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    packages: list[str] = field(default_factory=list)
    security_only: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


class PackageAdapter:
    """Base class for package manager adapters."""

    name = "none"
    binary = ""
    display_name = "none"

    def __init__(self, runner: Runner | None = None, root: str | os.PathLike = "/",
                 manifest: Any = None, probe: bool = True):
        self.runner: Runner = runner or default_runner
        self.root = str(root)
        self.manifest = manifest
        self._available: bool | None = None
        if probe:
            self._available = self._probe(self.binary) if self.binary else False

    # -- availability ------------------------------------------------------
    def _probe(self, binary: str) -> bool:
        if not binary:
            return False
        try:
            rc, _, _ = self.runner(
                ["sh", "-c", f"command -v {shlex.quote(binary)} >/dev/null 2>&1"],
                env=None,
                timeout=30,
            )
        except Exception:
            return False
        return rc == 0

    @property
    def available(self) -> bool:
        if self._available is None:
            self._available = self._probe(self.binary) if self.binary else False
        return bool(self._available)

    def capabilities(self) -> dict:
        caps = {
            "adapter": self.name,
            "available": self.available,
            "packages": False,
            "kernel": False,
            "drivers": False,
            "firmware": False,
            "snapshots": False,
            "rollback": False,
            "service_refresh": False,
            "update_check": False,
            "security_only": False,
        }
        if self.available:
            caps.update(self.capabilities_if_available())
            caps["adapter"] = self.name
            caps["available"] = True
        return caps

    def capabilities_if_available(self) -> dict:
        return {}

    # -- helpers -----------------------------------------------------------
    def _env(self) -> dict[str, str] | None:
        if self.root in ("/", ""):
            return None
        return {"AIOS_ROOT": self.root, "ROOT": self.root}

    def run(self, argv: list[str], timeout: float = 600, env: dict | None = None) -> tuple[int, str, str]:
        merged = self._env()
        if env:
            merged = {**(merged or {}), **{str(k): str(v) for k, v in env.items()}}
        return self.runner(argv, env=merged, timeout=timeout)

    def _unavailable(self, action: str) -> AdapterResult:
        return AdapterResult(
            adapter=self.name,
            action=action,
            supported=False,
            ok=False,
            detail=f"{self.name}: required tool '{self.binary}' was not found; "
                   f"package maintenance is not available on this system",
        )

    def _unavailable_list(self) -> UpdateList:
        return UpdateList(
            adapter=self.name,
            supported=False,
            detail=f"{self.name}: required tool '{self.binary}' was not found; "
                   f"cannot check for package updates",
        )

    # -- interface ---------------------------------------------------------
    def check_updates(self) -> UpdateList:
        raise NotImplementedError

    def update(self, security_only: bool = False) -> AdapterResult:
        raise NotImplementedError

    def installed_version(self, name: str) -> str | None:
        return None

    def is_installed(self, name: str) -> bool | None:
        if not self.available:
            return None
        return self.installed_version(name) is not None


class AptAdapter(PackageAdapter):
    name = "apt"
    binary = "apt-get"
    display_name = "APT (Debian/Ubuntu)"

    def capabilities_if_available(self) -> dict:
        return {
            "packages": True,
            "kernel": True,
            "drivers": True,
            "firmware": True,
            "service_refresh": True,
            "update_check": True,
            "security_only": True,
        }

    def check_updates(self) -> UpdateList:
        if not self.available:
            return self._unavailable_list()
        rc, out, err = self.run(["apt-get", "update"], timeout=600)
        if rc != 0:
            return UpdateList(
                adapter=self.name, supported=True,
                detail=f"apt-get update failed (exit {rc})",
                error=clip((err or out).strip(), 500), exit_code=rc,
            )
        rc, out, err = self.run(["apt-get", "-s", "upgrade"], timeout=300)
        if rc != 0:
            return UpdateList(
                adapter=self.name, supported=True,
                detail=f"apt-get -s upgrade failed (exit {rc})",
                error=clip((err or out).strip(), 500), exit_code=rc,
            )
        updates: list[UpdateInfo] = []
        pattern = re.compile(r"^Inst\s+(\S+)\s+\[([^\]]+)\]\s+\((\S+)\s+(\S+)")
        for line in out.splitlines():
            match = pattern.match(line.strip())
            if not match:
                continue
            pkg, current, new_ver, repo = match.groups()
            update = UpdateInfo(
                name=pkg,
                current_version=current,
                new_version=new_ver,
                repo=repo,
                security="security" in repo.lower(),
            )
            if not any(u.name == pkg for u in updates):
                updates.append(update)
        return UpdateList(
            adapter=self.name,
            supported=True,
            updates=updates,
            detail=f"{len(updates)} upgrade(s) available",
            raw=clip(out, 4000),
            exit_code=rc,
        )

    def update(self, security_only: bool = False) -> AdapterResult:
        if not self.available:
            return self._unavailable("update")
        action = "update-security" if security_only else "update"
        packages: list[str] = []
        if security_only:
            listing = self.check_updates()
            if listing.error:
                return AdapterResult(
                    adapter=self.name, action=action, supported=True, ok=False,
                    exit_code=listing.exit_code,
                    detail=f"cannot determine security updates: {listing.error}",
                )
            packages = [u.name for u in listing.updates if u.security]
            if not packages:
                return AdapterResult(
                    adapter=self.name, action=action, supported=True, ok=True,
                    upgraded=False, packages=[],
                    detail="no security updates available",
                )
            argv = ["apt-get", "install", "-y", "--only-upgrade", *packages]
        else:
            argv = [
                "apt-get", "-y",
                "-o", "Dpkg::Options::=--force-confdef",
                "-o", "Dpkg::Options::=--force-confold",
                "upgrade",
            ]
        rc, out, err = self.run(argv, timeout=3600)
        ok = rc == 0
        return AdapterResult(
            adapter=self.name,
            action=action,
            supported=True,
            ok=ok,
            upgraded=ok,
            exit_code=rc,
            detail="apt upgrade completed" if ok else f"apt upgrade failed (exit {rc})",
            stdout_excerpt=clip(out, 4000),
            stderr_excerpt=clip(err, 4000),
            packages=packages,
            security_only=security_only,
        )

    def installed_version(self, name: str) -> str | None:
        if not self.available:
            return None
        rc, out, _ = self.run(["dpkg-query", "-W", "-f=${Version}", name], timeout=60)
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0]
        return None


class PacmanAdapter(PackageAdapter):
    name = "pacman"
    binary = "pacman"
    display_name = "pacman (Arch)"

    def capabilities_if_available(self) -> dict:
        return {
            "packages": True,
            "kernel": True,
            "drivers": True,
            "firmware": True,
            "service_refresh": False,
            "update_check": True,
            "security_only": False,
        }

    def check_updates(self) -> UpdateList:
        if not self.available:
            return self._unavailable_list()
        rc, out, err = self.run(["pacman", "-Qu"], timeout=300)
        updates: list[UpdateInfo] = []
        pattern = re.compile(r"^(\S+)\s+(\S+)\s+->\s+(\S+)")
        for line in out.splitlines():
            match = pattern.match(line.strip())
            if match:
                pkg, current, new_ver = match.groups()
                updates.append(UpdateInfo(name=pkg, current_version=current, new_version=new_ver, repo=""))
        note = "pacman does not classify security updates; security-only updates are unsupported"
        if rc not in (0, 1):
            return UpdateList(
                adapter=self.name, supported=True,
                detail=f"pacman -Qu failed (exit {rc})",
                error=clip((err or out).strip(), 500), exit_code=rc,
            )
        return UpdateList(
            adapter=self.name,
            supported=True,
            updates=updates,
            detail=f"{len(updates)} update(s) available; {note}",
            raw=clip(out, 4000),
            exit_code=rc,
        )

    def update(self, security_only: bool = False) -> AdapterResult:
        if not self.available:
            return self._unavailable("update")
        if security_only:
            return AdapterResult(
                adapter=self.name, action="update-security", supported=False, ok=False,
                detail="pacman does not support security-only updates; use a full system upgrade",
                security_only=True,
            )
        rc, out, err = self.run(["pacman", "-Syu", "--noconfirm"], timeout=3600)
        ok = rc == 0
        return AdapterResult(
            adapter=self.name,
            action="update",
            supported=True,
            ok=ok,
            upgraded=ok,
            exit_code=rc,
            detail="pacman -Syu completed" if ok else f"pacman -Syu failed (exit {rc})",
            stdout_excerpt=clip(out, 4000),
            stderr_excerpt=clip(err, 4000),
        )


_ARCH_SUFFIXES = ("x86_64", "noarch", "i686", "i386", "aarch64", "arm64", "all")


class DnfAdapter(PackageAdapter):
    name = "dnf"
    binary = "dnf"
    display_name = "DNF (Fedora)"

    def capabilities_if_available(self) -> dict:
        return {
            "packages": True,
            "kernel": True,
            "drivers": True,
            "firmware": True,
            "service_refresh": True,
            "update_check": True,
            "security_only": True,
        }

    def check_updates(self) -> UpdateList:
        if not self.available:
            return self._unavailable_list()
        rc, out, err = self.run(["dnf", "-q", "check-update"], timeout=900)
        if rc == 0:
            return UpdateList(adapter=self.name, supported=True, updates=[],
                              detail="0 updates available", raw=clip(out, 4000), exit_code=0)
        if rc not in (100, 1) or (rc == 1 and not out.strip()):
            return UpdateList(
                adapter=self.name, supported=True,
                detail=f"dnf check-update failed (exit {rc})",
                error=clip((err or out).strip(), 500), exit_code=rc,
            )
        updates: list[UpdateInfo] = []
        pattern = re.compile(r"^(\S+)\s+(\S+)\s+(\S+)\s*$")
        for line in out.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("Last metadata", "Obsoleting", "Security:", "-")):
                continue
            match = pattern.match(stripped)
            if not match:
                continue
            full_name, new_ver, repo = match.groups()
            name = full_name
            if "." in full_name:
                stem, suffix = full_name.rsplit(".", 1)
                if suffix in _ARCH_SUFFIXES:
                    name = stem
            if repo in ("updateinfo", "updates"):
                # updateinfo summary lines are not package lines
                if new_ver.lower() in ("security", "bugfix", "enhancement"):
                    continue
            updates.append(UpdateInfo(
                name=name, current_version="", new_version=new_ver, repo=repo,
                security="security" in repo.lower(),
            ))
        return UpdateList(
            adapter=self.name,
            supported=True,
            updates=updates,
            detail=f"{len(updates)} update(s) available",
            raw=clip(out, 4000),
            exit_code=rc,
        )

    def update(self, security_only: bool = False) -> AdapterResult:
        if not self.available:
            return self._unavailable("update")
        action = "update-security" if security_only else "update"
        argv = ["dnf", "-y", "upgrade"]
        if security_only:
            argv.append("--security")
        rc, out, err = self.run(argv, timeout=3600)
        ok = rc == 0
        return AdapterResult(
            adapter=self.name,
            action=action,
            supported=True,
            ok=ok,
            upgraded=ok,
            exit_code=rc,
            detail="dnf upgrade completed" if ok else f"dnf upgrade failed (exit {rc})",
            stdout_excerpt=clip(out, 4000),
            stderr_excerpt=clip(err, 4000),
            security_only=security_only,
        )


class ApkAdapter(PackageAdapter):
    name = "apk"
    binary = "apk"
    display_name = "apk (Alpine)"

    def capabilities_if_available(self) -> dict:
        return {
            "packages": True,
            "kernel": True,
            "drivers": True,
            "firmware": True,
            "service_refresh": False,
            "update_check": True,
            "security_only": False,
        }

    def check_updates(self) -> UpdateList:
        if not self.available:
            return self._unavailable_list()
        rc, out, err = self.run(["apk", "update"], timeout=600)
        if rc != 0:
            return UpdateList(
                adapter=self.name, supported=True,
                detail=f"apk update failed (exit {rc})",
                error=clip((err or out).strip(), 500), exit_code=rc,
            )
        rc, out, err = self.run(["apk", "version", "-l", "<"], timeout=300)
        if rc != 0:
            return UpdateList(
                adapter=self.name, supported=True,
                detail=f"apk version failed (exit {rc})",
                error=clip((err or out).strip(), 500), exit_code=rc,
            )
        updates: list[UpdateInfo] = []
        pattern = re.compile(r"^(.+?)-(\d[^\s]*)\s+<\s+(\S+)")
        for line in out.splitlines():
            match = pattern.match(line.strip())
            if match:
                pkg, current, new_ver = match.groups()
                updates.append(UpdateInfo(name=pkg, current_version=current, new_version=new_ver, repo=""))
        return UpdateList(
            adapter=self.name,
            supported=True,
            updates=updates,
            detail=f"{len(updates)} update(s) available",
            raw=clip(out, 4000),
            exit_code=rc,
        )

    def update(self, security_only: bool = False) -> AdapterResult:
        if not self.available:
            return self._unavailable("update")
        if security_only:
            return AdapterResult(
                adapter=self.name, action="update-security", supported=False, ok=False,
                detail="apk does not support security-only updates; use a full upgrade",
                security_only=True,
            )
        rc, out, err = self.run(["apk", "upgrade", "-a"], timeout=3600)
        ok = rc == 0
        return AdapterResult(
            adapter=self.name,
            action="update",
            supported=True,
            ok=ok,
            upgraded=ok,
            exit_code=rc,
            detail="apk upgrade completed" if ok else f"apk upgrade failed (exit {rc})",
            stdout_excerpt=clip(out, 4000),
            stderr_excerpt=clip(err, 4000),
        )


class NullAdapter(PackageAdapter):
    """Adapter for systems without a supported package manager (e.g. BusyBox)."""

    name = "none"
    binary = ""
    display_name = "no supported package manager"

    def __init__(self, runner: Runner | None = None, root: str | os.PathLike = "/",
                 manifest: Any = None, probe: bool = False, detail: str = ""):
        super().__init__(runner=runner, root=root, manifest=manifest, probe=False)
        self._available = False
        self.detail = detail or (
            "no supported package manager for this system (base: "
            f"{getattr(manifest, 'base', '') or 'unknown'}); package updates are unsupported"
        )

    def capabilities(self) -> dict:
        caps = super().capabilities()
        caps["detail"] = self.detail
        return caps

    def check_updates(self) -> UpdateList:
        return UpdateList(adapter=self.name, supported=False, detail=self.detail)

    def update(self, security_only: bool = False) -> AdapterResult:
        return AdapterResult(
            adapter=self.name,
            action="update-security" if security_only else "update",
            supported=False,
            ok=False,
            detail=self.detail,
            security_only=security_only,
        )


def detect_adapter(manifest: Any, runner: Runner | None = None, root: str | os.PathLike = "/",
                   probe: bool = True) -> PackageAdapter:
    """Pick the package manager adapter that matches the manifest."""
    base = getattr(manifest, "base", "") if manifest is not None else ""
    managers = list(getattr(manifest, "package_managers", []) or []) if manifest is not None else []
    managers_lower = {str(m).lower() for m in managers}
    # Explicit package manager entries in the manifest take precedence.
    if "pacman" in managers_lower:
        return PacmanAdapter(runner=runner, root=root, manifest=manifest, probe=probe)
    if "dnf" in managers_lower:
        return DnfAdapter(runner=runner, root=root, manifest=manifest, probe=probe)
    if "apk" in managers_lower:
        return ApkAdapter(runner=runner, root=root, manifest=manifest, probe=probe)
    if "apt" in managers_lower or "apt-get" in managers_lower:
        return AptAdapter(runner=runner, root=root, manifest=manifest, probe=probe)
    if base == "arch":
        return PacmanAdapter(runner=runner, root=root, manifest=manifest, probe=probe)
    if base == "fedora":
        return DnfAdapter(runner=runner, root=root, manifest=manifest, probe=probe)
    if base == "debian":
        return AptAdapter(runner=runner, root=root, manifest=manifest, probe=probe)
    detail = (
        f"no supported package manager for this system (base: {base or 'unknown'}, "
        f"managers: {', '.join(managers) or 'none'}); package updates are unsupported"
    )
    return NullAdapter(runner=runner, root=root, manifest=manifest, detail=detail)
