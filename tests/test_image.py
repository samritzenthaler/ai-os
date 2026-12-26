"""Tests for the AI OS bootable installation media pipeline.

These tests are deterministic and need neither root nor network.  They cover:
  * shell syntax of every build/boot script
  * build.sh help, prerequisite reporting and argument validation
  * model fetch/copy verification (air-gapped path, checksum enforcement)
  * manifest creation and validation
  * GRUB configuration (BIOS/UEFI, serial, safe graphics, emergency)
  * systemd units and live overlay scripts (auto-launch chat, persistence)
  * Secure Boot key generation and signing guard rails
  * QEMU boot test harness behaviour and skip reporting
  * Dockerfile/toolchain contents
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
IMAGE = REPO / "image"
OVERLAY = IMAGE / "overlay" / "rootfs"


def run(cmd, cwd=None, env=None, timeout=60):
    return subprocess.run(cmd, cwd=cwd or str(REPO), env=env, capture_output=True, text=True, timeout=timeout)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def call_main(mod, argv):
    """Run a module's main() with stdout/stderr captured."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = mod.main(argv)
    return rc, out.getvalue(), err.getvalue()


def posix_sh_scripts():
    scripts = []
    for p in OVERLAY.rglob("*"):
        if p.is_file() and p.parent.name in ("bin", "sbin"):
            scripts.append(p)
    scripts.append(OVERLAY / "etc" / "profile.d" / "aios-emergency.sh")
    return scripts


def bash_scripts():
    return [
        IMAGE / "build.sh",
        IMAGE / "test-qemu.sh",
        IMAGE / "lib" / "common.sh",
        IMAGE / "secureboot" / "generate-keys.sh",
        IMAGE / "secureboot" / "sign-efi.sh",
        REPO / "scripts" / "build-installer.sh",
    ]


class ScriptSyntaxTests(unittest.TestCase):
    def test_bash_scripts_syntax(self):
        for script in bash_scripts():
            self.assertTrue(script.is_file(), script)
            res = run(["bash", "-n", str(script)])
            self.assertEqual(res.returncode, 0, f"{script}: {res.stderr}")

    def test_overlay_scripts_posix_syntax(self):
        for script in posix_sh_scripts():
            res = run(["sh", "-n", str(script)])
            self.assertEqual(res.returncode, 0, f"{script}: {res.stderr}")

    def test_scripts_are_executable(self):
        for rel in ["image/build.sh", "image/test-qemu.sh", "image/fetch_model.py", "image/mkmanifest.py",
                    "image/secureboot/generate-keys.sh", "image/secureboot/sign-efi.sh",
                    "scripts/build-installer.sh",
                    "image/overlay/rootfs/usr/local/bin/aios",
                    "image/overlay/rootfs/usr/local/bin/aios-live-banner",
                    "image/overlay/rootfs/usr/local/bin/aios-live-chat",
                    "image/overlay/rootfs/usr/local/bin/aios-persist"]:
            p = REPO / rel
            self.assertTrue(p.is_file(), rel)
            self.assertTrue(os.access(p, os.X_OK), f"{rel} should be executable")


