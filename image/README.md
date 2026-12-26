# AI OS installation media

`image/build.sh` builds the AI OS bootable installation media: a minimal live
Linux environment (Ubuntu noble base, casper read-only squashfs + tmpfs
overlay) that boots on Legacy BIOS and UEFI from one hybrid ISO, starts the
local AI agent chat automatically on tty1, and includes the inference engine
and a verified local model.

The media is separate from the operating system the agent builds.  The media
itself is not updated in place; obtain a new release image instead.

## Contents of the live environment

| Component | Implementation |
| --- | --- |
| Kernel | Ubuntu `linux-image-generic` (signed on Ubuntu; required for Secure Boot) |
| Init / live root | systemd + `casper` (squashfs lower layer + tmpfs overlay) |
| Bootloader | GRUB 2.12: BIOS El Torito (`i386-pc-eltorito`) + UEFI FAT ESP image, hybrid isohybrid/gpt for USB |
| Userspace | Ubuntu base, `python3`, networking (`NetworkManager`, `wpasupplicant`, `iw`, `isc-dhcp-client`), `ca-certificates`, diagnostic and disk tools (`e2fsprogs`, `dosfstools`, `gdisk`, `parted`, `pciutils`, `usbutils`) |
| Emergency shell | BusyBox static + root shells on tty2 (Ctrl+Alt+F2) and serial console |
| Inference | llama.cpp `b13718` release (`llama-server` + shared libraries) in `/usr/lib/aios/llama`, wrapper `/usr/lib/aios/bin/llama-server` |
| Model | default `qwen2.5-3b-instruct-q4km` (Q4_K_M, 2.1 GB, Apache-2.0, SHA-256 pinned in `aios/models.py`), verified before it is placed in the image |
| Agent runtime | the `aios` Python package in `/usr/lib/aios/aios`, launcher `/usr/local/bin/aios` |
| Live services | `aios-persist.service` → `aios-banner.service` → `aios-chat.service` (auto-starts `aios chat` on tty1) |
| Persistence | optional partition labelled `AIOSDATA` is mounted at `/var/lib/aios`; without it, state lives in the RAM overlay |

The live root is a read-only squashfs with a tmpfs overlay (casper), so
bootstrap components cannot be modified persistently by accident.  Kernel
updates are not part of the media workflow.

## Layout produced

```
aios-<version>-<secboot>-amd64.iso          hybrid BIOS + UEFI ISO (dd to USB)
aios-<version>-<secboot>-amd64.iso.sha256   checksum
aios-<version>-<secboot>-amd64.manifest.json build manifest (sizes, hashes, model, packages, host)
keys/                                       public Secure Boot keys (custom mode only)
```

ISO contents: `/casper/vmlinuz`, `/casper/initrd`, `/live/aios.squashfs`,
`/boot/grub/grub.cfg`, `/EFI/BOOT/{BOOTX64.EFI,grubx64.efi,grub.cfg}`,
`/boot/grub/efi.img` (FAT ESP image), `/boot/grub/i386-pc/eltorito.img`.

## Build on a privileged host

Requirements: Debian or Ubuntu host, root, and:

```sh
sudo apt-get install -y debootstrap squashfs-tools xorriso grub-common grub2-common \
    grub-pc-bin grub-efi-amd64-bin mtools dosfstools sbsigntool efitools ovmf \
    qemu-system-x86 python3 ca-certificates curl rsync xz-utils zstd openssl
# optional for custom Secure Boot keys:
sudo apt-get install -y efitools
```

Check prerequisites without building:

```sh
image/build.sh --check-prereqs
```

Build the default signed image (bundled Qwen2.5-3B-Instruct Q4_K_M model):

```sh
sudo image/build.sh --model-id qwen2.5-3b-instruct-q4km --secboot signed --output image/out
```

Air-gapped build from a local model file (SHA-256 verified against the
registry when `--model-id` is given, or against `--model-sha256` otherwise):

```sh
sudo image/build.sh --model-file /media/models/qwen2.5-3b-instruct-q4_k_m.gguf \
    --model-id qwen2.5-3b-instruct-q4km --secboot signed --output image/out
```

Custom Secure Boot keys (generated if missing, used to sign GRUB and the
kernel; public keys copied to `image/out/keys/`):

```sh
sudo image/build.sh --secboot custom --keys-dir /root/aios-secboot-keys --output image/out
```

Other options: `--version`, `--suite` (Ubuntu suite, default `noble`),
`--mirror`, `--llama-flavor cpu|vulkan|cuda`, `--llama-tarball PATH`,
`--skip-model`, `--extra-cmdline`, `--work-dir`, `--keep-work`,
`--iso-label`, `--allow-unverified-model` (not recommended),
`--no-secureboot-check` (skip the staged signed-binary check only; it does not
make unsigned firmware accept the media).  Run `image/build.sh --help` for the
full list and `scripts/build-installer.sh` as a wrapper.

The CPU llama.cpp tarball checksum is pinned in `image/build.sh`
(`LLAMA_CPU_SHA256`).  For the `vulkan` and `cuda` flavors no upstream checksum
is pinned in this repository; the measured SHA-256 is recorded in the manifest
and a warning is printed.  Set `AIOS_LLAMA_SHA256` to enforce your own pin.

