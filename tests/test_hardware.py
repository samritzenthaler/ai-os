"""Tests for aios.hardware using synthetic /proc, /sys and lsblk fixtures."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from aios.hardware import detect_os_name, inspect, parse_lsblk, summarize_hardware


class FakeRoot:
    def __init__(self, base: Path):
        self.base = base

    def write(self, rel: str, content: str | bytes = "") -> Path:
        path = self.base / rel.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def mkdir(self, rel: str) -> Path:
        path = self.base / rel.lstrip("/")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def symlink(self, rel: str, target: str) -> None:
        path = self.base / rel.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, path)


CPUINFO = """processor\t: 0
vendor_id\t: GenuineIntel
cpu family\t: 6
model name\t: Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz
physical id\t: 0
core id\t\t: 0
cpu cores\t: 4
flags\t\t: fpu vme de pse tsc msr sse2 avx2 vmx

processor\t: 1
vendor_id\t: GenuineIntel
cpu family\t: 6
model name\t: Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz
physical id\t: 0
core id\t\t: 1
cpu cores\t: 4
flags\t\t: fpu vme de pse tsc msr sse2 avx2 vmx
"""

MEMINFO = """MemTotal:       16384000 kB
MemFree:         8000000 kB
SwapTotal:       2097152 kB
"""


def lsblk_payload() -> dict:
    return {
        "blockdevices": [
            {
                "name": "sda", "path": "/dev/sda", "size": 500107862016, "type": "disk",
                "tran": "sata", "rota": 1, "rm": 0, "model": "Example SSD",
                "children": [
                    {"name": "sda1", "path": "/dev/sda1", "size": 536870912, "type": "part",
                     "fstype": "vfat", "mountpoint": "/boot/efi", "mountpoints": ["/boot/efi"],
                     "uuid": "AAAA-BBBB", "partuuid": "part-1", "label": "EFI"},
                    {"name": "sda2", "path": "/dev/sda2", "size": 100000000000, "type": "part",
                     "fstype": "ext4", "mountpoint": "/mnt/target", "mountpoints": ["/mnt/target"],
                     "uuid": "1111-2222", "partuuid": "part-2", "label": "root"},
                ],
            },
            {
                "name": "sdc", "path": "/dev/sdc", "size": 16000000000, "type": "disk",
                "tran": "usb", "rota": 0, "rm": 1, "model": "USB Stick",
                "children": [
                    {"name": "sdc1", "path": "/dev/sdc1", "size": 15990000000, "type": "part",
                     "fstype": "vfat", "mountpoint": "/run/live/medium",
                     "mountpoints": ["/run/live/medium"], "uuid": "CCCC-DDDD", "partuuid": "part-3",
                     "label": "AIOSDATA"},
                ],
            },
            {"name": "loop0", "path": "/dev/loop0", "size": 1000, "type": "loop"},
        ]
    }


class HardwareFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake = FakeRoot(self.root)
        self.fake.write("proc/cpuinfo", CPUINFO)
        self.fake.write("proc/meminfo", MEMINFO)
        self.fake.write("proc/asound/cards", " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
                                             "                      HDA Intel PCH at 0xf1234000 irq 130\n")
        self.fake.write("etc/os-release", 'PRETTY_NAME="TestOS 1.0"\nNAME="TestOS"\nVERSION="1.0"\n')
        # UEFI with Secure Boot enabled
        self.fake.mkdir("sys/firmware/efi")
        self.fake.write("sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c",
                        bytes([6, 0, 0, 0, 1]))
        # VM and laptop DMI data
        self.fake.write("sys/class/dmi/id/product_name", "KVM\n")
        self.fake.write("sys/class/dmi/id/sys_vendor", "QEMU\n")
        self.fake.write("sys/class/dmi/id/chassis_type", "10\n")
        self.fake.write("sys/class/power_supply/BAT0/type", "Battery\n")
        # NVIDIA GPU
        self.fake.write("sys/class/drm/card0/device/vendor", "0x10de\n")
        self.fake.write("sys/class/drm/card0/device/device", "0x2684\n")
        self.fake.write("sys/class/drm/card0/device/uevent", "DRIVER=nvidia\nPCI_ID=10DE:2684\n")
        self.fake.symlink("sys/class/drm/card0/device/driver", "../../../bus/pci/drivers/nvidia")
        self.fake.write("dev/nvidia0", "")
        self.fake.mkdir("dev/dri")
        self.fake.write("dev/dri/renderD128", "")
        self.fake.write("usr/share/vulkan/icd.d/nvidia_icd.json", "{}")
        # Network devices
        self.fake.write("sys/class/net/lo/address", "00:00:00:00:00:00\n")
        self.fake.write("sys/class/net/eth0/address", "52:54:00:12:34:56\n")
        self.fake.write("sys/class/net/eth0/operstate", "up\n")
        self.fake.write("sys/class/net/wlan0/address", "52:54:00:12:34:57\n")
        self.fake.write("sys/class/net/wlan0/operstate", "down\n")
        self.fake.mkdir("sys/class/net/wlan0/wireless")
        # Existing OS and live media mount points
        self.fake.write("mnt/target/etc/os-release", 'PRETTY_NAME="Existing Linux 12"\n')
        self.fake.write("run/live/medium/etc/aios-live", "AI OS live media\n")
        self.fake.write("run/live/medium/etc/os-release", 'PRETTY_NAME="AI OS 1.0"\n')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_proc_cpu_and_memory(self) -> None:
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        self.assertEqual(inv.arch, "x86_64")
        self.assertEqual(inv.cpu_model, "Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz")
        self.assertEqual(inv.cpu_vendor, "intel")
        self.assertEqual(inv.cpu_threads, 2)
        self.assertEqual(inv.cpu_cores, 2)
        self.assertIn("avx2", inv.cpu_features)
        self.assertEqual(inv.ram_mb, 16000)
        self.assertEqual(inv.swap_mb, 2048)

    def test_uefi_secure_boot_enabled(self) -> None:
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        self.assertEqual(inv.firmware, "uefi")
        self.assertIs(inv.secure_boot, True)

    def test_secure_boot_disabled_and_absent(self) -> None:
        efivar = self.root / "sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
        efivar.write_bytes(bytes([6, 0, 0, 0, 0]))
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        self.assertIs(inv.secure_boot, False)
        efivar.unlink()
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        self.assertIsNone(inv.secure_boot)
        # BIOS systems never report Secure Boot as active.
        import shutil
        shutil.rmtree(self.root / "sys/firmware/efi")
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        self.assertEqual(inv.firmware, "bios")
        self.assertFalse(inv.secure_boot)

    def test_disks_from_lsblk_os_detection_and_live_media(self) -> None:
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        disks = {d.name: d for d in inv.disks}
        self.assertEqual(set(disks), {"sda", "sdc"})  # loop devices excluded
        sda = disks["sda"]
        self.assertEqual(sda.transport, "sata")
        self.assertTrue(sda.rotational)
        self.assertFalse(sda.removable)
        self.assertFalse(sda.is_live_media)
        self.assertTrue(sda.mounted)
        self.assertEqual(sda.model, "Example SSD")
        self.assertEqual(sda.size_bytes, 500107862016)
        self.assertEqual(len(sda.partitions), 2)
        self.assertEqual(sda.partitions[0].fstype, "vfat")
        self.assertEqual(sda.partitions[1].uuid, "1111-2222")
        self.assertIn("ext4", sda.filesystems)
        self.assertIn("Existing Linux 12", sda.detected_os)
        self.assertEqual(sda.free_bytes, 500107862016 - 536870912 - 100000000000)

        sdc = disks["sdc"]
        self.assertEqual(sdc.transport, "usb")
        self.assertTrue(sdc.removable)
        self.assertFalse(sdc.rotational)
        self.assertTrue(sdc.is_live_media)
        self.assertIn("AI OS 1.0", sdc.detected_os)
        self.assertEqual(sdc.partitions[0].label, "AIOSDATA")
        self.assertEqual(inv.usb_persistence.get("label"), "AIOSDATA")
        self.assertEqual(inv.usb_persistence.get("device"), "/dev/sdc1")

    def test_gpu_detection(self) -> None:
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        self.assertEqual(len(inv.gpus), 1)
        gpu = inv.gpus[0]
        self.assertEqual(gpu.vendor, "nvidia")
        self.assertEqual(gpu.driver, "nvidia")
        self.assertEqual(gpu.pci_id, "10de:2684")
        self.assertEqual(gpu.render_node, "/dev/dri/renderD128")
        self.assertIn("vulkan", gpu.acceleration)
        self.assertIn("cuda", gpu.acceleration)

    def test_network_audio_and_os_name(self) -> None:
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        net = {n["name"]: n for n in inv.network}
        self.assertNotIn("lo", net)
        self.assertFalse(net["eth0"]["wireless"])
        self.assertTrue(net["wlan0"]["wireless"])
        self.assertEqual(net["eth0"]["address"], "52:54:00:12:34:56")
        self.assertEqual(len(inv.audio_devices), 2)
        self.assertIn("HDA-Intel", inv.audio_devices[0])
        self.assertEqual(inv.os_name, "TestOS 1.0")

    def test_vm_and_laptop_flags(self) -> None:
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        self.assertTrue(inv.is_vm)
        self.assertTrue(inv.is_laptop)
        self.assertTrue(inv.battery)

    def test_sysfs_disk_fallback(self) -> None:
        f = self.fake
        f.write("sys/block/nvme0n1/size", "1953525168\n")  # 1 TB in 512-byte sectors
        f.write("sys/block/nvme0n1/removable", "0\n")
        f.write("sys/block/nvme0n1/queue/rotational", "0\n")
        f.write("sys/block/nvme0n1/device/model", "Test NVMe      \n")
        f.write("sys/block/nvme0n1/device/uevent", "DRIVER=nvme\nPCI_CLASS=10802\n")
        f.write("sys/block/nvme0n1/nvme0n1p1/partition", "1\n")
        f.write("sys/block/nvme0n1/nvme0n1p1/size", "2097152\n")
        f.write("sys/block/loop0/size", "100\n")
        inv = inspect(root=self.root, use_external=False)
        disks = {d.name: d for d in inv.disks}
        self.assertIn("nvme0n1", disks)
        self.assertNotIn("loop0", disks)
        disk = disks["nvme0n1"]
        self.assertEqual(disk.transport, "nvme")
        self.assertEqual(disk.size_bytes, 1953525168 * 512)
        self.assertFalse(disk.readonly)
        self.assertFalse(disk.rotational)
        self.assertEqual(disk.model, "Test NVMe")
        self.assertEqual(len(disk.partitions), 1)
        self.assertEqual(disk.partitions[0].name, "nvme0n1p1")
        self.assertEqual(disk.partitions[0].size_bytes, 2097152 * 512)
        self.assertEqual(disk.free_bytes, (1953525168 - 2097152) * 512)

    def test_empty_root_does_not_fail(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            inv = inspect(root=empty, use_external=False)
            self.assertEqual(inv.ram_mb, 0)
            self.assertEqual(inv.disks, [])
            self.assertEqual(inv.firmware, "bios")
            self.assertFalse(inv.secure_boot)
            self.assertEqual(inv.gpus, [])
            self.assertEqual(inv.os_name, "")

    def test_to_dict_roundtrip(self) -> None:
        from aios.types import HardwareInventory
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        again = HardwareInventory.from_dict(inv.to_dict())
        self.assertEqual(again.os_name, "TestOS 1.0")
        self.assertEqual(len(again.disks), 2)
        self.assertEqual(again.to_dict(), inv.to_dict())
        self.assertEqual(again.gpus[0]["vendor"], "nvidia")

    def test_summarize_hardware(self) -> None:
        inv = inspect(root=self.root, use_external=False, lsblk_data=lsblk_payload())
        text = summarize_hardware(inv)
        self.assertIn("CPU:", text)
        self.assertIn("16000 MB", text)
        self.assertIn("nvidia", text)
        self.assertIn("SecureBoot=on", text)


class LsblkParsingTests(unittest.TestCase):
    def test_parse_json_string(self) -> None:
        disks = parse_lsblk(json.dumps({"blockdevices": [
            {"name": "vda", "path": "/dev/vda", "size": 100, "type": "disk", "tran": "virtio"},
        ]}))
        self.assertEqual(len(disks), 1)
        self.assertEqual(disks[0].transport, "virtio")
        self.assertEqual(disks[0].free_bytes, 100)

    def test_parse_mountpoint_fallback_and_bad_input(self) -> None:
        disks = parse_lsblk({"blockdevices": [
            {"name": "sdb", "path": "/dev/sdb", "size": 1000, "type": "disk", "children": [
                {"name": "sdb1", "path": "/dev/sdb1", "size": 900, "type": "part",
                 "fstype": "btrfs", "mountpoint": "/mnt/data", "uuid": "u-1", "partuuid": "p-1", "label": "data"},
            ]},
        ]})
        self.assertEqual(disks[0].partitions[0].mountpoint, "/mnt/data")
        self.assertEqual(disks[0].free_bytes, 100)
        self.assertEqual(parse_lsblk("not json"), [])
        self.assertEqual(parse_lsblk({"blockdevices": []}), [])
        self.assertEqual(parse_lsblk(None), [])

    def test_detect_os_name_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "etc").mkdir()
            (root / "etc/os-release").write_text('NAME="Debian GNU/Linux"\nVERSION="12 (bookworm)"\n')
            self.assertEqual(detect_os_name(root), "Debian GNU/Linux 12 (bookworm)")


class LiveHostSmokeTests(unittest.TestCase):
    def test_inspect_current_machine(self) -> None:
        inv = inspect()
        self.assertEqual(inv.arch, "x86_64")
        self.assertGreater(inv.ram_mb, 0)
        self.assertTrue(inv.cpu_model)
        self.assertIsInstance(inv.disks, list)
        self.assertIsInstance(inv.gpus, list)
        self.assertIn(inv.firmware, ("bios", "uefi"))
        self.assertIsInstance(summarize_hardware(inv), str)

    def test_external_commands_only_for_real_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inv = inspect(root=tmp, use_external=True)
            self.assertFalse(inv.raw.get("external_tools"))


if __name__ == "__main__":
    unittest.main()