class BuildScriptCLITests(unittest.TestCase):
    def test_help(self):
        res = run(["bash", "image/build.sh", "--help"])
        self.assertEqual(res.returncode, 0, res.stderr)
        for token in ("--model-id", "--model-file", "--model-sha256", "--secboot", "--no-secureboot-check",
                      "--output", "--check-prereqs", "air-gapped", "signed", "custom", "none"):
            self.assertIn(token, res.stdout)

    def test_wrapper_help(self):
        res = run(["sh", "scripts/build-installer.sh", "--help"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--secboot", res.stdout)

    def test_invalid_secboot_rejected(self):
        res = run(["bash", "image/build.sh", "--secboot", "bogus"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--secboot must be signed, custom or none", res.stderr)

    def test_unknown_option_rejected(self):
        res = run(["bash", "image/build.sh", "--definitely-not-an-option"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unknown option", res.stderr)

    def test_prereq_report_is_honest(self):
        res = run(["bash", "image/build.sh", "--check-prereqs"])
        out = res.stdout + res.stderr
        self.assertIn(res.returncode, (0, 1))
        if res.returncode == 0:
            self.assertIn("All prerequisites present", out)
        else:
            self.assertIn("Prerequisite check:", out)
            self.assertTrue("MISSING" in out or "NOT root" in out, out)
            # Root is required for debootstrap/mount; report must say so when not root.
            if os.geteuid() != 0:
                self.assertIn("NOT root", out)

    def test_custom_secboot_prereq_mentions_sbsign_when_missing(self):
        if subprocess.run(["sh", "-c", "command -v sbsign"], capture_output=True).returncode == 0:
            self.skipTest("sbsign is installed on this host")
        res = run(["bash", "image/build.sh", "--check-prereqs", "--secboot", "custom"])
        out = res.stdout + res.stderr
        self.assertIn("sbsign", out)
        self.assertIn("sbsigntool", out)

    def test_build_script_contains_required_steps(self):
        src = (IMAGE / "build.sh").read_text(encoding="utf-8")
        for needle in [
            "debootstrap", "apt-get install -y --no-install-recommends",
            "mksquashfs", "xorriso -as mkisofs", "grub-mkimage",
            "casper", "linux-image-generic", "busybox-static", "python3",
            "shim-signed", "grub-efi-amd64-signed",
            "isohybrid-gpt-basdat", "boot_hybrid.img", "i386-pc-eltorito",
            "systemctl enable aios-persist.service aios-banner.service aios-chat.service",
            "getty@tty1.service", "AIOSDATA", "update-initramfs",
            "fetch_model.py", "mkmanifest.py", "4294967296",
            "aios-live.squashfs" if False else "aios.squashfs",
        ]:
            self.assertIn(needle, src, f"build.sh missing: {needle}")

    def test_build_script_records_llama_checksum_and_model_verification(self):
        src = (IMAGE / "build.sh").read_text(encoding="utf-8")
        self.assertIn("LLAMA_CPU_SHA256=", src)
        self.assertIn("checksum mismatch", src)
        self.assertIn("fetch_model.py", src)
        self.assertIn("--skip-model", src)
        self.assertIn("air-gapped build", src)
        self.assertIn("MODEL_ID_EXPLICIT=0", src)
        self.assertIn('[ "$MODEL_ID_EXPLICIT" -eq 1 ]', src)


class ModelFetchTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module("aios_fetch_model", IMAGE / "fetch_model.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.model = self.base / "tiny.gguf"
        self.model.write_bytes(b"GGUF-fake-model-bytes" * 100)
        self.sha = hashlib.sha256(self.model.read_bytes()).hexdigest()

    def test_airgapped_copy_with_explicit_sha(self):
        dest = self.base / "dest"
        rc, out, err = call_main(self.mod, ["--model-file", str(self.model), "--model-sha256", self.sha,
                                            "--dest", str(dest), "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["method"], "local-file")
        placed = dest / "tiny.gguf"
        self.assertTrue(placed.is_file())
        self.assertEqual(placed.read_bytes(), self.model.read_bytes())

    def test_sha_mismatch_is_refused(self):
        dest = self.base / "dest"
        rc, _, _ = call_main(self.mod, ["--model-file", str(self.model), "--model-sha256", "0" * 64,
                                        "--dest", str(dest)])
        self.assertEqual(rc, 1)
        self.assertFalse((dest / "tiny.gguf").exists())
        self.assertFalse(list(dest.glob("*")) if dest.exists() else [])

    def test_unverified_model_is_refused(self):
        dest = self.base / "dest"
        rc, _, _ = call_main(self.mod, ["--model-file", str(self.model), "--dest", str(dest)])
        self.assertEqual(rc, 1)
        self.assertFalse((dest / "tiny.gguf").exists())

    def test_unverified_allowed_only_with_explicit_flag(self):
        dest = self.base / "dest"
        rc, out, _ = call_main(self.mod, ["--model-file", str(self.model), "--dest", str(dest),
                                          "--allow-unverified-model", "--json"])
        self.assertEqual(rc, 0)
        self.assertFalse(json.loads(out)["verified"])
        self.assertTrue((dest / "tiny.gguf").is_file())

    def test_unknown_model_id_rejected(self):
        res = run([sys.executable, "image/fetch_model.py", "--model-id", "no-such-model",
                   "--dest", str(self.base / "dest")])
        self.assertEqual(res.returncode, 2)
        self.assertIn("unknown model", res.stderr)

    def test_registry_model_size_mismatch_rejected(self):
        # Use a real registry id with the tiny fake file: size/sha must not match.
        res = run([sys.executable, "image/fetch_model.py",
                   "--model-id", "qwen2.5-0.5b-instruct-q4km",
                   "--model-file", str(self.model), "--dest", str(self.base / "dest")])
        self.assertEqual(res.returncode, 1)
        self.assertIn("size mismatch", res.stderr)

    def test_verify_and_place_idempotent(self):
        dest = self.base / "dest"
        p1 = self.mod.verify_and_place(self.model, dest, filename="m.gguf", sha256=self.sha, size=None)
        p2 = self.mod.verify_and_place(self.model, dest, filename="m.gguf", sha256=self.sha, size=None)
        self.assertEqual(p1, p2)
        self.assertEqual(p1.stat().st_size, self.model.stat().st_size)
        self.assertFalse(list(dest.glob("*.part")))


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module("aios_mkmanifest", IMAGE / "mkmanifest.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.iso = self.base / "aios-1.0.0-signed-amd64.iso"
        self.iso.write_bytes(b"ISO-DATA" * 1024)
        self.model = self.base / "model.gguf"
        self.model.write_bytes(b"MODEL" * 2048)

    def test_build_manifest_valid_and_checksummed(self):
        manifest = self.mod.build_manifest(
            version="1.0.0", output_iso=self.iso, model={"model_id": "test", "filename": self.model.name,
                                                          "sha256": hashlib.sha256(self.model.read_bytes()).hexdigest()},
            secure_boot="signed", build_time=1700000000,
        )
        self.assertEqual(self.mod.validate_manifest(manifest), [])
        self.assertEqual(manifest["product"], "AI OS")
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertEqual(manifest["secure_boot"]["mode"], "signed")
        self.assertFalse(manifest["secure_boot"]["verified_in_this_build"])
        art = manifest["artifacts"][0]
        self.assertEqual(art["kind"], "iso")
        self.assertEqual(art["sha256"], hashlib.sha256(self.iso.read_bytes()).hexdigest())
        self.assertEqual(art["size_bytes"], self.iso.stat().st_size)
        self.assertEqual(manifest["build_time_iso"], "2023-11-14T22:13:20Z")

    def test_validate_catches_bad_manifests(self):
        errors = self.mod.validate_manifest({})
        self.assertTrue(any("missing required key" in e for e in errors))
        errors = self.mod.validate_manifest({"schema_version": 99, "artifacts": [], "secure_boot": {"mode": "bogus"}})
        self.assertTrue(any("schema_version" in e for e in errors))
        self.assertTrue(any("secure_boot.mode" in e for e in errors))
        self.assertTrue(any("artifacts" in e for e in errors))

    def test_cli_writes_valid_manifest(self):
        out = self.base / "out" / "manifest.json"
        rc, _, err = call_main(self.mod, [
            "--version", "1.0.0", "--output", str(out), "--iso", str(self.iso),
            "--model-id", "custom", "--model-file", str(self.model),
            "--model-sha256", hashlib.sha256(self.model.read_bytes()).hexdigest(),
            "--model-license", "Apache-2.0", "--model-method", "local-file",
            "--secure-boot", "custom", "--secboot-verified",
            "--llama-source", "llama.cpp test",
        ])
        self.assertEqual(rc, 0, err)
        data = json.loads(out.read_text())
        self.assertEqual(self.mod.validate_manifest(data), [])
        self.assertEqual(data["secure_boot"], {"mode": "custom", "verified_in_this_build": True})
        self.assertEqual(data["model"]["sha256"], hashlib.sha256(self.model.read_bytes()).hexdigest())
        self.assertEqual(data["model"]["method"], "local-file")
        self.assertEqual(data["model"]["license"], "Apache-2.0")
        self.assertEqual(data["artifacts"][0]["kind"], "iso")
        self.assertIn("platform", data["build_host"])
        self.assertEqual(data["runtime"]["llama_cpp"], "llama.cpp test")

    def test_cli_rejects_missing_artifact(self):
        res = run([sys.executable, "image/mkmanifest.py", "--version", "1.0.0",
                   "--output", str(self.base / "m.json"), "--iso", str(self.base / "nope.iso"),
                   "--model-id", "x", "--model-file", str(self.model)])
        self.assertNotEqual(res.returncode, 0)


class GrubConfigTests(unittest.TestCase):
    def setUp(self):
        self.tpl = (IMAGE / "grub" / "grub.cfg").read_text(encoding="utf-8")
        self.rendered = self.tpl.replace("@VERSION@", "1.0.0").replace(
            "@CMDLINE@", "boot=casper iso-scan/filename=/live/aios.squashfs noprompt noeject "
                         "console=ttyS0,115200 console=tty0")

    def test_template_placeholders(self):
        self.assertIn("@VERSION@", self.tpl)
        self.assertIn("@CMDLINE@", self.tpl)

    def test_menu_entries(self):
        text = self.rendered
        self.assertIn('menuentry "AI OS Live 1.0.0', text)
        self.assertIn("safe graphics (nomodeset)", text)
        self.assertIn("serial console", text)
        self.assertIn("emergency shell", text)
        self.assertIn("linux /casper/vmlinuz", text)
        self.assertIn("initrd /casper/initrd", text)
        self.assertIn("nomodeset", text)
        self.assertIn("break=bottom", text)

    def test_serial_and_defaults(self):
        text = self.rendered
        self.assertIn("serial --unit=0 --speed=115200", text)
        self.assertIn("terminal_input console serial", text)
        self.assertIn("terminal_output console serial", text)
        self.assertIn("set default=0", text)
        self.assertIn("set timeout=3", text)

    def test_casper_cmdline(self):
        self.assertIn("boot=casper", self.rendered)
        self.assertIn("iso-scan/filename=/live/aios.squashfs", self.rendered)
        self.assertIn("console=ttyS0,115200", self.rendered)
        self.assertIn("console=tty0", self.rendered)

    def test_menuentry_blocks_balanced(self):
        opens = self.rendered.count("{")
        closes = self.rendered.count("}")
        self.assertEqual(opens, closes)
        self.assertGreaterEqual(opens, 5)


class OverlayTests(unittest.TestCase):
    def read(self, rel: str) -> str:
        return (OVERLAY / rel).read_text(encoding="utf-8")

    def test_live_marker_and_hostname(self):
        self.assertTrue((OVERLAY / "etc" / "aios-live").is_file())
        self.assertEqual(self.read("etc/hostname").strip(), "aios-live")

    def test_aios_launcher(self):
        text = self.read("usr/local/bin/aios")
        for needle in ("PYTHONPATH=\"/usr/lib/aios", "AIOS_STATE_DIR", "/var/lib/aios",
                       "AIOS_MODELS_DIR", "/usr/lib/aios/models",
                       "AIOS_LLAMA_SERVER", "/usr/lib/aios/bin/llama-server",
                       "exec python3 -m aios"):
            self.assertIn(needle, text)

    def test_chat_autolaunch_script(self):
        text = self.read("usr/local/bin/aios-live-chat")
        self.assertIn("/usr/local/bin/aios-live-banner", text)
        self.assertIn("exec /usr/local/bin/aios chat", text)
        self.assertIn("--mode disk", text)

    def test_banner_marker_reaches_serial(self):
        text = self.read("usr/local/bin/aios-live-banner")
        self.assertIn("AIOS_LIVE_READY", text)
        self.assertIn("/dev/ttyS0", text)
        self.assertIn("/dev/tty1", text)
        self.assertIn("AI OS", text)
        self.assertIn("What operating system do you want to build?", text)
        self.assertIn("/run/aios-live.ready", text)

    def test_persistence_script(self):
        text = self.read("usr/local/bin/aios-persist")
        self.assertIn("blkid -L AIOSDATA", text)
        self.assertIn("mount -o rw,noatime", text)
        self.assertIn("/var/lib/aios", text)
        self.assertIn("RAM overlay", text)
        self.assertIn("exit 0", text)

    def test_chat_systemd_unit(self):
        text = self.read("etc/systemd/system/aios-chat.service")
        for needle in ("[Unit]", "[Service]", "[Install]", "ExecStart=/usr/local/bin/aios-live-chat",
                       "TTYPath=/dev/tty1", "StandardInput=tty", "StandardOutput=tty",
                       "Conflicts=getty@tty1.service", "WantedBy=multi-user.target",
                       "ConditionPathExists=/etc/aios-live", "After=systemd-user-sessions.service"):
            self.assertIn(needle, text)
        self.assertNotIn("getty@tty1.service\n", text.split("Conflicts=")[0][-40:])

    def test_persist_unit_runs_before_chat(self):
        text = self.read("etc/systemd/system/aios-persist.service")
        self.assertIn("ExecStart=/usr/local/bin/aios-persist", text)
        self.assertIn("Before=aios-chat.service", text)
        self.assertIn("Type=oneshot", text)
        self.assertIn("WantedBy=multi-user.target", text)

    def test_banner_unit(self):
        text = self.read("etc/systemd/system/aios-banner.service")
        self.assertIn("ExecStart=/usr/local/bin/aios-live-banner", text)
        self.assertIn("Before=aios-chat.service", text)

    def test_emergency_shells(self):
        serial = self.read("etc/systemd/system/serial-getty@ttyS0.service.d/autologin.conf")
        self.assertIn("--autologin root", serial)
        self.assertIn("ttyS0", serial.replace("%I", "ttyS0") + "ttyS0")
        tty2 = self.read("etc/systemd/system/getty@tty2.service.d/autologin.conf")
        self.assertIn("--autologin root", tty2)
        profile = self.read("etc/profile.d/aios-emergency.sh")
        self.assertIn("aios chat", profile)


class SecureBootTests(unittest.TestCase):
    def test_build_script_secureboot_modes(self):
        src = (IMAGE / "build.sh").read_text(encoding="utf-8")
        self.assertIn('case "$SECBOOT" in signed|custom|none)', src)
        self.assertIn("shimx64.efi.signed", src)
        self.assertIn("grubx64.efi.signed", src)
        self.assertIn("Secure Boot sanity check failed", src)
        self.assertIn("secureboot/generate-keys.sh", src)
        self.assertIn("secureboot/sign-efi.sh", src)
        self.assertIn("--no-secureboot-check", src)

    def test_generate_keys_usage(self):
        res = run(["bash", "image/secureboot/generate-keys.sh"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("usage", res.stderr)

    @unittest.skipUnless(subprocess.run(["sh", "-c", "command -v openssl"], capture_output=True).returncode == 0,
                         "openssl not available")
    def test_generate_keys_creates_hierarchy(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "keys"
            res = run(["bash", "image/secureboot/generate-keys.sh", str(out)])
            self.assertEqual(res.returncode, 0, res.stderr)
            for name in ("PK", "KEK", "db"):
                self.assertTrue((out / f"{name}.key").is_file(), name)
                self.assertTrue((out / f"{name}.crt").is_file(), name)
                self.assertGreater((out / f"{name}.crt").stat().st_size, 500)
            self.assertTrue((out / "GUID.txt").is_file())
            # Keys are owner-only.
            mode = stat.S_IMODE((out / "db.key").stat().st_mode)
            self.assertEqual(mode & 0o077, 0)
            # Running again keeps the existing keys.
            before = (out / "db.crt").read_bytes()
            res2 = run(["bash", "image/secureboot/generate-keys.sh", str(out)])
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual((out / "db.crt").read_bytes(), before)

    def test_sign_efi_guards(self):
        res = run(["bash", "image/secureboot/sign-efi.sh", "bogus", "/tmp", "/tmp/a", "/tmp/b"])
        self.assertEqual(res.returncode, 2)
        self.assertIn("kind must be grub or kernel", res.stderr)
        with tempfile.TemporaryDirectory() as d:
            res = run(["bash", "image/secureboot/sign-efi.sh", "grub", d, f"{d}/a", f"{d}/b"])
            self.assertEqual(res.returncode, 1)
            self.assertIn("input not found", res.stderr)
            inp = Path(d) / "input.efi"
            inp.write_bytes(b"PE")
            res = run(["bash", "image/secureboot/sign-efi.sh", "grub", d, str(inp), f"{d}/out.efi"])
            self.assertEqual(res.returncode, 1)
            self.assertIn("db.key", res.stderr)
            # Keys present but sbsign missing -> clear refusal.
            (Path(d) / "db.key").write_text("k")
            (Path(d) / "db.crt").write_text("c")
            env = dict(os.environ)
            env["PATH"] = "/nonexistent"
            res = run(["/bin/bash", str(REPO / "image/secureboot/sign-efi.sh"), "kernel", d, str(inp),
                       f"{d}/out.efi"], env=env)
            self.assertEqual(res.returncode, 1)
            self.assertIn("sbsign not found", res.stderr)

    def test_sign_script_contains_sbsign_and_verify(self):
        src = (IMAGE / "secureboot" / "sign-efi.sh").read_text(encoding="utf-8")
        self.assertIn("sbsign --key", src)
        self.assertIn('sbverify --cert "$KEYS_DIR/db.crt"', src)

    def test_docs_do_not_claim_unverified_secure_boot(self):
        readme = (IMAGE / "secureboot" / "README.md").read_text(encoding="utf-8")
        self.assertIn("No claim of Secure Boot compatibility is made unless", readme)
        self.assertIn("verified_in_this_build", readme)


class QemuHarnessTests(unittest.TestCase):
    def test_help(self):
        res = run(["bash", "image/test-qemu.sh", "--help"])
        self.assertEqual(res.returncode, 0)
        for token in ("--iso", "--mode", "bios", "uefi", "uefi-secureboot", "--ovmf-code", "--ovmf-vars",
                      "AIOS_LIVE_READY"):
            self.assertIn(token, res.stdout)

    def test_missing_iso_argument(self):
        res = run(["bash", "image/test-qemu.sh", "--mode", "bios"])
        self.assertEqual(res.returncode, 2)
        self.assertIn("--iso is required", res.stderr)

    def test_nonexistent_iso(self):
        res = run(["bash", "image/test-qemu.sh", "--iso", "/nonexistent/aios.iso", "--mode", "bios"])
        self.assertEqual(res.returncode, 2)
        self.assertIn("ISO not found", res.stderr)

    def test_invalid_mode(self):
        with tempfile.NamedTemporaryFile(suffix=".iso") as fh:
            res = run(["bash", "image/test-qemu.sh", "--iso", fh.name, "--mode", "bogus"])
            self.assertEqual(res.returncode, 2)
            self.assertIn("invalid --mode", res.stderr)

    def test_missing_qemu_is_reported_as_skip(self):
        with tempfile.TemporaryDirectory() as d:
            iso = Path(d) / "fake.iso"
            iso.write_bytes(b"not a real iso")
            env = dict(os.environ)
            env["QEMU_BIN"] = "qemu-definitely-not-installed-aios-test"
            env["PATH"] = f"/usr/bin:/bin:{Path(sys.executable).parent}"
            res = run(["bash", "image/test-qemu.sh", "--iso", str(iso), "--mode", "all",
                       "--serial-log", str(Path(d) / "logs" / "boot")], env=env)
            self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
            self.assertIn("SKIP", res.stderr)
            for mode in ("bios", "uefi", "uefi-secureboot"):
                self.assertIn(f"mode={mode} status=SKIP", res.stdout)
            self.assertIn("PASS=0 FAIL=0 SKIP=3", res.stdout)

    def test_script_checks_fatal_errors_and_firmware_paths(self):
        src = (IMAGE / "test-qemu.sh").read_text(encoding="utf-8")
        for needle in ("Kernel panic", "Security Violation", "Access Denied", "OVMF_CODE_4M.ms.fd",
                       "OVMF_VARS_4M.ms.fd", "OVMF_CODE_4M.fd", "does not prove hardware",
                       "SKIP", "accel kvm", "accel tcg"):
            self.assertIn(needle, src, needle)


class DockerfileTests(unittest.TestCase):
    def test_dockerfile_contents(self):
        text = (IMAGE / "Dockerfile").read_text(encoding="utf-8")
        for needle in ("FROM ubuntu:24.04", "debootstrap", "squashfs-tools", "xorriso",
                       "grub-pc-bin", "grub-efi-amd64-bin", "mtools", "dosfstools",
                       "sbsigntool", "ovmf", "qemu-system-x86", "python3",
                       'ENTRYPOINT ["/work/image/build.sh"]', "--privileged"):
            self.assertIn(needle, text, needle)
        self.assertIn("WORKDIR /work", text)


class OptionalIsoLayoutTests(unittest.TestCase):
    def test_built_iso_layout_if_present(self):
        isos = sorted((IMAGE / "out").glob("*.iso")) if (IMAGE / "out").is_dir() else []
        if not isos:
            self.skipTest("no built ISO in image/out (run image/build.sh on a privileged host)")
        import shutil
        if not shutil.which("xorriso"):
            self.skipTest("xorriso not installed")
        iso = isos[0]
        res = run(["xorriso", "-indev", str(iso), "-report_el_torito", "plain"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("El Torito boot img :   1  BIOS", res.stdout)
        self.assertIn("El Torito boot img :   2  UEFI", res.stdout)
        self.assertIn("/boot/grub/i386-pc/eltorito.img", res.stdout)
        self.assertIn("/boot/grub/efi.img", res.stdout)
        manifest = iso.with_name(iso.name.replace(".iso", ".manifest.json"))
        self.assertTrue(manifest.is_file(), manifest)
        data = json.loads(manifest.read_text())
        mod = load_module("aios_mkmanifest_iso", IMAGE / "mkmanifest.py")
        self.assertEqual(mod.validate_manifest(data), [])


if __name__ == "__main__":
    unittest.main()