Size target: the image should stay below 4 GiB.  With the default 3B model the
estimate is roughly 2.5–3.3 GiB (not measured here; the build prints the real
size and warns when the ISO exceeds 4 GiB).  Smaller tiers (`--model-id
qwen2.5-1.5b-instruct-q4km`, `qwen2.5-0.5b-instruct-q4km`) or `--skip-model`
reduce the size at the cost of agent capability.

### Reproducible builder container

```sh
docker build -t aios-image-builder image/
docker run --rm --privileged -v "$PWD":/work aios-image-builder \
    --model-id qwen2.5-3b-instruct-q4km --secboot signed --output /work/image/out
```

The container needs `--privileged` because debootstrap, chroot and mount are
used during the build.  It is a builder toolchain, not a way to run AI OS.

## Flashing and booting

```sh
sha256sum -c image/out/aios-1.0.0-signed-amd64.iso.sha256
sudo dd if=image/out/aios-1.0.0-signed-amd64.iso of=/dev/sdX bs=4M status=progress oflag=sync
sync
```

Choose the USB device carefully; `dd` destroys its current contents.  Boot the
target computer from the USB device:

* **UEFI:** select the USB device or its "Ubuntu"/"shim" entry in the firmware
  boot menu.  Secure Boot can stay enabled for `--secboot signed`; for
  `--secboot none` disable Secure Boot; for `--secboot custom` enroll the keys
  first (see `image/secureboot/README.md`).
* **Legacy BIOS:** select the USB device.  GRUB starts automatically after 3
  seconds and the default entry boots the live environment.

On boot the screen switches to the AI OS chat on tty1 (the agent starts
automatically and asks what operating system to build).  Emergency shells:
tty2 (`Ctrl+Alt+F2`, root autologin) and the serial console (`ttyS0`,
115200 baud).  From any shell run `aios chat`.  Remote/headless use:
`console=ttyS0,115200` is on the kernel command line.

### Persistent state (optional)

State (SQLite memory, logs, active session) defaults to `/var/lib/aios`.  To
keep conversation history and installation state across reboots, provide a
partition labelled `AIOSDATA`:

* **Separate drive** (simplest, recommended for first use):
  `sudo mkfs.ext4 -L AIOSDATA /dev/sdY1` (this erases that partition).
* **Same USB stick** larger than the ISO: after flashing, add a partition in
  the free space after the ISO (for example with `gdisk`), set its name
  `AIOSDATA`, and format it with `mkfs.ext4 -L AIOSDATA`.  Keep a backup of
  the stick; partition edits can corrupt the ISO layout if done incorrectly.

`aios-persist.service` finds the partition with `blkid -L AIOSDATA` and mounts
it on `/var/lib/aios` (rw, noatime) before the chat service starts.  When no
such partition exists, the service logs that state will not survive poweroff
and uses the RAM overlay.  Persistence is not a copy of the image; the live
root stays read-only.

## Wi-Fi and networking

Ethernet is configured automatically by NetworkManager/DHCP.  Wi-Fi hardware
firmware (`linux-firmware`, `iwlwifi`, etc.) and `NetworkManager` +
`wpasupplicant` + `iw` are included.  Wi-Fi can be configured conversationally
with the agent (`nmcli device wifi list`, `nmcli device wifi connect ...` run
through the execution controller) or manually in the emergency shell.

## QEMU boot tests

`image/test-qemu.sh` boots the ISO with QEMU and checks a serial-log marker
(`AIOS_LIVE_READY`, printed by `aios-live-banner` on the live system):

```sh
image/test-qemu.sh --iso image/out/aios-1.0.0-signed-amd64.iso --mode all
image/test-qemu.sh --iso image/out/aios-1.0.0-signed-amd64.iso --mode uefi-secureboot
```

Modes: `bios` (SeaBIOS, `-machine q35`), `uefi` (OVMF), `uefi-secureboot`
(OVMF Microsoft-enrolled variables).  Options `--ovmf-code/--ovmf-vars` point
at OVMF firmware files on hosts where they are not in `/usr/share/OVMF`;
`--custom-keys DIR` is only a reminder to pass pre-enrolled variables.
`--accel auto` uses KVM when `/dev/kvm` is usable and falls back to TCG
(slower).  Exit codes: `0` all selected modes passed, `1` a failure, `2` usage
error, `3` skipped (missing qemu/OVMF/KVM; skips are reported as
`status=SKIP`, never silently passed).  A PASS proves the serial marker
appeared and no kernel panic/Secure Boot violation was logged in that VM; it
does not prove physical-hardware compatibility.

## Secure Boot

See `image/secureboot/README.md`.  Summary:

