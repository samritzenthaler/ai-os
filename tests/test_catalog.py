"""Tests for aios.catalog and aios.compat."""
from __future__ import annotations

import unittest

from aios.catalog import (
    CATALOG,
    all_components,
    find_by_category,
    get_component,
    manager_for_base,
    package_names,
    supports_base,
    validate_catalog,
)
from aios.compat import Resolution, parse_request, resolve, resolve_base
from aios.types import GPU, HardwareInventory


def inv(*, ram: int = 16384, gpus: list[GPU] | None = None, firmware: str = "uefi",
        secure_boot: bool = False, laptop: bool = False, wireless: bool = False,
        network: list[dict] | None = None) -> HardwareInventory:
    if gpus is None:
        gpus = [GPU(vendor="amd", model="RX 6800")]
    net = network if network is not None else ([{"name": "wlan0", "wireless": True}] if wireless else [])
    return HardwareInventory(ram_mb=ram, gpus=gpus, firmware=firmware, secure_boot=secure_boot,
                             is_laptop=laptop, network=net)


NV = inv(gpus=[GPU(vendor="nvidia", model="RTX 4070")])
AMD = inv()
INTEL = inv(gpus=[GPU(vendor="intel")])
EMPTY_GPU = inv(gpus=[], ram=4096)
I3_GAMING = ("Build me a lightweight Linux gaming system using i3, NVIDIA drivers, "
             "Steam, Proton, and minimal background services.")


class CatalogTests(unittest.TestCase):
    def test_catalog_is_valid(self) -> None:
        self.assertEqual(validate_catalog(), [])

    def test_catalog_size_and_required_components(self) -> None:
        self.assertGreaterEqual(len(CATALOG), 55)
        ids = {c.id for c in CATALOG}
        required = {
            "base-debian", "base-arch", "base-fedora", "base-independent",
            "init-systemd", "init-openrc", "init-runit", "init-busybox",
            "libc-glibc", "libc-musl", "bootloader-grub", "bootloader-systemd-boot",
            "kernel-linux", "kernel-lts", "pkg-apt", "pkg-pacman", "pkg-dnf", "pkg-apk",
            "pkg-flatpak", "firmware-linux", "firmware-nonfree", "mesa", "vulkan",
            "nvidia-driver", "xorg", "wayland", "xwayland", "i3", "sway", "kde-plasma",
            "gnome", "xfce", "openbox", "pipewire", "networkmanager", "iwd", "dhcpcd",
            "openssh-server", "firewall-nftables", "steam", "proton", "wine", "gamescope",
            "gamemode", "mangohud", "multilib", "qemu-kvm", "docker", "podman", "firefox",
            "python3", "build-tools", "llama-cpp",
        }
        self.assertEqual(required - ids, set())
        self.assertEqual(len(ids), len(CATALOG), "component ids must be unique")

    def test_get_component_and_all(self) -> None:
        self.assertIsNone(get_component("does-not-exist"))
        comp = get_component("steam")
        self.assertIsNotNone(comp)
        self.assertEqual(comp.kind, "gaming")
        self.assertEqual(len(all_components()), len(CATALOG))
        # Mutating the returned list must not mutate the catalog.
        all_components().clear()
        self.assertEqual(len(CATALOG), len(all_components()))

    def test_package_names_per_base(self) -> None:
        self.assertIn("nvidia-driver", package_names("nvidia-driver", "debian"))
        self.assertIn("nvidia-utils", package_names("nvidia-driver", "arch"))
        self.assertIn("steam-installer", package_names("steam", "debian"))
        self.assertIn("plasma-meta", package_names("kde-plasma", "arch"))
        self.assertIn("kde-desktop", package_names("kde-plasma", "fedora"))
        self.assertIn("busybox-static", package_names("base-independent", "independent"))
        self.assertIn("grub", package_names("bootloader-grub", "independent"))
        self.assertEqual(package_names("does-not-exist", "debian"), [])
        self.assertEqual(package_names("kde-plasma", "independent"), [])

    def test_supports_base(self) -> None:
        self.assertTrue(supports_base("kernel-linux", "independent"))
        self.assertTrue(supports_base("kernel-linux", "debian"))
        self.assertFalse(supports_base("kde-plasma", "independent"))
        self.assertFalse(supports_base("base-arch", "debian"))
        self.assertFalse(supports_base("nope", "debian"))
        self.assertEqual(manager_for_base("debian"), "apt")
        self.assertEqual(manager_for_base("arch"), "pacman")
        self.assertEqual(manager_for_base("fedora"), "dnf")
        self.assertEqual(manager_for_base("independent"), "source")

    def test_find_by_category(self) -> None:
        gaming = {c.id for c in find_by_category("gaming")}
        self.assertTrue({"steam", "proton", "wine", "vulkan", "mangohud"} <= gaming)
        self.assertIn("openssh-server", {c.id for c in find_by_category("server")})
        self.assertIn("nvidia-driver", {c.id for c in find_by_category("graphics")})

    def test_proprietary_flags(self) -> None:
        self.assertTrue(get_component("nvidia-driver").proprietary)
        self.assertTrue(get_component("firmware-nonfree").proprietary)
        self.assertFalse(get_component("mesa").proprietary)
        self.assertFalse(get_component("base-debian").proprietary)

    def test_window_manager_conflicts_are_symmetric(self) -> None:
        for wm in ("i3", "sway", "kde-plasma", "gnome", "xfce", "openbox"):
            comp = get_component(wm)
            self.assertTrue(supports_base(wm, "debian"), wm)
            for other in ("i3", "sway", "kde-plasma", "gnome", "xfce", "openbox"):
                if other != wm:
                    self.assertIn(other, comp.conflicts, f"{wm} should conflict with {other}")


