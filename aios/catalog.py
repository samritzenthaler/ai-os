"""Catalog of software components that AI OS can assemble into a system.

The catalog is deliberately data-driven: each :class:`~aios.types.Component`
declares which bases it supports, the native package names per package manager
(or ``source`` for independently built bases), dependencies, conflicts,
licensing and approximate size.  The compatibility resolver and the planner
consume this catalog; nothing here executes commands.
"""
from __future__ import annotations

from typing import Iterable

from .types import Component

_DISTRO_BASES = ["debian", "arch", "fedora"]
_ANY_DISTRO_OR_SOURCE = ["debian", "arch", "fedora", "independent"]
_ALL_BASES = ["debian", "arch", "fedora", "independent"]
_WINDOW_MANAGERS = ["i3", "sway", "kde-plasma", "gnome", "xfce", "openbox"]


def _conflicts(*ids: str) -> list[str]:
    return list(ids)


def _c(cid: str, name: str, kind: str, *, desc: str = "", bases: list[str] | None = None,
       packages: dict[str, list[str]] | None = None, requires: list[str] | None = None,
       conflicts: list[str] | None = None, optional_requires: list[str] | None = None,
       proprietary: bool = False, license: str = "open-source", size: float = 0.0,
       dl: float = 0.0, source_url: str = "", categories: list[str] | None = None,
       gpu_vendors: list[str] | None = None, display_servers: list[str] | None = None,
       notes: str = "", needs_32bit: bool = False, services: list[str] | None = None) -> Component:
    return Component(
        id=cid, name=name, kind=kind, description=desc,
        bases=bases or ["any"], packages=packages or {}, requires=requires or [],
        conflicts=conflicts or [], optional_requires=optional_requires or [],
        proprietary=proprietary, license=license, size_mb=size, download_mb=dl,
        source_url=source_url, categories=categories or [], gpu_vendors=gpu_vendors or [],
        display_servers=display_servers or [], notes=notes, needs_32bit=needs_32bit,
        services=services or [],
    )


