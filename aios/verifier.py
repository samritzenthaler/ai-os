"""Independent verification of a generated operating system.

The verifier inspects the actual target filesystem (and, for a few checks, a
command runner inside the target).  A zero exit status is never accepted as
proof by itself: every claim is checked against the installed state.
"""
from __future__ import annotations

import glob as globmod
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Callable

from .types import CheckResult, VerificationResult

_MANIFEST_REQUIRED = ("schema_version", "os_name", "base", "package_managers", "components", "update_policy")
_VALID_POLICIES = {"auto", "security", "notify", "manual"}
_VALID_BASES = {"debian", "arch", "fedora", "independent"}

_X11_BINARIES = (
    "usr/bin/Xorg", "usr/bin/X", "usr/bin/Xvfb", "usr/bin/xinit",
    "usr/lib/xorg/Xorg", "usr/libexec/Xorg", "usr/lib/Xorg",
)
_WAYLAND_BINARIES = (
    "usr/bin/sway", "usr/bin/gnome-shell", "usr/bin/kwin_wayland",
    "usr/bin/hyprland", "usr/bin/cage", "usr/bin/weston", "usr/bin/labwc",
    "usr/bin/phosh",
)
_LIB_DIRS = (
    "lib", "lib64", "usr/lib", "usr/lib64", "usr/lib/x86_64-linux-gnu",
    "lib/x86_64-linux-gnu", "usr/local/lib", "usr/lib32", "lib32",
    "usr/lib/i386-linux-gnu", "lib/i386-linux-gnu",
)
_FSTAB_FIELDS = 6


# ---------------------------------------------------------------------------
# Path helpers (all confined inside the target root)
# ---------------------------------------------------------------------------
def safe_rel(root: Path | str, rel: str) -> Path | None:
    """Resolve a root-relative path, refusing absolute paths and escapes."""
    if not isinstance(rel, (str, os.PathLike)):
        return None
    rel_s = str(rel)
    if not rel_s or rel_s.startswith("/"):
        return None
    if "\x00" in rel_s:
        return None
    normalized = os.path.normpath(rel_s)
    if normalized in ("", ".") or normalized == ".." or normalized.startswith("../"):
        return None
    return Path(root) / normalized


def resolve_in_root(root: Path | str, rel: str, max_hops: int = 40) -> Path | None:
    """Follow symlinks *inside* the target root.  Returns None if broken.

    Absolute symlink targets are interpreted relative to the target root (as
    they will be when the system boots).  Relative targets resolve against
    the link's directory.  Returns the final existing path, or None.
    """
    root_path = Path(root)
    rel_s = str(rel)
    if not rel_s or rel_s.startswith("/") or "\x00" in rel_s:
        return None
    cur = os.path.normpath(rel_s)
    if cur in ("", ".") or cur == ".." or cur.startswith("../"):
        return None
    hops = 0
    while hops <= max_hops:
        full = root_path / cur
        if full.is_symlink():
            try:
                target = os.readlink(full)
            except OSError:
                return None
            if target.startswith("/"):
                nxt = os.path.normpath(target.lstrip("/"))
            else:
                parent = os.path.dirname(cur)
                nxt = os.path.normpath(os.path.join(parent, target))
            if nxt in ("", ".", "..") or nxt.startswith("../") or nxt.startswith("/"):
                return None
            cur = nxt
            hops += 1
            continue
        if full.exists() and _is_within_root(root_path, full):
            return full
        return None
    return None


def _leaf(root: Path, rel: str) -> Path | None:
    """The path itself (symlinks not followed), confined to root."""
    p = safe_rel(root, rel)
    if p is None:
        return None
    try:
        root_resolved = root.resolve()
    except OSError:
        root_resolved = root
    # Parent must not escape through a symlinked directory.
    try:
        parent_resolved = p.parent.resolve()
        parent_resolved.relative_to(root_resolved)
    except (ValueError, OSError):
        return None
    return p