class RequestParsingTests(unittest.TestCase):
    def test_i3_gaming_request_parsing(self) -> None:
        p = parse_request(I3_GAMING)
        self.assertIn("gaming", p["categories"])
        self.assertIn("minimal", p["categories"])
        self.assertIn("desktop", p["categories"])
        self.assertEqual(p["wanted_wms"][0], "i3")
        self.assertTrue(p["mentions_nvidia"])
        self.assertEqual(p["base_hint"], "auto")

    def test_base_hints(self) -> None:
        self.assertEqual(resolve_base("Install Arch Linux with KDE"), "arch")
        self.assertEqual(resolve_base("A Fedora workstation"), "fedora")
        self.assertEqual(resolve_base("Debian stable server"), "debian")
        self.assertEqual(resolve_base("Ubuntu desktop"), "debian")
        self.assertEqual(resolve_base("Build an independent system from scratch"), "independent")
        self.assertEqual(resolve_base("anything", base="arch"), "arch")
        with self.assertRaises(ValueError):
            resolve_base("anything", base="gentoo")

    def test_arch_word_boundary(self) -> None:
        # "architecture" must not be read as Arch Linux.
        self.assertEqual(resolve_base("a system for my x86 architecture"), "debian")


class ResolutionTests(unittest.TestCase):
    def assert_closure(self, r: Resolution) -> None:
        positions = {cid: i for i, cid in enumerate(r.components)}
        for cid in r.components:
            comp = get_component(cid)
            self.assertIsNotNone(comp, cid)
            for dep in comp.requires:
                self.assertIn(dep, positions, f"{cid} misses requirement {dep}")
                self.assertLess(positions[dep], positions[cid], f"{dep} must come before {cid}")
        for pkg_list in r.packages.values():
            self.assertEqual(len(pkg_list), len(set(pkg_list)), "duplicate package names")
        manager = manager_for_base(r.base)
        self.assertEqual(set(r.packages.keys()), {manager})

    def test_spec_example_i3_gaming_nvidia(self) -> None:
        r = resolve(I3_GAMING, NV)
        self.assertEqual(r.base, "debian")
        self.assertEqual(r.strategy, "existing_distro")
        self.assertEqual(r.display_server, "x11")
        self.assertEqual(r.window_manager, "i3")
        self.assertEqual(r.gpu_driver, "nvidia")
        self.assertTrue(r.multilib)
        for cid in ("i3", "xorg", "steam", "proton", "vulkan", "multilib", "nvidia-driver",
                    "mesa", "pipewire", "networkmanager", "kernel-linux", "bootloader-grub"):
            self.assertIn(cid, r.components)
        for cid in ("kde-plasma", "gnome", "xfce", "openbox", "firefox", "wine", "gamemode",
                    "mangohud", "qemu-kvm"):
            self.assertNotIn(cid, r.components)
        apt = r.packages["apt"]
        for pkg in ("i3-wm", "steam-installer", "nvidia-driver", "mesa-vulkan-drivers",
                    "libgl1:i386", "pipewire", "xserver-xorg"):
            self.assertIn(pkg, apt)
        approvals = {a["component"]: a for a in r.approvals_required}
        self.assertIn("nvidia-driver", approvals)
        self.assertEqual(approvals["nvidia-driver"]["kind"], "proprietary_driver")
        self.assertIn("nvidia", approvals["nvidia-driver"]["consequences"].lower())
        self.assertEqual(r.warnings, [])
        self.assertGreater(r.download_mb, 500)
        self.assertGreater(r.installed_mb, r.download_mb)
        self.assertNotIn("sshd.service", r.services)
        self.assert_closure(r)

    def test_gaming_defaults_on_amd(self) -> None:
        r = resolve("Build a gaming system with Steam", AMD)
        self.assertEqual(r.gpu_driver, "amdgpu")
        self.assertEqual(r.window_manager, "openbox")
        self.assertEqual(r.display_server, "x11")
        self.assertIn("steam", r.components)
        self.assertIn("proton", r.components)
        self.assertNotIn("nvidia-driver", r.components)
        self.assertNotIn("wine", r.components)
        self.assertNotIn("gamemode", r.components)
        self.assertNotIn("mangohud", r.components)
        self.assertNotIn("firefox", r.components)
        self.assertEqual(r.approvals_required, [])
        self.assert_closure(r)

    def test_minimal_cli_system(self) -> None:
        r = resolve("Build a minimal command-line system.", NV)
        self.assertEqual(r.display_server, "none")
        self.assertEqual(r.window_manager, "")
        self.assertFalse(r.multilib)
        for cid in ("base-debian", "pkg-apt", "init-systemd", "bootloader-grub", "kernel-linux",
                    "dhcpcd"):
            self.assertIn(cid, r.components)
        for cid in ("xorg", "wayland", "i3", "xfce", "openbox", "pipewire", "networkmanager",
                    "steam", "nvidia-driver", "firefox", "openssh-server", "microcode"):
            self.assertNotIn(cid, r.components)
        self.assertNotIn("microcode", r.components)  # only on desktop/gaming/laptop
        self.assertEqual(r.approvals_required, [])
        self.assertEqual(r.services, ["dhcpcd.service"])
        self.assert_closure(r)

    def test_desktop_defaults_to_xfce_x11(self) -> None:
        r = resolve("Build a desktop system", AMD)
        self.assertEqual(r.window_manager, "xfce")
        self.assertEqual(r.display_server, "x11")
        self.assertIn("xorg", r.components)
        self.assertIn("networkmanager", r.components)
        self.assertIn("pipewire", r.components)
        self.assertNotIn("firefox", r.components)
        self.assert_closure(r)
        r2 = resolve("Build a minimal desktop system", AMD)
        self.assertEqual(r2.window_manager, "openbox")

    def test_kde_workstation_debian(self) -> None:
        r = resolve("I want a workstation with KDE Plasma and a web browser", AMD)
        self.assertEqual(r.window_manager, "kde-plasma")
        self.assertEqual(r.display_server, "wayland")
        for cid in ("kde-plasma", "wayland", "xwayland", "mesa", "firefox", "python3", "build-tools"):
            self.assertIn(cid, r.components)
        self.assertEqual(r.base, "debian")
        self.assert_closure(r)

    def test_arch_kde(self) -> None:
        r = resolve("Install Arch Linux with KDE Plasma for my workstation", INTEL)
        self.assertEqual(r.base, "arch")
        self.assertEqual(r.strategy, "existing_distro")
        self.assertEqual(r.package_manager, "pacman")
        self.assertEqual(r.display_server, "wayland")
        self.assertEqual(r.window_manager, "kde-plasma")
        self.assertIn("plasma-meta", r.packages["pacman"])
        self.assertIn("pkg-pacman", r.components)
        self.assertNotIn("pkg-apt", r.components)
        self.assertIn("sudo", r.packages["pacman"])
        self.assert_closure(r)

    def test_fedora_sway_wayland(self) -> None:
        r = resolve("lightweight sway wayland desktop on fedora", INTEL)
        self.assertEqual(r.base, "fedora")
        self.assertEqual(r.package_manager, "dnf")
        self.assertEqual(r.window_manager, "sway")
        self.assertEqual(r.display_server, "wayland")
        for cid in ("sway", "wayland", "xwayland"):
            self.assertIn(cid, r.components)
        self.assertNotIn("xorg", r.components)
        self.assertIn("sway", r.packages["dnf"])
        self.assertIn("xorg-x11-server-Xwayland", r.packages["dnf"])
        self.assert_closure(r)

    def test_headless_server(self) -> None:
        r = resolve("Build a headless server with SSH and nftables firewall", AMD)
        self.assertEqual(r.display_server, "none")
        self.assertFalse(r.multilib)
        for cid in ("openssh-server", "firewall-nftables", "dhcpcd"):
            self.assertIn(cid, r.components)
        for cid in ("xorg", "pipewire", "networkmanager", "xfce", "firefox", "python3", "steam"):
            self.assertNotIn(cid, r.components)
        self.assertIn("sshd.service", r.services)
        self.assertNotIn("NetworkManager.service", r.services)
        self.assert_closure(r)

    def test_minimal_server_with_wireless(self) -> None:
        r = resolve("Build a minimal server", inv(wireless=True))
        self.assertIn("iwd", r.components)
        self.assertIn("dhcpcd", r.components)
        self.assertNotIn("networkmanager", r.components)

    def test_laptop(self) -> None:
        laptop = inv(laptop=True, wireless=True, gpus=[GPU(vendor="intel")])
        r = resolve("Set up a desktop for my laptop", laptop)
        self.assertIn("laptop", r.categories)
        for cid in ("power-profiles-daemon", "networkmanager", "pipewire", "firmware-linux"):
            self.assertIn(cid, r.components)
        self.assertNotIn("tlp", r.components)
        self.assert_closure(r)

    def test_independent_base(self) -> None:
        r = resolve("Build an independent minimal Linux system from scratch using busybox", AMD)
        self.assertEqual(r.base, "independent")
        self.assertEqual(r.strategy, "independent")
        self.assertEqual(r.package_manager, "source")
        self.assertEqual(r.display_server, "none")
        for cid in ("base-independent", "init-busybox", "libc-musl", "bootloader-grub", "kernel-linux", "dhcpcd"):
            self.assertIn(cid, r.components)
        for cid in ("pkg-apt", "init-systemd", "libc-glibc", "nvidia-driver", "firmware-linux"):
            self.assertNotIn(cid, r.components)
        src = r.packages["source"]
        for name in ("busybox-static", "musl", "linux", "grub", "dhcpcd"):
            self.assertIn(name, src)
        self.assertLess(r.download_mb, 150)
        self.assertEqual(r.compromises, [])
        self.assert_closure(r)

    def test_independent_with_apk(self) -> None:
        r = resolve("independent system with apk package manager", AMD)
        self.assertIn("pkg-apk", r.components)
        self.assertIn("apk-tools", r.packages["source"])

    def test_independent_desktop_reports_compromises(self) -> None:
        r = resolve("Build an independent desktop with KDE from scratch", AMD)
        self.assertEqual(r.base, "independent")
        self.assertEqual(r.display_server, "none")
        self.assertTrue(any("Independent base selected" in c for c in r.compromises))
        self.assertNotIn("kde-plasma", r.components)
        self.assert_closure(r)

    def test_open_source_nvidia(self) -> None:
        r = resolve("Build a gaming system with open source nvidia driver", NV)
        self.assertEqual(r.gpu_driver, "nouveau")
        self.assertNotIn("nvidia-driver", r.components)
        self.assertEqual(r.approvals_required, [])
        self.assertTrue(any("Nouveau" in c for c in r.compromises))
        self.assert_closure(r)

    def test_nvidia_driver_on_nvidia_gpu(self) -> None:
        r = resolve("Build a desktop system", NV)
        self.assertEqual(r.gpu_driver, "nvidia")
        self.assertIn("nvidia-driver", r.components)
        self.assertEqual([a["component"] for a in r.approvals_required], ["nvidia-driver"])

    def test_nvidia_requested_without_nvidia_gpu(self) -> None:
        r = resolve("Build a gaming system with nvidia drivers and Steam", INTEL)
        self.assertNotIn("nvidia-driver", r.components)
        self.assertEqual(r.approvals_required, [])
        self.assertTrue(any("no NVIDIA GPU" in w for w in r.warnings))
        self.assertNotEqual(r.gpu_driver, "nvidia")

    def test_low_ram_and_no_gpu_warning(self) -> None:
        r = resolve("gaming system with steam", EMPTY_GPU)
        self.assertTrue(any("No compatible GPU" in w for w in r.warnings))
        self.assertTrue(any("4096 MB RAM" in w for w in r.warnings))

    def test_gaming_explicit_extras(self) -> None:
        r = resolve("gaming system with steam, proton, wine, gamemode, mangohud, gamescope and browser", AMD)
        for cid in ("steam", "proton", "wine", "gamemode", "mangohud", "gamescope", "firefox", "multilib"):
            self.assertIn(cid, r.components)
        self.assertIn("wine", r.packages["apt"])
        self.assert_closure(r)

    def test_explicit_components(self) -> None:
        r = resolve("minimal system", NV, explicit_components=["i3", "steam", "nvidia"])
        for cid in ("i3", "steam", "xorg", "vulkan", "multilib", "nvidia-driver"):
            self.assertIn(cid, r.components)
        self.assertEqual(r.window_manager, "i3")
        self.assertEqual(r.display_server, "x11")
        self.assertEqual(r.gpu_driver, "nvidia")
        self.assertEqual([a["component"] for a in r.approvals_required], ["nvidia-driver"])
        self.assert_closure(r)
        # Explicit NVIDIA driver on a non-NVIDIA machine is skipped with a warning.
        r_bad = resolve("minimal system", AMD, explicit_components=["nvidia"])
        self.assertNotIn("nvidia-driver", r_bad.components)
        self.assertTrue(any("needs GPU vendor nvidia" in w for w in r_bad.warnings))

    def test_conflicting_explicit_components_last_wins(self) -> None:
        r = resolve("desktop", NV, explicit_components=["i3", "sway"])
        self.assertIn("sway", r.components)
        self.assertNotIn("i3", r.components)
        self.assertEqual(r.window_manager, "sway")
        self.assertEqual(r.display_server, "wayland")
        self.assertTrue(any("Replaced i3 with sway" in c for c in r.compromises))
        self.assertTrue(any("NVIDIA proprietary driver with Wayland" in c for c in r.compromises))
        self.assert_closure(r)

    def test_unknown_explicit_component_warns(self) -> None:
        r = resolve("minimal system", AMD, explicit_components=["does-not-exist", "firefox"])
        self.assertIn("firefox", r.components)
        self.assertTrue(any("Unknown component 'does-not-exist'" in w for w in r.warnings))

    def test_explicit_component_unsupported_on_base_warns(self) -> None:
        r = resolve("independent system", AMD, explicit_components=["kde-plasma"])
        self.assertNotIn("kde-plasma", r.components)
        self.assertTrue(any("not supported on base 'independent'" in w for w in r.warnings))

    def test_proprietary_firmware_requires_approval(self) -> None:
        r = resolve("desktop with non-free firmware for my laptop", inv(laptop=True))
        self.assertIn("firmware-nonfree", r.components)
        approvals = {a["component"]: a for a in r.approvals_required}
        self.assertIn("firmware-nonfree", approvals)
        self.assertEqual(approvals["firmware-nonfree"]["kind"], "proprietary_firmware")

    def test_secure_boot_warnings(self) -> None:
        nv_sb = inv(gpus=[GPU(vendor="nvidia")], secure_boot=True)
        r = resolve("gaming system with steam", nv_sb)
        self.assertTrue(any("Secure Boot is enabled" in w for w in r.warnings))
        r2 = resolve("independent system from scratch", inv(secure_boot=True))
        self.assertTrue(any("Independent base with Secure Boot" in w for w in r2.warnings))

    def test_virtualization_containers_ai_flatpak(self) -> None:
        r = resolve("workstation with docker, qemu virtual machines, flatpak, python and local ai", AMD)
        for cid in ("docker", "qemu-kvm", "pkg-flatpak", "python3", "llama-cpp"):
            self.assertIn(cid, r.components)
        self.assertNotIn("podman", r.components)
        self.assertIn("flatpak", r.packages["apt"])
        self.assert_closure(r)
        r2 = resolve("server with containers", AMD)
        self.assertIn("podman", r2.components)
        self.assert_closure(r2)

    def test_subset_of_services_are_declared(self) -> None:
        r = resolve("gaming system with steam", AMD)
        self.assertIn("NetworkManager.service", r.services)
        self.assertIn("pipewire.service", r.services)
        self.assertNotIn("sshd.service", r.services)

    def test_encrypted_passthrough(self) -> None:
        r = resolve("minimal system", AMD, encrypted=True)
        self.assertTrue(r.encrypted)
        self.assertFalse(resolve("minimal system", AMD).encrypted)

    def test_resolution_serialization(self) -> None:
        r = resolve(I3_GAMING, NV)
        data = r.to_dict()
        again = Resolution.from_dict(data)
        self.assertEqual(again.components, r.components)
        self.assertEqual(again.packages, r.packages)
        self.assertEqual(again.display_server, "x11")
        self.assertEqual(again.approvals_required, r.approvals_required)


if __name__ == "__main__":
    unittest.main()