| Mode | Chain | Built | Verified |
| --- | --- | --- | --- |
| `signed` (default) | Ubuntu signed `shim` → Canonical signed GRUB → Ubuntu signed kernel | yes | boot-verified in QEMU OVMF Secure Boot (see below) for the sandbox boot-chain image; full live build not executed here |
| `custom` | own PK/KEK/db → `sbsign` signed GRUB → `sbsign` signed kernel | yes | key generation + sbsign/sbverify of a GRUB EFI binary verified; booting with enrolled custom keys **not verified** (no OVMF variable enrollment performed) |
| `none` | unsigned GRUB | yes | boot-verified in BIOS and UEFI; Secure Boot must be disabled |

No Secure Boot compatibility is claimed unless the corresponding test has
actually passed.

## Verification status (2026-12-26)

Development sandbox: unprivileged x86-64 Ubuntu 24.04 container without root,
debootstrap, mksquashfs or VirtualBox/Docker.  QEMU 8.2.2+ds, OVMF 2024.02 and
GRUB 2.12 were extracted from Ubuntu noble `.deb` packages into `/tmp`, and
`/dev/kvm` was usable.  What was actually run:

1. **Unit/static tests — PASS.** `python3 -m unittest tests.test_image` → 50
   tests, OK (1 skipped: optional built-ISO layout check).  Covers shell syntax
   of every script, `build.sh` help/prerequisite/argument handling, model
   verification (air-gapped copy, SHA mismatch refusal, missing verification
   refusal, registry size enforcement), manifest creation/validation, GRUB
   template, systemd units, persistence and banner scripts, Secure Boot key
   generation (`generate-keys.sh` with openssl), signing guards, QEMU harness
   SKIP behaviour, and Dockerfile contents.
2. **Custom signing flow — PASS (not booted).** `generate-keys.sh` produced
   PK/KEK/db key+cert; `build_unsigned_grub` module list built a 901,120-byte
   `grubx64.efi`; `sign-efi.sh grub` produced a 902,744-byte signed binary
   verified with `sbverify` against `db.crt`.  Secure Boot boot with enrolled
   custom keys was not tested.
3. **Hybrid ISO boot chain — PASS in QEMU/KVM for BIOS, UEFI and UEFI Secure
   Boot.** The verified sandbox ISO is kept at
   `image/out/aios-1.0.0-sandbox-bootchain-amd64.iso` (with `.sha256` and
   `.manifest.json`); serial logs are in `docs/evidence/qemu/`. A
   58,556,416-byte sandbox ISO was assembled with the exact GRUB EFI
   setup, `grub-mkimage` module lists, El Torito/efi.img command and `xorriso`
   command from `image/build.sh`.  Because debootstrap/chroot are unavailable
   in the sandbox, the ISO payload was *not* the full casper Ubuntu rootfs: it
   contained the real Ubuntu 6.8.0-31 signed kernel plus a BusyBox initramfs
   that prints `AIOS_LIVE_READY` and the AI OS banner, and the signed shim +
   signed GRUB extracted from `shim-signed` and `grub-efi-amd64-signed`.
   `image/test-qemu.sh` results (marker seen, no panic):
   * `bios` PASS after 9 s (KVM, SeaBIOS)
   * `uefi` PASS after 11 s (OVMF_CODE_4M.fd / OVMF_VARS_4M.fd)
   * `uefi-secureboot` PASS after 10 s (OVMF_CODE_4M.ms.fd /
     OVMF_VARS_4M.ms.fd; serial log contains "EFI stub: UEFI Secure Boot is
     enabled", "Kernel is locked down from EFI Secure Boot mode" and the
     Canonical Secure Boot signing certificates)
   This validates the GRUB configuration, El Torito BIOS entry, ESP/UEFI
   entry, signed shim→GRUB chain, kernel/initrd loading, template rendering
   and `test-qemu.sh` itself.  It does **not** validate casper boot, systemd
   services, the live AI runtime or llama inference inside the VM.
4. **Full image build (`build.sh` end-to-end with debootstrap, casper,
   llama.cpp, model, squashfs) — NOT RUN** in this sandbox (requires root,
   mount, debootstrap and ~5 GB of toolchain/downloads).  Run it on a
   privileged Ubuntu host or with `image/Dockerfile`.
5. **Not verified anywhere yet:** full casper live boot to tty1 AI chat,
   local inference inside the live environment, physical USB boot, physical
   BIOS/UEFI/Secure Boot firmware, custom-key Secure Boot boot, hardware
   Wi-Fi/firmware.  Measure and confirm these on the target hardware before a
   release.

## Known limitations

* The live rootfs is Ubuntu-based (`casper`); the build host may be Debian or
  Ubuntu.  Debian suites are not supported by the casper live layout without
  changing the initramfs mechanism.
* Secure Boot `signed` relies on Ubuntu-maintained signed `shim` and GRUB,
  which embed Canonical certificates and fetch updates through normal package
  updates in the live rootfs.  If Ubuntu rotates/revokes a signing chain, a
  fresh image build is required.
* The default model is 2.1 GB; full images with it are close to the 4 GiB
  target depending on package versions.  Use the 1.5B tier or `--skip-model`
  if size matters more than reasoning quality.
* Building requires network access for Ubuntu packages, llama.cpp (unless
  `--llama-tarball`) and the model (unless `--model-file`).  Nothing is sent
  to an AI cloud service.
* The media has no in-place updater; flash a new image to update AI OS.
