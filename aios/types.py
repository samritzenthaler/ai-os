"""Shared data structures for AI OS.

These dataclasses are the contracts between modules.  Keep them JSON-friendly
(use ``to_dict`` / ``from_dict``) so they can be checkpointed and stored in
SQLite.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any


def now() -> float:
    return time.time()


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:12]
    return f"{prefix}{raw}" if prefix else raw


def _dc_to_dict(obj: Any) -> Any:
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _dc_to_dict(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {k: _dc_to_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_dc_to_dict(v) for v in obj]
    return obj


class Serializable:
    def to_dict(self) -> dict:
        return _dc_to_dict(self)

    @classmethod
    def from_dict(cls, data: dict):
        names = cls.__dataclass_fields__.keys()  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in (data or {}).items() if k in names})  # type: ignore[operator]


# --------------------------------------------------------------------------
# Hardware
# --------------------------------------------------------------------------
@dataclass
class Partition(Serializable):
    name: str
    path: str = ""
    size_bytes: int = 0
    fstype: str = ""
    mountpoint: str = ""
    uuid: str = ""
    partuuid: str = ""
    label: str = ""
    bootable: bool = False


@dataclass
class Disk(Serializable):
    name: str
    path: str
    size_bytes: int = 0
    model: str = ""
    transport: str = ""  # sata, nvme, usb, virtio, mmc, other
    removable: bool = False
    rotational: bool = False
    readonly: bool = False
    partitions: list[Partition] = field(default_factory=list)
    filesystems: list[str] = field(default_factory=list)
    detected_os: list[str] = field(default_factory=list)
    mounted: bool = False
    is_live_media: bool = False
    free_bytes: int = 0


@dataclass
class GPU(Serializable):
    vendor: str = ""  # nvidia, amd, intel, other, unknown
    model: str = ""
    pci_id: str = ""
    driver: str = ""
    is_apu: bool = False
    vram_mb: int = 0
    render_node: str = ""
    acceleration: list[str] = field(default_factory=list)  # vulkan, cuda, rocm, vaapi


@dataclass
class HardwareInventory(Serializable):
    arch: str = "x86_64"
    cpu_model: str = ""
    cpu_vendor: str = ""
    cpu_cores: int = 0
    cpu_threads: int = 0
    cpu_features: list[str] = field(default_factory=list)
    ram_mb: int = 0
    swap_mb: int = 0
    gpus: list[GPU] = field(default_factory=list)
    disks: list[Disk] = field(default_factory=list)
    network: list[dict] = field(default_factory=list)
    firmware: str = "bios"  # bios | uefi
    secure_boot: bool | None = None
    is_vm: bool = False
    is_laptop: bool = False
    battery: bool = False
    audio_devices: list[str] = field(default_factory=list)
    usb_persistence: dict = field(default_factory=dict)
    os_name: str = ""
    timestamp: float = field(default_factory=now)
    raw: dict = field(default_factory=dict)


# --------------------------------------------------------------------------
# Catalog and planning
# --------------------------------------------------------------------------
@dataclass
class Component(Serializable):
    id: str
    name: str
    kind: str
    description: str = ""
    bases: list[str] = field(default_factory=lambda: ["any"])  # debian, arch, fedora, independent, any
    packages: dict[str, list[str]] = field(default_factory=dict)  # manager/source -> names
    requires: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    optional_requires: list[str] = field(default_factory=list)
    proprietary: bool = False
    license: str = "open-source"
    size_mb: float = 0.0
    download_mb: float = 0.0
    source_url: str = ""
    categories: list[str] = field(default_factory=list)  # minimal, desktop, gaming, server, workstation, laptop
    gpu_vendors: list[str] = field(default_factory=list)  # empty = any
    display_servers: list[str] = field(default_factory=list)  # x11, wayland, both
    notes: str = ""
    needs_32bit: bool = False
    services: list[str] = field(default_factory=list)


@dataclass
class PlannedStage(Serializable):
    id: str
    title: str
    description: str = ""
    commands: list[Any] = field(default_factory=list)  # each: str (shell) or list[str] (argv)
    verify_checks: list[dict] = field(default_factory=list)
    requires_approval: bool = False
    destructive: bool = False
    checkpoint: bool = True
    optional: bool = False
    shell_script: str = ""  # written to root as script if set
    files: dict[str, str] = field(default_factory=dict)  # relative path in target root -> content


@dataclass
class InstallPlan(Serializable):
    id: str = field(default_factory=lambda: new_id("plan_"))
    request: str = ""
    os_name: str = "AI OS System"
    strategy: str = "existing_distro"  # existing_distro | independent | custom
    base: str = "debian"  # debian | arch | fedora | independent
    target_device: str = ""  # e.g. /dev/sdb (empty in dry-run / rootfs mode)
    target_root: str = "/mnt/aios-target"
    mode: str = "disk"  # disk | rootfs (unprivileged directory) | live
    partition_plan: list[dict] = field(default_factory=list)
    filesystem: str = "ext4"
    boot_mode: str = "uefi"
    encrypted: bool = False
    multilib: bool = False
    display_server: str = ""  # x11 | wayland | none
    desktop: str = ""
    window_manager: str = ""
    gpu_driver: str = "auto"
    package_manager: str = "apt"
    components: list[str] = field(default_factory=list)
    packages: dict[str, list[str]] = field(default_factory=dict)
    stages: list[PlannedStage] = field(default_factory=list)
    verify_checks: list[dict] = field(default_factory=list)
    approvals_required: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    compromises: list[str] = field(default_factory=list)
    estimates: dict = field(default_factory=dict)  # download_mb, installed_mb, minutes_min, minutes_max
    updater_policy: dict = field(default_factory=dict)
    generated_files: dict[str, str] = field(default_factory=dict)
    created_at: float = field(default_factory=now)


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------
@dataclass
class CheckResult(Serializable):
    name: str
    ok: bool
    detail: str = ""
    critical: bool = True


@dataclass
class VerificationResult(Serializable):
    ok: bool
    checks: list[CheckResult] = field(default_factory=list)
    summary: str = ""
    timestamp: float = field(default_factory=now)


# --------------------------------------------------------------------------
# Command execution
# --------------------------------------------------------------------------
@dataclass
class CommandResult(Serializable):
    id: str = ""
    command: Any = ""
    status: str = "error"  # ok | failed | timeout | denied | needs_approval | error
    exit_code: int | None = None
    duration_s: float = 0.0
    log_path: str = ""
    bytes_out: int = 0
    lines_out: int = 0
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    summary: str = ""
    approval_id: str = ""
    operation_class: str = "readonly"
    target_device: str = ""
    verified: bool | None = None
    verification: dict = field(default_factory=dict)
    result_hash: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass
class PolicyDecision(Serializable):
    operation_class: str = "readonly"  # readonly | system_change | destructive | proprietary | privileged
    requires_approval: bool = False
    blocked: bool = False
    protected: bool = False
    reason: str = ""
    target_device: str = ""
    operation_hash: str = ""
    consequences: str = ""
    risk: str = "low"


# --------------------------------------------------------------------------
# Research
# --------------------------------------------------------------------------
@dataclass
class SearchResult(Serializable):
    title: str
    url: str
    snippet: str = ""
    engine: str = ""
    trust: str = "untrusted"


@dataclass
class Document(Serializable):
    url: str
    title: str = ""
    text: str = ""
    sha256: str = ""
    trust: str = "untrusted"
    injection_flags: list[str] = field(default_factory=list)
    content_type: str = "text/html"
    status: int = 0
    fetched_at: float = field(default_factory=now)


@dataclass
class DownloadResult(Serializable):
    ok: bool
    url: str = ""
    path: str = ""
    sha256: str = ""
    size_bytes: int = 0
    verified: bool = False
    verification_method: str = ""  # sha256 | gpg | package-repo | none
    error: str = ""
    provenance: dict = field(default_factory=dict)


# --------------------------------------------------------------------------
# Requirements resolution (compatibility resolver output)
# --------------------------------------------------------------------------
@dataclass
class Resolution(Serializable):
    request: str = ""
    strategy: str = "existing_distro"  # existing_distro | independent | custom
    base: str = "debian"  # debian | arch | fedora | independent
    package_manager: str = "apt"
    components: list[str] = field(default_factory=list)  # component ids, dependency ordered
    packages: dict[str, list[str]] = field(default_factory=dict)  # manager/source -> package names
    display_server: str = "none"  # x11 | wayland | none
    desktop: str = ""
    window_manager: str = ""
    gpu_driver: str = "auto"  # auto | nvidia | amdgpu | intel | nouveau
    multilib: bool = False
    encrypted: bool = False
    categories: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    compromises: list[str] = field(default_factory=list)
    approvals_required: list[dict] = field(default_factory=list)
    download_mb: float = 0.0
    installed_mb: float = 0.0
    services: list[str] = field(default_factory=list)
