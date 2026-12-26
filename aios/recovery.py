"""AI-powered Linux recovery workflows for AI OS.

The recovery controller diagnoses an existing (possibly broken) installation
without changing anything, proposes concrete repairs with verification
criteria, and executes approved repairs through the controlled executor.
Personal data is never deleted or overwritten by the generated repairs.
"""
from __future__ import annotations

import glob as globmod
import json
import os
import re
import shutil
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .memory import MemoryStore
from .types import CheckResult, CommandResult
from .util import canonical_command, canonical_json, sha256_text
from .verifier import Verifier, _run_external, normalize_check, resolve_in_root, safe_rel

_MANIFEST_REQUIRED = ("schema_version", "os_name", "base", "package_managers", "components", "update_policy")
_VALID_BASES = {"debian", "arch", "fedora", "independent"}
_BASE_MANAGERS = {"debian": ["apt"], "arch": ["pacman"], "fedora": ["dnf"], "independent": ["busybox"]}
_FS_ERROR_PATTERNS = [
    re.compile(r"EXT4-fs error", re.I), re.compile(r"EXT4-fs \(.*\): error", re.I),
    re.compile(r"XFS .*error", re.I), re.compile(r"BTRFS (error|critical)", re.I),
    re.compile(r"FAT-fs .*error", re.I), re.compile(r"I/O error", re.I),
    re.compile(r"kernel panic", re.I), re.compile(r"Buffer I/O error", re.I),
    re.compile(r"corrupt", re.I),
]
_LOG_ERROR_RE = re.compile(r"\b(error|fatal|failed|panic|segfault)\b", re.I)
_SYMLINK_SCAN_DIRS = ("bin", "sbin", "usr/bin", "usr/sbin", "lib")
_MAX_SCAN_ENTRIES = 20000


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class RecoveryIssue:
    code: str
    severity: str = "critical"  # critical | warning
    path: str = ""
    description: str = ""
    suggested_action: str = ""

    @property
    def critical(self) -> bool:
        return self.severity == "critical"

    def to_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "path": self.path,
                "description": self.description, "suggested_action": self.suggested_action}


@dataclass
class RecoveryReport:
    target_root: str
    detected_os: str = ""
    base: str = ""
    boot_mode: str = "bios"
    issues: list[RecoveryIssue] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)
    verified_state: dict = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    @property
    def ok(self) -> bool:
        return not any(i.critical for i in self.issues)

    def critical_issues(self) -> list[RecoveryIssue]:
        return [i for i in self.issues if i.critical]

    def warnings(self) -> list[RecoveryIssue]:
        return [i for i in self.issues if not i.critical]

    def issue_codes(self) -> set[str]:
        return {i.code for i in self.issues}

    def to_dict(self) -> dict:
        return {
            "target_root": self.target_root, "detected_os": self.detected_os,
            "base": self.base, "boot_mode": self.boot_mode,
            "issues": [i.to_dict() for i in self.issues],
            "checks": [c.to_dict() for c in self.checks],
            "verified_state": self.verified_state, "timestamp": self.timestamp,
            "ok": self.ok,
        }


@dataclass
class RepairAction:
    id: str
    title: str
    description: str = ""
    commands: list[Any] = field(default_factory=list)
    requires_approval: bool = False
    destructive: bool = False
    verify_checks: list[dict] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    symlinks: dict[str, str] = field(default_factory=dict)
    target_device: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "description": self.description,
            "commands": self.commands, "requires_approval": self.requires_approval,
            "destructive": self.destructive, "verify_checks": self.verify_checks,
            "files": list(self.files.keys()), "symlinks": self.symlinks,
            "target_device": self.target_device,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _read_rel(root: Path, rel: str) -> str | None:
    p = resolve_in_root(root, rel)
    if p is None or not p.is_file():
        return None
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _leaf_exists(root: Path, rel: str) -> bool:
    p = safe_rel(root, rel)
    return bool(p is not None and os.path.lexists(p))


