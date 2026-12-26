"""Tests for aios.policy: command classification, scope, approvals."""
from __future__ import annotations

import os
import tempfile
import time
import unittest

from aios.memory import MemoryStore
from aios.policy import (
    PolicyEngine,
    compute_operation_hash,
    is_affirmative,
    is_negative,
    resolve_user_approval,
)


class PolicyClassificationTests(unittest.TestCase):
    def setUp(self):
        self.engine = PolicyEngine(target_root="/mnt/aios-target")

    def cls(self, command, **kw):
        return self.engine.classify(command, **kw)

    def test_readonly_commands_have_no_approval(self):
        for cmd in [
            "ls -la /",
            "cat /etc/os-release",
            "grep -r steam /etc",
            "lsblk -o NAME,SIZE",
            "df -h",
            "df -h /mnt/aios-target",
            "uname -r",
            "sed -n '1,5p' /etc/fstab",
            "parted /dev/sdb print",
            "parted -l",
            "sgdisk -p /dev/sdb",
            "sgdisk --print /dev/sdb",
            "fdisk -l /dev/sdb",
            "sfdisk -d /dev/sdb",
            "wipefs /dev/sdb",
            "systemctl status sshd",
            "journalctl -b -p err",
            "apt list --installed",
            "apt-get -s install -y nvidia-driver",
            "pacman -Ss steam",
            "pacman -Q nvidia",
            "dpkg -l",
            "echo hello",
            "sh -c 'echo hello'",
            "echo x >/dev/null",
            "command -v mkfs.ext4",
            "which sgdisk",
        ]:
            with self.subTest(cmd=cmd):
                d = self.cls(cmd)
                self.assertEqual(d.operation_class, "readonly", f"{cmd}: {d.reason}")
                self.assertFalse(d.requires_approval)
                self.assertFalse(d.blocked)

    def test_normal_install_ops_in_target_scope_need_no_approval(self):
        root = "/mnt/aios-target"
        for cmd in [
            f"mkdir -p {root}/etc",
            f"echo 'AI OS' > {root}/etc/hostname",
            f"mount /dev/sdb1 {root}",
            ["debootstrap", "--arch=amd64", "bookworm", root, "http://deb.debian.org/debian"],
            ["chroot", root, "apt-get", "install", "-y", "steam"],
            f"chroot {root} apt-get install -y nvidia-driver",  # proprietary -> checked below
            f"rm -rf {root}/var/cache/apt/*",
            f"chmod -R 755 {root}/usr",
            "DEBIAN_FRONTEND=noninteractive apt-get install -y steam",
            "systemctl enable sshd",
            "apt-get update",
            "git clone https://example.org/repo.git",
            ["mkfs.ext4", "-F", "/tmp/disk.img"],
        ]:
            if "nvidia" in str(cmd):
                continue
            with self.subTest(cmd=cmd):
                d = self.cls(cmd, target_device="/dev/sdb")
                self.assertFalse(d.blocked, f"{cmd}: {d.reason}")
                self.assertFalse(d.requires_approval, f"{cmd}: {d.operation_class} {d.reason}")
                self.assertIn(d.operation_class, ("readonly", "system_change", "privileged"))

    def test_destructive_operations_require_approval(self):
        cases = [
            "mkfs.ext4 -F /dev/sdb1",
            "mkfs.ext4 -L data /dev/sdb1",
            "mke2fs -t ext4 /dev/sdb1",
            "mkswap /dev/sdb2",
            "wipefs -a /dev/sdb",
            "wipefs --all /dev/sdb1",
            "blkdiscard -f /dev/sdb",
            "dd if=/dev/zero of=/dev/sdb bs=4M status=progress",
            "dd if=image.raw of=/dev/sdb1",
            "cat image.raw > /dev/sdb",
            "echo x >/dev/sdb",
            "tee /dev/sdb < image.raw",
            "cp image.raw /dev/sdb",
            "parted -s /dev/sdb mklabel gpt",
            "parted -s /dev/sdb rm 1",
            "parted -s /dev/sdb mkpart primary ext4 0% 100%",
            "parted /dev/sdb",
            "sgdisk --zap-all /dev/sdb",
            "sgdisk -Z /dev/sdb",
            "sgdisk -n 1:0:+512M -t 1:ef00 /dev/sdb",
            "sfdisk --delete /dev/sdb",
            "sfdisk /dev/sdb < layout.txt",
            "fdisk /dev/sdb",
            "cfdisk /dev/sdb",
            "cryptsetup luksFormat /dev/sdb1",
            "cryptsetup -y luksFormat /dev/sdb2",
            "shred -n 3 /dev/sdb",
            "pvcreate /dev/sdb1",
            "vgremove vg0",
            "lvremove /dev/vg0/root",
            "mdadm --create /dev/md0 --level=1 /dev/sdb1 /dev/sdc1",
            "zpool create tank /dev/sdb",
            "sudo mkfs.ext4 /dev/sdb1",
            "sudo -u root -E mkfs.ext4 /dev/sdb1",
            "DEBIAN_FRONTEND=noninteractive mkfs.ext4 /dev/sdb1",
            "timeout 60 mkfs.ext4 /dev/sdb1",
            "nice -n 10 mkfs.ext4 /dev/sdb1",
            "env FOO=bar mkfs.ext4 /dev/sdb1",
            "sh -c 'mkfs.ext4 /dev/sdb1'",
            "bash -lc \"wipefs -a /dev/sdb\"",
            "echo $(mkfs.ext4 /dev/sdb1)",
            "X=$(mkfs.ext4 /dev/sdb1) echo hi",
            "sudo sh -c 'dd if=/dev/zero of=/dev/sdb'",
            "echo /dev/sdb | xargs -I{} mkfs.ext4 {}",
            "xargs mkfs.ext4",
            "echo hi; mkfs.ext4 /dev/sdb1",
            "true && sgdisk --zap-all /dev/sdb",
            "rm -rf /",
            "rm -rf /*",
            "rm -rf /boot",
            "rm -rf /boot/efi",
            "rm -rf /etc",
            "rm -rf /home/user",
            "rm -rf /mnt/aios-target",
            "rm -rf --no-preserve-root /",
            "find / -name '*.tmp' -delete",
            "find / -xdev -exec rm -rf {} \\;",
            "chmod -R 777 /",
            "chown -R nobody:nogroup /home",
            "shred -u /home/user/private.txt",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                d = self.cls(cmd)
                self.assertEqual(d.operation_class, "destructive", f"{cmd}: {d.operation_class} ({d.reason})")
                self.assertTrue(d.requires_approval, cmd)
                self.assertTrue(d.consequences, cmd)

    def test_formatting_image_file_and_safe_rm_are_not_approval_ops(self):
        for cmd in [
            "mkfs.ext4 -F /tmp/disk.img",
            "dd if=/dev/zero of=/tmp/disk.img bs=1M count=10",
            "rm -rf /tmp/build-aios",
            "rm -rf /var/tmp/aios-build",
            "rm -rf /mnt/aios-target/var/cache/apt/*",
            "find /tmp/aios-build -name '*.o' -delete",
            "rm -rf build/output",
        ]:
            with self.subTest(cmd=cmd):
                d = self.cls(cmd, cwd="/home/builder/project")
                self.assertNotEqual(d.operation_class, "destructive", f"{cmd}: {d.reason}")
                self.assertFalse(d.requires_approval, cmd)

    def test_proprietary_driver_and_firmware_need_approval(self):
        cases = [
            "apt-get install -y nvidia-driver",
            "apt install -y nvidia-driver-550 firmware-linux-nonfree",
            "DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nvidia-driver",
            "apt-get -o Dpkg::Options::=--force-confnew install -y nvidia-dkms",
            "pacman -S --noconfirm nvidia nvidia-utils",
            "pacman -Sy nvidia",
            "dnf install -y akmod-nvidia xorg-x11-drv-nvidia",
            "zypper install -y nvidia-video-G06",
            "apt-get install -y firmware-iwlwifi",
            "apt-get install -y broadcom-sta-dkms",
            "dpkg -i nvidia-driver-550_amd64.deb",
            "chroot /mnt/aios-target apt-get install -y nvidia-driver",
            "apt-get install -y ubuntu-drivers-common && ubuntu-drivers autoinstall",
            "bash NVIDIA-Linux-x86_64-550.54.14.run",
            "apt-get install -y cuda-toolkit",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                d = self.cls(cmd)
                self.assertEqual(d.operation_class, "proprietary", f"{cmd}: {d.operation_class} ({d.reason})")
                self.assertTrue(d.requires_approval, cmd)
                self.assertIn("proprietary", d.consequences.lower())

    def test_ordinary_packages_are_not_proprietary(self):
        for cmd in [
            "apt-get install -y steam",
            "apt-get install -y wine wine64 vulkan-tools",
            "pacman -S steam wine vulkan-radeon",
            "dnf install steam",
            "apt-get install -y firmware-linux-free linux-firmware",
            "apt-get install -y nouveau-firmware",
            "apt-get install -y nvidia-vaapi-driver",
            "apt-get install -y mesa-vulkan-drivers",
            "apt-get remove -y nvidia-driver",
            "dpkg -l | grep nvidia",
            "pacman -R nvidia",
        ]:
            with self.subTest(cmd=cmd):
                d = self.cls(cmd)
                self.assertNotEqual(d.operation_class, "proprietary", f"{cmd}: {d.reason}")
                self.assertFalse(d.requires_approval)

    def test_override_escalates_but_never_downgrades(self):
        d = self.cls("echo hi", operation_class="destructive", target_device="/dev/sdb")
        self.assertEqual(d.operation_class, "destructive")
        self.assertTrue(d.requires_approval)
        d2 = self.cls("echo hi", operation_class="proprietary")
        self.assertEqual(d2.operation_class, "proprietary")
        self.assertTrue(d2.requires_approval)
        # A caller cannot talk the policy out of a destructive classification.
        d3 = self.cls("mkfs.ext4 /dev/sdb1", operation_class="readonly")
        self.assertEqual(d3.operation_class, "destructive")
        self.assertTrue(d3.requires_approval)

    def test_scope_protects_unrelated_and_live_devices(self):
        engine = PolicyEngine(protected_devices=["/dev/sda"], live_device="/dev/sda",
                              target_root="/mnt/aios-target")
        # The selected target may be formatted, but only with approval.
        d = engine.classify("mkfs.ext4 /dev/sdb1", target_device="/dev/sdb")
        self.assertFalse(d.blocked, d.reason)
        self.assertTrue(d.requires_approval)
        self.assertEqual(d.target_device, "/dev/sdb")
        # A partition of the selected target is inside scope.
        d = engine.classify(["sgdisk", "-n", "1:0:+512M", "/dev/sdb"], target_device="/dev/sdb")
        self.assertFalse(d.blocked, d.reason)
        self.assertTrue(d.requires_approval)
        # Another drive is outside scope.
        d = engine.classify("mkfs.ext4 /dev/sdc1", target_device="/dev/sdb")
        self.assertTrue(d.blocked)
        self.assertFalse(d.requires_approval)
        self.assertIn("/dev/sdc1", d.reason)
        # The live media is never a legal target.
        d = engine.classify("mkfs.ext4 /dev/sda1", target_device="/dev/sda")
        self.assertTrue(d.blocked)
        self.assertIn("live", d.reason.lower())
        # Protected device without an explicit target selection.
        d = engine.classify("mkfs.ext4 /dev/sda1")
        self.assertTrue(d.blocked)
        # Read-only inspection of any device is still allowed.
        d = engine.classify("parted /dev/sdb print", target_device="/dev/sdb")
        self.assertEqual(d.operation_class, "readonly")
        self.assertFalse(d.blocked)
        d = engine.classify("lsblk -o NAME,SIZE /dev/sdc")
        self.assertEqual(d.operation_class, "readonly")
        self.assertFalse(d.blocked)
        # No target supplied: destructive op needs approval but is not blocked.
        d = engine.classify("dd if=/dev/zero of=/dev/sdc count=1")
        self.assertFalse(d.blocked)
        self.assertTrue(d.requires_approval)
        self.assertEqual(d.target_device, "/dev/sdc")
        # Target disks list allows several explicit disks.
        engine2 = PolicyEngine(target_disks=["/dev/sdb", "/dev/sdc"])
        self.assertFalse(engine2.classify("sgdisk --zap-all /dev/sdc").blocked)
        self.assertTrue(engine2.classify("sgdisk --zap-all /dev/sdd").blocked)

    def test_operation_hash_binds_command_device_and_class(self):
        h1 = compute_operation_hash("mkfs.ext4 /dev/sdb1", "/dev/sdb", "destructive")
        h2 = compute_operation_hash("mkfs.ext4 /dev/sdc1", "/dev/sdb", "destructive")
        h3 = compute_operation_hash("mkfs.ext4 /dev/sdb1", "/dev/sdc", "destructive")
        h4 = compute_operation_hash("mkfs.ext4 /dev/sdb1", "/dev/sdb", "proprietary")
        h5 = compute_operation_hash(["mkfs.ext4", "/dev/sdb1"], "/dev/sdb", "destructive")
        h6 = compute_operation_hash("mkfs.ext4 -F /dev/sdb1", "/dev/sdb", "destructive")
        self.assertEqual(len({h1, h2, h3, h4, h6}), 5)
        # Equivalent argv and shell spellings canonicalise to the same hash.
        self.assertEqual(h1, h5)
        d = self.cls("mkfs.ext4 /dev/sdb1", target_device="/dev/sdb")
        self.assertEqual(d.operation_hash, h1)
        self.assertEqual(d.target_device, "/dev/sdb")

    def test_classification_of_list_argv(self):
        d = self.cls(["mkfs.ext4", "-F", "/dev/sdb1"])
        self.assertEqual(d.operation_class, "destructive")
        self.assertTrue(d.requires_approval)
        d = self.cls(["apt-get", "install", "-y", "nvidia-driver"])
        self.assertEqual(d.operation_class, "proprietary")
        d = self.cls(["ls", "-l", "/"])
        self.assertEqual(d.operation_class, "readonly")
        d = self.cls(["echo", "hi", ">", "/tmp/x"])  # not a shell redirect in argv form
        self.assertEqual(d.operation_class, "readonly")

    def test_privileged_flag_is_privileged_not_destructive(self):
        d = self.cls("systemctl restart sshd", privileged=True)
        self.assertEqual(d.operation_class, "privileged")
        self.assertFalse(d.requires_approval)


class ApprovalLanguageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "mem.db"))
        self.sid = self.store.create_session("approval-tests")
        self.aid = self.store.create_approval(
            self.sid,
            compute_operation_hash("mkfs.ext4 /dev/sdb1", "/dev/sdb1", "destructive"),
            {"command": "mkfs.ext4 /dev/sdb1", "operation_class": "destructive", "target_device": "/dev/sdb1"},
            target_device="/dev/sdb1",
            consequences="Erases everything on /dev/sdb1.",
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reply(self, text):
        # Reset to pending before each independent reply test.
        self.store.set_approval_status(self.aid, "pending")
        return resolve_user_approval(self.store, self.aid, text)

    def test_explicit_affirmatives_grant(self):
        for text in ["yes", "Yes.", "YES!", "y", "yeah", "approve", "approved",
                     "I approve", "I approve this operation", "confirm", "confirmed",
                     "go ahead", "please proceed", "proceed", "do it", "go for it",
                     "Yes, go ahead and format it", "ok, approve", "authorized", "sure, go ahead"]:
            with self.subTest(text=text):
                self.assertEqual(self.reply(text), "granted")
                self.assertEqual(self.store.get_approval(self.aid)["status"], "granted")

    def test_explicit_negatives_deny(self):
        for text in ["no", "No.", "nope", "cancel", "abort", "stop", "deny", "rejected",
                     "decline", "never", "don't", "do not", "I do not approve",
                     "don't approve this", "not approved", "no thanks", "absolutely not"]:
            with self.subTest(text=text):
                self.assertEqual(self.reply(text), "denied", text)
                self.assertEqual(self.store.get_approval(self.aid)["status"], "denied")

    def test_vague_or_unrelated_replies_never_grant_or_deny(self):
        for text in ["ok", "okay", "sure", "fine", "whatever", "maybe", "sounds good",
                     "ok whatever", "sure do something", "do what you think",
                     "up to you", "yes?", "ok?", "wait, explain", "what does it do?",
                     "hmm", "interesting", "I like turtles", "", "   ", "please continue",
                     "go on", "as you wish", "if you think so"]:
            with self.subTest(text=text):
                self.assertEqual(self.reply(text), "not_granted", repr(text))
                self.assertEqual(self.store.get_approval(self.aid)["status"], "pending")

    def test_unknown_and_empty_approval_id(self):
        self.assertEqual(resolve_user_approval(self.store, "ap_doesnotexist", "yes"), "not_granted")
        self.assertEqual(resolve_user_approval(self.store, "", "yes"), "not_granted")

    def test_expired_approval_is_not_granted(self):
        self.store.set_approval_status(self.aid, "pending")
        with self.store._lock:
            self.store._conn.execute("UPDATE approvals SET expires_at=? WHERE id=?",
                                     (time.time() - 5, self.aid))
            self.store._conn.commit()
        self.assertEqual(resolve_user_approval(self.store, self.aid, "yes"), "expired")
        self.assertEqual(self.store.get_approval(self.aid)["status"], "expired")

    def test_helpers(self):
        self.assertTrue(is_affirmative("Yes, approve it."))
        self.assertFalse(is_affirmative("ok whatever"))
        self.assertFalse(is_affirmative("yes?"))
        self.assertTrue(is_negative("no"))
        self.assertFalse(is_affirmative("do not approve"))
        self.assertTrue(is_negative("do not approve"))


if __name__ == "__main__":
    unittest.main()
