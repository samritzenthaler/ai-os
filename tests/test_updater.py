"""Tests for the AI OS universal updater (independent of any AI model)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aios.updater import cli as updater_cli
from aios.updater.adapters import (
    AdapterResult,
    ApkAdapter,
    AptAdapter,
    DnfAdapter,
    NullAdapter,
    PacmanAdapter,
    detect_adapter,
)
from aios.updater.manifest import Manifest, ManifestError, validate_manifest
from aios.updater.migrations import MigrationManager
from aios.updater.service import (
    Updater,
    build_source_plan,
    dependency_matches,
)
from aios.updater.snapshots import SnapshotManager
from aios.updater.ui import gui_available, gui_update, text_ui

REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeRunner:
    """Deterministic command runner for tests.

    - Answers ``sh -c command -v <tool>`` from ``which``.
    - Answers ``sh -c stat -f -c %T ...`` with ``fs``.
    - Optionally executes ``sh`` commands for real (migrations, build commands).
    - Matches other commands against regex ``rules``.
    - Raises AssertionError for unexpected commands (unless ``default`` is set).
    """

    def __init__(self, rules=None, which=None, default=None, fs="ext4", real_sh=False):
        self.rules = list(rules or [])
        self.which = dict(which or {})
        self.default = default
        self.fs = fs
        self.real_sh = real_sh
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, env=None, timeout=600):
        argv = [str(a) for a in argv]
        env = dict(env or {})
        self.calls.append((argv, env))
        cmd = shlex.join(argv)
        if argv[:2] == ["sh", "-c"] and len(argv) >= 3:
            script = argv[2]
            match = re.match(r"command -v (\S+)", script)
            if match:
                binary = match.group(1)
                if self.which.get(binary):
                    return 0, f"/usr/bin/{binary}\n", ""
                return 1, "", ""
            if script.startswith("stat -f -c %T"):
                return 0, self.fs + "\n", ""
            if self.real_sh:
                proc = subprocess.run(
                    argv, capture_output=True, text=True,
                    env={**os.environ, **env}, timeout=timeout,
                )
                return proc.returncode, proc.stdout or "", proc.stderr or ""
        elif self.real_sh and argv and argv[0] == "sh":
            proc = subprocess.run(
                argv, capture_output=True, text=True,
                env={**os.environ, **env}, timeout=timeout,
            )
            return proc.returncode, proc.stdout or "", proc.stderr or ""
        for pattern, result in self.rules:
            matched = pattern(cmd) if callable(pattern) else bool(re.search(pattern, cmd))
            if matched:
                if callable(result):
                    return result(argv, env)
                return result
        if callable(self.default):
            return self.default(argv, env)
        if self.default is not None:
            return self.default
        raise AssertionError(f"unexpected command executed in test: {cmd}")

    def commands(self) -> list[str]:
        return [shlex.join(argv) for argv, _ in self.calls]


def write_file(root: Path, rel: str, content: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def make_manifest(root: Path, *, base="debian", policy="notify", snapshot="tar",
                  sources=None, migrations=None, os_name="Test OS",
                  managers=None) -> Manifest:
    manifest = Manifest.default(root, os_name=os_name, base=base, policy=policy,
                                snapshot_strategy=snapshot)
    if sources is not None:
        manifest.data["source_built"] = sources
    if migrations is not None:
        manifest.data["config_migrations"] = migrations
    if managers is not None:
        manifest.data["package_managers"] = managers
    manifest.save()
    return manifest


def read_manifest(root: Path) -> dict:
    return json.loads((root / "etc/aios/system.json").read_text(encoding="utf-8"))


APT_CHECK_OK = (
    "NOTE: This is only a simulation!\n"
    "Inst libc6 [2.38-1] (2.39-1 Debian-Security:12/stable-security [amd64])\n"
    "Inst vim [2:9.0.1378-2] (2:9.1.0016-1 Debian:12/stable [amd64])\n"
    "Conf libc6 (2.39-1 Debian-Security:12/stable-security [amd64])\n"
)

APT_RULES = [
    (r"^apt-get update$", (0, "Hit:1 http://deb.debian.org stable InRelease\n", "")),
    (r"^apt-get -s upgrade$", (0, APT_CHECK_OK, "")),
    (r"^apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade$",
     (0, "Reading package lists...\nUpgrading libc6 vim\n", "")),
    (r"^apt-get install -y --only-upgrade libc6$", (0, "Upgraded libc6\n", "")),
]


def make_updater(root: Path, rules=None, which=None, real_sh=True, base="debian",
                 policy="notify", snapshot="tar", sources=None, migrations=None,
                 fs="ext4") -> tuple[Updater, FakeRunner]:
    if not (root / "etc/aios/system.json").exists():
        make_manifest(root, base=base, policy=policy, snapshot=snapshot,
                      sources=sources, migrations=migrations)
    which = {"apt-get": True} if which is None else which
    runner = FakeRunner(rules=rules if rules is not None else APT_RULES,
                        which=which, real_sh=real_sh, fs=fs)
    return Updater(root=root, runner=runner), runner


class UpdaterTempRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aios-updater-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------
class ManifestTests(UpdaterTempRoot):
    def test_default_save_load_roundtrip(self):
        manifest = Manifest.default(self.tmp, os_name="My OS", base="debian", policy="auto",
                                    snapshot_strategy="tar")
        self.assertTrue(manifest.validate() == [])
        path = manifest.save()
        self.assertTrue(path.exists())
        loaded = Manifest.load(self.tmp, required=True)
        self.assertTrue(loaded.exists)
        self.assertEqual(loaded.validate(), [])
        self.assertEqual(loaded.os_name, "My OS")
        self.assertEqual(loaded.base, "debian")
        self.assertEqual(loaded.update_policy, "auto")
        self.assertEqual(loaded.snapshot_strategy, "tar")
        self.assertEqual(loaded.package_managers, ["apt"])
        self.assertTrue(loaded.python_required)
        self.assertTrue(loaded.valid)

    def test_independent_default_python_not_required(self):
        manifest = Manifest.default(self.tmp, base="independent")
        self.assertEqual(manifest.package_managers, ["busybox"])
        self.assertFalse(manifest.python_required)
        self.assertEqual(manifest.snapshot_strategy, "tar")

    def test_planner_style_manifest_is_accepted(self):
        data = {
            "schema_version": 1,
            "os_name": "AI OS Gaming",
            "base": "arch",
            "strategy": "existing_distro",
            "package_managers": ["pacman"],
            "components": ["base-arch", "steam"],
            "update_policy": "notify",
            "source_built": [],
            "config_migrations": [],
            "snapshot": {"strategy": "tar"},
            "services": ["NetworkManager"],
            "updater": {"command": "aios-updater", "python_required": True},
            "created_at": 1234567890.0,
        }
        self.assertEqual(validate_manifest(data), [])
        write_file(self.tmp, "etc/aios/system.json", json.dumps(data))
        manifest = Manifest.load(self.tmp)
        self.assertEqual(manifest.base, "arch")
        self.assertEqual(manifest.snapshot_strategy, "tar")
        self.assertEqual(manifest.package_managers, ["pacman"])
        self.assertTrue(manifest.python_required)

    def test_snapshot_strategy_variants(self):
        data = Manifest.default(self.tmp).to_dict()
        data["snapshot"] = {"strategy": "btrfs"}
        self.assertEqual(Manifest(self.tmp, data).snapshot_strategy, "btrfs")
        data.pop("snapshot")
        data["snapshot_strategy"] = "zfs"
        self.assertEqual(Manifest(self.tmp, data).snapshot_strategy, "zfs")
        data.pop("snapshot_strategy")
        self.assertEqual(Manifest(self.tmp, data).snapshot_strategy, "auto")

    def test_validation_errors(self):
        self.assertIn("manifest is not a JSON object", validate_manifest([])[0])
        self.assertIn("manifest is empty", validate_manifest({})[0])
        missing = validate_manifest({"schema_version": 1})
        self.assertTrue(any("missing required key" in e for e in missing))
        bad = {
            "schema_version": 2,
            "os_name": "",
            "base": "gentoo",
            "package_managers": [],
            "update_policy": "sometimes",
            "source_built": [{"version": "1.0"}, {"name": "x", "build_commands": "nope",
                                                  "update_strategy": "weird"}],
            "config_migrations": "not-a-list",
            "snapshot": {"strategy": "magic"},
            "created_at": 1.0,
        }
        errors = validate_manifest(bad)
        joined = "\n".join(errors)
        self.assertIn("unsupported schema_version", joined)
        self.assertIn("unsupported base", joined)
        self.assertIn("unsupported update_policy", joined)
        self.assertIn("package_managers must be a non-empty list", joined)
        self.assertIn("source_built[0] needs a non-empty 'name'", joined)
        self.assertIn("source_built[1].build_commands must be a list", joined)
        self.assertIn("source_built[1].update_strategy is invalid", joined)
        self.assertIn("config_migrations must be a list", joined)
        self.assertIn("unsupported snapshot.strategy", joined)

    def test_missing_manifest(self):
        missing = Manifest.load(self.tmp)
        self.assertFalse(missing.exists)
        self.assertFalse(missing.valid)
        self.assertIn("manifest not found", missing.validate()[0])
        with self.assertRaises(ManifestError):
            Manifest.load(self.tmp, required=True)

    def test_invalid_json(self):
        write_file(self.tmp, "etc/aios/system.json", "{not json")
        with self.assertRaises(ManifestError):
            Manifest.load(self.tmp)

    def test_source_and_migration_updates_persist(self):
        manifest = make_manifest(self.tmp)
        record = manifest.upsert_source({
            "name": "hello", "version": "1.0", "source_url": "https://example.invalid/hello.tar.gz",
            "build_commands": ["make install"], "dependencies": ["glibc"],
            "installed_files": ["usr/local/bin/hello"], "checksum": "sha256:abc",
            "update_strategy": "rebuild", "metadata": {"latest_version": "2.0"},
        })
        self.assertEqual(record["name"], "hello")
        manifest.upsert_source({"name": "hello", "version": "1.1"})
        self.assertEqual(len(manifest.source_built()), 1)
        self.assertEqual(manifest.get_source("hello")["version"], "1.1")
        manifest.record_migration("001-first.sh")
        manifest.mark_migration_applied("002-second.sh")
        loaded = Manifest.load(self.tmp)
        self.assertEqual(loaded.get_source("hello")["version"], "1.1")
        self.assertEqual(loaded.applied_migrations(), ["001-first.sh", "002-second.sh"])
        self.assertTrue(loaded.remove_source("hello"))
        self.assertFalse(loaded.remove_source("hello"))

    def test_policy_setter(self):
        manifest = make_manifest(self.tmp)
        manifest.set_update_policy("security")
        self.assertEqual(manifest.update_policy, "security")
        with self.assertRaises(ManifestError):
            manifest.set_update_policy("whenever")


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------
class AdapterTests(UpdaterTempRoot):
    def test_apt_capabilities_and_check_parsing(self):
        runner = FakeRunner(rules=APT_RULES, which={"apt-get": True})
        adapter = AptAdapter(runner=runner, root=self.tmp)
        caps = adapter.capabilities()
        self.assertTrue(caps["available"])
        self.assertTrue(caps["packages"] and caps["kernel"] and caps["drivers"] and caps["firmware"])
        self.assertTrue(caps["security_only"])
        self.assertFalse(caps["snapshots"])
        self.assertFalse(caps["rollback"])
        listing = adapter.check_updates()
        self.assertTrue(listing.supported)
        self.assertEqual(listing.error, "")
        self.assertEqual([u.name for u in listing.updates], ["libc6", "vim"])
        libc6 = listing.updates[0]
        self.assertTrue(libc6.security)
        self.assertEqual(libc6.current_version, "2.38-1")
        self.assertEqual(libc6.new_version, "2.39-1")
        self.assertFalse(listing.updates[1].security)
        self.assertEqual(listing.security_names(), ["libc6"])
        self.assertEqual(listing.to_dict()["count"], 2)

    def test_apt_update_commands(self):
        runner = FakeRunner(rules=APT_RULES, which={"apt-get": True})
        adapter = AptAdapter(runner=runner, root=self.tmp)
        result = adapter.update()
        self.assertTrue(result.ok and result.upgraded and result.supported)
        self.assertEqual(result.action, "update")
        update_cmds = [c for c in runner.commands() if "upgrade" in c and "-s" not in c]
        self.assertEqual(len(update_cmds), 1)
        self.assertIn("--force-confold", update_cmds[0])

        runner2 = FakeRunner(rules=APT_RULES, which={"apt-get": True})
        adapter2 = AptAdapter(runner=runner2, root=self.tmp)
        result2 = adapter2.update(security_only=True)
        self.assertTrue(result2.ok and result2.security_only)
        self.assertEqual(result2.action, "update-security")
        self.assertEqual(result2.packages, ["libc6"])
        self.assertIn("apt-get install -y --only-upgrade libc6", runner2.commands())

    def test_apt_update_failure_reported(self):
        rules = APT_RULES[:2] + [
            (r"^apt-get -y .*upgrade$", (100, "E: Unable to fetch some archives\n", "failed")),
        ]
        runner = FakeRunner(rules=rules, which={"apt-get": True})
        adapter = AptAdapter(runner=runner, root=self.tmp)
        result = adapter.update()
        self.assertFalse(result.ok)
        self.assertFalse(result.upgraded)
        self.assertEqual(result.exit_code, 100)
        self.assertIn("failed", result.detail)

    def test_apt_check_error_and_no_security_updates(self):
        rules = [
            (r"^apt-get update$", (0, "", "")),
            (r"^apt-get -s upgrade$", (0, "Inst vim [1] (2 Debian:stable [amd64])\n", "")),
        ]
        runner = FakeRunner(rules=rules, which={"apt-get": True})
        adapter = AptAdapter(runner=runner, root=self.tmp)
        listing = adapter.check_updates()
        self.assertEqual([u.name for u in listing.updates], ["vim"])
        result = adapter.update(security_only=True)
        self.assertTrue(result.ok)
        self.assertFalse(result.upgraded)
        self.assertEqual(result.packages, [])
        self.assertIn("no security updates", result.detail)

        failing = FakeRunner(rules=[(r"^apt-get update$", (1, "", "Could not resolve host"))],
                             which={"apt-get": True})
        listing_fail = AptAdapter(runner=failing, root=self.tmp).check_updates()
        self.assertTrue(listing_fail.supported)
        self.assertEqual(listing_fail.updates, [])
        self.assertIn("apt-get update failed", listing_fail.detail)
        self.assertIn("Could not resolve host", listing_fail.error)

    def test_unavailable_adapter_is_reported(self):
        runner = FakeRunner(rules=[], which={})
        adapter = AptAdapter(runner=runner, root=self.tmp)
        caps = adapter.capabilities()
        self.assertFalse(caps["available"])
        self.assertFalse(caps["packages"])
        listing = adapter.check_updates()
        self.assertFalse(listing.supported)
        self.assertIn("apt-get", listing.detail)
        result = adapter.update()
        self.assertFalse(result.supported)
        self.assertFalse(result.ok)

    def test_pacman_adapter(self):
        rules = [
            (r"^pacman -Qu$", (0, "linux 6.8.1-1 -> 6.8.2-1\nmesa 24.0-1 -> 24.1-1\n", "")),
            (r"^pacman -Syu --noconfirm$", (0, "upgraded\n", "")),
        ]
        runner = FakeRunner(rules=rules, which={"pacman": True})
        adapter = PacmanAdapter(runner=runner, root=self.tmp)
        caps = adapter.capabilities()
        self.assertTrue(caps["packages"])
        self.assertFalse(caps["security_only"])
        listing = adapter.check_updates()
        self.assertTrue(listing.supported)
        self.assertEqual((listing.updates[0].name, listing.updates[0].new_version), ("linux", "6.8.2-1"))
        self.assertFalse(any(u.security for u in listing.updates))
        sec = adapter.update(security_only=True)
        self.assertFalse(sec.supported)
        self.assertIn("security-only", sec.detail)
        self.assertNotIn("pacman -Syu --noconfirm", runner.commands())
        full = adapter.update()
        self.assertTrue(full.ok and full.upgraded)
        self.assertIn("pacman -Syu --noconfirm", runner.commands())

    def test_dnf_adapter(self):
        out = (
            "Last metadata expiration check: 0:00:01 ago.\n\n"
            "kernel.x86_64        6.9.1-200.fc42   updates-security\n"
            "vim-enhanced.x86_64  9.1-1.fc42      updates\n"
        )
        rules = [
            (r"^dnf -q check-update$", (100, out, "")),
            (r"^dnf -y upgrade --security$", (0, "complete", "")),
            (r"^dnf -y upgrade$", (0, "complete", "")),
        ]
        runner = FakeRunner(rules=rules, which={"dnf": True})
        adapter = DnfAdapter(runner=runner, root=self.tmp)
        listing = adapter.check_updates()
        self.assertTrue(listing.supported)
        self.assertEqual([u.name for u in listing.updates], ["kernel", "vim-enhanced"])
        self.assertTrue(listing.updates[0].security)
        self.assertFalse(listing.updates[1].security)
        result = adapter.update(security_only=True)
        self.assertTrue(result.ok)
        self.assertIn("dnf -y upgrade --security", runner.commands())
        runner2 = FakeRunner(rules=[(r"^dnf -q check-update$", (0, "", "")),
                                    (r"^dnf -y upgrade$", (0, "", ""))],
                             which={"dnf": True})
        adapter2 = DnfAdapter(runner=runner2, root=self.tmp)
        self.assertEqual(adapter2.check_updates().updates, [])
        self.assertTrue(adapter2.update().ok)

    def test_apk_adapter(self):
        rules = [
            (r"^apk update$", (0, "OK: 10 distinct packages", "")),
            (r"^apk version -l ['\"]?<['\"]?$", (0, "busybox-1.36.1-r0 < 1.37.0-r0\nmusl-1.2.4-r2 < 1.2.5-r0\n", "")),
            (r"^apk upgrade -a$", (0, "OK", "")),
        ]
        runner = FakeRunner(rules=rules, which={"apk": True})
        adapter = ApkAdapter(runner=runner, root=self.tmp)
        listing = adapter.check_updates()
        self.assertEqual([(u.name, u.new_version) for u in listing.updates],
                         [("busybox", "1.37.0-r0"), ("musl", "1.2.5-r0")])
        self.assertFalse(adapter.capabilities()["security_only"])
        self.assertFalse(adapter.update(security_only=True).supported)
        self.assertTrue(adapter.update().ok)
        self.assertIn("apk upgrade -a", runner.commands())

    def test_null_adapter_and_detect_adapter(self):
        runner = FakeRunner(rules=[], which={})
        null = NullAdapter(runner=runner, manifest=Manifest.default(self.tmp, base="independent"))
        self.assertEqual(null.name, "none")
        self.assertFalse(null.available)
        self.assertFalse(null.capabilities()["packages"])
        self.assertFalse(null.check_updates().supported)
        self.assertFalse(null.update().supported)

        m = Manifest.default(self.tmp, base="debian")
        self.assertIsInstance(detect_adapter(m, runner, self.tmp), AptAdapter)
        m = Manifest.default(self.tmp, base="arch")
        self.assertIsInstance(detect_adapter(m, runner, self.tmp), PacmanAdapter)
        m = Manifest.default(self.tmp, base="fedora")
        self.assertIsInstance(detect_adapter(m, runner, self.tmp), DnfAdapter)
        m = Manifest.default(self.tmp, base="independent")
        self.assertIsInstance(detect_adapter(m, runner, self.tmp), NullAdapter)
        self.assertIsInstance(detect_adapter(None, runner, self.tmp), NullAdapter)
        self.assertIsInstance(detect_adapter(m, runner, self.tmp), NullAdapter)
        m2 = Manifest.default(self.tmp, base="debian")
        m2.data["package_managers"] = ["apk"]
        self.assertIsInstance(detect_adapter(m2, runner, self.tmp), ApkAdapter)


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------
class SnapshotTests(UpdaterTempRoot):
    def _populate(self):
        write_file(self.tmp, "etc/hostname", "orig-host\n")
        write_file(self.tmp, "etc/aios/system.json", '{"schema_version": 1}\n')
        write_file(self.tmp, "var/lib/aios/state.txt", "state-v1\n")
        os.makedirs(self.tmp / "etc/aios/migrations", exist_ok=True)
        os.symlink("hostname", self.tmp / "etc/hostname-link")

    def test_tar_snapshot_and_restore_roundtrip(self):
        self._populate()
        manager = SnapshotManager(self.tmp, strategy="tar")
        caps = manager.capabilities()
        self.assertTrue(caps["snapshots"] and caps["rollback"])
        self.assertEqual(caps["kind"], "tar")
        created = manager.create(label="before-change")
        self.assertTrue(created.ok, created.detail)
        self.assertEqual(created.kind, "tar")
        snap_id = created.snapshot_id
        self.assertTrue(snap_id.startswith("snap-"))
        self.assertTrue(Path(created.snapshot.path).exists())
        self.assertIn("etc/hostname", created.snapshot.files)
        self.assertTrue(created.detail)

        # modify, add and delete files after the snapshot
        write_file(self.tmp, "etc/hostname", "broken-host\n")
        write_file(self.tmp, "etc/extra-new-file", "new\n")
        write_file(self.tmp, "var/lib/aios/state.txt", "state-v2\n")
        (self.tmp / "etc/hostname-link").unlink()

        restored = manager.restore(snap_id)
        self.assertTrue(restored.ok, restored.detail)
        self.assertEqual(restored.restored_files >= 3, True)
        self.assertEqual((self.tmp / "etc/hostname").read_text(), "orig-host\n")
        self.assertEqual((self.tmp / "var/lib/aios/state.txt").read_text(), "state-v1\n")
        self.assertFalse((self.tmp / "etc/extra-new-file").exists())
        self.assertTrue((self.tmp / "etc/hostname-link").is_symlink())
        self.assertTrue(restored.safety_snapshot)
        self.assertIn("safety snapshot", restored.detail)
        marker = self.tmp / "var/lib/aios/last-rollback.json"
        self.assertTrue(marker.exists())
        self.assertEqual(json.loads(marker.read_text())["snapshot_id"], snap_id)
        # backup archives survive the restore
        self.assertTrue(Path(created.snapshot.path).exists())
        listed = manager.list()
        ids = [info.id for info in listed]
        self.assertIn(snap_id, ids)
        self.assertIn(restored.safety_snapshot, ids)

    def test_tar_snapshot_does_not_escape_root(self):
        self._populate()
        manager = SnapshotManager(self.tmp, strategy="tar")
        outside = self.tmp.parent / f"aios-escape-{os.getpid()}.txt"
        self.addCleanup(lambda: outside.unlink() if outside.exists() else None)
        bad_archive = self.tmp / "var/backups/aios/snap-malicious.tar.gz"
        bad_archive.parent.mkdir(parents=True, exist_ok=True)
        payload = b"pwned"
        with tarfile.open(bad_archive, "w:gz") as tar:
            info = tarfile.TarInfo("../" + outside.name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
            info2 = tarfile.TarInfo(str(outside))
            info2.size = len(payload)
            tar.addfile(info2, io.BytesIO(payload))
            good = tarfile.TarInfo("etc/hostname")
            good.size = len(b"safe-host\n")
            tar.addfile(good, io.BytesIO(b"safe-host\n"))
        result = manager.restore("snap-malicious", create_safety=False)
        self.assertTrue(result.ok)
        self.assertFalse(outside.exists())
        self.assertEqual((self.tmp / "etc/hostname").read_text(), "safe-host\n")

    def test_unknown_snapshot(self):
        manager = SnapshotManager(self.tmp, strategy="tar")
        result = manager.restore("snap-does-not-exist")
        self.assertFalse(result.ok)
        self.assertIn("unknown snapshot", result.detail)

    def test_none_strategy_unsupported(self):
        manager = SnapshotManager(self.tmp, strategy="none")
        caps = manager.capabilities()
        self.assertFalse(caps["snapshots"])
        self.assertFalse(caps["rollback"])
        result = manager.create()
        self.assertFalse(result.supported)
        self.assertFalse(result.ok)
        self.assertIn("disabled", result.detail)

    def test_auto_detection(self):
        ext4_runner = FakeRunner(which={"btrfs": True}, fs="ext4")
        self.assertEqual(SnapshotManager(self.tmp, runner=ext4_runner, strategy="auto").detect_kind(), "tar")
        btrfs_runner = FakeRunner(which={"btrfs": True}, fs="btrfs")
        self.assertEqual(SnapshotManager(self.tmp, runner=btrfs_runner, strategy="auto").detect_kind(), "btrfs")
        zfs_runner = FakeRunner(which={"zfs": True}, fs="zfs")
        self.assertEqual(SnapshotManager(self.tmp, runner=zfs_runner, strategy="auto").detect_kind(), "zfs")
        no_tool_runner = FakeRunner(which={}, fs="btrfs")
        self.assertEqual(SnapshotManager(self.tmp, runner=no_tool_runner, strategy="auto").detect_kind(), "tar")

    def test_btrfs_snapshot_and_restore_commands(self):
        rules = [
            (r"^btrfs subvolume snapshot -r .*snap-.*", (0, "Create readonly snapshot\n", "")),
            (r"^btrfs subvolume snapshot (?!-r )", (0, "", "")),
        ]
        runner = FakeRunner(rules=rules, which={"btrfs": True}, fs="btrfs")
        manager = SnapshotManager(self.tmp, runner=runner, strategy="auto")
        created = manager.create(label="pre-upgrade")
        self.assertTrue(created.ok, created.detail)
        self.assertTrue(created.supported)
        self.assertEqual(created.kind, "btrfs")
        btrfs_cmds = [c for c in runner.commands() if c.startswith("btrfs ")]
        self.assertTrue(btrfs_cmds)
        self.assertIn("subvolume snapshot -r", btrfs_cmds[0])
        listed = manager.list()
        self.assertTrue(any(info.id == created.snapshot_id and info.kind == "btrfs" for info in listed))
        restored = manager.restore(created.snapshot_id)
        self.assertTrue(restored.ok, restored.detail)
        self.assertEqual(restored.kind, "btrfs")
        rollback_cmds = [c for c in runner.commands() if c.startswith("btrfs subvolume snapshot ") and " -r " not in c]
        self.assertTrue(rollback_cmds, runner.commands())

    def test_btrfs_failure_is_reported(self):
        runner = FakeRunner(rules=[(r"^btrfs subvolume snapshot", (1, "", "ERROR: not a btrfs subvolume"))],
                            which={"btrfs": True}, fs="btrfs")
        manager = SnapshotManager(self.tmp, runner=runner, strategy="auto")
        result = manager.create()
        self.assertFalse(result.ok)
        self.assertTrue(result.supported)
        self.assertEqual(result.kind, "btrfs")
        self.assertIn("btrfs snapshot failed", result.detail)
        self.assertEqual(result.errors, ["ERROR: not a btrfs subvolume"])

    def test_zfs_snapshot(self):
        rules = [
            (r"^zfs list -H -o name", (0, "tank/root\n", "")),
            (r"^zfs snapshot tank/root@snap-", (0, "", "")),
            (r"^zfs rollback -r tank/root@snap-", (0, "", "")),
        ]
        runner = FakeRunner(rules=rules, which={"zfs": True}, fs="zfs")
        manifest = make_manifest(self.tmp, snapshot="auto")
        updater = Updater(root=self.tmp, runner=runner)
        created = updater.snapshot_create("zfs-test")
        self.assertTrue(created.ok, created.detail)
        self.assertEqual(created.kind, "zfs")
        self.assertTrue(any("zfs snapshot tank/root@snap-" in c for c in runner.commands()))
        self.assertEqual(manifest.snapshot_strategy, "auto")


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------
class MigrationTests(UpdaterTempRoot):
    def test_migrations_apply_once_with_real_sh(self):
        write_file(self.tmp, "etc/aios/migrations/001-hostname.sh",
                   '#!/bin/sh\nset -eu\nmkdir -p "$ROOT/etc/aios"\n'
                   'echo "migrated-1" > "$ROOT/etc/aios/migrated.txt"\n')
        write_file(self.tmp, "etc/aios/migrations/002-second.sh",
                   '#!/bin/sh\nset -eu\necho "second" >> "$ROOT/etc/aios/migrated.txt"\n')
        manifest = make_manifest(self.tmp, migrations=["001-hostname.sh", "002-second.sh"])
        manager = MigrationManager(self.tmp)  # real sh runner
        self.assertEqual(manager.list_available(), ["001-hostname.sh", "002-second.sh"])
        self.assertEqual(manager.list_pending(manifest), ["001-hostname.sh", "002-second.sh"])
        report = manager.migrate(manifest=manifest)
        self.assertTrue(report.ok, report.detail)
        self.assertEqual(report.applied, ["001-hostname.sh", "002-second.sh"])
        self.assertEqual(report.remaining, [])
        content = (self.tmp / "etc/aios/migrated.txt").read_text()
        self.assertEqual(content.strip().splitlines(), ["migrated-1", "second"])
        state = json.loads((self.tmp / "var/lib/aios/migrations.json").read_text())
        self.assertEqual(state["applied"], ["001-hostname.sh", "002-second.sh"])
        self.assertEqual(len(state["history"]), 2)
        self.assertEqual(manifest.applied_migrations(), ["001-hostname.sh", "002-second.sh"])
        # idempotent
        again = manager.migrate(manifest=manifest)
        self.assertTrue(again.ok)
        self.assertEqual(again.applied, [])
        self.assertEqual((self.tmp / "etc/aios/migrated.txt").read_text().count("migrated-1"), 1)

    def test_failed_migration_stops_and_reports(self):
        write_file(self.tmp, "etc/aios/migrations/001-ok.sh",
                   '#!/bin/sh\nset -eu\necho ok > "$ROOT/etc/aios/one.txt"\n')
        write_file(self.tmp, "etc/aios/migrations/002-fail.sh",
                   '#!/bin/sh\necho "boom" >&2\nexit 7\n')
        write_file(self.tmp, "etc/aios/migrations/003-later.sh",
                   '#!/bin/sh\necho later > "$ROOT/etc/aios/three.txt"\n')
        manager = MigrationManager(self.tmp)
        report = manager.migrate()
        self.assertFalse(report.ok)
        self.assertEqual(report.applied, ["001-ok.sh"])
        self.assertEqual(len(report.failed), 1)
        self.assertEqual(report.failed[0].exit_code, 7)
        self.assertIn("boom", report.failed[0].stderr_excerpt)
        self.assertEqual(report.remaining, ["003-later.sh"])
        self.assertTrue((self.tmp / "etc/aios/one.txt").exists())
        self.assertFalse((self.tmp / "etc/aios/three.txt").exists())
        state = json.loads((self.tmp / "var/lib/aios/migrations.json").read_text())
        self.assertEqual(state["applied"], ["001-ok.sh"])
        self.assertEqual(manager.list_pending(), ["002-fail.sh", "003-later.sh"])

    def test_missing_migration_script_is_reported(self):
        manifest = make_manifest(self.tmp, migrations=["999-not-there.sh"])
        manager = MigrationManager(self.tmp)
        report = manager.migrate(manifest=manifest)
        self.assertTrue(report.ok)
        self.assertEqual(report.missing, ["999-not-there.sh"])
        self.assertEqual(report.applied, [])
        self.assertIn("no pending", report.detail)


# ---------------------------------------------------------------------------
# Source-built software tracking / plan
# ---------------------------------------------------------------------------
class SourcePlanTests(UpdaterTempRoot):
    def test_dependency_matching(self):
        self.assertTrue(dependency_matches("glibc", "libc6"))
        self.assertTrue(dependency_matches("glibc", "libc6:amd64"))
        self.assertTrue(dependency_matches("openssl", "libssl3t64"))
        self.assertTrue(dependency_matches("zlib", "zlib1g"))
        self.assertTrue(dependency_matches("libstdc++", "libstdc++6"))
        self.assertTrue(dependency_matches("python3", "python3.12"))
        self.assertTrue(dependency_matches("ffmpeg", "libavcodec61"))
        self.assertFalse(dependency_matches("zlib", "vim"))
        self.assertFalse(dependency_matches("glibc", "nano"))
        self.assertFalse(dependency_matches("", "vim"))

    def test_build_source_plan_strategies(self):
        manifest = make_manifest(self.tmp, sources=[
            {"name": "foo", "version": "1.0", "dependencies": ["glibc"], "update_strategy": "rebuild"},
            {"name": "bar", "version": "1.0", "dependencies": ["zlib"], "update_strategy": "rebuild"},
            {"name": "baz", "version": "1.0", "dependencies": [], "update_strategy": "always"},
            {"name": "qux", "version": "1.0", "dependencies": ["glibc"], "update_strategy": "manual"},
            {"name": "quux", "version": "1.0", "dependencies": ["glibc"], "update_strategy": "never"},
            {"name": "ver", "version": "1.0", "dependencies": [], "update_strategy": "rebuild",
             "metadata": {"latest_version": "2.0"}},
            {"name": "same", "version": "1.0", "dependencies": [], "update_strategy": "rebuild",
             "metadata": {"latest_version": "1.0"}},
        ])
        self.assertEqual(build_source_plan(manifest, []), ["baz", "ver"])
        self.assertEqual(build_source_plan(manifest, ["libc6"]), ["foo", "baz", "ver"])
        self.assertEqual(build_source_plan(manifest, ["zlib1g"]), ["bar", "baz", "ver"])
        self.assertEqual(build_source_plan(manifest, ["vim"]), ["baz", "ver"])


# ---------------------------------------------------------------------------
# Updater flows
# ---------------------------------------------------------------------------
class UpdaterFlowTests(UpdaterTempRoot):
    def test_status_without_ai(self):
        write_file(self.tmp, "etc/hostname", "orig\n")
        updater, _ = make_updater(self.tmp, policy="notify")
        status = updater.status()
        self.assertTrue(status["manifest_valid"])
        self.assertEqual(status["errors"], [])
        self.assertEqual(status["os_name"], "Test OS")
        self.assertEqual(status["base"], "debian")
        self.assertEqual(status["policy"], "notify")
        self.assertEqual(status["package_manager"], "apt")
        self.assertEqual(status["capabilities"]["adapter"], "apt")
        self.assertTrue(status["capabilities"]["packages"])
        self.assertTrue(status["capabilities"]["snapshots"])
        self.assertTrue(status["capabilities"]["rollback"])
        self.assertEqual(status["capabilities"]["snapshot_kind"], "tar")
        self.assertIsNone(status["up_to_date"])
        self.assertEqual(status["source_built_count"], 0)
        self.assertEqual(status["pending_migrations"], [])
        self.assertTrue(status["python_required"])
        self.assertEqual(status["detail"], "system manifest valid")

        # independent base: no package manager, snapshots still work
        independent_root = self.tmp / "independent"
        independent_root.mkdir()
        write_file(independent_root, "etc/hostname", "ind\n")
        make_manifest(independent_root, base="independent")
        updater2, _ = make_updater(independent_root, which={}, rules=[])
        status2 = updater2.status()
        self.assertEqual(status2["package_manager"], "none")
        self.assertFalse(status2["capabilities"]["packages"])
        self.assertFalse(status2["capabilities"]["available"])
        self.assertTrue(status2["capabilities"]["snapshots"])
        self.assertIn("no supported package manager", status2["capabilities"]["detail"])
        self.assertFalse(status2["python_required"])

    def test_status_missing_or_invalid_manifest(self):
        updater = Updater(root=self.tmp, runner=FakeRunner(which={}))
        status = updater.status()
        self.assertFalse(status["manifest_valid"])
        self.assertIn("manifest not found", status["errors"][0])
        report = updater.update()
        self.assertFalse(report.ok)
        self.assertFalse(report.supported)
        self.assertIn("manifest not found", report.errors[0])
        auto = updater.auto_update()
        self.assertFalse(auto.ok)

        bad_root = self.tmp / "bad"
        write_file(bad_root, "etc/aios/system.json", json.dumps({"schema_version": 1, "base": "bogus"}))
        updater_bad = Updater(root=bad_root, runner=FakeRunner(which={}))
        status_bad = updater_bad.status()
        self.assertFalse(status_bad["manifest_valid"])
        self.assertTrue(status_bad["errors"])
        report_bad = updater_bad.update()
        self.assertFalse(report_bad.ok)
        self.assertFalse(report_bad.supported)

    def _rich_root(self, policy="auto", source_strategy="rebuild", with_migration=True):
        write_file(self.tmp, "etc/hostname", "orig-host\n")
        (self.tmp / "usr/local/bin").mkdir(parents=True, exist_ok=True)
        sources = [{
            "name": "hello",
            "version": "1.0",
            "source_url": "https://example.invalid/hello-1.0.tar.xz",
            "build_commands": [["sh", "-c",
                                'mkdir -p "$ROOT/usr/local/bin" && printf "v2" > "$ROOT/usr/local/bin/hello"']],
            "dependencies": ["glibc"],
            "installed_files": ["usr/local/bin/hello"],
            "checksum": "sha256:old",
            "update_strategy": source_strategy,
            "metadata": {"latest_version": "2.0"},
        }]
        migrations = None
        if with_migration:
            write_file(self.tmp, "etc/aios/migrations/001-setup.sh",
                       '#!/bin/sh\nset -eu\nmkdir -p "$ROOT/etc/aios"\n'
                       'echo "migrated" > "$ROOT/etc/aios/migration-applied.txt"\n')
            migrations = ["001-setup.sh"]
        make_manifest(self.tmp, policy=policy, snapshot="tar", sources=sources,
                      migrations=migrations)

    def test_update_full_flow_snapshot_source_rebuild_and_migration(self):
        self._rich_root(policy="auto")
        updater, runner = make_updater(self.tmp, real_sh=True)
        report = updater.update()
        self.assertTrue(report.ok, report.to_dict())
        self.assertTrue(report.upgraded)
        self.assertTrue(report.checked)
        self.assertTrue(report.supported)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])
        self.assertEqual(report.unsupported, [])
        # updates detected
        self.assertEqual([u.name for u in report.updates], ["libc6", "vim"])
        self.assertTrue(report.updates[0].security)
        # snapshot created before changes
        self.assertIsNotNone(report.snapshot)
        self.assertTrue(report.snapshot.id.startswith("snap-"))
        self.assertTrue(Path(report.snapshot.path).exists())
        self.assertTrue(any(p.startswith("snapshot:") for p in report.performed))
        # packages upgraded
        self.assertIsNotNone(report.adapter_result)
        self.assertTrue(report.adapter_result.ok)
        self.assertTrue(any(p == "packages:update" for p in report.performed))
        self.assertIn("apt-get -y -o Dpkg::Options::=--force-confdef "
                      "-o Dpkg::Options::=--force-confold upgrade", runner.commands())
        # source rebuilt because libc6 (glibc) changed and latest_version=2.0
        self.assertEqual(len(report.source_rebuilds), 1)
        rebuild = report.source_rebuilds[0]
        self.assertTrue(rebuild.ok, rebuild.detail)
        self.assertEqual(rebuild.version_before, "1.0")
        self.assertEqual(rebuild.version_after, "2.0")
        self.assertEqual((self.tmp / "usr/local/bin/hello").read_text(), "v2")
        self.assertTrue(rebuild.checksum.startswith("sha256:"))
        self.assertIn("source-rebuild:hello", report.performed)
        # manifest updated on disk
        disk = read_manifest(self.tmp)
        self.assertEqual(disk["source_built"][0]["version"], "2.0")
        self.assertEqual(disk["source_built"][0]["checksum"], rebuild.checksum)
        self.assertNotIn("latest_version", disk["source_built"][0]["metadata"])
        self.assertEqual(disk["update_policy"], "auto")
        # migration applied once and recorded
        self.assertIsNotNone(report.migrations)
        self.assertTrue(report.migrations.ok)
        self.assertEqual(report.migrations.applied, ["001-setup.sh"])
        self.assertTrue((self.tmp / "etc/aios/migration-applied.txt").exists())
        self.assertIn("migrations:1", report.performed)
        self.assertIn("001-setup.sh", disk["config_migrations_applied"])
        state = json.loads((self.tmp / "var/lib/aios/migrations.json").read_text())
        self.assertEqual(state["applied"], ["001-setup.sh"])
        # second update: pretend the package index is now current (no updates left)
        runner.rules = [
            (r"^apt-get update$", (0, "", "")),
            (r"^apt-get -s upgrade$", (0, "", "")),
        ]
        runner.calls.clear()
        report2 = updater.update()
        self.assertTrue(report2.ok)
        self.assertFalse(report2.upgraded)
        self.assertEqual(report2.performed, ["packages:no-op"])
        self.assertIsNone(report2.snapshot)
        self.assertFalse(any("upgrade" in c and "-s" not in c and "apt-get -y" in c
                             for c in runner.commands()))

    def test_update_security_only_uses_security_packages_only(self):
        self._rich_root(policy="auto", with_migration=False)
        updater, runner = make_updater(self.tmp, real_sh=True)
        report = updater.update(security_only=True)
        self.assertTrue(report.ok, report.to_dict())
        self.assertTrue(report.upgraded)
        self.assertTrue(report.security_only)
        self.assertTrue(any(c == "apt-get install -y --only-upgrade libc6" for c in runner.commands()))
        self.assertEqual(report.adapter_result.packages, ["libc6"])
        self.assertFalse(any(" -s upgrade" in c and c != "apt-get -s upgrade" for c in runner.commands()))
        # libc6 is security -> glibc alias triggers rebuild
        self.assertEqual([r.name for r in report.source_rebuilds], ["hello"])
        self.assertEqual(report.updates and [u.name for u in report.updates], ["libc6", "vim"])

    def test_update_check_only_changes_nothing(self):
        self._rich_root(policy="notify", with_migration=False)
        updater, runner = make_updater(self.tmp)
        report = updater.update(apply=False)
        self.assertTrue(report.ok)
        self.assertFalse(report.apply)
        self.assertTrue(report.checked)
        self.assertEqual([u.name for u in report.updates], ["libc6", "vim"])
        self.assertIsNone(report.snapshot)
        self.assertFalse(report.upgraded)
        self.assertFalse(any("upgrade" in c and "-s" not in c for c in runner.commands()))
        self.assertFalse((self.tmp / "usr/local/bin/hello").exists())

    def test_update_no_snapshot_option(self):
        self._rich_root(policy="auto", with_migration=False)
        updater, runner = make_updater(self.tmp)
        report = updater.update(create_snapshot=False)
        self.assertTrue(report.ok, report.to_dict())
        self.assertIsNone(report.snapshot)
        self.assertFalse(any(p.startswith("snapshot:") for p in report.performed))
        self.assertFalse((self.tmp / "var/backups/aios").exists())

    def test_update_failure_skips_source_and_migrations(self):
        self._rich_root(policy="auto", with_migration=True)
        rules = APT_RULES[:2] + [
            (r"^apt-get -y .*upgrade$", (100, "", "E: Failed to fetch packages")),
        ]
        updater, runner = make_updater(self.tmp, rules=rules)
        report = updater.update()
        self.assertFalse(report.ok)
        self.assertFalse(report.upgraded)
        self.assertTrue(report.errors)
        self.assertIn("apt upgrade failed", report.errors[0])
        self.assertEqual(report.source_rebuilds, [])
        self.assertIsNone(report.migrations)
        self.assertFalse((self.tmp / "etc/aios/migration-applied.txt").exists())
        self.assertTrue(report.snapshot is not None)  # safety snapshot before attempting
        self.assertTrue(any("skipped because the package update failed" in w for w in report.warnings))

    def test_update_unsupported_package_manager_still_applies_migrations(self):
        independent_root = self.tmp / "ind"
        write_file(independent_root, "etc/aios/migrations/001-busy.sh",
                   '#!/bin/sh\nset -eu\necho ok > "$ROOT/etc/aios/busy-migrated.txt"\n')
        make_manifest(independent_root, base="independent", policy="auto",
                      migrations=["001-busy.sh"])
        runner = FakeRunner(rules=[], which={}, real_sh=True)
        updater = Updater(root=independent_root, runner=runner)
        report = updater.update()
        self.assertTrue(report.ok, report.to_dict())
        self.assertFalse(report.supported)
        self.assertTrue(any("package updates" in u for u in report.unsupported))
        self.assertTrue((independent_root / "etc/aios/busy-migrated.txt").exists())
        self.assertIn("migrations:1", report.performed)
        self.assertTrue(report.snapshot is not None)
        self.assertTrue(any(c.startswith("sh ") for c in runner.commands()))
        self.assertFalse(any("apt" in c or "pacman" in c or "dnf" in c for c in runner.commands()))

    def test_auto_update_policies(self):
        # notify: checks and reports, does not install
        self._rich_root(policy="notify", with_migration=False)
        updater, runner = make_updater(self.tmp)
        report = updater.auto_update()
        self.assertTrue(report.ok)
        self.assertFalse(report.apply)
        self.assertTrue(report.checked)
        self.assertEqual(report.policy, "notify")
        self.assertEqual([u.name for u in report.updates], ["libc6", "vim"])
        self.assertIn("notify", report.detail)
        self.assertFalse(any("apt-get -y" in c for c in runner.commands()))
        self.assertFalse((self.tmp / "etc/aios/updater-lock").exists())

        # manual: does nothing
        self._rich_root(policy="manual", with_migration=False)
        updater_m, runner_m = make_updater(self.tmp)
        runner_m.calls.clear()
        report_m = updater_m.auto_update()
        self.assertTrue(report_m.ok)
        self.assertFalse(report_m.checked)
        self.assertEqual(report_m.updates, [])
        self.assertEqual(runner_m.calls, [])
        self.assertIn("manual", report_m.detail)

        # auto: full update
        root_auto = self.tmp / "auto"
        write_file(root_auto, "etc/hostname", "auto\n")
        make_manifest(root_auto, policy="auto")
        updater_a, runner_a = make_updater(root_auto)
        report_a = updater_a.auto_update()
        self.assertTrue(report_a.ok, report_a.to_dict())
        self.assertTrue(report_a.upgraded)
        self.assertTrue(any("apt-get -y" in c for c in runner_a.commands()))

        # security: only security packages
        root_sec = self.tmp / "sec"
        write_file(root_sec, "etc/hostname", "sec\n")
        make_manifest(root_sec, policy="security")
        updater_s, runner_s = make_updater(root_sec)
        report_s = updater_s.auto_update()
        self.assertTrue(report_s.ok, report_s.to_dict())
        self.assertTrue(report_s.security_only)
        self.assertTrue(any(c == "apt-get install -y --only-upgrade libc6" for c in runner_s.commands()))

    def test_source_rebuild_explicit_and_unsupported(self):
        write_file(self.tmp, "etc/hostname", "src\n")
        (self.tmp / "usr/local/bin").mkdir(parents=True, exist_ok=True)
        sources = [
            {"name": "foo", "version": "1.0", "dependencies": ["zlib"],
             "build_commands": [["sh", "-c", 'printf "foo-new" > "$ROOT/usr/local/bin/foo"']],
             "installed_files": ["usr/local/bin/foo"], "update_strategy": "rebuild"},
            {"name": "nodeps", "version": "1.0", "dependencies": ["zlib"], "update_strategy": "rebuild"},
            {"name": "manual-one", "version": "1.0", "update_strategy": "rebuild",
             "build_commands": [["sh", "-c", 'printf "manual-built" > "$ROOT/usr/local/bin/manual-one"']],
             "installed_files": ["usr/local/bin/manual-one"],
             "metadata": {"latest_version": "9.9"}},
        ]
        make_manifest(self.tmp, policy="manual", sources=sources)
        (self.tmp / "usr/local/bin/foo").write_text("foo-old")
        updater, runner = make_updater(self.tmp, policy="manual")
        listed_before = updater.source_list()
        self.assertEqual({s["name"] for s in listed_before}, {"foo", "nodeps", "manual-one"})
        results = updater.source_rebuild("foo")
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].ok, results[0].detail)
        self.assertEqual((self.tmp / "usr/local/bin/foo").read_text(), "foo-new")
        self.assertTrue(results[0].checksum.startswith("sha256:"))
        disk = read_manifest(self.tmp)
        self.assertEqual(next(s for s in disk["source_built"] if s["name"] == "foo")["checksum"],
                         results[0].checksum)
        # unsupported: no build commands recorded
        bad = updater.source_rebuild("nodeps")
        self.assertEqual(len(bad), 1)
        self.assertFalse(bad[0].ok)
        self.assertTrue(bad[0].unsupported)
        self.assertIn("no recorded build commands", bad[0].detail)
        # explicit rebuild with no changes in dependencies still works
        again = updater.source_rebuild("manual-one")
        self.assertTrue(again[0].ok, again[0].detail)
        self.assertEqual(again[0].version_after, "9.9")
        disk2 = read_manifest(self.tmp)
        self.assertEqual(next(s for s in disk2["source_built"] if s["name"] == "manual-one")["version"], "9.9")
        # rebuild due to package change: zlib1g update -> foo and nodeps need rebuild
        rules = [
            (r"^apt-get update$", (0, "", "")),
            (r"^apt-get -s upgrade$", (0, "Inst zlib1g [1.2] (1.3 Debian:stable [amd64])\n", "")),
        ]
        runner2 = FakeRunner(rules=rules, which={"apt-get": True}, real_sh=True)
        updater2 = Updater(root=self.tmp, runner=runner2)
        listed = {s["name"]: s for s in updater2.source_list()}
        self.assertTrue(listed["foo"]["rebuild_needed"])
        self.assertTrue(listed["nodeps"]["rebuild_needed"])
        results2 = updater2.source_rebuild()
        by_name = {r.name: r for r in results2}
        self.assertEqual(set(by_name), {"foo", "nodeps"})
        self.assertTrue(by_name["foo"].ok)
        self.assertFalse(by_name["nodeps"].ok)
        self.assertTrue(by_name["nodeps"].unsupported)

    def test_rollback_after_config_change(self):
        write_file(self.tmp, "etc/hostname", "good-host\n")
        write_file(self.tmp, "etc/aios/system.json", "{}")
        make_manifest(self.tmp, policy="manual")
        updater, _ = make_updater(self.tmp, policy="manual")
        created = updater.snapshot_create("known-good")
        self.assertTrue(created.ok, created.detail)
        snap_id = created.snapshot_id
        write_file(self.tmp, "etc/hostname", "bad-host\n")
        write_file(self.tmp, "etc/extra", "junk\n")
        result = updater.rollback(snap_id)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual((self.tmp / "etc/hostname").read_text(), "good-host\n")
        self.assertFalse((self.tmp / "etc/extra").exists())
        self.assertTrue(result.safety_snapshot)
        ids = [info.id for info in updater.snapshot_list()]
        self.assertIn(snap_id, ids)
        self.assertIn(result.safety_snapshot, ids)
        unknown = updater.rollback("snap-nope")
        self.assertFalse(unknown.ok)

    def test_migrate_via_updater_saves_manifest(self):
        self._rich_root(policy="manual", with_migration=True, source_strategy="manual")
        updater, runner = make_updater(self.tmp, policy="manual")
        report = updater.migrate()
        self.assertTrue(report.ok, report.detail)
        self.assertEqual(report.applied, ["001-setup.sh"])
        disk = read_manifest(self.tmp)
        self.assertIn("001-setup.sh", disk["config_migrations_applied"])
        again = updater.migrate()
        self.assertTrue(again.ok)
        self.assertEqual(again.applied, [])

    def test_update_report_serialises_to_dict(self):
        self._rich_root(policy="auto", with_migration=True)
        updater, _ = make_updater(self.tmp)
        report = updater.update()
        data = report.to_dict()
        json.dumps(data)  # must be JSON serialisable
        self.assertTrue(data["ok"])
        self.assertEqual(data["updates"][0]["name"], "libc6")
        self.assertTrue(data["update_list"]["supported"])
        self.assertEqual(data["snapshot"]["kind"], "tar")
        self.assertEqual(data["migrations"]["applied"], ["001-setup.sh"])


# ---------------------------------------------------------------------------
# UI and CLI
# ---------------------------------------------------------------------------
class UiAndCliTests(UpdaterTempRoot):
    def _ready_root(self, policy="auto"):
        write_file(self.tmp, "etc/hostname", "cli-host\n")
        make_manifest(self.tmp, policy=policy, snapshot="tar", os_name="CLI OS")

    def test_text_ui_menu_and_actions(self):
        root = self.tmp / "ui"
        write_file(root, "etc/hostname", "ui-host\n")
        make_manifest(root, policy="auto", snapshot="tar", os_name="UI OS")
        updater, runner = make_updater(root)
        inputs = iter(["1", "2", "5", "8", "7", "n", "bogus", "9"])
        out: list[str] = []
        rc = text_ui(updater, input_fn=lambda prompt: next(inputs), print_fn=out.append)
        self.assertEqual(rc, 0)
        text = "\n".join(out)
        self.assertIn("AI OS Updater - UI OS", text)
        self.assertIn("System:", text)
        self.assertIn("libc6", text)
        self.assertIn("No snapshots found.", text)
        self.assertIn("migrations", text.lower())
        self.assertIn("No source-built software is tracked", text)
        self.assertIn("Invalid choice", text)

    def test_text_ui_update_flow_and_eof(self):
        root = self.tmp / "ui2"
        write_file(root, "etc/hostname", "ui-host\n")
        make_manifest(root, policy="auto", snapshot="tar", os_name="UI2 OS")
        updater, runner = make_updater(root)
        out: list[str] = []
        inputs = iter(["3", "4", "manual-snap", "5", "9"])
        rc = text_ui(updater, input_fn=lambda prompt: next(inputs), print_fn=out.append)
        self.assertEqual(rc, 0)
        text = "\n".join(out)
        self.assertIn("update finished", text)
        self.assertIn("Snapshot create OK", text)
        self.assertIn("manual-snap", text)
        # EOF exits cleanly
        rc_eof = text_ui(updater, input_fn=lambda prompt: (_ for _ in ()).throw(EOFError()), print_fn=lambda s: None)
        self.assertEqual(rc_eof, 0)

    def test_gui_availability_and_unsupported(self):
        self.assertFalse(gui_available({}))
        self.assertFalse(gui_available({"DISPLAY": ":0"}))  # no zenity/kdialog here
        updater, _ = make_updater(self.tmp)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DISPLAY", None)
            os.environ.pop("WAYLAND_DISPLAY", None)
            with self.assertRaises(Exception) as ctx:
                gui_update(updater)
            self.assertEqual(getattr(ctx.exception, "operation", ""), "gui")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = updater_cli.main(["--root", str(self.tmp), "gui"], runner=FakeRunner(which={"apt-get": True}))
            self.assertEqual(rc, 1)
            self.assertIn("Graphical updater unavailable", buf.getvalue())

    def _cli(self, args, updater_runner=None):
        buf = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = updater_cli.main(args, runner=updater_runner)
        return rc, buf.getvalue(), err.getvalue()

    def test_cli_status_human_and_json(self):
        self._ready_root(policy="notify")
        runner = FakeRunner(which={"apt-get": True})
        rc, out, _ = self._cli(["--root", str(self.tmp), "status"], runner)
        self.assertEqual(rc, 0)
        self.assertIn("CLI OS", out)
        self.assertIn("Package manager: apt", out)
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "status"], runner)
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["manifest_valid"])
        self.assertEqual(data["os_name"], "CLI OS")
        self.assertTrue(data["capabilities"]["snapshots"])

    def test_cli_status_missing_manifest_returns_1(self):
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "status"], FakeRunner(which={}))
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertFalse(data["manifest_valid"])
        self.assertTrue(data["errors"])

    def test_cli_invalid_manifest_json_error(self):
        bad = self.tmp / "broken"
        write_file(bad, "etc/aios/system.json", "not-json")
        rc, out, _ = self._cli(["--root", str(bad), "--json", "status"], FakeRunner(which={}))
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_cli_check_update_json(self):
        self._ready_root(policy="auto")
        runner = FakeRunner(rules=APT_RULES, which={"apt-get": True}, real_sh=True)
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "check"], runner)
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["supported"])
        self.assertEqual(data["count"], 2)

        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "update"], runner)
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertTrue(data["upgraded"])
        self.assertTrue(any(p.startswith("snapshot:") for p in data["performed"]))
        self.assertEqual(data["updates"][0]["name"], "libc6")

    def test_cli_check_only_does_not_apply(self):
        self._ready_root(policy="notify")
        runner = FakeRunner(rules=APT_RULES, which={"apt-get": True}, real_sh=True)
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "update", "--check-only"], runner)
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["count"], 2)
        self.assertFalse(any("apt-get -y" in c for c in runner.commands()))

    def test_cli_unsupported_exit_codes(self):
        root = self.tmp / "ind"
        write_file(root, "etc/hostname", "ind\n")
        make_manifest(root, base="independent", policy="manual")
        runner = FakeRunner(which={}, rules=[])
        rc, out, _ = self._cli(["--root", str(root), "--json", "status"], runner)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["package_manager"], "none")
        rc, out, _ = self._cli(["--root", str(root), "--json", "check"], runner)
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out)["supported"])
        rc, out, _ = self._cli(["--root", str(root), "--json", "update"], runner)
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertFalse(data["supported"])
        self.assertTrue(data["unsupported"])
        self.assertEqual(data["ok"], True)  # no errors, but nothing was possible either

    def test_cli_snapshot_commands(self):
        self._ready_root(policy="manual")
        runner = FakeRunner(which={"apt-get": True})
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "snapshot", "create",
                                "--label", "cli-snap"], runner)
        self.assertEqual(rc, 0)
        created = json.loads(out)
        self.assertTrue(created["ok"])
        snap_id = created["snapshot_id"]
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "snapshot", "list"], runner)
        self.assertEqual(rc, 0)
        snapshots = json.loads(out)["snapshots"]
        self.assertIn(snap_id, [s["id"] for s in snapshots])
        write_file(self.tmp, "etc/hostname", "changed\n")
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "snapshot", "rollback", snap_id], runner)
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual((self.tmp / "etc/hostname").read_text(), "cli-host\n")
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "snapshot", "rollback", "snap-missing"], runner)
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_cli_source_and_migrate_commands(self):
        (self.tmp / "usr/local/bin").mkdir(parents=True, exist_ok=True)
        write_file(self.tmp, "etc/aios/migrations/001-cli.sh",
                   '#!/bin/sh\nset -eu\necho done > "$ROOT/etc/aios/cli-migrated.txt"\n')
        make_manifest(self.tmp, policy="manual", migrations=["001-cli.sh"], sources=[{
            "name": "tool", "version": "1.0", "dependencies": ["glibc"],
            "build_commands": [["sh", "-c", 'printf "built" > "$ROOT/usr/local/bin/tool"']],
            "installed_files": ["usr/local/bin/tool"], "update_strategy": "rebuild",
        }])
        runner = FakeRunner(which={"apt-get": True}, rules=[], real_sh=True)
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "source", "list"], runner)
        self.assertEqual(rc, 0)
        sources = json.loads(out)["source_built"]
        self.assertEqual(sources[0]["name"], "tool")
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "source", "rebuild", "tool"], runner)
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual((self.tmp / "usr/local/bin/tool").read_text(), "built")
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "source", "rebuild", "missing"], runner)
        self.assertEqual(rc, 1)
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "migrate"], runner)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["applied"], ["001-cli.sh"])
        self.assertTrue((self.tmp / "etc/aios/cli-migrated.txt").exists())
        rc, out, _ = self._cli(["--root", str(self.tmp), "--json", "migrate"], runner)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["applied"], [])

    def test_cli_bad_arguments(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                updater_cli.main(["bogus-command"])
        self.assertEqual(ctx.exception.code, 2)


# ---------------------------------------------------------------------------
# Independence from the AI model
# ---------------------------------------------------------------------------
class IndependenceTests(unittest.TestCase):
    FORBIDDEN = (
        "aios.inference", "aios.orchestrator", "aios.memory", "aios.executor",
        "aios.policy", "aios.research", "aios.planner", "aios.installer",
        "aios.llama", "llama_cpp", "transformers", "torch",
    )

    def test_updater_import_does_not_load_ai_modules(self):
        code = (
            "import sys, json; import aios.updater.cli, aios.updater.ui, aios.updater.service; "
            "bad = [m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in "
            f"{self.FORBIDDEN!r})]; print(json.dumps(bad))"
        )
        proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), [])

    def test_updater_sources_have_no_ai_imports(self):
        updater_dir = REPO_ROOT / "aios" / "updater"
        for path in sorted(updater_dir.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            for forbidden in self.FORBIDDEN:
                self.assertNotIn(f"import {forbidden}", source, f"{path.name} imports {forbidden}")
                self.assertNotIn(f"from {forbidden}", source, f"{path.name} imports {forbidden}")
            self.assertNotIn("http://", source, f"{path.name} should not need network access")
            self.assertNotIn("https://", source, f"{path.name} should not need network access")


if __name__ == "__main__":
    unittest.main()
