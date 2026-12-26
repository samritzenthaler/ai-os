"""Hardware and storage inventory for AI OS.

The inspector reads Linux's virtual filesystems (``/proc`` and ``/sys``) and
optionally enriches the result with ``lsblk``, ``lspci`` and ``nvidia-smi``.
It never fails when a file or tool is missing: it returns what is known and
records notes in ``HardwareInventory.raw``.

All paths are resolved below an optional ``root`` directory.  This keeps the
inspector testable against fixtures and lets the installer inspect a mounted
target system.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .types import Disk, GPU, HardwareInventory, Partition

_PCI_VENDORS = {"0x10de": "nvidia", "0x1002": "amd", "0x8086": "intel"}
_VM_STRINGS = ("kvm", "qemu", "virtualbox", "vmware", "virtual machine", "bochs", "xen", "parallels")
_BLOCK_PREFIXES = ("sd", "hd", "vd", "xvd", "nvme", "mmcblk")


def _root_path(root: str | Path, rel: str) -> Path:
    return Path(root) / rel.lstrip("/")


def _read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return default


def _read_stripped(path: Path, default: str = "") -> str:
    return _read_text(path, default).strip()


def _run(argv: list[str], timeout: int = 8) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError):
        return 127, "", ""


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _is_disk_name(name: str) -> bool:
    return name.startswith(_BLOCK_PREFIXES) and not name.startswith("loop")


# --------------------------------------------------------------------------
# /proc and /sys parsing
# --------------------------------------------------------------------------
def _parse_proc(proc: Path, raw: dict) -> dict:
    info: dict[str, Any] = {}
    cpuinfo = proc / "cpuinfo"
    if not cpuinfo.exists():
        # Some test fixtures use a direct file at <root>/proc/cpuinfo.
        alt = proc.parent / "proc_cpuinfo"
        if alt.is_file():
            cpuinfo = alt
    text = _read_text(cpuinfo)
    if text:
        processors = 0
        cores: set[tuple[str, str]] = set()
        vendor = ""
        model = ""
        features: list[str] = []
        cur_phys = ""
        cur_core = ""
        for line in text.splitlines():
            if not line.strip():
                if cur_phys or cur_core:
                    cores.add((cur_phys, cur_core))
                    cur_phys = cur_core = ""
                continue
            key, _, val = line.partition(":")
            key = key.strip().lower()
            val = val.strip()
            if key == "processor":
                processors += 1
            elif key == "vendor_id":
                vendor = val
            elif key == "model name":
                model = model or val
            elif key == "flags" and not features:
                features = val.split()
            elif key == "physical id":
                cur_phys = val
            elif key == "core id":
                cur_core = val
        if cur_phys or cur_core:
            cores.add((cur_phys, cur_core))
        info["cpu_model"] = model
        if vendor.lower() == "authenticamd":
            info["cpu_vendor"] = "amd"
        elif vendor.lower() == "genuineintel":
            info["cpu_vendor"] = "intel"
        else:
            info["cpu_vendor"] = vendor.lower()
        info["cpu_threads"] = processors
        info["cpu_cores"] = len(cores) if cores else processors
        info["cpu_features"] = features[:200]

    meminfo = proc / "meminfo"
    text = _read_text(meminfo)
    if text:
        for line in text.splitlines():
            if line.startswith("MemTotal:"):
                info["ram_mb"] = _to_int(line.split()[1]) // 1024
            elif line.startswith("SwapTotal:"):
                info["swap_mb"] = _to_int(line.split()[1]) // 1024
    return info


def _parse_secure_boot(root: str | Path) -> bool | None:
    dirpath = _root_path(root, "sys/firmware/efi/efivars")
    if not dirpath.is_dir():
        return None
    for entry in dirpath.iterdir():
        if entry.name.startswith("SecureBoot-"):
            try:
                data = entry.read_bytes()
            except OSError:
                return None
            if len(data) >= 5:
                return data[4] == 1
            if data:
                return data[-1] == 1
    return None


def _parse_gpus(root: str | Path, external: bool, raw: dict) -> list[GPU]:
    drm = _root_path(root, "sys/class/drm")
    gpus: list[GPU] = []
    if drm.is_dir():
        for card in sorted(drm.iterdir()):
            if not re.fullmatch(r"card\d+", card.name):
                continue
            device = _root_path(root, f"sys/class/drm/{card.name}/device")
            if not device.exists():
                continue
            vendor_id = _read_stripped(device / "vendor")
            device_id = _read_stripped(device / "device")
            vendor = _PCI_VENDORS.get(vendor_id.lower(), "other" if vendor_id else "unknown")
            pci_id = ""
            uevent = _read_text(device / "uevent")
            m = re.search(r"PCI_ID=([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})", uevent)
            if m:
                pci_id = f"{m.group(1).lower()}:{m.group(2).lower()}"
                if not vendor_id:
                    vendor = _PCI_VENDORS.get("0x" + m.group(1).lower(), vendor)
            driver = ""
            driver_link = device / "driver"
            try:
                if driver_link.is_symlink():
                    driver = os.path.basename(os.readlink(driver_link).rstrip("/"))
                elif driver_link.exists():
                    driver = os.path.basename(str(driver_link.resolve()))
            except OSError:
                driver = ""
            model = ""
            name_map = {"nvidia": "NVIDIA GPU", "amd": "AMD GPU", "intel": "Intel GPU"}
            model = name_map.get(vendor, "Unknown GPU")
            if pci_id:
                model += f" ({pci_id})"
            if driver:
                model += f" driver={driver}"
            render_node = ""
            for node in _root_path(root, "dev/dri").glob("renderD*") if _root_path(root, "dev/dri").is_dir() else []:
                render_node = f"/dev/dri/{node.name}"
                break
            accel: list[str] = []
            if vendor == "nvidia":
                if external and shutil.which("nvidia-smi"):
                    accel.append("cuda")
                elif _root_path(root, "dev/nvidia0").exists():
                    accel.append("cuda")
                if _root_path(root, "usr/share/vulkan/icd.d").is_dir() or render_node:
                    accel.append("vulkan")
            elif vendor in ("amd", "intel"):
                if render_node or _root_path(root, "usr/share/vulkan/icd.d").is_dir():
                    accel.append("vulkan")
                accel.append("vaapi")
                if vendor == "amd" and (_root_path(root, "dev/kfd").exists() or _root_path(root, "opt/rocm").exists()):
                    accel.append("rocm")
            is_apu = False
            gpus.append(GPU(vendor=vendor, model=model, pci_id=pci_id, driver=driver, is_apu=is_apu,
                            render_node=render_node, acceleration=accel))
    if external:
        # Enrich model names from lspci when available.
        try:
            rc, out, _ = _run(["lspci", "-nn"])
        except Exception:  # pragma: no cover - defensive
            rc, out = 1, ""
        if rc == 0:
            models: dict[str, str] = {}
            for line in out.splitlines():
                if re.search(r"(VGA compatible controller|3D controller|Display controller)", line):
                    m = re.search(r"\[([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\]", line)
                    if m:
                        models[f"{m.group(1).lower()}:{m.group(2).lower()}"] = line.split(": ", 1)[-1].strip()
            for gpu in gpus:
                if gpu.pci_id and gpu.pci_id in models:
                    suffix = f" driver={gpu.driver}" if gpu.driver else ""
                    gpu.model = models[gpu.pci_id] + suffix
        if not gpus:
            raw.setdefault("notes", []).append("no GPU detected in /sys/class/drm")
    return gpus


def _parse_network(root: str | Path) -> list[dict]:
    netdir = _root_path(root, "sys/class/net")
    result: list[dict] = []
    if not netdir.is_dir():
        return result
    for dev in sorted(netdir.iterdir()):
        name = dev.name
        if name == "lo":
            continue
        wireless = (dev / "wireless").exists() or (dev / "phy80211").exists()
        result.append({
            "name": name,
            "wireless": wireless,
            "address": _read_stripped(dev / "address"),
            "operstate": _read_stripped(dev / "operstate", "unknown"),
            "type": "wifi" if wireless else "ethernet",
        })
    return result


def _parse_audio(root: str | Path) -> list[str]:
    text = _read_text(_root_path(root, "proc/asound/cards"))
    devices: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("---"):
            continue
        devices.append(" ".join(line.split()))
    return devices


def _detect_vm(root: str | Path, proc_info: dict) -> tuple[bool, str, str]:
    product = _read_stripped(_root_path(root, "sys/class/dmi/id/product_name"))
    sys_vendor = _read_stripped(_root_path(root, "sys/class/dmi/id/sys_vendor"))
    board = _read_stripped(_root_path(root, "sys/class/dmi/id/board_name"))
    hay = " ".join([product, sys_vendor, board]).lower()
    is_vm = any(s in hay for s in _VM_STRINGS)
    if not is_vm and "hypervisor" in (proc_info.get("cpu_features") or []):
        is_vm = True
    return is_vm, product, sys_vendor


def _detect_laptop(root: str | Path) -> tuple[bool, bool]:
    battery = False
    ps = _root_path(root, "sys/class/power_supply")
    if ps.is_dir():
        for entry in ps.iterdir():
            if _read_stripped(entry / "type").lower() == "battery":
                battery = True
                break
    chassis = _to_int(_read_stripped(_root_path(root, "sys/class/dmi/id/chassis_type")), 0)
    laptop = battery or chassis in (8, 9, 10, 14)
    return laptop, battery


def detect_os_name(root: str | Path = "/") -> str:
    """Return the PRETTY_NAME (or NAME) from ``<root>/etc/os-release``."""
    text = _read_text(_root_path(root, "etc/os-release")) or _read_text(_root_path(root, "usr/lib/os-release"))
    if not text:
        return ""
    pretty = name = version = ""
    for line in text.splitlines():
        key, _, val = line.partition("=")
        val = val.strip().strip('"').strip("'")
        if key == "PRETTY_NAME":
            pretty = val
        elif key == "NAME":
            name = val
        elif key == "VERSION":
            version = val
    return pretty or (f"{name} {version}".strip() if name else "")


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------
def _transport_for_name(name: str, uevent: str = "") -> str:
    if name.startswith("nvme"):
        return "nvme"
    if name.startswith(("vd", "xvd")):
        return "virtio"
    if name.startswith("mmcblk"):
        return "mmc"
    if "usb" in uevent.lower():
        return "usb"
    if name.startswith(("sd", "hd")):
        return "sata"
    return "other"


def _sysfs_disks(root: str | Path, external: bool) -> list[Disk]:
    blockdir = _root_path(root, "sys/block")
    disks: list[Disk] = []
    if not blockdir.is_dir():
        return disks
    for entry in sorted(blockdir.iterdir()):
        name = entry.name
        if not _is_disk_name(name):
            continue
        sectors = _to_int(_read_stripped(entry / "size"))
        uevent = _read_text(entry / "device/uevent") + _read_text(entry / "uevent")
        model = _read_stripped(entry / "device/model") or _read_stripped(entry / "model")
        if not model:
            m = re.search(r"^MODEL=(.+)$", uevent, re.M)
            if m:
                model = m.group(1).strip()
        transport = _transport_for_name(name, uevent)
        disk = Disk(
            name=name,
            path=f"/dev/{name}",
            size_bytes=sectors * 512,
            model=model,
            transport=transport,
            removable=_bool(_read_stripped(entry / "removable", "0")),
            rotational=_bool(_read_stripped(entry / "queue/rotational", "0")),
            readonly=_bool(_read_stripped(entry / "ro", "0")),
        )
        partdirs = sorted(p for p in entry.iterdir() if p.is_dir() and (p / "partition").exists())
        for pdir in partdirs:
            psectors = _to_int(_read_stripped(pdir / "size"))
            disk.partitions.append(Partition(
                name=pdir.name,
                path=f"/dev/{pdir.name}",
                size_bytes=psectors * 512,
                fstype="",
                mountpoint="",
            ))
        used = sum(p.size_bytes for p in disk.partitions)
        disk.free_bytes = max(0, disk.size_bytes - used)
        disks.append(disk)
    return disks


def parse_lsblk(data: Any, root: str | Path = "/") -> list[Disk]:
    """Parse ``lsblk -J -b`` output into :class:`Disk` objects."""
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data)
        except ValueError:
            return []
    if not isinstance(data, (dict, list)):
        return []
    devices = data.get("blockdevices", []) if isinstance(data, dict) else data
    disks: list[Disk] = []
    for dev in devices or []:
        if not isinstance(dev, dict):
            continue
        dtype = (dev.get("type") or "disk").lower()
        name = str(dev.get("name") or "")
        if dtype != "disk" or not name or name.startswith("loop"):
            continue
        tran = str(dev.get("tran") or "").lower()
        transport = _transport_for_name(name, tran)
        if tran:
            if tran in ("sata", "ata"):
                transport = "sata"
            elif tran in ("nvme", "usb", "virtio", "mmc"):
                transport = tran
        disk = Disk(
            name=name,
            path=str(dev.get("path") or f"/dev/{name}"),
            size_bytes=_to_int(dev.get("size")),
            model=str(dev.get("model") or "").strip(),
            transport=transport,
            removable=_bool(dev.get("rm", dev.get("removable", 0))),
            rotational=_bool(dev.get("rota", dev.get("rotational", 0))),
            readonly=_bool(dev.get("ro", dev.get("readonly", 0))),
        )
        for child in dev.get("children") or []:
            if not isinstance(child, dict):
                continue
            if (child.get("type") or "").lower() != "part":
                continue
            mounts = child.get("mountpoints")
            if isinstance(mounts, list):
                mountpoints = [str(m) for m in mounts if m]
            else:
                single = child.get("mountpoint")
                mountpoints = [str(single)] if single else []
            cname = str(child.get("name") or "")
            part = Partition(
                name=cname,
                path=str(child.get("path") or f"/dev/{cname}"),
                size_bytes=_to_int(child.get("size")),
                fstype=str(child.get("fstype") or ""),
                mountpoint=mountpoints[0] if mountpoints else "",
                uuid=str(child.get("uuid") or ""),
                partuuid=str(child.get("partuuid") or ""),
                label=str(child.get("label") or ""),
                bootable=_bool(child.get("boot", 0)),
            )
            if part.fstype:
                disk.filesystems.append(part.fstype)
            disk.partitions.append(part)
        if disk.partitions:
            used = sum(p.size_bytes for p in disk.partitions)
            disk.free_bytes = max(0, disk.size_bytes - used)
        else:
            disk.free_bytes = disk.size_bytes
        disks.append(disk)
    _annotate_disks(disks, root)
    return disks


def _annotate_disks(disks: list[Disk], root: str | Path) -> None:
    """Detect mounted state, existing operating systems and live media."""
    for disk in disks:
        mounted = False
        for part in disk.partitions:
            if not part.mountpoint:
                continue
            mounted = True
            mp = part.mountpoint
            if "etc/aios-live" in mp:
                disk.is_live_media = True
            osname = detect_os_name_at(root, mp)
            if osname and osname not in disk.detected_os:
                disk.detected_os.append(osname)
            if part.fstype in ("iso9660", "squashfs") or mp == "/run/live/medium":
                disk.is_live_media = True
        disk.mounted = mounted


def detect_os_name_at(root: str | Path, mountpoint: str) -> str:
    """Read ``etc/os-release`` below ``<root><mountpoint>``."""
    base = str(root).rstrip("/")
    mp = mountpoint.strip("/")
    path = Path(base + "/" + mp) if mp else Path(base or "/")
    return detect_os_name(path)


def _external_lsblk() -> list[Disk] | None:
    fields = "NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT,MOUNTPOINTS,ROTA,REMOVABLE,MODEL,TRAN,UUID,PARTUUID,LABEL"
    rc, out, _ = _run(["lsblk", "-J", "-b", "-o", fields])
    if rc == 0 and out.strip():
        try:
            disks = parse_lsblk(out, root="/")
            return disks
        except Exception:  # pragma: no cover - defensive
            pass
    return None


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------
def inspect(root: str | Path = "/", use_external: bool = True, lsblk_data: Any = None) -> HardwareInventory:
    """Collect a :class:`HardwareInventory` for the system below ``root``.

    ``use_external`` enables host commands (``lsblk``, ``lspci``) and is only
    honoured when ``root`` is ``/``.  ``lsblk_data`` can inject an ``lsblk -J``
    payload (used by tests and by callers that inspect a remote target).
    """
    root_path = Path(root)
    effective_external = bool(use_external and root_path.resolve() == Path("/"))
    raw: dict[str, Any] = {"notes": []}

    arch = platform.machine() or "x86_64"
    if arch == "amd64":
        arch = "x86_64"
    inv = HardwareInventory(arch=arch)

    proc_info = _parse_proc(_root_path(root, "proc"), raw)
    inv.cpu_model = proc_info.get("cpu_model", "")
    inv.cpu_vendor = proc_info.get("cpu_vendor", "")
    inv.cpu_cores = proc_info.get("cpu_cores", 0)
    inv.cpu_threads = proc_info.get("cpu_threads", 0)
    inv.cpu_features = proc_info.get("cpu_features", [])
    inv.ram_mb = proc_info.get("ram_mb", 0)
    inv.swap_mb = proc_info.get("swap_mb", 0)

    inv.firmware = "uefi" if _root_path(root, "sys/firmware/efi").exists() else "bios"
    inv.secure_boot = _parse_secure_boot(root) if inv.firmware == "uefi" else False
    inv.is_vm, product, sys_vendor = _detect_vm(root, proc_info)
    inv.is_laptop, inv.battery = _detect_laptop(root)

    inv.gpus = _parse_gpus(root, effective_external, raw)
    inv.network = _parse_network(root)
    inv.audio_devices = _parse_audio(root)
    inv.os_name = detect_os_name(root)

    # Storage
    disks: list[Disk] = []
    if lsblk_data is not None:
        disks = parse_lsblk(lsblk_data, root=root)
    elif effective_external:
        parsed = _external_lsblk()
        if parsed is not None:
            disks = parsed
        else:
            raw["notes"].append("lsblk unavailable; using /sys/block")
            disks = _sysfs_disks(root, effective_external)
            _annotate_disks(disks, root)
    else:
        disks = _sysfs_disks(root, effective_external)
        _annotate_disks(disks, root)
    inv.disks = disks

    # USB persistence indicator: writable partition label AIOSDATA on removable media.
    for disk in disks:
        for part in disk.partitions:
            if "AIOSDATA" in (part.label or "") or "AIOSDATA" in (part.mountpoint or ""):
                inv.usb_persistence = {"device": part.path or disk.path, "label": part.label or "AIOSDATA",
                                       "removable": disk.removable}
                break

    raw["product_name"] = product
    raw["sys_vendor"] = sys_vendor
    raw["external_tools"] = effective_external
    inv.raw = raw
    return inv


def summarize_hardware(inv: HardwareInventory) -> str:
    """One-line human readable summary used in prompts and logs."""
    gpu = ", ".join(f"{g.vendor}:{g.model}" if g.model else g.vendor for g in inv.gpus) or "none detected"
    parts = [
        f"CPU: {inv.cpu_model or inv.arch} ({inv.cpu_cores}C/{inv.cpu_threads}T)",
        f"RAM: {inv.ram_mb} MB",
        f"GPU: {gpu}",
        f"Firmware: {inv.firmware}" + (f" SecureBoot={'on' if inv.secure_boot else 'off'}" if inv.firmware == "uefi" else ""),
        "Disks: " + (", ".join(f"{d.path}={d.size_bytes // (1024 ** 3)}G" for d in inv.disks) or "none detected"),
    ]
    return "; ".join(parts)


__all__ = [
    "inspect", "parse_lsblk", "detect_os_name", "detect_os_name_at",
    "summarize_hardware",
]