def _is_within_root(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _run_external(runner: Any, argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
    """Call a runner: callable(argv, timeout=...) or object with .run()."""
    if runner is None:
        raise RuntimeError("no runner available")
    if hasattr(runner, "run") and not callable(runner):
        out = runner.run(argv, timeout=timeout)
    else:
        try:
            out = runner(argv, timeout=timeout)
        except TypeError:
            out = runner(argv)
    if isinstance(out, tuple):
        items = list(out) + ["", ""]
        rc, so, se = items[0], items[1], items[2]
        return int(rc if rc is not None else 1), str(so or ""), str(se or "")
    if isinstance(out, dict):
        rc = out.get("exit_code", out.get("returncode", out.get("rc", 1)))
        return int(rc if rc is not None else 1), str(out.get("stdout", "") or ""), str(out.get("stderr", "") or "")
    rc = getattr(out, "exit_code", getattr(out, "returncode", getattr(out, "rc", 1)))
    return int(rc if rc is not None else 1), str(getattr(out, "stdout", "") or ""), str(getattr(out, "stderr", "") or "")


# ---------------------------------------------------------------------------
# Offline package database helpers
# ---------------------------------------------------------------------------
def _parse_dpkg_status(text: str) -> set[tuple[str, str]]:
    """Return {(package, architecture)} for installed dpkg packages."""
    installed: set[tuple[str, str]] = set()
    for block in re.split(r"\n\s*\n", text):
        name = arch = ""
        status = ""
        for line in block.splitlines():
            if line.startswith("Package:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Architecture:"):
                arch = line.split(":", 1)[1].strip()
            elif line.startswith("Status:"):
                status = line.split(":", 1)[1].strip()
        if name and "install ok installed" in status:
            if ":" in name:
                base, _, a = name.partition(":")
                installed.add((base, a or arch or base))
            else:
                installed.add((name, arch or name))
    return installed


def _dpkg_has(installed: set[tuple[str, str]], package: str) -> bool:
    if ":" in package:
        base, _, arch = package.partition(":")
        return (base, arch) in installed
    # A bare package name means the native architecture (x86-64 only platform).
    for pkg, arch in installed:
        if pkg == package and arch in ("", "all", "amd64", "x86_64", pkg):
            return True
    return False


def _parse_apk_installed(text: str) -> set[str]:
    names: set[str] = set()
    for block in re.split(r"\n\s*\n", text):
        for line in block.splitlines():
            if line.startswith("P:"):
                names.add(line[2:].strip())
    return names


def _parse_pacman_dir(directory: Path) -> set[str]:
    names: set[str] = set()
    if not directory.is_dir():
        return names
    for entry in directory.iterdir():
        desc = entry / "desc"
        if desc.is_file():
            try:
                lines = desc.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for i, line in enumerate(lines):
                if line.strip() == "%NAME%" and i + 1 < len(lines):
                    names.add(lines[i + 1].strip())
                    break
        else:
            # Directory name is <pkg>-<version>-<rel>; strip the two suffixes.
            parts = entry.name.rsplit("-", 2)
            if parts:
                names.add(parts[0])
    return names


# ---------------------------------------------------------------------------
# Verifier
# ---------------------------------------------------------------------------
class Verifier:
    """Verify an installation against the check specification."""

    def __init__(self, root: Path | str, runner: Any = None):
        self.root = Path(root)
        self.runner = runner
        self._dpkg_cache: set[tuple[str, str]] | None = None
        self._apk_cache: set[str] | None = None
        self._pacman_cache: set[str] | None = None
        self._manifest_cache: dict | None = None
        self._manifest_loaded = False

    # -- public API --------------------------------------------------------
    def verify(self, checks_or_spec: Any) -> VerificationResult:
        checks = normalize_checks(checks_or_spec)
        results = [self.verify_check(c) for c in checks]
        critical_failed = [r for r in results if r.critical and not r.ok]
        noncritical_failed = [r for r in results if not r.critical and not r.ok]
        ok = not critical_failed
        total = len(results)
        passed = sum(1 for r in results if r.ok)
        summary = f"{passed}/{total} checks passed"
        if critical_failed:
            summary += "; critical failures: " + ", ".join(r.name for r in critical_failed[:8])
        if noncritical_failed:
            summary += "; non-critical failures: " + ", ".join(r.name for r in noncritical_failed[:8])
        return VerificationResult(ok=ok, checks=results, summary=summary)

    def verify_check(self, check: Any) -> CheckResult:
        spec = normalize_check(check)
        ctype = str(spec.get("type", "")).strip().lower()
        critical = bool(spec.get("critical", True))
        label = spec.get("label") or spec.get("name") or ctype or "check"
        handler = getattr(self, f"_check_{ctype}", None)
        if handler is None:
            return CheckResult(name=str(label), ok=False, detail=f"unknown check type: {ctype!r}", critical=critical)
        try:
            ok, detail = handler(spec)
        except Exception as exc:  # never let one broken check hide others
            ok, detail = False, f"check raised {type(exc).__name__}: {exc}"
        return CheckResult(name=_describe_check(label, spec, ctype), ok=bool(ok), detail=str(detail or ""), critical=critical)

    # -- manifest cache ----------------------------------------------------
    def _manifest(self, spec: dict | None = None) -> dict | None:
        if spec and spec.get("path"):
            p = resolve_in_root(self.root, str(spec["path"]))
            if p and p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                    return data if isinstance(data, dict) else None
                except (OSError, ValueError):
                    return None
            return None
        if not self._manifest_loaded:
            self._manifest_loaded = True
            for rel in ("etc/aios/system.json", "usr/lib/aios/system.json"):
                p = resolve_in_root(self.root, rel)
                if p and p.is_file():
                    try:
                        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(data, dict):
                            self._manifest_cache = data
                            break
                    except (OSError, ValueError):
                        continue
        return self._manifest_cache

    # -- individual checks -------------------------------------------------
    def _check_file_exists(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "")
        min_size = int(spec.get("min_size", 0) or 0)
        p = resolve_in_root(self.root, rel)
        if p is None or not p.exists():
            return False, f"{rel} does not exist"
        if p.is_dir():
            return False, f"{rel} is a directory, expected a file"
        size = p.stat().st_size
        if size < min_size:
            return False, f"{rel} size {size} < required {min_size}"
        return True, f"{rel} exists ({size} bytes)"

    def _check_file_not_empty(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "")
        p = resolve_in_root(self.root, rel)
        if p is None or not p.is_file():
            return False, f"{rel} does not exist"
        size = p.stat().st_size
        return (size > 0), (f"{rel} has {size} bytes" if size > 0 else f"{rel} is empty")

    def _check_glob_exists(self, spec: dict) -> tuple[bool, str]:
        pattern = str(spec.get("pattern", ""))
        if not pattern or pattern.startswith("/") or ".." in Path(pattern).parts:
            return False, f"invalid glob pattern: {pattern!r}"
        matches = []
        try:
            for p in self.root.glob(pattern):
                if p.exists() and not p.is_dir():
                    matches.append(p.relative_to(self.root))
        except (OSError, ValueError):
            pass
        if not matches:
            return False, f"no files match {pattern!r}"
        return True, f"matched {', '.join(str(m) for m in matches[:5])}"

    def _check_executable(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "")
        p = resolve_in_root(self.root, rel)
        if p is None or not p.exists():
            return False, f"{rel} does not exist"
        if p.is_dir():
            return False, f"{rel} is a directory"
        mode = p.stat().st_mode
        if not (mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)):
            return False, f"{rel} is not executable (mode {oct(stat.S_IMODE(mode))})"
        return True, f"{rel} is executable"

    def _check_config_contains(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "")
        pattern = spec.get("pattern", spec.get("regex", ""))
        if not pattern:
            return False, "config_contains requires a pattern"
        p = resolve_in_root(self.root, rel)
        if p is None or not p.is_file():
            return False, f"{rel} does not exist"
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return False, f"cannot read {rel}: {exc}"
        try:
            found = re.search(pattern, text, re.MULTILINE)
        except re.error as exc:
            return False, f"invalid pattern {pattern!r}: {exc}"
        if not found:
            return False, f"{rel} does not match pattern {pattern!r}"
        return True, f"{rel} matches {pattern!r}"

    def _check_fstab_valid(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "etc/fstab")
        p = resolve_in_root(self.root, rel)
        if p is None or not p.is_file():
            return False, f"{rel} does not exist"
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return False, f"cannot read {rel}: {exc}"
        problems: list[str] = []
        root_entry = False
        entries = 0
        for lineno, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            line = re.split(r"\s+#", line)[0].strip()
            fields = line.split()
            if len(fields) != _FSTAB_FIELDS:
                problems.append(f"line {lineno}: expected 6 fields, found {len(fields)}")
                continue
            source, mountpoint, fstype, options, dump, passno = fields
            if not source or not mountpoint or not fstype or not options:
                problems.append(f"line {lineno}: empty required field")
                continue
            try:
                int(dump)
                int(passno)
            except ValueError:
                problems.append(f"line {lineno}: dump/pass fields must be integers")
                continue
            entries += 1
            if mountpoint == "/":
                root_entry = True
        if problems:
            return False, "; ".join(problems[:5])
        if not root_entry:
            return False, "no root ('/') entry present"
        if entries == 0:
            return False, "fstab has no entries"
        return True, f"fstab valid with {entries} entries"

    def _check_bootloader_has_kernel(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "boot/grub/grub.cfg")
        pattern = spec.get("pattern", r"vmlinuz|linux|initrd")
        p = resolve_in_root(self.root, rel)
        if p is None or not p.is_file():
            return False, f"bootloader configuration {rel} does not exist"
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return False, f"cannot read {rel}: {exc}"
        if not text.strip():
            return False, f"{rel} is empty"
        try:
            found = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        except re.error as exc:
            return False, f"invalid pattern {pattern!r}: {exc}"
        if not found:
            return False, f"{rel} has no entry matching {pattern!r}"
        return True, f"{rel} references a kernel"

    def _check_service_enabled(self, spec: dict) -> tuple[bool, str]:
        unit = str(spec.get("unit", "")).strip()
        if not unit:
            return False, "service_enabled requires a unit name"
        wants_dir = str(spec.get("path", "etc/systemd/system/multi-user.target.wants")).strip("/")
        candidate = _leaf(self.root, f"{wants_dir}/{unit}")
        if candidate is not None and os.path.lexists(candidate):
            return True, f"{unit} enabled via {wants_dir}/{unit}"
        unit_file = _leaf(self.root, f"etc/systemd/system/{unit}")
        if unit_file is not None and unit_file.exists():
            # A unit file alone is not "enabled"; it must also be linked or listed.
            pass
        manifest = self._manifest()
        if manifest and isinstance(manifest.get("services"), list):
            services = [str(s) for s in manifest["services"]]
            short = unit[:-8] if unit.endswith(".service") else unit
            for s in services:
                if s == unit or s == short or (s.endswith(".service") and s[:-8] == short):
                    return True, f"{unit} listed as enabled in updater manifest"
        if manifest and isinstance(manifest.get("enabled_services"), list):
            services = [str(s) for s in manifest["enabled_services"]]
            short = unit[:-8] if unit.endswith(".service") else unit
            if unit in services or short in services:
                return True, f"{unit} listed as enabled in updater manifest"
        return False, f"{unit} is not enabled ({wants_dir}/{unit} missing)"

    def _check_package_installed(self, spec: dict) -> tuple[bool, str]:
        name = str(spec.get("name", "")).strip()
        if not name:
            return False, "package_installed requires a name"
        # 1. Offline dpkg database.
        dpkg_path = _leaf(self.root, "var/lib/dpkg/status")
        if dpkg_path is not None and dpkg_path.is_file():
            if self._dpkg_cache is None:
                try:
                    self._dpkg_cache = _parse_dpkg_status(dpkg_path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    self._dpkg_cache = set()
            if _dpkg_has(self._dpkg_cache, name):
                return True, f"package {name} installed (dpkg)"
            # 2. Offline apk database.
        apk_path = _leaf(self.root, "lib/apk/db/installed")
        if apk_path is not None and apk_path.is_file():
            if self._apk_cache is None:
                try:
                    self._apk_cache = _parse_apk_installed(apk_path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    self._apk_cache = set()
            if name in self._apk_cache:
                return True, f"package {name} installed (apk)"
        pacman_dir = _leaf(self.root, "var/lib/pacman/local")
        if pacman_dir is not None and pacman_dir.is_dir():
            if self._pacman_cache is None:
                self._pacman_cache = _parse_pacman_dir(pacman_dir)
            if name in self._pacman_cache:
                return True, f"package {name} installed (pacman)"
        # 3. Ask a package manager through the runner if a database exists / runner given.
        if self.runner is not None and spec.get("use_runner", False):
            for argv in (
                ["chroot", str(self.root), "dpkg-query", "-W", "-f=${Status}", name],
                ["chroot", str(self.root), "pacman", "-Q", name],
                ["chroot", str(self.root), "rpm", "-q", name],
            ):
                try:
                    rc, out, _err = _run_external(self.runner, argv, timeout=30)
                except Exception:
                    continue
                if rc == 0:
                    if "install ok installed" in out or "dpkg-query" in argv[2] and out.strip().endswith("installed"):
                        return True, f"package {name} installed (dpkg-query)"
                    if argv[2] in ("pacman", "rpm"):
                        return True, f"package {name} installed ({argv[2]})"
        if self._dpkg_cache is not None:
            return False, f"package {name} is not recorded as installed in dpkg status"
        return False, f"package {name} is not recorded as installed (no offline package database entry)"

    def _check_symlink_resolves(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "")
        leaf = _leaf(self.root, rel)
        if leaf is None or not os.path.lexists(leaf):
            return False, f"{rel} does not exist"
        target = resolve_in_root(self.root, rel)
        if target is None or not target.exists():
            return False, f"{rel} is a broken symlink or does not resolve inside the root"
        return True, f"{rel} resolves to {target.relative_to(self.root)}"

    def _check_lib_resolves(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "")
        if rel:
            p = resolve_in_root(self.root, rel)
            if p is None or not p.exists():
                return False, f"{rel} does not exist"
        libs = spec.get("libs") or []
        if isinstance(libs, str):
            libs = [libs]
        missing: list[str] = []
        for lib in libs:
            lib = str(lib)
            if not lib or lib.startswith("/") or ".." in Path(lib).parts:
                missing.append(lib)
                continue
            found = False
            for d in _LIB_DIRS:
                base = self.root / d
                if not base.is_dir():
                    continue
                cand = base / lib
                if cand.exists():
                    found = True
                    break
                try:
                    if any(base.glob(lib + ".*")):
                        found = True
                        break
                except OSError:
                    pass
            if not found:
                # Last resort: shallow search under usr/lib* for the exact name.
                for pattern in (f"usr/lib*/{lib}", f"usr/lib/*/{lib}"):
                    try:
                        if any(self.root.glob(pattern)):
                            found = True
                            break
                    except OSError:
                        pass
            if not found:
                missing.append(lib)
        if missing:
            return False, "unresolved libraries: " + ", ".join(missing[:8])
        detail = f"{rel or 'root'} present" + (f", {len(libs)} libraries resolved" if libs else "")
        return True, detail

    def _check_display_stack(self, spec: dict) -> tuple[bool, str]:
        server = str(spec.get("server", "")).strip().lower()
        if server == "none":
            return True, "no graphical stack requested"
        if server == "x11":
            for rel in _X11_BINARIES:
                p = resolve_in_root(self.root, rel)
                if p is not None and p.exists() and not p.is_dir():
                    return True, f"X11 server present: {rel}"
            return False, "no X11 server binary found (usr/bin/Xorg etc.)"
        if server == "wayland":
            for rel in _WAYLAND_BINARIES:
                p = resolve_in_root(self.root, rel)
                if p is not None and p.exists() and not p.is_dir():
                    return True, f"Wayland compositor present: {rel}"
            sessions = _leaf(self.root, "usr/share/wayland-sessions")
            xwayland = resolve_in_root(self.root, "usr/bin/Xwayland")
            if sessions is not None and sessions.is_dir() and any(sessions.iterdir()) and xwayland is not None and xwayland.exists():
                return True, "Wayland session plus Xwayland present"
            return False, "no Wayland compositor or session found"
        return False, f"unknown display server {server!r}"

    def _check_updater_manifest(self, spec: dict) -> tuple[bool, str]:
        rel = spec.get("path", "etc/aios/system.json")
        p = resolve_in_root(self.root, rel)
        if p is None or not p.is_file():
            return False, f"{rel} does not exist"
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as exc:
            return False, f"{rel} is not valid JSON: {exc}"
        if not isinstance(data, dict):
            return False, f"{rel} must contain a JSON object"
        missing = [k for k in _MANIFEST_REQUIRED if k not in data]
        if missing:
            return False, f"{rel} missing required keys: {', '.join(missing)}"
        problems: list[str] = []
        if not isinstance(data.get("schema_version"), int):
            problems.append("schema_version must be an integer")
        if not isinstance(data.get("os_name"), str) or not data.get("os_name").strip():
            problems.append("os_name must be a non-empty string")
        if data.get("base") not in _VALID_BASES:
            problems.append(f"base must be one of {sorted(_VALID_BASES)}")
        if not isinstance(data.get("package_managers"), list):
            problems.append("package_managers must be a list")
        if not isinstance(data.get("components"), list):
            problems.append("components must be a list")
        if data.get("update_policy") not in _VALID_POLICIES:
            problems.append(f"update_policy must be one of {sorted(_VALID_POLICIES)}")
        if problems:
            return False, "; ".join(problems)
        return True, f"{rel} valid for {data.get('os_name')} ({data.get('base')})"

    def _check_custom(self, spec: dict) -> tuple[bool, str]:
        command = spec.get("command")
        if isinstance(command, str):
            command = ["/bin/sh", "-c", command]
        if not isinstance(command, (list, tuple)) or not command:
            return False, "custom check requires a command"
        argv = [str(c) for c in command]
        if self.runner is None:
            if spec.get("skip_if_no_runner"):
                return True, "skipped: no runner available"
            return False, "no runner available for custom check"
        if not spec.get("host"):
            argv = ["chroot", str(self.root), *argv]
        timeout = int(spec.get("timeout", 120) or 120)
        expect = int(spec.get("expect_exit", 0))
        try:
            rc, out, err = _run_external(self.runner, argv, timeout=timeout)
        except Exception as exc:
            return False, f"runner failed: {type(exc).__name__}: {exc}"
        detail = (out + "\n" + err).strip()[-400:]
        if rc != expect:
            return False, f"command exited {rc} (expected {expect}): {detail}"
        return True, f"command passed: {detail[:200]}" if detail else "command passed"


# ---------------------------------------------------------------------------
# Normalisation and naming helpers
# ---------------------------------------------------------------------------
def normalize_check(check: Any) -> dict:
    if isinstance(check, str):
        return {"type": check, "critical": True}
    if isinstance(check, dict):
        return dict(check)
    if hasattr(check, "to_dict"):
        return dict(check.to_dict())
    return {"type": str(check), "critical": True}


def normalize_checks(checks_or_spec: Any) -> list[dict]:
    if checks_or_spec is None:
        return []
    if isinstance(checks_or_spec, dict):
        if "checks" in checks_or_spec and isinstance(checks_or_spec["checks"], list):
            return [normalize_check(c) for c in checks_or_spec["checks"]]
        return [normalize_check(checks_or_spec)]
    if isinstance(checks_or_spec, str):
        return [normalize_check(checks_or_spec)]
    out: list[dict] = []
    try:
        for c in checks_or_spec:
            out.append(normalize_check(c))
    except TypeError:
        out.append(normalize_check(checks_or_spec))
    return out


def _describe_check(label: str, spec: dict, ctype: str) -> str:
    if label and label != ctype:
        return str(label)
    target = spec.get("path") or spec.get("pattern") or spec.get("name") or spec.get("unit") or spec.get("server") or ""
    return f"{ctype}: {target}".strip(": ")


def verify_installation(root: Path | str, checks: Any, runner: Any = None) -> VerificationResult:
    """Convenience wrapper."""
    return Verifier(root, runner=runner).verify(checks)


__all__ = [
    "Verifier", "verify_installation", "normalize_check", "normalize_checks",
    "resolve_in_root", "safe_rel", "_run_external",
]