CATALOG: list[Component] = [
    # ------------------------------------------------------------------
    # Base systems
    # ------------------------------------------------------------------
    _c("base-debian", "Debian base system", "base", bases=["debian"],
       desc="Minimal Debian (stable) root filesystem installed with debootstrap.",
       packages={"apt": ["base-files", "base-passwd", "bash", "coreutils", "dash", "debianutils",
                         "dpkg", "apt", "sed", "grep", "findutils", "tar", "gzip", "util-linux",
                         "mount", "login", "passwd", "kmod", "procps"]},
       size=180, dl=45, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://www.debian.org", notes="Default and most compatible existing-distribution base."),
    _c("base-arch", "Arch Linux base system", "base", bases=["arch"],
       desc="Rolling-release Arch Linux base installed with pacstrap.",
       packages={"pacman": ["base", "filesystem", "pacman", "sudo", "mkinitcpio"]},
       size=200, dl=55, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://archlinux.org", notes="Latest packages and AUR access; rolling release needs regular updates."),
    _c("base-fedora", "Fedora base system", "base", bases=["fedora"],
       desc="Fedora minimal root filesystem installed with dnf --installroot.",
       packages={"dnf": ["fedora-release", "basesystem", "coreutils", "bash", "dnf", "util-linux",
                         "setup", "sudo", "systemd", "kmod"]},
       size=240, dl=65, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://fedoraproject.org", notes="Recent upstream packages with SELinux by default."),
    _c("base-independent", "Independent busybox/musl base", "base", bases=["independent"],
       desc="Self-assembled root filesystem from upstream busybox-static, musl and kernel sources.",
       packages={"source": ["busybox-static", "musl", "linux"]},
       size=14, dl=4, categories=["minimal", "server", "independent"],
       source_url="https://busybox.net", notes="No distribution. Fully custom; smaller and harder to maintain."),

    # ------------------------------------------------------------------
    # Init systems and C libraries
    # ------------------------------------------------------------------
    _c("init-systemd", "systemd init", "init", bases=_DISTRO_BASES,
       desc="systemd PID 1 with service management, journald and cgroup support.",
       packages={"apt": ["systemd", "systemd-sysv"], "pacman": ["systemd"], "dnf": ["systemd"]},
       requires=["libc-glibc"], conflicts=["init-openrc", "init-runit", "init-busybox"],
       size=45, dl=14, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://systemd.io"),
    _c("init-openrc", "OpenRC init", "init", bases=_DISTRO_BASES,
       desc="Lightweight dependency-based init system (alternative to systemd).",
       packages={"apt": ["openrc"], "pacman": ["openrc"], "dnf": ["openrc"]},
       requires=["libc-glibc"], conflicts=["init-systemd", "init-runit", "init-busybox"],
       size=4, dl=1.5, categories=["minimal", "server"], source_url="https://github.com/OpenRC/openrc"),
    _c("init-runit", "runit init", "init", bases=_DISTRO_BASES,
       desc="Small, reliable supervision suite and init.",
       packages={"apt": ["runit"], "pacman": ["runit"], "dnf": ["runit"]},
       requires=["libc-glibc"], conflicts=["init-systemd", "init-openrc", "init-busybox"],
       size=1.2, dl=0.4, categories=["minimal", "server"], source_url="http://smarden.org/runit"),
    _c("init-busybox", "busybox init", "init", bases=["independent"],
       desc="Static busybox provides init, shell and the core utilities.",
       packages={"source": ["busybox-static"]}, conflicts=["init-systemd", "init-openrc", "init-runit"],
       size=2, dl=0.7, categories=["minimal", "server", "independent"], source_url="https://busybox.net"),
    _c("libc-glibc", "GNU C Library (glibc)", "libc", bases=_DISTRO_BASES,
       desc="Standard glibc used by mainstream distributions and proprietary applications.",
       packages={"apt": ["libc6"], "pacman": ["glibc"], "dnf": ["glibc"]},
       conflicts=["libc-musl"], size=45, dl=13,
       categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://www.gnu.org/software/libc"),
    _c("libc-musl", "musl C library", "libc", bases=["independent"],
       desc="Small, static-friendly C library used by the independent base.",
       packages={"source": ["musl"]}, conflicts=["libc-glibc"],
       size=1.5, dl=0.6, categories=["minimal", "independent"], source_url="https://musl.libc.org"),

    # ------------------------------------------------------------------
    # Bootloaders, kernels, package managers
    # ------------------------------------------------------------------
    _c("bootloader-grub", "GRUB 2 bootloader", "bootloader", bases=_ANY_DISTRO_OR_SOURCE,
       desc="GRUB 2 for Legacy BIOS and UEFI boot; supports Secure Boot via signed chain or custom keys.",
       packages={"apt": ["grub-pc-bin", "grub-efi-amd64-bin", "grub-efi-amd64-signed", "os-prober"],
                 "pacman": ["grub", "efibootmgr", "dosfstools", "os-prober"],
                 "dnf": ["grub2-tools", "grub2-efi-x64", "grub2-pc", "efibootmgr", "os-prober"],
                 "source": ["grub"]},
       size=28, dl=9, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://www.gnu.org/software/grub", notes="Default bootloader; one bootloader per system."),
    _c("bootloader-systemd-boot", "systemd-boot", "bootloader", bases=_DISTRO_BASES,
       desc="Simple UEFI-only boot manager for systemd-boot installations.",
       packages={"apt": ["systemd-boot-efi", "efibootmgr"], "pacman": ["systemd", "efibootmgr"],
                 "dnf": ["systemd-boot-unsigned", "efibootmgr"]},
       size=6, dl=2, categories=["desktop", "workstation", "minimal"],
       source_url="https://www.freedesktop.org/wiki/Software/systemd/systemd-boot", notes="UEFI only; requires ESP."),
    _c("kernel-linux", "Linux kernel (current)", "kernel", bases=_ANY_DISTRO_OR_SOURCE,
       desc="Current distribution Linux kernel with headers for module builds.",
       packages={"apt": ["linux-image-amd64", "linux-headers-amd64"],
                 "pacman": ["linux", "linux-headers"],
                 "dnf": ["kernel", "kernel-devel"],
                 "source": ["linux"]},
       size=190, dl=75, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://www.kernel.org", notes="Required for NVIDIA/AMD GPU modules and zram."),
    _c("kernel-lts", "Linux kernel (LTS)", "kernel", bases=_ANY_DISTRO_OR_SOURCE,
       desc="Long-term-support kernel for stability and older hardware.",
       packages={"apt": ["linux-image-amd64", "linux-headers-amd64"],
                 "pacman": ["linux-lts", "linux-lts-headers"],
                 "dnf": ["kernel", "kernel-devel"]},
       size=180, dl=70, categories=["server", "workstation", "older-hardware"],
       source_url="https://www.kernel.org"),
    _c("pkg-apt", "APT / dpkg package manager", "pkgmgr", bases=["debian"],
       desc="Debian package manager with signed repository metadata.",
       packages={"apt": ["apt", "dpkg", "apt-utils"]}, requires=["base-debian"],
       size=0, dl=0, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"]),
    _c("pkg-pacman", "pacman package manager", "pkgmgr", bases=["arch"],
       desc="Arch Linux package manager.",
       packages={"pacman": ["pacman", "pacman-contrib"]}, requires=["base-arch"],
       size=0, dl=0, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"]),
    _c("pkg-dnf", "DNF / RPM package manager", "pkgmgr", bases=["fedora"],
       desc="Fedora package manager with GPG-signed repository metadata.",
       packages={"dnf": ["dnf", "rpm"]}, requires=["base-fedora"],
       size=0, dl=0, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"]),
    _c("pkg-apk", "apk-tools package manager", "pkgmgr", bases=["independent"],
       desc="Small package manager with signed package indexes for independent systems.",
       packages={"source": ["apk-tools"]}, requires=["base-independent"],
       size=3, dl=1, categories=["independent", "minimal"], source_url="https://gitlab.alpinelinux.org/alpine/apk-tools"),
    _c("pkg-flatpak", "Flatpak", "pkgmgr", bases=_DISTRO_BASES,
       desc="Sandboxed desktop application distribution with signed remotes (Flathub).",
       packages={"apt": ["flatpak"], "pacman": ["flatpak"], "dnf": ["flatpak"]},
       size=45, dl=20, categories=["desktop", "gaming", "workstation"],
       source_url="https://flatpak.org"),

    # ------------------------------------------------------------------
    # Firmware and graphics drivers
    # ------------------------------------------------------------------
    _c("firmware-linux", "Linux firmware (redistributable)", "firmware", bases=_ANY_DISTRO_OR_SOURCE,
       desc="Openly redistributable firmware files for Wi-Fi, GPU, audio and other devices.",
       packages={"apt": ["linux-firmware", "firmware-linux-free"],
                 "pacman": ["linux-firmware"],
                 "dnf": ["linux-firmware"]},
       size=450, dl=160, categories=["minimal", "desktop", "gaming", "server", "workstation", "laptop"],
       source_url="https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git",
       notes="Required for most Wi-Fi chipsets and AMD/Intel GPUs."),
    _c("firmware-nonfree", "Non-free device firmware", "firmware", bases=_DISTRO_BASES,
       desc="Firmware with redistribution restrictions (some Broadcom/Realtek/Ivy Bridge devices).",
       packages={"apt": ["firmware-linux-nonfree", "firmware-iwlwifi", "firmware-realtek", "firmware-brcm80211"],
                 "pacman": ["linux-firmware"], "dnf": ["linux-firmware"]},
       proprietary=True, license="various proprietary firmware licenses",
       size=120, dl=40, categories=["desktop", "gaming", "laptop"],
       notes="Only needed for specific hardware; requires approval before install."),
    _c("microcode", "CPU microcode updates", "firmware", bases=_DISTRO_BASES,
       desc="Latest Intel/AMD CPU microcode security and stability updates.",
       packages={"apt": ["intel-microcode", "amd64-microcode"],
                 "pacman": ["intel-ucode", "amd-ucode"],
                 "dnf": ["microcode_ctl"]},
       license="Intel/AMD microcode licenses", size=15, dl=6,
       categories=["laptop", "workstation", "desktop", "gaming"],
       notes="Applied early at boot by the initramfs."),
    _c("mesa", "Mesa 3D graphics stack", "graphics", bases=_DISTRO_BASES,
       desc="Open-source OpenGL/EGL/Vulkan drivers for AMD, Intel and software rendering.",
       packages={"apt": ["mesa-utils", "libgl1-mesa-dri", "libglx-mesa0", "libegl-mesa0", "libgbm1"],
                 "pacman": ["mesa"],
                 "dnf": ["mesa-dri-drivers", "mesa-libGL", "mesa-libEGL"]},
       size=175, dl=58, display_servers=["x11", "wayland"],
       categories=["desktop", "gaming", "workstation", "laptop"], source_url="https://mesa3d.org"),
    _c("vulkan", "Vulkan runtime and drivers", "graphics", bases=_DISTRO_BASES,
       desc="Vulkan loader plus Mesa Vulkan drivers (Intel ANV, AMD RADV) and tools.",
       packages={"apt": ["vulkan-tools", "mesa-vulkan-drivers", "libvulkan1"],
                 "pacman": ["vulkan-icd-loader", "vulkan-tools", "vulkan-radeon", "vulkan-intel"],
                 "dnf": ["vulkan-loader", "vulkan-tools", "mesa-vulkan-drivers"]},
       requires=["mesa"], size=90, dl=32, categories=["gaming", "desktop", "workstation"],
       source_url="https://www.khronos.org/vulkan"),
    _c("nvidia-driver", "NVIDIA proprietary driver", "graphics", bases=_DISTRO_BASES,
       desc="Proprietary NVIDIA kernel modules, CUDA userspace and Vulkan/EGL libraries.",
       packages={"apt": ["nvidia-driver", "nvidia-driver-libs", "nvidia-settings"],
                 "pacman": ["nvidia", "nvidia-utils", "nvidia-settings"],
                 "dnf": ["akmod-nvidia", "xorg-x11-drv-nvidia", "xorg-x11-drv-nvidia-cuda"]},
       proprietary=True, license="NVIDIA proprietary EULA", size=950, dl=400,
       gpu_vendors=["nvidia"], display_servers=["x11", "wayland"],
       categories=["desktop", "gaming", "workstation"],
       source_url="https://www.nvidia.com/en-us/drivers/",
       notes="Requires approval. Kernel modules must be signed to load with Secure Boot enabled."),

    # ------------------------------------------------------------------
    # Display servers
    # ------------------------------------------------------------------
    _c("xorg", "X.Org display server (X11)", "display_server", bases=_DISTRO_BASES,
       desc="X11 server with libinput input driver and xinit utilities.",
       packages={"apt": ["xserver-xorg", "xserver-xorg-core", "xserver-xorg-input-libinput", "xinit", "x11-xserver-utils"],
                 "pacman": ["xorg-server", "xorg-xinit", "xorg-xinput", "libinput"],
                 "dnf": ["xorg-x11-server-Xorg", "xorg-x11-xinit", "xorg-x11-drv-libinput", "xorg-x11-server-utils"]},
       size=135, dl=47, display_servers=["x11"], categories=["desktop", "gaming", "workstation"],
       source_url="https://www.x.org"),
    _c("wayland", "Wayland compositor libraries", "display_server", bases=_DISTRO_BASES,
       desc="Wayland protocol libraries and headers used by modern compositors.",
       packages={"apt": ["libwayland-server0", "libwayland-client0", "libwayland-egl1", "wayland-protocols"],
                 "pacman": ["wayland", "wayland-protocols"],
                 "dnf": ["wayland", "wayland-protocols"]},
       size=14, dl=4, display_servers=["wayland"], categories=["desktop", "workstation"],
       source_url="https://wayland.freedesktop.org"),
    _c("xwayland", "XWayland", "display_server", bases=_DISTRO_BASES,
       desc="X11 compatibility server for Wayland sessions (needed by Steam and many apps).",
       packages={"apt": ["xwayland"], "pacman": ["xorg-xwayland"], "dnf": ["xorg-x11-server-Xwayland"]},
       requires=["wayland"], size=30, dl=10, display_servers=["wayland"],
       categories=["desktop", "gaming", "workstation"]),

    # ------------------------------------------------------------------
    # Window managers and desktop environments
    # ------------------------------------------------------------------
    _c("i3", "i3 tiling window manager", "window_manager", bases=_DISTRO_BASES,
       desc="Keyboard-driven tiling window manager for X11, with i3status, dmenu and xterm.",
       packages={"apt": ["i3-wm", "i3status", "dmenu", "xterm"],
                 "pacman": ["i3-wm", "i3status", "dmenu", "xterm"],
                 "dnf": ["i3", "i3status", "dmenu", "xterm"]},
       requires=["xorg"], conflicts=_conflicts(*[w for w in _WINDOW_MANAGERS if w != "i3"]),
       display_servers=["x11"], size=32, dl=11,
       categories=["desktop", "gaming", "workstation", "minimal"],
       source_url="https://i3wm.org", notes="X11 only. Fast and lightweight."),
    _c("sway", "Sway Wayland compositor", "window_manager", bases=_DISTRO_BASES,
       desc="i3-compatible tiling compositor for Wayland, with swaybg, swaylock, foot and fuzzel.",
       packages={"apt": ["sway", "swaybg", "swaylock", "foot", "fuzzel"],
                 "pacman": ["sway", "swaybg", "swaylock", "foot", "fuzzel"],
                 "dnf": ["sway", "swaybg", "swaylock", "foot", "fuzzel"]},
       requires=["wayland", "xwayland"], conflicts=_conflicts(*[w for w in _WINDOW_MANAGERS if w != "sway"]),
       display_servers=["wayland"], size=48, dl=16,
       categories=["desktop", "workstation", "minimal"],
       source_url="https://swaywm.org", notes="Wayland only; i3-compatible configuration."),
    _c("kde-plasma", "KDE Plasma desktop", "desktop", bases=_DISTRO_BASES,
       desc="Full-featured KDE Plasma desktop with SDDM, Dolphin and Konsole.",
       packages={"apt": ["kde-plasma-desktop", "sddm", "dolphin", "konsole"],
                 "pacman": ["plasma-meta", "sddm", "dolphin", "konsole"],
                 "dnf": ["kde-desktop", "sddm", "dolphin", "konsole"]},
       requires=["wayland", "xwayland", "mesa"], conflicts=_conflicts(*[w for w in _WINDOW_MANAGERS if w != "kde-plasma"]),
       display_servers=["wayland", "x11"], size=1900, dl=680,
       categories=["desktop", "workstation", "laptop"],
       source_url="https://kde.org", notes="Wayland session by default with X11 fallback."),
    _c("gnome", "GNOME desktop", "desktop", bases=_DISTRO_BASES,
       desc="GNOME desktop with GDM, Nautilus and GNOME Terminal.",
       packages={"apt": ["gnome-core", "gdm3", "nautilus", "gnome-terminal"],
                 "pacman": ["gnome", "gdm", "nautilus", "gnome-terminal"],
                 "dnf": ["gnome-shell", "gdm", "nautilus", "gnome-terminal"]},
       requires=["wayland", "xwayland", "mesa"], conflicts=_conflicts(*[w for w in _WINDOW_MANAGERS if w != "gnome"]),
       display_servers=["wayland", "x11"], size=2300, dl=820,
       categories=["desktop", "workstation", "laptop"],
       source_url="https://www.gnome.org", notes="Wayland session by default."),
    _c("xfce", "Xfce desktop", "desktop", bases=_DISTRO_BASES,
       desc="Lightweight traditional desktop with LightDM/X11 and Xfce Terminal.",
       packages={"apt": ["xfce4", "xfce4-terminal", "lightdm", "lightdm-gtk-greeter", "xterm"],
                 "pacman": ["xfce4", "xfce4-terminal", "lightdm", "lightdm-gtk-greeter", "xterm"],
                 "dnf": ["xfce4-session", "xfwm4", "xfce4-panel", "xfce4-terminal", "lightdm", "lightdm-gtk", "xterm"]},
       requires=["xorg"], conflicts=_conflicts(*[w for w in _WINDOW_MANAGERS if w != "xfce"]),
       display_servers=["x11"], size=440, dl=165,
       categories=["desktop", "workstation", "laptop"], source_url="https://xfce.org"),
    _c("openbox", "Openbox window manager", "window_manager", bases=_DISTRO_BASES,
       desc="Small, fast X11 window manager with a panel and dmenu (good for gaming).",
       packages={"apt": ["openbox", "tint2", "dmenu", "xterm"],
                 "pacman": ["openbox", "tint2", "dmenu", "xterm"],
                 "dnf": ["openbox", "tint2", "dmenu", "xterm"]},
       requires=["xorg"], conflicts=_conflicts(*[w for w in _WINDOW_MANAGERS if w != "openbox"]),
       display_servers=["x11"], size=26, dl=9,
       categories=["desktop", "gaming", "workstation", "minimal"],
       source_url="http://openbox.org"),
    _c("display-manager-sddm", "SDDM display manager", "display_manager", bases=_DISTRO_BASES,
       desc="Themeable display manager for X11 and Wayland sessions.",
       packages={"apt": ["sddm"], "pacman": ["sddm"], "dnf": ["sddm"]},
       requires=["xorg"], conflicts=["display-manager-lightdm"], size=40, dl=15,
       categories=["desktop", "workstation"], services=["sddm.service"]),
    _c("display-manager-lightdm", "LightDM display manager", "display_manager", bases=_DISTRO_BASES,
       desc="Lightweight display manager with a GTK greeter.",
       packages={"apt": ["lightdm", "lightdm-gtk-greeter"], "pacman": ["lightdm", "lightdm-gtk-greeter"],
                 "dnf": ["lightdm", "lightdm-gtk"]},
       requires=["xorg"], conflicts=["display-manager-sddm"], size=20, dl=8,
       categories=["desktop", "workstation", "laptop"], services=["lightdm.service"]),

    # ------------------------------------------------------------------
    # Audio
    # ------------------------------------------------------------------
    _c("pipewire", "PipeWire audio stack", "audio", bases=_DISTRO_BASES,
       desc="PipeWire with PulseAudio compatibility, ALSA plugin and WirePlumber session manager.",
       packages={"apt": ["pipewire", "pipewire-pulse", "pipewire-alsa", "wireplumber"],
                 "pacman": ["pipewire", "pipewire-pulse", "pipewire-alsa", "wireplumber"],
                 "dnf": ["pipewire", "pipewire-pulseaudio", "pipewire-alsa", "wireplumber"]},
       size=25, dl=8, categories=["desktop", "gaming", "workstation", "laptop"],
       services=["pipewire.service", "wireplumber.service"], source_url="https://pipewire.org"),
    _c("alsa-utils", "ALSA utilities", "audio", bases=_DISTRO_BASES,
       desc="alsamixer, aplay and related tools for audio diagnostics.",
       packages={"apt": ["alsa-utils"], "pacman": ["alsa-utils"], "dnf": ["alsa-utils"]},
       size=4, dl=1.5, categories=["desktop", "gaming", "workstation", "server", "laptop"]),

    # ------------------------------------------------------------------
    # Networking and security
    # ------------------------------------------------------------------
    _c("networkmanager", "NetworkManager", "network", bases=_DISTRO_BASES,
       desc="Automatic Ethernet/Wi-Fi configuration for desktop systems (also used by AI OS Wi-Fi setup).",
       packages={"apt": ["network-manager", "wpasupplicant"], "pacman": ["networkmanager"],
                 "dnf": ["NetworkManager", "wpa_supplicant"]},
       size=32, dl=11, categories=["desktop", "gaming", "workstation", "laptop"],
       services=["NetworkManager.service"], source_url="https://networkmanager.dev"),
    _c("iwd", "iwd Wi-Fi daemon", "network", bases=_ANY_DISTRO_OR_SOURCE,
       desc="Small wireless daemon for Wi-Fi setup on minimal and server systems.",
       packages={"apt": ["iwd"], "pacman": ["iwd"], "dnf": ["iwd"], "source": ["iwd"]},
       size=3, dl=1.2, categories=["minimal", "server", "laptop"],
       services=["iwd.service"], source_url="https://iwd.io"),
    _c("dhcpcd", "dhcpcd network configuration", "network", bases=_ANY_DISTRO_OR_SOURCE,
       desc="DHCP client and simple static network configuration without NetworkManager.",
       packages={"apt": ["dhcpcd-base"], "pacman": ["dhcpcd"], "dnf": ["dhcp-client"], "source": ["dhcpcd"]},
       size=2.5, dl=0.9, categories=["minimal", "server", "laptop"],
       services=["dhcpcd.service"], source_url="https://github.com/NetworkConfiguration/dhcpcd"),
    _c("openssh-server", "OpenSSH server", "network", bases=_ANY_DISTRO_OR_SOURCE,
       desc="Secure remote shell access (sshd).",
       packages={"apt": ["openssh-server"], "pacman": ["openssh"], "dnf": ["openssh-server"], "source": ["openssh"]},
       size=5, dl=2, categories=["server", "workstation"],
       services=["sshd.service"], source_url="https://www.openssh.com"),
    _c("firewall-nftables", "nftables firewall", "network", bases=_ANY_DISTRO_OR_SOURCE,
       desc="Kernel packet filtering with a basic input firewall.",
       packages={"apt": ["nftables"], "pacman": ["nftables"], "dnf": ["nftables"], "source": ["nftables"]},
       size=2.5, dl=0.9, categories=["server", "workstation"],
       services=["nftables.service"], source_url="https://www.netfilter.org"),

    # ------------------------------------------------------------------
    # Gaming
    # ------------------------------------------------------------------
    _c("steam", "Steam client", "gaming", bases=_DISTRO_BASES,
       desc="Valve Steam client from official distribution repositories.",
       packages={"apt": ["steam-installer"], "pacman": ["steam"], "dnf": ["steam"]},
       requires=["multilib", "vulkan", "mesa"], needs_32bit=True,
       license="Proprietary Steam client (freeware) via authorised repositories",
       size=4500, dl=1200, categories=["gaming"],
       source_url="https://store.steampowered.com", services=[],
       notes="Proton is bundled with Steam; 32-bit libraries are required."),
    _c("proton", "Proton / Proton-GE compatibility layer", "gaming", bases=_DISTRO_BASES,
       desc="Windows game compatibility layer. Steam's Proton ships with Steam; Proton-GE is fetched from its upstream release page.",
       packages={"apt": [], "pacman": [], "dnf": []},
       requires=["steam"], size=60, dl=50, categories=["gaming"],
       source_url="https://github.com/GloriousEggroll/proton-ge-custom"),
    _c("wine", "Wine", "gaming", bases=_DISTRO_BASES,
       desc="Windows API compatibility layer for non-Steam Windows applications, plus winetricks.",
       packages={"apt": ["wine", "wine64", "winetricks"],
                 "pacman": ["wine", "winetricks"],
                 "dnf": ["wine", "winetricks"]},
       requires=["multilib"], needs_32bit=True, license="LGPL-2.1",
       size=950, dl=370, categories=["gaming"], source_url="https://www.winehq.org"),
    _c("gamescope", "Gamescope micro-compositor", "gaming", bases=_DISTRO_BASES,
       desc="Valve's gaming micro-compositor for resolution scaling and FSR.",
       packages={"apt": ["gamescope"], "pacman": ["gamescope"], "dnf": ["gamescope"]},
       requires=["vulkan"], size=25, dl=9, categories=["gaming"],
       source_url="https://github.com/ValveSoftware/gamescope"),
    _c("gamemode", "GameMode", "gaming", bases=_DISTRO_BASES,
       desc="Feral Interactive's on-demand CPU governor and scheduling optimiser for games.",
       packages={"apt": ["gamemode"], "pacman": ["gamemode"], "dnf": ["gamemode"]},
       size=3, dl=1.2, categories=["gaming"], source_url="https://github.com/FeralInteractive/gamemode"),
    _c("mangohud", "MangoHud", "gaming", bases=_DISTRO_BASES,
       desc="Vulkan/OpenGL performance overlay (FPS, frame times, temperatures).",
       packages={"apt": ["mangohud"], "pacman": ["mangohud"], "dnf": ["mangohud"]},
       requires=["mesa", "vulkan"], size=8, dl=3, categories=["gaming"],
       source_url="https://github.com/flightlessmango/MangoHud"),
    _c("multilib", "32-bit compatibility libraries", "libraries", bases=_DISTRO_BASES,
       desc="32-bit glibc, GCC runtime, OpenGL and Vulkan libraries required by Steam, Proton and Wine.",
       packages={"apt": ["libc6-i386", "lib32z1", "lib32gcc-s1", "libgl1:i386", "libvulkan1:i386"],
                 "pacman": ["lib32-glibc", "lib32-gcc-libs", "lib32-libgl", "lib32-vulkan-icd-loader"],
                 "dnf": ["glibc.i686", "libgcc.i686", "mesa-libGL.i686", "vulkan-loader.i686"]},
       requires=["mesa"], needs_32bit=True, size=460, dl=165,
       categories=["gaming"], notes="32-bit support must be enabled in the package manager (dpkg --add-architecture i386 on Debian)."),

    # ------------------------------------------------------------------
    # Virtualisation and containers
    # ------------------------------------------------------------------
    _c("qemu-kvm", "QEMU/KVM virtualisation", "virtualization", bases=_DISTRO_BASES,
       desc="QEMU with KVM acceleration, libvirt and virt-manager.",
       packages={"apt": ["qemu-system-x86", "qemu-utils", "libvirt-daemon-system", "virt-manager", "ovmf"],
                 "pacman": ["qemu-full", "libvirt", "virt-manager", "edk2-ovmf"],
                 "dnf": ["qemu-kvm", "libvirt", "virt-manager", "edk2-ovmf"]},
       requires=["mesa"], size=560, dl=215, categories=["workstation", "development", "virtualization"],
       services=["libvirtd.service"], source_url="https://www.qemu.org"),
    _c("docker", "Docker Engine", "containers", bases=_DISTRO_BASES,
       desc="Container runtime and CLI (docker.io / community engine packages).",
       packages={"apt": ["docker.io"], "pacman": ["docker"], "dnf": ["moby-engine"]},
       size=290, dl=115, categories=["server", "development", "workstation", "containers"],
       services=["docker.service"], source_url="https://www.docker.com"),
    _c("podman", "Podman", "containers", bases=_DISTRO_BASES,
       desc="Daemonless, rootless container engine.",
       packages={"apt": ["podman"], "pacman": ["podman"], "dnf": ["podman"]},
       size=155, dl=58, categories=["server", "development", "workstation", "containers"],
       source_url="https://podman.io"),

    # ------------------------------------------------------------------
    # Applications and development tools
    # ------------------------------------------------------------------
    _c("firefox", "Firefox web browser", "application", bases=_DISTRO_BASES,
       desc="Mozilla Firefox (firefox-esr on Debian).",
       packages={"apt": ["firefox-esr"], "pacman": ["firefox"], "dnf": ["firefox"]},
       size=270, dl=100, categories=["desktop", "workstation"],
       source_url="https://www.mozilla.org/firefox"),
    _c("fonts", "Desktop fonts", "desktop", bases=_DISTRO_BASES,
       desc="DejaVu, Liberation and Noto base fonts.",
       packages={"apt": ["fonts-dejavu-core", "fonts-liberation", "fonts-noto-core"],
                 "pacman": ["ttf-dejavu", "ttf-liberation", "noto-fonts"],
                 "dnf": ["dejavu-sans-fonts", "liberation-sans-fonts", "google-noto-sans-fonts"]},
       size=50, dl=20, categories=["desktop", "workstation", "laptop"]),
    _c("python3", "Python 3 runtime", "development", bases=_DISTRO_BASES,
       desc="Python 3 interpreter with pip and venv.",
       packages={"apt": ["python3", "python3-pip", "python3-venv"],
                 "pacman": ["python", "python-pip"],
                 "dnf": ["python3", "python3-pip"]},
       size=35, dl=14, categories=["development", "workstation", "ai"]),
    _c("build-tools", "Build tools and git", "development", bases=_DISTRO_BASES,
       desc="Compiler toolchain, make, git and curl for building software from source.",
       packages={"apt": ["build-essential", "git", "curl"],
                 "pacman": ["base-devel", "git", "curl"],
                 "dnf": ["gcc", "make", "git", "curl"]},
       size=230, dl=85, categories=["development", "workstation"]),
    _c("power-profiles-daemon", "Power profiles daemon", "laptop", bases=_DISTRO_BASES,
       desc="Balanced/power-saver/performance profiles for laptops.",
       packages={"apt": ["power-profiles-daemon"], "pacman": ["power-profiles-daemon"],
                 "dnf": ["power-profiles-daemon"]},
       conflicts=["tlp"], size=1.5, dl=0.5,
       categories=["laptop", "desktop"], services=["power-profiles-daemon.service"]),
    _c("tlp", "TLP power management", "laptop", bases=_DISTRO_BASES,
       desc="Advanced laptop battery and thermal tuning.",
       packages={"apt": ["tlp"], "pacman": ["tlp"], "dnf": ["tlp"]},
       conflicts=["power-profiles-daemon"], size=1, dl=0.4, categories=["laptop"],
       services=["tlp.service"], source_url="https://linrunner.de/tlp"),
    _c("llama-cpp", "llama.cpp local AI runtime (optional)", "ai", bases=_ALL_BASES,
       desc="Optional local inference runtime and a compact model kept on the generated system.",
       packages={"source": ["llama.cpp"]}, license="MIT", size=1600, dl=1400,
       categories=["ai", "workstation", "development"],
       source_url="https://github.com/ggml-org/llama.cpp",
       notes="Only included when the user asks to keep a local AI model on the new system."),
]

_BY_ID: dict[str, Component] = {c.id: c for c in CATALOG}
_MANAGER_FOR_BASE = {"debian": "apt", "arch": "pacman", "fedora": "dnf", "independent": "source"}
_VALID_BASES = {"any", "debian", "arch", "fedora", "independent"}


def get_component(component_id: str) -> Component | None:
    return _BY_ID.get(component_id)


def all_components() -> list[Component]:
    return list(CATALOG)


def find_by_category(category: str) -> list[Component]:
    cat = category.lower()
    return [c for c in CATALOG if cat in c.categories or cat == c.kind.lower()]


def manager_for_base(base: str) -> str:
    return _MANAGER_FOR_BASE.get(base, "apt")


def package_names(component_id: str, base: str) -> list[str]:
    """Return native packages for ``component_id`` on ``base`` (empty if unsupported)."""
    comp = get_component(component_id)
    if not comp:
        return []
    if "any" not in comp.bases and base not in comp.bases:
        return []
    return list(comp.packages.get(manager_for_base(base), []))


def supports_base(component_id: str, base: str) -> bool:
    comp = get_component(component_id)
    if not comp:
        return False
    return "any" in comp.bases or base in comp.bases


def validate_catalog() -> list[str]:
    """Return a list of catalog consistency errors (empty means valid)."""
    errors: list[str] = []
    seen: set[str] = set()
    for comp in CATALOG:
        if comp.id in seen:
            errors.append(f"duplicate component id: {comp.id}")
        seen.add(comp.id)
        if not comp.bases:
            errors.append(f"{comp.id}: no bases")
        for b in comp.bases:
            if b not in _VALID_BASES:
                errors.append(f"{comp.id}: invalid base {b!r}")
        if "any" in comp.bases and len(comp.bases) > 1:
            errors.append(f"{comp.id}: 'any' base should not be combined with explicit bases")
        for mgr in comp.packages:
            if mgr not in ("apt", "pacman", "dnf", "source"):
                errors.append(f"{comp.id}: unknown package manager {mgr!r}")
        if comp.kind not in ("base", "init", "libc", "bootloader", "kernel", "pkgmgr", "firmware",
                             "graphics", "display_server", "desktop", "window_manager",
                             "display_manager", "audio", "network", "gaming", "libraries",
                             "virtualization", "containers", "application", "development", "laptop", "ai"):
            errors.append(f"{comp.id}: unknown kind {comp.kind!r}")
        if comp.size_mb < 0 or comp.download_mb < 0:
            errors.append(f"{comp.id}: negative size")
        for dep in comp.requires:
            if dep not in _BY_ID:
                errors.append(f"{comp.id}: requires unknown component {dep!r}")
            if dep == comp.id:
                errors.append(f"{comp.id}: requires itself")
        for dep in comp.optional_requires:
            if dep not in _BY_ID:
                errors.append(f"{comp.id}: optional_requires unknown component {dep!r}")
        for con in comp.conflicts:
            if con not in _BY_ID:
                errors.append(f"{comp.id}: conflicts with unknown component {con!r}")
            if con == comp.id:
                errors.append(f"{comp.id}: conflicts with itself")
    # Symmetric conflict declaration.
    for comp in CATALOG:
        for con in comp.conflicts:
            other = _BY_ID.get(con)
            if other and comp.id not in other.conflicts:
                errors.append(f"{comp.id} conflicts with {con}, but {con} does not declare the conflict")
    # Cycle detection over requires.
    state: dict[str, int] = {}

    def visit(node: str, stack: list[str]) -> None:
        state[node] = 1
        for dep in _BY_ID[node].requires:
            if state.get(dep) == 1:
                errors.append("dependency cycle: " + " -> ".join(stack + [node, dep]))
            elif state.get(dep, 0) == 0 and dep in _BY_ID:
                visit(dep, stack + [node])
        state[node] = 2

    for comp in CATALOG:
        if not state.get(comp.id):
            visit(comp.id, [])
    return errors


def _check_catalog() -> None:
    errors = validate_catalog()
    if errors:  # fail fast during development and tests
        raise RuntimeError("invalid component catalog:\n" + "\n".join(errors))


_check_catalog()

__all__ = [
    "CATALOG", "get_component", "all_components", "find_by_category", "package_names",
    "supports_base", "manager_for_base", "validate_catalog",
]