def _parse_os_release(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        out[key.strip()] = value
    return out


def _base_from_os_release(data: dict[str, str]) -> str:
    ids = (data.get("ID", "") + " " + data.get("ID_LIKE", "")).lower()
    if any(k in ids for k in ("debian", "ubuntu", "linuxmint", "pop")):
        return "debian"
    if any(k in ids for k in ("arch", "manjaro", "endeavouros")):
        return "arch"
    if any(k in ids for k in ("fedora", "rhel", "centos", "rocky", "alma")):
        return "fedora"
    return ""


def _parse_fstab(text: str) -> tuple[list[dict], list[str]]:
    """Return (entries, problems).  Entries include invalid lines flagged."""
    entries: list[dict] = []
    problems: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        line = re.split(r"\s+#", raw)[0].strip()
        fields = line.split()
        valid = True
        if len(fields) != 6:
            valid = False
            problems.append(f"line {lineno}: expected 6 fields, found {len(fields)}")
            entries.append({"raw": raw, "lineno": lineno, "valid": False, "source": fields[0] if fields else "",
                            "mountpoint": fields[1] if len(fields) > 1 else "", "fstype": fields[2] if len(fields) > 2 else "",
                            "options": fields[3] if len(fields) > 3 else "", "dump": "0", "passno": "0"})
            continue
        source, mountpoint, fstype, options, dump, passno = fields
        if not source or not mountpoint or not fstype or not options:
            valid = False
            problems.append(f"line {lineno}: empty required field")
        try:
            int(dump)
            int(passno)
        except ValueError:
            valid = False
            problems.append(f"line {lineno}: dump/pass fields must be integers")
        entries.append({"raw": raw, "lineno": lineno, "valid": valid, "source": source,
                        "mountpoint": mountpoint, "fstype": fstype, "options": options,
                        "dump": dump, "passno": passno})
    if not any(e["mountpoint"] == "/" and e["valid"] for e in entries):
        problems.append("no valid root ('/') entry present")
    return entries, problems


def _parse_blkid(output: str) -> dict[str, dict[str, str]]:
    """Map UUID/PARTUUID -> device attributes."""
    out: dict[str, dict[str, str]] = {}
    for line in (output or "").splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        dev, _, rest = line.partition(":")
        attrs: dict[str, str] = {}
        for m in re.finditer(r'([A-Z_]+)="([^"]*)"', rest):
            attrs[m.group(1)] = m.group(2)
        if attrs:
            attrs["device"] = dev.strip()
            out[dev.strip()] = attrs
    return out


def _validate_manifest(data: Any) -> str:
    if not isinstance(data, dict):
        return "manifest is not a JSON object"
    missing = [k for k in _MANIFEST_REQUIRED if k not in data]
    if missing:
        return "missing keys: " + ", ".join(missing)
    if data.get("base") not in _VALID_BASES:
        return f"invalid base {data.get('base')!r}"
    if not isinstance(data.get("package_managers"), list) or not isinstance(data.get("components"), list):
        return "package_managers/components must be lists"
    if data.get("update_policy") not in {"auto", "security", "notify", "manual"}:
        return f"invalid update_policy {data.get('update_policy')!r}"
    if not isinstance(data.get("schema_version"), int):
        return "schema_version must be an integer"
    return ""


def _snapshot_manifest(root: Path) -> tuple[str, dict] | None:
    """Return (text, parsed) for the newest valid manifest found in backups."""
    snaps = sorted(globmod.glob(str(root / "var/backups/aios" / "*.tar.gz")))
    for snap in reversed(snaps):
        try:
            with tarfile.open(snap, "r:gz") as tf:
                for member in tf.getmembers():
                    name = member.name.lstrip("./")
                    if name == "etc/aios/system.json" and member.isfile():
                        fh = tf.extractfile(member)
                        if fh is None:
                            continue
                        text = fh.read().decode("utf-8", "replace")
                        try:
                            data = json.loads(text)
                        except ValueError:
                            continue
                        if not _validate_manifest(data):
                            return text, data
        except (OSError, tarfile.TarError):
            continue
    return None


def _reinstall_commands(base: str, root: str, package: str) -> list[Any]:
    if base == "debian":
        return [
            ["chroot", root, "apt-get", "update"],
            ["chroot", root, "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "--reinstall", "-y", package],
        ]
    if base == "arch":
        return [["arch-chroot", root, "pacman", "-S", "--noconfirm", package]]
    if base == "fedora":
        return [["chroot", root, "dnf", "reinstall", "-y", package]]
    return []


def _restore_kernel_commands(base: str, root: str) -> list[Any]:
    if base == "debian":
        return [
            ["chroot", root, "apt-get", "update"],
            ["chroot", root, "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "--reinstall", "-y", "linux-image-amd64"],
        ]
    if base == "arch":
        return [["arch-chroot", root, "pacman", "-S", "--noconfirm", "linux"]]
    if base == "fedora":
        return [["chroot", root, "dnf", "reinstall", "-y", "kernel"]]
    return []


# ---------------------------------------------------------------------------
# Recovery controller
# ---------------------------------------------------------------------------
class RecoveryController:
    """Diagnose and repair an existing Linux installation."""

    def __init__(self, store: MemoryStore, executor: Any, session_id: str, runner: Any = None,
                 target_device: str | None = None, task_id: str = ""):
        self.store = store
        self.executor = executor
        self.session_id = session_id
        self.runner = runner
        self.target_device = target_device or ""
        self.task_id = task_id
        self._last_target_root: str = ""
        self._last_report: RecoveryReport | None = None

    # ------------------------------------------------------------------
    # Diagnostics (read-only)
    # ------------------------------------------------------------------
    def diagnose(self, target_root: str | Path) -> RecoveryReport:
        root = Path(target_root)
        self._last_target_root = str(root)
        report = RecoveryReport(target_root=str(root))
        state = report.verified_state
        checks: list[CheckResult] = report.checks

        def add_issue(code: str, severity: str, path: str, description: str, suggested: str = "",
                      check_name: str | None = None, check_ok: bool | None = None) -> None:
            report.issues.append(RecoveryIssue(code=code, severity=severity, path=path,
                                               description=description, suggested_action=suggested))
            if check_name is not None:
                checks.append(CheckResult(name=check_name, ok=bool(check_ok), detail=description,
                                          critical=(severity == "critical")))

        if target_root is None or str(target_root) == "" or not root.exists():
            add_issue("root_missing", "critical", str(root),
                      "Target root does not exist or is not mounted",
                      "Mount the target filesystem and run diagnosis again", "target_root", False)
            return report
        if not root.is_dir():
            add_issue("root_missing", "critical", str(root),
                      "Target root is not a directory", "Provide a mounted directory root", "target_root", False)
            return report

        state["root"] = str(root)
        state["target_device"] = self.target_device

        # --- os-release ---------------------------------------------------
        osrel_text = _read_rel(root, "etc/os-release") or _read_rel(root, "usr/lib/os-release")
        osrel: dict[str, str] = {}
        if osrel_text:
            osrel = _parse_os_release(osrel_text)
            report.detected_os = osrel.get("PRETTY_NAME") or osrel.get("NAME") or osrel.get("ID") or ""
            state["os_release"] = osrel
            checks.append(CheckResult(name="os-release", ok=True, detail=f"detected {report.detected_os or 'unknown'}", critical=False))
        else:
            add_issue("missing_os_release", "critical", "etc/os-release", "etc/os-release is missing; the installation identity is unknown",
                      "Restore /etc/os-release (for example from the backup snapshot)", "os-release", False)

        # --- manifest -----------------------------------------------------
        manifest_text = _read_rel(root, "etc/aios/system.json")
        manifest: dict | None = None
        manifest_err = ""
        if manifest_text is None:
            add_issue("manifest_missing", "critical", "etc/aios/system.json", "AI OS system manifest is missing",
                      "Restore the manifest from a snapshot or regenerate it", "updater-manifest", False)
            manifest_err = "missing"
        else:
            try:
                parsed = json.loads(manifest_text)
                manifest_err = _validate_manifest(parsed)
                if manifest_err:
                    add_issue("manifest_invalid", "critical", "etc/aios/system.json", f"AI OS manifest is invalid: {manifest_err}",
                              "Restore the manifest from a snapshot or regenerate it", "updater-manifest", False)
                else:
                    manifest = parsed
                    state["manifest"] = manifest
                    checks.append(CheckResult(name="updater-manifest", ok=True, detail="manifest valid", critical=True))
            except ValueError as exc:
                manifest_err = f"invalid JSON: {exc}"
                add_issue("manifest_invalid", "critical", "etc/aios/system.json", f"AI OS manifest is not valid JSON: {exc}",
                          "Restore the manifest from a snapshot or regenerate it", "updater-manifest", False)

        # --- base / boot mode --------------------------------------------
        # If the manifest is missing or invalid, a valid backup snapshot can still
        # tell us the requested components (diagnosis only; it is not restored here).
        snap_manifest = None
        if manifest is None:
            snap_manifest = _snapshot_manifest(root)
            if snap_manifest is not None:
                state["snapshot_manifest"] = {
                    "os_name": snap_manifest[1].get("os_name"),
                    "base": snap_manifest[1].get("base"),
                    "components": list(snap_manifest[1].get("components") or []),
                }
        source_manifest = manifest or (snap_manifest[1] if snap_manifest else None)
        base = ""
        if source_manifest and source_manifest.get("base") in _VALID_BASES:
            base = source_manifest["base"]
        elif osrel:
            base = _base_from_os_release(osrel)
        report.base = base
        state["base"] = base
        if base not in _VALID_BASES:
            state["base"] = base or ""
        state["components"] = list(source_manifest.get("components", [])) if source_manifest else []

        # Boot mode inference: manifest snapshot? EFI dir presence.
        if _leaf_exists(root, "boot/efi") or _leaf_exists(root, "boot/efi/EFI") or _leaf_exists(root, "EFI"):
            report.boot_mode = "uefi"
        else:
            report.boot_mode = "bios"
        state["boot_mode"] = report.boot_mode

        # --- kernel -------------------------------------------------------
        kernels: list[str] = []
        for pattern in ("boot/vmlinuz*", "boot/kernel*", "boot/Image*"):
            for p in root.glob(pattern):
                if p.is_file() and p.stat().st_size > 0:
                    kernels.append(str(p.relative_to(root)))
        kernels = sorted(set(kernels))
        if kernels:
            state["kernel_path"] = kernels[0]
            state["kernels"] = kernels
            checks.append(CheckResult(name="kernel-image", ok=True, detail=f"found {kernels[0]}", critical=True))
        else:
            add_issue("missing_kernel", "critical", "boot/vmlinuz*",
                      "No kernel image found under /boot",
                      "Reinstall the kernel package for this system" if base in ("debian", "arch", "fedora")
                      else "Copy a compatible kernel and initramfs into /boot manually",
                      "kernel-image", False)

        # --- init ---------------------------------------------------------
        init_path = ""
        init_missing = False
        if base == "independent":
            init_file = resolve_in_root(root, "init")
            if init_file is not None and init_file.is_file() and (init_file.stat().st_mode & 0o111):
                init_path = "init"
            else:
                init_missing = True
        else:
            candidates = ("lib/systemd/systemd", "usr/lib/systemd/systemd", "sbin/init", "usr/sbin/init",
                          "bin/systemd", "sbin/openrc-init")
            for rel in candidates:
                p = resolve_in_root(root, rel)
                if p is not None and p.is_file():
                    init_path = rel
                    break
            if not init_path:
                init_missing = True
        if init_missing:
            add_issue("missing_init", "critical", "sbin/init" if base != "independent" else "init",
                      "No init program found; the system cannot boot to userspace",
                      "Reinstall the init package" if base in ("debian", "arch", "fedora")
                      else "Restore the /init script", "init-program", False)
        else:
            state["init_path"] = init_path
            checks.append(CheckResult(name="init-program", ok=True, detail=f"init found: {init_path}", critical=True))

        # --- fstab --------------------------------------------------------
        fstab_text = _read_rel(root, "etc/fstab")
        entries: list[dict] = []
        problems: list[str] = []
        if fstab_text is None:
            add_issue("invalid_fstab", "critical", "etc/fstab", "etc/fstab is missing",
                      "Regenerate /etc/fstab", "fstab", False)
            problems = ["file missing"]
        else:
            entries, problems = _parse_fstab(fstab_text)
            state["fstab_entries"] = entries
            state["fstab_problems"] = problems
            if problems:
                add_issue("invalid_fstab", "critical", "etc/fstab",
                          "fstab is invalid: " + "; ".join(problems[:5]),
                          "Rewrite the invalid entries and ensure a root entry exists", "fstab", False)
            else:
                checks.append(CheckResult(name="fstab", ok=True, detail=f"valid with {len(entries)} entries", critical=True))

        # Optional UUID verification against blkid (only when the runner works).
        if fstab_text is not None and self.runner is not None:
            try:
                rc, out, _err = _run_external(self.runner, ["blkid"], timeout=15)
            except Exception:
                rc, out = 1, ""
            if rc == 0 and out.strip():
                blkid = _parse_blkid(out)
                state["blkid"] = blkid
                known_uuids = {a.get("UUID") for a in blkid.values() if a.get("UUID")}
                known_partuuids = {a.get("PARTUUID") for a in blkid.values() if a.get("PARTUUID")}
                unknown: list[dict] = []
                for e in entries:
                    if not e.get("valid"):
                        continue
                    src = e.get("source", "")
                    if src.startswith("UUID="):
                        uuid = src.split("=", 1)[1].strip('"')
                        if uuid not in known_uuids:
                            unknown.append(e)
                    elif src.startswith("PARTUUID="):
                        pu = src.split("=", 1)[1].strip('"')
                        if pu not in known_partuuids:
                            unknown.append(e)
                if unknown:
                    state["unknown_uuid_entries"] = unknown
                    root_affected = any(e.get("mountpoint") == "/" for e in unknown)
                    add_issue(
                        "fstab_unknown_uuid", "critical" if root_affected else "warning", "etc/fstab",
                        "fstab references devices that blkid does not report: " +
                        ", ".join(e.get("source", "") for e in unknown[:4]),
                        "Point /etc/fstab at the current device UUIDs", "fstab-uuids", not root_affected,
                    )

        # --- bootloader ---------------------------------------------------
        grub_candidates = [p for p in ("boot/grub/grub.cfg", "boot/grub2/grub.cfg")
                           if (resolve_in_root(root, p) is not None and resolve_in_root(root, p).is_file())]
        loader_entries: list[str] = []
        for p in sorted(root.glob("boot/loader/entries/*.conf")) if (root / "boot/loader/entries").is_dir() else []:
            loader_entries.append(str(p.relative_to(root)))
        state["grub_candidates"] = grub_candidates
        state["loader_entries"] = loader_entries
        kernel_re = re.compile(r"vmlinuz|linux|kernel|initrd", re.I)
        boot_ok = False
        boot_path = ""
        boot_problem = ""
        for rel in grub_candidates:
            text = _read_rel(root, rel) or ""
            if text.strip() and kernel_re.search(text):
                boot_ok, boot_path = True, rel
                break
            boot_problem = f"{rel} does not reference a kernel"
        if not boot_path and loader_entries:
            for rel in loader_entries:
                text = _read_rel(root, rel) or ""
                if kernel_re.search(text):
                    boot_ok, boot_path = True, rel
                    break
        efi_binaries = [p for p in ("boot/efi/EFI/BOOT/BOOTX64.EFI", "boot/efi/EFI/BOOT/BOOTAA64.EFI",
                                    "EFI/BOOT/BOOTX64.EFI", "boot/efi/EFI/aios/grubx64.efi",
                                    "boot/efi/EFI/debian/grubx64.efi", "boot/efi/EFI/fedora/grubx64.efi")
                        if _leaf_exists(root, p)]
        state["efi_binaries"] = efi_binaries
        if boot_ok:
            state["bootloader_path"] = boot_path
            checks.append(CheckResult(name="bootloader-config", ok=True, detail=f"bootloader configuration found: {boot_path}", critical=True))
        elif grub_candidates or loader_entries:
            add_issue("bootloader_invalid_kernel_ref", "critical", boot_path or (grub_candidates[0] if grub_candidates else "boot/grub/grub.cfg"),
                      boot_problem or "Bootloader files exist but no kernel entry was found",
                      "Regenerate the bootloader configuration", "bootloader-config", False)
        else:
            add_issue("bootloader_missing", "critical", "boot/grub/grub.cfg",
                      "No bootloader configuration found (GRUB / systemd-boot)"
                      + (" although EFI boot binaries exist" if efi_binaries else ""),
                      "Reinstall GRUB and regenerate its configuration", "bootloader-config", False)

        # --- broken symlinks ---------------------------------------------
        broken: list[dict] = []
        scanned = 0
        for d in _SYMLINK_SCAN_DIRS:
            base_dir = root / d
            if not base_dir.is_dir() or base_dir.is_symlink():
                continue
            try:
                entries_iter = sorted(os.scandir(base_dir), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries_iter:
                scanned += 1
                if scanned > _MAX_SCAN_ENTRIES:
                    break
                if not entry.is_symlink():
                    continue
                rel = f"{d}/{entry.name}"
                resolved = resolve_in_root(root, rel)
                if resolved is None or not resolved.exists():
                    try:
                        target = os.readlink(root / rel)
                    except OSError:
                        target = ""
                    broken.append({"path": rel, "target": target})
            if scanned > _MAX_SCAN_ENTRIES:
                break
        state["broken_symlinks"] = broken
        critical_broken = [b for b in broken if b["path"] in ("bin/sh", "sbin/init", "usr/bin/sh", "sbin/sh")
                           or (base == "independent" and b["path"] == "init")]
        state["critical_broken_symlinks"] = critical_broken
        if critical_broken:
            add_issue("broken_critical_symlink", "critical", ",".join(b["path"] for b in critical_broken[:5]),
                      "Essential system symlinks resolve to nothing: " +
                      ", ".join(f"{b['path']} -> {b['target']}" for b in critical_broken[:5]),
                      "Recreate the missing links", "essential-symlinks", False)
        other_broken = [b for b in broken if b not in critical_broken]
        if other_broken:
            add_issue("broken_symlinks", "warning", ",".join(b["path"] for b in other_broken[:5]),
                      f"{len(other_broken)} non-essential symlink(s) are broken: " +
                      ", ".join(f"{b['path']} -> {b['target']}" for b in other_broken[:5]),
                      "Review these links; they may belong to removed software", None)

        # --- package database --------------------------------------------
        if base == "debian":
            db_ok = resolve_in_root(root, "var/lib/dpkg/status") is not None
        elif base == "arch":
            p = root / "var/lib/pacman/local"
            db_ok = p.is_dir() and any(p.iterdir()) if p.is_dir() else False
        elif base == "fedora":
            db_ok = (root / "var/lib/rpm").is_dir()
        else:
            db_ok = True
        state["package_db_ok"] = db_ok
        if not db_ok:
            add_issue("package_db_missing", "critical", "var/lib/dpkg/status" if base == "debian" else "var/lib/pacman/local" if base == "arch" else "var/lib/rpm",
                      "The package manager database is missing; package operations cannot work",
                      "Reinstall the package manager database or restore it from backup", "package-db", False)
        else:
            checks.append(CheckResult(name="package-db", ok=True, detail="package database present", critical=False))

        # --- display stack (only when the requested system had graphics) --
        comps = set(state.get("components") or [])
        graphics = comps & {"xorg", "xwayland", "i3", "sway", "kde-plasma", "gnome", "xfce", "openbox",
                            "nvidia-driver", "display-manager-lightdm", "display-manager-sddm"}
        if graphics:
            server = "x11" if (comps & {"xorg", "i3", "xfce", "openbox"}) else "wayland"
            state["display_server"] = server
            res = Verifier(root).verify([{"type": "display_stack", "server": server, "critical": True}])
            if not res.ok:
                add_issue("display_stack_missing", "warning", "usr/bin",
                          f"The requested {server.upper()} graphics stack appears incomplete",
                          "Reinstall the display server packages", "display-stack", False)
            else:
                checks.append(CheckResult(name="display-stack", ok=True, detail=f"{server} stack present", critical=False))

        # --- account database --------------------------------------------
        if resolve_in_root(root, "etc/passwd") is None:
            add_issue("missing_passwd", "warning", "etc/passwd", "/etc/passwd is missing",
                      "Restore /etc/passwd from a snapshot", None)
        else:
            checks.append(CheckResult(name="passwd", ok=True, detail="etc/passwd present", critical=False))

        # --- log analysis -------------------------------------------------
        fs_errors: list[str] = []
        log_errors: list[str] = []
        log_dir = root / "var/log"
        log_files = sorted([p for p in log_dir.iterdir() if p.is_file()])[:12] if log_dir.is_dir() else []
        for lf in log_files:
            try:
                data = lf.read_bytes()[-65536:].decode("utf-8", "replace")
            except OSError:
                continue
            for line in data.splitlines():
                if any(pat.search(line) for pat in _FS_ERROR_PATTERNS):
                    fs_errors.append(f"{lf.name}: {line.strip()[:200]}")
                elif _LOG_ERROR_RE.search(line):
                    log_errors.append(f"{lf.name}: {line.strip()[:200]}")
        state["log_files_scanned"] = [str(p.relative_to(root)) for p in log_files]
        if fs_errors:
            add_issue("filesystem_error", "critical", "var/log",
                      "Filesystem or disk errors in system logs: " + " | ".join(fs_errors[:3]),
                      "Run a filesystem check (fsck) on the affected device; it must be unmounted", "filesystem-logs", False)
        elif log_errors:
            add_issue("log_errors", "warning", "var/log",
                      f"{len(log_errors)} error line(s) in system logs: " + " | ".join(log_errors[:3]),
                      "Review the logs for the failing service", None)
        if log_files:
            checks.append(CheckResult(name="system-logs", ok=not fs_errors,
                                      detail=f"scanned {len(log_files)} log file(s); {len(fs_errors)} filesystem error line(s), {len(log_errors)} other error line(s)",
                                      critical=True))

        # --- disk space ---------------------------------------------------
        try:
            usage = shutil.disk_usage(str(root))
            state["free_bytes"] = usage.free
            if usage.free < 512 * 1024 * 1024:
                add_issue("low_disk_space", "warning", str(root),
                          f"Only {usage.free // (1024 * 1024)} MiB free on the target filesystem",
                          "Free disk space before updating or repairing", None)
            else:
                checks.append(CheckResult(name="disk-space", ok=True, detail=f"{usage.free // (1024 * 1024)} MiB free", critical=False))
        except OSError:
            pass

        checks.append(CheckResult(name="diagnosis", ok=report.ok,
                                  detail=f"{len(report.critical_issues())} critical issue(s), {len(report.warnings())} warning(s)",
                                  critical=False))
        self._last_report = report
        try:
            self.store.add_event(self.session_id, "recovery_diagnosis", {
                "target_root": str(root), "detected_os": report.detected_os,
                "critical": [i.code for i in report.critical_issues()],
                "warnings": [i.code for i in report.warnings()],
            })
        except Exception:
            pass
        return report

    # ------------------------------------------------------------------
    # Repair planning (pure, no changes)
    # ------------------------------------------------------------------
    def plan_repair(self, report: RecoveryReport) -> list[RepairAction]:
        root = str(report.target_root)
        root_path = Path(root)
        state = report.verified_state or {}
        base = report.base if report.base in _VALID_BASES else ""
        codes = report.issue_codes()
        actions: list[RepairAction] = []
        seen: set[str] = set()

        def add(action: RepairAction) -> None:
            if action.id in seen:
                return
            seen.add(action.id)
            actions.append(action)

        # 1. Manifest ------------------------------------------------------
        if codes & {"manifest_missing", "manifest_invalid"}:
            snap = _snapshot_manifest(root_path)
            content = snap[0] if snap is not None else None
            if content is None and base:
                manifest = {
                    "schema_version": 1,
                    "os_name": report.detected_os or "AI OS System",
                    "base": base,
                    "strategy": "independent" if base == "independent" else "existing_distro",
                    "package_managers": _BASE_MANAGERS.get(base, []),
                    "components": list(state.get("components") or []),
                    "update_policy": "notify",
                    "source_built": [],
                    "config_migrations": [],
                    "snapshot": {"strategy": "tar"},
                    "recovered_by": "aios-recovery",
                    "recovered_at": time.time(),
                }
                content = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
            if content is not None:
                add(RepairAction(
                    id="restore-manifest", title="Restore AI OS system manifest",
                    description="Restore /etc/aios/system.json from the latest backup snapshot, or regenerate a valid manifest from diagnostics.",
                    files={"etc/aios/system.json": content},
                    verify_checks=[{"type": "updater_manifest", "path": "etc/aios/system.json", "critical": True}],
                ))

        # 2. fstab ---------------------------------------------------------
        if codes & {"invalid_fstab", "fstab_unknown_uuid"}:
            new_text = self._render_fstab(report)
            if new_text is not None:
                add(RepairAction(
                    id="fix-fstab", title="Repair /etc/fstab",
                    description="Comment out invalid entries, replace unknown UUIDs with a valid root entry, and keep all valid entries.",
                    files={"etc/fstab": new_text},
                    verify_checks=[{"type": "fstab_valid", "path": "etc/fstab", "critical": True}],
                ))

        # 3. Essential symlinks -------------------------------------------
        broken = state.get("critical_broken_symlinks") or []
        if codes & {"broken_critical_symlink"} and broken:
            links: dict[str, str] = {}
            for item in broken:
                rel = item["path"]
                target = self._proposed_symlink_target(root_path, rel, base)
                if target:
                    links[rel] = target
            if links:
                add(RepairAction(
                    id="fix-critical-symlinks", title="Recreate essential system symlinks",
                    description="Recreate the broken shell/init links: " + ", ".join(f"{k} -> {v}" for k, v in links.items()),
                    symlinks=links,
                    verify_checks=[{"type": "symlink_resolves", "path": k, "critical": True} for k in links],
                ))

        # 4. init ----------------------------------------------------------
        if "missing_init" in codes:
            if base in ("debian", "arch", "fedora"):
                pkg = {"debian": "systemd-sysv", "arch": "systemd", "fedora": "systemd"}[base]
                sysd = "lib/systemd/systemd" if base == "debian" else "usr/lib/systemd/systemd"
                add(RepairAction(
                    id="restore-init", title=f"Reinstall init package ({pkg})",
                    description=f"Reinstall {pkg} inside the target to restore the init program.",
                    commands=_reinstall_commands(base, root, pkg),
                    verify_checks=[{"type": "file_exists", "path": sysd, "critical": False},
                                   {"type": "executable", "path": sysd, "critical": True}],
                ))

        # 5. kernel --------------------------------------------------------
        if "missing_kernel" in codes and base in ("debian", "arch", "fedora"):
            add(RepairAction(
                id="restore-kernel", title="Reinstall the kernel package",
                description=f"Reinstall the kernel package for the {base} system inside the target root.",
                commands=_restore_kernel_commands(base, root),
                verify_checks=[{"type": "glob_exists", "pattern": "boot/vmlinuz*", "critical": True}],
            ))

        # 6. Bootloader configuration -------------------------------------
        if codes & {"bootloader_missing", "bootloader_invalid_kernel_ref"}:
            kernel = state.get("kernel_path") or "boot/vmlinuz"
            cfg_rel = state.get("bootloader_path") or ""
            if not cfg_rel or not cfg_rel.startswith("boot/grub"):
                cfg_rel = "boot/grub2/grub.cfg" if base == "fedora" else "boot/grub/grub.cfg"
            linux_line = "/" + kernel.lstrip("/")
            os_label = (report.detected_os or "Linux").replace('"', "'")
            cfg_text = (
                "# AI OS recovery GRUB configuration\n"
                "set default=0\nset timeout=3\n"
                f'menuentry "{os_label}" {{\n'
                f"    linux {linux_line} root=/dev/root rw quiet\n"
                "    initrd /boot/initrd.img\n"
                "}\n"
            )
            regen_cmds: list[Any] = []
            if base == "debian":
                regen_cmds = [["chroot", root, "update-grub"]]
            elif base == "arch":
                regen_cmds = [["arch-chroot", root, "grub-mkconfig", "-o", "/boot/grub/grub.cfg"]]
            elif base == "fedora":
                regen_cmds = [["chroot", root, "grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"]]
            add(RepairAction(
                id="restore-bootloader-config", title="Restore bootloader configuration",
                description="Write a working GRUB entry for the installed kernel and regenerate the bootloader configuration.",
                commands=regen_cmds,
                files={cfg_rel: cfg_text},
                verify_checks=[{"type": "bootloader_has_kernel", "path": cfg_rel, "pattern": r"vmlinuz|linux|initrd", "critical": True}],
            ))
            target_dev = self.target_device or state.get("target_device") or ""
            if target_dev or report.boot_mode == "uefi":
                if report.boot_mode == "uefi":
                    cmd = ["chroot", root, "grub-install", "--target=x86_64-efi", "--efi-directory=/boot/efi", "--bootloader-id=AIOS"]
                else:
                    cmd = ["chroot", root, "grub-install", "--target=i386-pc", target_dev]
                add(RepairAction(
                    id="reinstall-bootloader", title="Reinstall the bootloader onto the disk",
                    description="Reinstall GRUB so the firmware can find it" + (f" on {target_dev}." if target_dev else " on the EFI system partition."),
                    commands=[cmd],
                    requires_approval=True, destructive=False, target_device=target_dev,
                    verify_checks=[{"type": "bootloader_has_kernel", "path": cfg_rel, "critical": False}],
                ))

        # 7. Graphics ------------------------------------------------------
        if "display_stack_missing" in codes and base in ("debian", "arch", "fedora"):
            server = state.get("display_server") or "x11"
            if base == "debian":
                package = "xserver-xorg" if server == "x11" else "sway"
            elif base == "arch":
                package = "xorg-server" if server == "x11" else "sway"
            else:
                package = "xorg-x11-server-Xorg" if server == "x11" else "sway"
            add(RepairAction(
                id="restore-graphics", title="Reinstall the display server",
                description=f"Reinstall the {server.upper()} display stack inside the target.",
                commands=_reinstall_commands(base, root, package),
                verify_checks=[{"type": "display_stack", "server": server, "critical": True}],
            ))

        # 8. fsck (always approval-gated; only for detected filesystem errors)
        if "filesystem_error" in codes:
            dev = self.target_device or state.get("target_device") or "/dev/root"
            add(RepairAction(
                id="fsck", title="Run a filesystem check (fsck)",
                description=f"Run fsck -y on {dev}. The device must be unmounted. This can modify filesystem metadata and may discard data; explicit approval is required.",
                commands=[["fsck", "-y", dev]],
                requires_approval=True, destructive=True, target_device=dev,
                verify_checks=[],
            ))

        return actions

    # ------------------------------------------------------------------
    # Repair execution
    # ------------------------------------------------------------------
    def execute_repair(self, actions: list[RepairAction], approvals: dict | None = None,
                       target_root: str | None = None) -> list[CommandResult]:
        root_raw = target_root or self._last_target_root or (self._last_report.target_root if self._last_report else "")
        if not root_raw:
            return [CommandResult(command="recovery", status="error",
                                  summary="No target root is known; run diagnose(target_root) first or pass target_root",
                                  errors=["target root unknown"])]
        root = Path(root_raw)
        if not root.exists():
            return [CommandResult(command="recovery", status="error",
                                  summary=f"Target root {root} does not exist or is not mounted; cannot apply repairs",
                                  errors=["target root unavailable"])]
        approvals = approvals or {}
        results: list[CommandResult] = []
        self.store.create_checkpoint(self.session_id, "recovery_start",
                                     {"root": str(root), "actions": [a.id for a in actions]},
                                     label="recovery_start")
        for action in actions:
            ap_id = approvals.get(action.id) if isinstance(approvals, dict) else None
            digest = sha256_text(canonical_json({
                "id": action.id, "files": action.files, "symlinks": action.symlinks,
                "commands": [canonical_command(c) for c in action.commands],
            }))[:12]
            base_kwargs: dict[str, Any] = {
                "task_id": self.task_id,
                "target_device": action.target_device or self.target_device or None,
            }
            if action.requires_approval and not ap_id:
                if action.commands:
                    res = self.executor.execute(action.commands[0], operation_class="destructive",
                                                idempotency_key=f"recovery:{action.id}:0:{digest}", **base_kwargs)
                else:
                    res = CommandResult(command=action.id, status="needs_approval",
                                        summary=f"Action '{action.title}' requires approval before it can run",
                                        approval_id="")
                results.append(res)
                continue

            action_ok = True
            err_text = ""
            last_res: CommandResult | None = None

            # Apply files (confined to target root).
            try:
                for rel, content in (action.files or {}).items():
                    dest = safe_rel(root, rel)
                    if dest is None:
                        raise ValueError(f"unsafe repair path: {rel!r}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.is_symlink():
                        dest.unlink()
                    dest.write_text(content, encoding="utf-8")
                for rel, link_target in (action.symlinks or {}).items():
                    link = safe_rel(root, rel)
                    if link is None:
                        raise ValueError(f"unsafe repair symlink path: {rel!r}")
                    if os.path.lexists(link):
                        if link.is_dir() and not link.is_symlink():
                            raise ValueError(f"refusing to replace directory {rel} with a symlink")
                        link.unlink()
                    link.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(link_target, link)
            except (OSError, ValueError) as exc:
                action_ok = False
                err_text = f"could not apply repair files: {type(exc).__name__}: {exc}"

            # Apply commands through the controlled executor.
            if action_ok:
                for i, cmd in enumerate(action.commands or []):
                    kwargs = dict(base_kwargs)
                    kwargs["idempotency_key"] = f"recovery:{action.id}:{i}:{digest}"
                    if action.requires_approval:
                        kwargs["approval_id"] = ap_id
                        kwargs["operation_class"] = "destructive"
                    try:
                        res = self.executor.execute(cmd, **kwargs)
                    except Exception as exc:
                        res = CommandResult(command=cmd, status="error",
                                            errors=[f"executor error: {type(exc).__name__}: {exc}"],
                                            summary=f"executor error: {type(exc).__name__}: {exc}")
                    last_res = res
                    if res.status != "ok":
                        action_ok = False
                        err_text = res.summary or f"command failed with status {res.status}"
                        break

            # Verify the actual result.
            if action_ok and action.verify_checks:
                v = Verifier(root).verify(action.verify_checks)
                if last_res is not None:
                    last_res.verified = v.ok
                    last_res.verification = v.to_dict()
                    if not v.ok:
                        last_res.errors = (list(last_res.errors) + [c.name + ": " + c.detail for c in v.checks if not c.ok])[:8]
                        last_res.summary = (last_res.summary + " [verification FAILED]").strip()
                    else:
                        last_res.summary = (last_res.summary + " [verified]").strip()
                else:
                    last_res = CommandResult(
                        command=action.id, status="ok" if v.ok else "failed",
                        summary=f"Repair '{action.title}' applied and verified" if v.ok else f"Repair verification failed: {v.summary}",
                        verified=v.ok, verification=v.to_dict(),
                        errors=[] if v.ok else [c.name + ": " + c.detail for c in v.checks if not c.ok][:8],
                    )
                if not v.ok:
                    action_ok = False
                    err_text = f"verification failed: {v.summary}"
            if action_ok and last_res is None:
                last_res = CommandResult(command=action.id, status="ok",
                                         summary=f"Repair '{action.title}' applied")

            if not action_ok:
                if last_res is None:
                    last_res = CommandResult(command=action.id, status="failed",
                                             summary=f"Repair '{action.title}' failed: {err_text}",
                                             errors=[err_text])
                elif err_text and not last_res.errors:
                    last_res.errors = [err_text]
                try:
                    self.store.record_error(self.session_id, self.task_id, "recovery_repair_failed",
                                            f"{action.id}: {err_text}"[:1000])
                except Exception:
                    pass
            if last_res is not None:
                results.append(last_res)

        self.store.create_checkpoint(self.session_id, "recovery_done", {
            "root": str(root),
            "actions": [a.id for a in actions],
            "results": [{"action": a.id, "status": r.status, "summary": r.summary[:200], "verified": r.verified}
                        for a, r in zip(actions, results)],
            "ok": bool(results) and all(r.status == "ok" for r in results) and len(results) == len(actions),
        }, label="recovery_done")
        try:
            self.store.add_event(self.session_id, "recovery_repair", {
                "root": str(root),
                "results": [{"action": a.id, "status": r.status, "verified": r.verified}
                            for a, r in zip(actions, results)],
            })
        except Exception:
            pass
        return results

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _render_fstab(report: RecoveryReport) -> str | None:
        state = report.verified_state or {}
        entries: list[dict] = list(state.get("fstab_entries") or [])
        unknown = {id(e) for e in (state.get("unknown_uuid_entries") or [])}
        blkid = state.get("blkid") or {}
        # Candidate replacement device when a root UUID is unknown.
        data_devs = []
        for dev, attrs in blkid.items():
            if attrs.get("TYPE") in ("ext4", "ext3", "btrfs", "xfs", "f2fs"):
                if attrs.get("UUID"):
                    data_devs.append(attrs)
        out_lines: list[str] = ["# AI OS recovery fstab"]
        kept_root = False
        kept_mountpoints: set[str] = set()
        for e in entries:
            raw = e.get("raw", "")
            if not e.get("valid"):
                out_lines.append("# disabled by AI OS recovery (invalid entry): " + raw.strip())
                continue
            source = e.get("source", "")
            mountpoint = e.get("mountpoint", "")
            is_unknown = id(e) in unknown
            if is_unknown:
                if mountpoint == "/":
                    if len(data_devs) == 1:
                        source = f"UUID={data_devs[0]['UUID']}"
                    else:
                        source = "/dev/root"
                    out_lines.append(f"# AI OS recovery: replaced unknown root device for {raw.strip()}")
                else:
                    out_lines.append(f"# disabled by AI OS recovery (unknown device): {raw.strip()}")
                    continue
            out_lines.append(f"{source}\t{mountpoint}\t{e['fstype']}\t{e['options']}\t{e['dump']}\t{e['passno']}")
            kept_mountpoints.add(mountpoint)
            if mountpoint == "/":
                kept_root = True
        if not kept_root:
            # Remove stale root entry comment if present; add a valid fallback root line.
            fallback = "/dev/root"
            if len(data_devs) == 1:
                fallback = f"UUID={data_devs[0]['UUID']}"
            out_lines.append(f"{fallback}\t/\text4\tdefaults\t0\t1")
            kept_mountpoints.add("/")
        defaults = [("proc", "/proc", "proc", "defaults", "0", "0"),
                    ("sysfs", "/sys", "sysfs", "defaults", "0", "0"),
                    ("devtmpfs", "/dev", "devtmpfs", "mode=0755", "0", "0"),
                    ("tmpfs", "/tmp", "tmpfs", "defaults", "0", "0")]
        for src, mp, fs, opts, d, p in defaults:
            if mp not in kept_mountpoints:
                out_lines.append(f"{src}\t{mp}\t{fs}\t{opts}\t{d}\t{p}")
        return "\n".join(out_lines) + "\n"

    @staticmethod
    def _proposed_symlink_target(root: Path, rel: str, base: str) -> str:
        """Choose a safe, verified target for a broken essential symlink."""
        def exists(rel_path: str) -> bool:
            p = resolve_in_root(root, rel_path)
            return bool(p is not None and p.exists())

        has_busybox = exists("bin/busybox")
        if rel in ("bin/sh", "usr/bin/sh", "sbin/sh"):
            if has_busybox and (root / "bin/busybox").is_file():
                return "busybox"
            for name in ("dash", "bash"):
                if (root / "bin" / name).is_file():
                    return name
                if exists(f"usr/bin/{name}"):
                    return f"/usr/bin/{name}"
            if has_busybox:
                return "/bin/busybox"
            return ""
        if rel == "sbin/init":
            if base == "independent" and has_busybox:
                return "../bin/busybox"
            for candidate, target in (("lib/systemd/systemd", "../lib/systemd/systemd"),
                                      ("usr/lib/systemd/systemd", "../usr/lib/systemd/systemd"),
                                      ("sbin/openrc-init", "openrc-init")):
                if exists(candidate):
                    return target
            if has_busybox:
                return "../bin/busybox"
            return ""
        if rel == "init" and base == "independent":
            return "bin/busybox" if has_busybox else ""
        # Generic: keep the original link if its target now exists relative to the link directory.
        link = root / rel
        try:
            target = os.readlink(link)
        except OSError:
            return ""
        if target.startswith("/"):
            candidate = target.lstrip("/")
            return target if exists(candidate) else ""
        candidate = os.path.normpath(os.path.join(os.path.dirname(rel), target))
        return target if exists(candidate) else ""


__all__ = [
    "RecoveryController", "RecoveryIssue", "RecoveryReport", "RepairAction",
    "Verifier",
]
