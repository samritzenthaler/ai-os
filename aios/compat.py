"""Requirement interpretation and component compatibility resolution.

Turns a natural-language request plus a hardware inventory into a concrete,
dependency-ordered :class:`~aios.types.Resolution`: base distribution,
components, native package names, display server, GPU driver, compatibility
warnings/compromises and the approvals needed for proprietary software.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from .catalog import _BY_ID, get_component, manager_for_base, supports_base
from .types import Component, HardwareInventory, Resolution

__all__ = ["Resolution", "resolve", "resolve_base", "parse_request", "ALIASES", "KNOWN_BASES"]

KNOWN_BASES = ("debian", "arch", "fedora", "independent")

ALIASES: dict[str, str] = {
    "kde": "kde-plasma",
    "plasma": "kde-plasma",
    "kde-plasma": "kde-plasma",
    "kde-plasma-desktop": "kde-plasma",
    "gnome": "gnome",
    "gnome-desktop": "gnome",
    "xfce": "xfce",
    "xfce4": "xfce",
    "i3": "i3",
    "i3wm": "i3",
    "i3-wm": "i3",
    "sway": "sway",
    "openbox": "openbox",
    "nvidia": "nvidia-driver",
    "nvidia-driver": "nvidia-driver",
    "nvidia-drivers": "nvidia-driver",
    "steam": "steam",
    "proton": "proton",
    "wine": "wine",
    "vulkan": "vulkan",
    "mesa": "mesa",
    "multilib": "multilib",
    "32-bit": "multilib",
    "gamescope": "gamescope",
    "gamemode": "gamemode",
    "mangohud": "mangohud",
    "flatpak": "pkg-flatpak",
    "llama": "llama-cpp",
    "llama.cpp": "llama-cpp",
    "llama-cpp": "llama-cpp",
    "firefox": "firefox",
    "browser": "firefox",
    "docker": "docker",
    "podman": "podman",
    "qemu": "qemu-kvm",
    "qemu-kvm": "qemu-kvm",
    "libvirt": "qemu-kvm",
    "virt-manager": "qemu-kvm",
    "ssh": "openssh-server",
    "openssh-server": "openssh-server",
    "openssh": "openssh-server",
    "pipewire": "pipewire",
    "x11": "xorg",
    "xorg": "xorg",
    "wayland": "wayland",
    "systemd": "init-systemd",
    "openrc": "init-openrc",
    "runit": "init-runit",
    "busybox": "init-busybox",
    "grub": "bootloader-grub",
    "systemd-boot": "bootloader-systemd-boot",
    "zsh": None,  # placeholder removed below
}
ALIASES = {k: v for k, v in ALIASES.items() if v is not None}

_WM_IDS = ("i3", "sway", "kde-plasma", "gnome", "xfce", "openbox")
_WM_ALIASES: dict[str, str] = {
    "i3": "i3", "i3wm": "i3", "i3-wm": "i3",
    "sway": "sway",
    "kde": "kde-plasma", "plasma": "kde-plasma", "kde-plasma": "kde-plasma",
    "gnome": "gnome", "gnome-desktop": "gnome",
    "xfce": "xfce", "xfce4": "xfce",
    "openbox": "openbox",
}
_DE_WM_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("i3", re.compile(r"\bi3(?:wm|-wm)?\b", re.I)),
    ("sway", re.compile(r"\bsway\b", re.I)),
    ("kde-plasma", re.compile(r"\b(?:kde|plasma)\b", re.I)),
    ("gnome", re.compile(r"\bgnome\b", re.I)),
    ("xfce", re.compile(r"\bxfce4?\b", re.I)),
    ("openbox", re.compile(r"\bopenbox\b", re.I)),
]

_BASE_KEYWORDS = [
    ("independent", [r"\bindependent\b", r"\bfrom scratch\b", r"\blinux from scratch\b", r"\blfs\b",
                     r"\bno distro(?:bution)?\b", r"\bwithout (?:a )?distro(?:bution)?\b",
                     r"\bfrom upstream\b", r"\bsource-based\b", r"\bminimal custom\b"]),
    ("arch", [r"\barch(?:\s+linux)?\b"]),
    ("fedora", [r"\bfedora\b"]),
    ("debian", [r"\bdebian\b", r"\bubuntu\b"]),
]

_CATEGORY_PATTERNS: dict[str, list[str]] = {
    "gaming": [r"\bgam(?:e|es|ing)\b", r"\bsteam\b", r"\bproton\b", r"\bwine\b", r"\bvulkan\b",
               r"\blutris\b", r"\bgamescope\b", r"\bgamemode\b", r"\bmangohud\b"],
    "server": [r"\bserver\b", r"\bheadless\b", r"\bnas\b", r"\bhomelab\b", r"\bcontainer host\b"],
    "workstation": [r"\bworkstation\b", r"\bdeveloper\b", r"\bdevelopment\b", r"\bprogramming\b",
                    r"\bcoding\b", r"\bcompil(?:e|ing)\b", r"\bblender\b", r"\bvideo edit(?:ing|or)\b",
                    r"\bcontent creation\b"],
    "minimal": [r"\bminimal(?:ist)?\b", r"\blightweight\b", r"\blight weight\b", r"\blean\b",
                r"\bsmall footprint\b"],
    "laptop": [r"\blaptop\b", r"\bnotebook\b"],
    "desktop": [r"\bdesktop\b", r"\bgraphical\b", r"\bgui\b", r"\bx11\b", r"\bwayland\b",
                r"\blaptop\b", r"\bbrowser\b", r"\bfirefox\b", r"\bmedia center\b", r"\bhtpc\b",
                r"\boffice\b"],
    "ai": [r"\bllama(?:\.cpp|-cpp)?\b", r"\blocal ai\b", r"\boffline ai\b", r"\bkeep (?:the )?ai\b",
           r"\bai model\b", r"\bllm\b", r"\bollama\b"],
    "virtualization": [r"\bvirtuall?i[sz]ation\b", r"\bqemu\b", r"\bkvm\b", r"\blibvirt\b",
                       r"\bvirt-manager\b", r"\bvirtual machines?\b", r"\bvms?\b"],
    "containers": [r"\bdocker\b", r"\bpodman\b", r"\bcontainers?\b"],
}


def _matches(text: str, patterns: Iterable[str]) -> bool:
    return any(re.search(p, text, re.I) for p in patterns)


def parse_request(request: str) -> dict[str, Any]:
    """Extract categories, base hints and GUI/GPU hints from a request."""
    text = request or ""
    categories = [cat for cat, pats in _CATEGORY_PATTERNS.items() if _matches(text, pats)]
    # Any explicitly named desktop/WM implies a desktop category.
    if any(p.search(text) for _, p in _DE_WM_PATTERNS) and "desktop" not in categories:
        categories.append("desktop")
    base_hint = "auto"
    for base, pats in _BASE_KEYWORDS:
        if _matches(text, pats):
            base_hint = base
            break
    wanted_wms: list[tuple[int, str]] = []
    for wm, pat in _DE_WM_PATTERNS:
        m = pat.search(text)
        if m:
            wanted_wms.append((m.start(), wm))
    wanted_wms.sort()
    return {
        "categories": categories,
        "base_hint": base_hint,
        "wanted_wms": [wm for _, wm in wanted_wms],
        "mentions_nvidia": bool(re.search(r"\bnvidia\b", text, re.I)),
        "open_source_gpu": bool(re.search(r"\b(open[ -]?source|nouveau|oss)\b", text, re.I)),
        "wants_wifi": bool(re.search(r"\b(wi-?fi|wireless|wlan)\b", text, re.I)),
        "wants_ssh": bool(re.search(r"\b(ssh|openssh|remote access)\b", text, re.I)),
        "wants_firewall": bool(re.search(r"\b(firewall|nftables)\b", text, re.I)),
        "wants_browser": bool(re.search(r"\b(firefox|browser|web browsing)\b", text, re.I)),
        "wants_wine": bool(re.search(r"\bwine\b", text, re.I)),
        "wants_gamemode": bool(re.search(r"\bgamemode\b|\bgaming performance\b|\boptimi[sz]ed gaming\b", text, re.I)),
        "wants_mangohud": bool(re.search(r"\bmangohud\b|\bfps overlay\b|\bperformance overlay\b", text, re.I)),
        "wants_gamescope": bool(re.search(r"\bgamescope\b", text, re.I)),
        "wants_flatpak": bool(re.search(r"\bflatpak\b", text, re.I)),
        "wants_nonfree_firmware": bool(re.search(r"\b(non-?free firmware|proprietary firmware)\b", text, re.I)),
        "wants_microcode": bool(re.search(r"\bmicrocode\b", text, re.I)),
        "wants_docker": bool(re.search(r"\bdocker\b", text, re.I)),
        "wants_podman": bool(re.search(r"\bpodman\b", text, re.I)),
        "wants_containers": bool(re.search(r"\bcontainers?\b", text, re.I)),
        "wants_python": bool(re.search(r"\bpython\b", text, re.I)),
        "wants_build_tools": bool(re.search(r"\b(build tools|compiler|gcc|git|develop(?:ment)? tools)\b", text, re.I)),
        "wants_office": bool(re.search(r"\boffice\b|\blibreoffice\b", text, re.I)),
    }


def resolve_base(request: str, base: str = "auto") -> str:
    """Choose the base distribution from an explicit value or the request text."""
    if base and base != "auto":
        if base not in KNOWN_BASES:
            raise ValueError(f"unknown base {base!r}; expected one of {', '.join(KNOWN_BASES)}")
        return base
    return parse_request(request)["base_hint"] if parse_request(request)["base_hint"] != "auto" else "debian"


def _dedupe(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


class _Resolver:
    def __init__(self, request: str, inventory: HardwareInventory, base: str,
                 explicit_components: list[str] | None, encrypted: bool):
        self.request = request or ""
        self.text = self.request
        self.inventory = inventory
        self.base = base
        self.explicit_input = [str(c).strip() for c in (explicit_components or []) if str(c).strip()]
        self.encrypted = encrypted
        self.parsed = parse_request(self.text)
        self.categories: list[str] = list(self.parsed["categories"])
        self.selected: list[str] = []
        self.wm_choice: str | None = None
        self.warnings: list[str] = []
        self.compromises: list[str] = []
        self.approvals: list[dict] = []
        self.gpu_driver = "auto"
        self._gpu_vendors = {g.vendor for g in inventory.gpus if g.vendor and g.vendor not in ("unknown", "other")}

    # -- helpers -----------------------------------------------------------
    def _warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def _compromise(self, text: str) -> None:
        if text not in self.compromises:
            self.compromises.append(text)

    def _selected_set(self) -> set[str]:
        return set(self.selected)

    def _gpu_compatible(self, comp: Component) -> bool:
        if not comp.gpu_vendors:
            return True
        if not self._gpu_vendors:
            return True  # unknown hardware: allow and warn in caller if relevant
        return bool(set(comp.gpu_vendors) & self._gpu_vendors)

    def _strip_conflicts(self, cid: str) -> None:
        comp = _BY_ID[cid]
        for conflict in comp.conflicts:
            if conflict in self.selected:
                self.selected.remove(conflict)
                self._compromise(f"Replaced {conflict} with {cid} to resolve a component conflict.")
                if self.wm_choice == conflict:
                    self.wm_choice = None

    def _has_conflict(self, cid: str) -> str | None:
        comp = _BY_ID[cid]
        for conflict in comp.conflicts:
            if conflict in self.selected:
                return conflict
        return None

    def _mark_wm(self, cid: str) -> None:
        if cid in _WM_IDS:
            self.wm_choice = cid

    def add(self, cid: str, *, explicit: bool = False, stack: tuple[str, ...] = ()) -> bool:
        """Add a component (and its requirements). Returns True if selected."""
        if cid in stack:
            self._warn(f"Dependency loop ignored for {cid}.")
            return False
        comp = get_component(cid)
        if comp is None:
            if explicit:
                self._warn(f"Unknown component '{cid}' was ignored.")
            return False
        if cid in self.selected:
            return True
        if not supports_base(cid, self.base):
            if explicit:
                self._warn(f"Component '{cid}' ({comp.name}) is not supported on base '{self.base}' and was skipped.")
            else:
                self._compromise(
                    f"{comp.name} has no {self.base} recipe and was skipped; this limits functionality on the independent base."
                )
            return False
        if not self._gpu_compatible(comp):
            vendors = ", ".join(sorted(self._gpu_vendors))
            self._warn(f"Component '{cid}' needs GPU vendor {'/'.join(comp.gpu_vendors)} but detected: {vendors}; skipped.")
            return False
        if self.base == "independent" and not explicit and not comp.packages.get("source"):
            # Universal component without an independent build recipe: do not auto-select.
            return False
        conflict = self._has_conflict(cid)
        if conflict is not None:
            if explicit:
                self._strip_conflicts(cid)
            else:
                self._warn(f"Component '{cid}' conflicts with '{conflict}' and was skipped.")
                return False
        # Add requirements first, keeping topological order.
        for dep in comp.requires:
            self.add(dep, explicit=False, stack=stack + (cid,))
        if cid in self.selected:
            return True
        # A requirement may have been skipped (incompatible/conflict); verify closure.
        missing = [d for d in comp.requires if d not in self.selected]
        if missing:
            self._warn(f"Component '{cid}' skipped because requirements are unavailable: {', '.join(missing)}.")
            return False
        self.selected.append(cid)
        self._mark_wm(cid)
        if comp.proprietary:
            kind = {"graphics": "proprietary_driver", "firmware": "proprietary_firmware"}.get(comp.kind, "proprietary_software")
            entry = {
                "kind": kind,
                "component": comp.id,
                "name": comp.name,
                "reason": f"{comp.name} is proprietary software ({comp.license}) and requires your approval before installation.",
                "consequences": f"Installs proprietary {comp.name} packages. {comp.notes}".strip(),
                "license": comp.license,
            }
            if not any(a["component"] == comp.id for a in self.approvals):
                self.approvals.append(entry)
        return True

    # -- main selection ----------------------------------------------------
    def build(self) -> Resolution:
        inv = self.inventory
        cats = self.categories
        parsed = self.parsed

        desktop_like = any(c in cats for c in ("desktop", "gaming", "workstation", "laptop"))
        independent = self.base == "independent"

        # Core base, init, libc, boot, kernel, firmware.
        self.add(f"base-{self.base}", explicit=True)
        if not independent:
            pkg = {"debian": "pkg-apt", "arch": "pkg-pacman", "fedora": "pkg-dnf"}[self.base]
            self.add(pkg)
            self.add("init-systemd")
            self.add("libc-glibc")
        else:
            self.add("init-busybox")
            self.add("libc-musl")
            if re.search(r"\b(apk|package manager)\b", self.text, re.I):
                self.add("pkg-apk", explicit=True)
        self.add("bootloader-grub")
        self.add("kernel-linux")
        self.add("firmware-linux")
        if parsed["wants_nonfree_firmware"]:
            self.add("firmware-nonfree", explicit=True)
        if parsed["wants_microcode"] or (desktop_like and not independent):
            self.add("microcode")

        # Networking.
        wireless_hw = any(n.get("wireless") for n in (inv.network or []))
        needs_wifi = bool(parsed["wants_wifi"] or wireless_hw or inv.is_laptop)
        if desktop_like and not independent:
            self.add("networkmanager")
        else:
            self.add("dhcpcd")
            if needs_wifi:
                self.add("iwd")
        if parsed["wants_ssh"] or "server" in cats:
            self.add("openssh-server", explicit="server" in cats or parsed["wants_ssh"])
        if parsed["wants_firewall"] or "server" in cats:
            self.add("firewall-nftables", explicit=parsed["wants_firewall"] or "server" in cats)

        # Audio.
        if desktop_like or re.search(r"\b(audio|sound|pipewire)\b", self.text, re.I):
            self.add("pipewire")
            self.add("alsa-utils")

        # GPU driver decision.
        has_nvidia_gpu = any(g.vendor == "nvidia" for g in inv.gpus)
        gpu_known = bool(self._gpu_vendors)
        nvidia_requested = parsed["mentions_nvidia"]
        open_source_nvidia = parsed["open_source_gpu"] and (nvidia_requested or has_nvidia_gpu)
        if open_source_nvidia:
            self.gpu_driver = "nouveau"
            self._compromise(
                "Nouveau open-source NVIDIA driver selected: it may have lower gaming performance and fewer features than the proprietary driver."
            )
        elif nvidia_requested and gpu_known and not has_nvidia_gpu:
            self._warn("NVIDIA driver was requested but no NVIDIA GPU was detected; proprietary NVIDIA driver skipped.")
        elif nvidia_requested or (has_nvidia_gpu and (desktop_like or "desktop" in cats)):
            self.gpu_driver = "nvidia"
            self.add("nvidia-driver", explicit=True)
        else:
            for vendor in ("amd", "intel"):
                if vendor in self._gpu_vendors:
                    self.gpu_driver = "amdgpu" if vendor == "amd" else "intel"
                    break

        # Window manager / desktop environment.
        explicit_wms: list[str] = []
        for raw in self.explicit_input:
            key = raw.lower()
            mapped = ALIASES.get(key)
            if mapped is None:
                # Maybe an exact component id.
                mapped = key if key in _BY_ID else None
            if mapped is None:
                self._warn(f"Unknown component '{raw}' was ignored.")
                continue
            if mapped in _WM_IDS:
                explicit_wms.append(mapped)
            self.add(mapped, explicit=True)

        # Window manager from the request text, in the order mentioned.
        requested_wms = [w for w in parsed["wanted_wms"]
                         if w not in self.selected and self.wm_choice is None]
        for wm in requested_wms:
            if self.wm_choice is not None:
                break
            self.add(wm, explicit=False)

        # Default graphical environment when a graphical purpose is requested.
        if self.wm_choice is None and (desktop_like or "desktop" in cats):
            if "gaming" in cats and "desktop" not in cats:
                default_wm = "openbox"
            elif "minimal" in cats:
                default_wm = "openbox"
            else:
                default_wm = "xfce"
            if not self.add(default_wm, explicit=False) and default_wm != "openbox":
                self.add("openbox", explicit=False)

        # Explicit display-server request without a WM.
        if "xorg" in self.selected and self.wm_choice is None:
            pass
        if "wayland" in self.selected and self.wm_choice is None:
            pass

        # Gaming stack.
        if "gaming" in cats:
            self.add("steam", explicit=False)
            if re.search(r"\bproton\b", self.text, re.I) or "steam" in self.selected:
                self.add("proton", explicit=False)
            if parsed["wants_wine"]:
                self.add("wine", explicit=True)
            if parsed["wants_gamemode"]:
                self.add("gamemode", explicit=True)
            if parsed["wants_mangohud"]:
                self.add("mangohud", explicit=True)
            if parsed["wants_gamescope"]:
                self.add("gamescope", explicit=True)

        # Workstation/development extras.
        if "workstation" in cats or "development" in cats:
            self.add("python3", explicit=False)
            self.add("build-tools", explicit=False)
        if parsed["wants_python"]:
            self.add("python3", explicit=True)
        if parsed["wants_build_tools"]:
            self.add("build-tools", explicit=True)
        if parsed["wants_browser"]:
            self.add("firefox", explicit=True)
        if "desktop" in cats or "workstation" in cats or "laptop" in cats or "gaming" in cats:
            self.add("fonts", explicit=False)

        # Virtualisation, containers, AI, flatpak, laptop power.
        if "virtualization" in cats:
            self.add("qemu-kvm", explicit=False)
        if parsed["wants_docker"]:
            self.add("docker", explicit=True)
        if parsed["wants_podman"]:
            self.add("podman", explicit=True)
        elif parsed["wants_containers"] and not parsed["wants_docker"]:
            self.add("podman", explicit=False)
        if "ai" in cats:
            self.add("llama-cpp", explicit=True)
        if parsed["wants_flatpak"]:
            self.add("pkg-flatpak", explicit=True)
        if inv.is_laptop and desktop_like and "server" not in cats:
            self.add("power-profiles-daemon")

        # Ensure every selected component still has its requirements present.
        for cid in list(self.selected):
            comp = _BY_ID.get(cid)
            if comp:
                for dep in comp.requires:
                    if dep not in self.selected:
                        self.add(dep, explicit=False)

        if "nvidia-driver" in self.selected:
            self.gpu_driver = "nvidia"

        # Display server.
        if self.wm_choice in ("sway", "kde-plasma", "gnome"):
            display_server = "wayland"
        elif self.wm_choice in ("i3", "xfce", "openbox"):
            display_server = "x11"
        elif "wayland" in self.selected and "xorg" not in self.selected:
            display_server = "wayland"
        elif "xorg" in self.selected:
            display_server = "x11"
        else:
            display_server = "none"
        if display_server == "none" and self.wm_choice is None:
            # Remove display-server libraries that were only explicitly requested; keep xorg/wayland if explicit.
            pass

        if self.gpu_driver == "nvidia" and display_server == "wayland":
            self._compromise(
                "NVIDIA proprietary driver with Wayland: some features or games may require the X11 session as a fallback."
            )
        if self.gpu_driver == "nvidia" and inv.secure_boot:
            self._warn(
                "Secure Boot is enabled: NVIDIA kernel modules must be signed (or MOK-enrolled) before they can load."
            )

        # Hardware compatibility notices.
        if "gaming" in cats:
            if not inv.gpus:
                self._warn("No compatible GPU was detected; gaming performance will be limited or unavailable.")
            if inv.ram_mb and inv.ram_mb < 8192:
                self._warn(f"Only {inv.ram_mb} MB RAM detected; Steam/Proton games typically need at least 8 GB.")
        if independent and (desktop_like or "desktop" in cats):
            self._compromise(
                "Independent base selected: graphical and gaming software has no prebuilt recipes and needs manual source builds; "
                "a distribution base (Debian, Arch or Fedora) is more reliable for desktops."
            )
        if independent and inv.secure_boot:
            self._warn("Independent base with Secure Boot: you must enrol custom signing keys or disable Secure Boot to boot it.")
        # Aggregate packages and estimates.
        manager = manager_for_base(self.base)
        pkgs: list[str] = []
        dl = 0.0
        installed = 0.0
        services: list[str] = []
        for cid in self.selected:
            comp = _BY_ID[cid]
            for p in comp.packages.get(manager, []):
                if p not in pkgs:
                    pkgs.append(p)
            dl += comp.download_mb
            installed += comp.size_mb
            for svc in comp.services:
                if svc not in services:
                    services.append(svc)

        desktop_name = self.wm_choice or ""
        return Resolution(
            request=self.request,
            strategy="independent" if independent else "existing_distro",
            base=self.base,
            package_manager=manager,
            components=list(self.selected),
            packages={manager: pkgs},
            display_server=display_server,
            desktop=desktop_name,
            window_manager=desktop_name,
            gpu_driver=self.gpu_driver,
            multilib="multilib" in self.selected,
            encrypted=self.encrypted,
            categories=list(self.categories),
            warnings=list(self.warnings),
            compromises=list(self.compromises),
            approvals_required=list(self.approvals),
            download_mb=round(dl, 1),
            installed_mb=round(installed, 1),
            services=services,
        )


def resolve(request: str, inventory: HardwareInventory | None = None, *, base: str = "auto",
            explicit_components: list[str] | None = None, encrypted: bool = False) -> Resolution:
    """Resolve a natural-language request against the catalog and hardware."""
    inv = inventory or HardwareInventory()
    chosen_base = resolve_base(request, base)
    return _Resolver(request, inv, chosen_base, explicit_components, encrypted).build()
