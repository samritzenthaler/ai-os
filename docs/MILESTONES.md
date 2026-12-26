# Development Milestones

Revision: current repository working tree (2026-12-26). Test counts are from
`python3 -m unittest discover -s tests`: **464 tests, all pass, 1 skipped**.
Build sandbox: x86-64 container, 2 vCPU, 3910 MiB RAM, no root, no
`debootstrap`/`mksquashfs`, no GPU. QEMU 8.2.2, OVMF, GRUB, xorriso and
`sbsign` were extracted from Ubuntu `.deb` packages into `/tmp` for the QEMU
boot-chain tests.

Status keys: **Verified** = automated tests or real execution in this sandbox
confirm it. **Partial** = implementation exists and parts are tested, but a
material part needs root, QEMU, hardware or the network and was not run.
**Not run** = nothing was verified.

## Milestone 0 — Architecture and feasibility

Status: **Verified (design), Partial (measurements)**

- Complete architecture and component boundaries: `docs/ARCHITECTURE.md`.
- Technology selection matrix and ADRs: `docs/TECH_SELECTION.md`,
  `docs/adr/0001`–`0009`.
- Persistence schema, security architecture, approval model, task execution
  model: implemented in `aios/memory.py`, `aios/policy.py`, `aios/tasks.py`,
  `aios/context.py`, `aios/executor.py`.
- Acceptance criteria: `docs/ACCEPTANCE_TESTS.md`.
- 8 GB feasibility: the default bundle is Qwen2.5-3B-Instruct Q4_K_M (2007
  MiB) with an 8192-token runtime context (4096 below 6 GB RAM, 16384 above
  12 GB). This is a reasoned budget, not a measurement on an 8 GB machine.
  The only local model benchmark possible in the sandbox was
  Qwen2.5-0.5B-Instruct on 2 vCPU / 3.9 GiB RAM: 18.9–19.4 completion tokens
  per second (see `docs/BENCHMARKS.md`).
- Exit criteria met: architecture, matrix, schemas and tests defined.

## Milestone 1 — Bootable bootstrap environment

Status: **Partial (boot chain verified in QEMU; full live image not built)**

- `image/`: `build.sh` builds a hybrid BIOS+UEFI ISO from an Ubuntu noble
  live rootfs (`debootstrap` + `casper` + squashfs zstd) with llama.cpp, a
  verified model, the AI OS runtime, GRUB BIOS El Torito and a UEFI FAT ESP,
  `signed` (Ubuntu shim + GRUB), `custom` (`sbsign` keys) or `none` Secure
  Boot, manifest and SHA-256. Overlay: chat auto-start on tty1, tty2 and
  serial emergency shells, `AIOSDATA` persistence, `AIOS_LIVE_READY` banner.
  `image/Dockerfile` gives a reproducible privileged builder;
  `image/test-qemu.sh` runs BIOS/UEFI/Secure Boot boot tests; `image/secureboot/`
  generates keys and signs EFI binaries.
- Verified with `tests/test_image.py` (50 tests, 1 skipped): shell syntax,
  build argument/prerequisite handling, model hash and air-gapped checks,
  manifest validation, GRUB config, systemd units, persistence and banner
  scripts, Secure Boot key generation and signing guards, QEMU harness SKIP
  behaviour, Dockerfile.
- Real QEMU/KVM boot-chain test passed for the sandbox ISO
  (`image/out/aios-1.0.0-sandbox-bootchain-amd64.iso`, 58,556,416 bytes):
  `bios` PASS in 8 s (SeaBIOS), `uefi` PASS in 9 s (OVMF), `uefi-secureboot`
  PASS in 9 s (OVMF Microsoft-enrolled variables; serial log shows "EFI stub:
  UEFI Secure Boot is enabled" and kernel lockdown). The ISO uses the exact
  GRUB module lists, El Torito/efi.img and `xorriso` command from `build.sh`,
  a real signed Ubuntu 6.8.0-31 kernel, BusyBox initramfs and the signed
  shim→GRUB chain. Serial logs: `docs/evidence/qemu/` (BIOS, UEFI, UEFI
  Secure Boot).
- Custom-key signing was run for real (`generate-keys.sh`, `sbsign`,
  `sbverify` on a GRUB EFI binary). Booting with enrolled custom keys was not
  tested.
- Hardware and host software tested: hardware/disk/GPU/Secure Boot detection
  (`tests/test_hardware.py`, 16 tests), UI emergency-shell hints, pinned
  SHA-256 model download, `aios shell` emergency command.
- **Not run**: full `image/build.sh` end to end (needs root, mount;
  debootstrap, mksquashfs), booting the full live image to the AI chat and
  llama inference inside the VM, physical USB boot, physical firmware, Wi-Fi,
  custom-key Secure Boot boot with enrolled keys. The sandbox ISO is a
  boot-chain proof, not a usable installer.
- Remaining: build the full image on a privileged host, verify casper boot
  and chat/inference in QEMU, verify on physical USB/firmware.

## Milestone 2 — Local AI inference

Status: **Verified (CPU, 0.5B model) / Partial (GPU, UI visuals)**

- `llama-server` backend keeps the model loaded and streams chat; live smoke
  test and benchmark passed on CPU (Qwen2.5-0.5B-Instruct Q4_K_M, SHA-256
  verified). `/tokenize`, `/props` context detection, SSE streaming and model
  server lifecycle were exercised.
- GGUF metadata parsing (`aios/gguf.py`) and model registry with sizes and
  pinned SHA-256 for 0.5B/1.5B/3B/7B/14B (`aios/models.py`). Model download
  verification is tested; the 0.5B file was downloaded and hash-checked.
- Auto UI selection, TUI logic, web API and terminal streaming:
  `tests/test_ui.py` (30 tests). The web UI and curses TUI were not visually
  inspected in a real browser or terminal by this document.
- Stronger-model offer with user approval and hot switch: implemented and
  tested with an injected downloader (`tests/test_agent.py`); a real 3B/7B
  download was not run in the sandbox.
- GPU acceleration (`-ngl` auto-detection): code exists; **not run** on GPU
  hardware. 3B, 7B, 14B models were not benchmarked (RAM/disk limits).

## Milestone 3 — Continuous agent runtime

Status: **Verified**

- External persistent memory (SQLite + FTS5), token budgeting with
  conservative estimates and real tokenizer hook, proactive context rotation,
  fresh context reconstruction, requirement preservation, task graph with
  dependencies, attempts and blocking, durable checkpoints, crash recovery,
  continuation after inference failures.
- Evidence: `tests/test_agent.py` (21 tests) and `tests/test_inference_core.py`
  (29 tests). A 55-step tool task with a 4096-token scripted context rotated
  at least 5 times, kept the verbatim original requirement in every prompt,
  used one model load and completed one task in one session. Inference
  failure then resume without user re-entry passed. Crash simulation
  (`BaseException`) preserved state and marked a running destructive command
  `interrupted` without re-running it.
- Remaining: verify with a larger real model on 8 GB hardware; verify very
  long real-world sessions beyond the scripted 55-step run.

## Milestone 4 — Autonomous execution

Status: **Verified (automated) / Partial (live internet)**

- Internet research with untrusted-content isolation, quarantine and SSRF
  blocking; verified downloads need SHA-256 or GPG: `tests/test_research.py`
  (28 tests using a local HTTP server). Live DuckDuckGo HTML search can be
  rate-limited or blocked (`202`); SearXNG is configurable via
  `AIOS_SEARXNG_URL` and an offline official-docs index is the fallback.
- Shell command generation through the model protocol, controlled execution,
  timeouts, output archiving and compression, risk classification, protected
  scope, approvals bound to the exact operation, vague-reply rejection,
  idempotency, interrupt recovery: `tests/test_policy.py` (17),
  `tests/test_executor.py` (24), `tests/test_agent.py`.
- Verification is independent of exit codes: `tests/test_verifier.py` (23)
  and tool/install verification tests.
- Remaining: run real research queries against live official documentation
  and live package repositories from a deployment network; tune for small
  models if needed.

## Milestone 5 — Operating system construction

Status: **Partial**

- Implemented: 60-component catalog (`catalog.py`, 39 tests with compat),
  requirement interpretation and compatibility resolution (`compat.py`),
  partition planning with UEFI/BIOS layouts, LUKS plan, free-space dual-boot
  handling, disk selection safeguards, four bases (debian, arch, fedora,
  independent), stage pipeline, generated files, 83-check verification for a
  gaming plan, updater manifest, estimates labelled as estimates
  (`planner.py`, 64 tests).
- Independent base: the BusyBox rootfs builder ran as an unprivileged user in
  the sandbox against a pinned busybox-static package. Plan in 0.014 s,
  install in 2.46 s, 9/9 verification checks passed (directory rootfs, no
  kernel or bootloader). Tested again with a deterministic scripted agent run
  (two context rotations) through `aios run`.
- Installer engine: stage checkpoints, pause/resume, approval pause, idempotent
  replay, crash recovery that refuses to re-run an interrupted destructive
  stage, verification failures fail the plan (`installer.py`, 18 tests;
  `test_agent.py`).
- **Not run**: real `debootstrap`, `pacstrap`, `dnf --installroot`, `chroot`,
  partitioning, `mkfs`, LUKS, `grub-install`. These need root and a target
  disk; tests use injected runners or directory installs.
- Remaining: run real Debian, Arch, Fedora, and independent installs on a
  privileged test host and in QEMU; verify boots.

## Milestone 6 — Desktop and application construction

Status: **Partial**

- Verified in tests: hardware-aware display selection (X11 vs Wayland),
  i3/Sway/KDE/GNOME/Xfce/Openbox selection, NVIDIA/AMD/Intel/Mesa driver
  selection, proprietary approval entries, Steam/Proton/Wine/Vulkan/multilib/
  GameMode/MangoHud resolution, i3 and NVIDIA Xorg config generation, gaming
  requirements and warnings. A quick plan shows 77 apt packages for the i3
  NVIDIA gaming request (not installed).
- **Not run**: real desktop/gaming package installation, 32-bit runtime,
  proprietary driver installation, real GPU sessions, Proton game tests.
- Remaining: verify on physical NVIDIA and AMD hardware with Secure Boot
  considerations; test Wine/Proton compatibility on a real installation.

## Milestone 7 — Universal updater

Status: **Verified (automated, no AI) / Partial (real package managers)**

- `aios/updater/`: manifest, adapters for apt/pacman/dnf/apk, honest
  capabilities and unsupported reporting, source-built software tracking and
  dependency-triggered rebuilds with real shell commands, tar snapshot and
  rollback round trip, btrfs/zfs command generation, idempotent configuration
  migrations with real `sh`, CLI and text UI, import isolation from AI modules:
  `tests/test_updater.py` (58 tests).
- **Not run**: real `apt-get upgrade`, `pacman -Syu`, `dnf upgrade`,
  `apk upgrade`, real btrfs/zfs snapshots and rollbacks, rebuilding a real
  upstream project.
- Remaining: install into a real generated system and run an upgrade, reboot,
  rollback cycle.

## Milestone 8 — Recovery

Status: **Verified (directory installs) / Partial (real boot repair)**

- `aios/recovery.py`: read-only diagnosis, repair planning, approval-gated
  repairs, confined file/symlink repair, post-repair verification and data
  protection; `tests/test_recovery.py` (31 tests) on deliberately broken
  directory installations. Agent tools `diagnose_system` and `repair_system`
  are covered in `tests/test_agent.py`. Persistent conversation and
  installation history across sessions is provided by SQLite.
- **Not run**: repairing a real unbootable installation from the USB media,
  real `fsck`, real `grub-install`/`update-grub`, hardware compatibility
  diagnosis on failing devices.
- Remaining: test recovery from the booted USB image on a broken VM and
  physical machine.

## Milestone 9 — Release qualification

Status: **Partial**

- Automated regression suite: **464 tests pass, 1 skipped** (28.3 s unittest
  time). The skip is the optional xorriso layout check for a built ISO
  (`xorriso` is not on `PATH` in the sandbox).
- QEMU/KVM boot-chain tests pass for BIOS, UEFI and UEFI Secure Boot on the
  sandbox boot-chain ISO in `image/out/` (logs in `docs/evidence/qemu/`).
- Live local inference benchmark for the smallest tier (CPU only).
- **Not run**: full live installer image build and boot to the AI chat,
  physical hardware tests, custom-key Secure Boot boot with enrolled keys,
  end-to-end generated-system boot and update tests, GPU benchmark.
- Release images are not claimed as verified. The sandbox boot-chain ISO is
  not a release installer. The media build pipeline in `image/` must be built
  with `image/build.sh` on a privileged host and boot-tested before release.

## Summary table

| Milestone | Implemented | Automated tests pass | Real sandbox verification | Remaining blocker |
|---|---|---|---|---|
| 0 Architecture | Yes | n/a | Docs, 0.5B CPU benchmark | 8 GB / 3B measurement |
| 1 Bootstrap media | Yes (`image/`) | 50 image tests + hardware tests | QEMU BIOS/UEFI/Secure Boot boot-chain ISO PASS | Full live image build/boot, physical USB/firmware |
| 2 Local inference | Yes | 30 UI + inference tests | Live 0.5B llama-server | GPU, larger models, visual UI check |
| 3 Continuous runtime | Yes | 50 tests | Scripted 55-step, crash, resume | Real-model long session |
| 4 Autonomous execution | Yes | 69 tests | Real subprocess, local HTTP | Live search reliability |
| 5 OS construction | Yes | 121 tests | Independent rootfs 9/9 checks | Root disk installs, boot |
| 6 Desktop and gaming | Yes | Included above | Plans and configs only | Real desktop/gaming install |
| 7 Universal updater | Yes | 58 tests | Tar snapshot, migrations, source rebuild | Real package manager upgrades |
| 8 Recovery | Yes | 31 + agent tests | Broken directory repair | Real boot repair from USB |
| 9 Release qualification | Partial | 464 tests (1 skipped) | QEMU boot chain, CPU benchmark | Full live image, hardware/boot matrix |
