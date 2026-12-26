# AI OS

AI OS is an autonomous, AI-powered operating system constructor. It is a
minimal bootable Linux environment that runs a local AI agent. The agent
researches, plans, builds, installs, verifies, maintains and repairs Linux
operating systems from natural-language instructions. All inference stays on
the local machine.

**Central principle: Finite model context. Persistent agent memory. Continuous autonomous execution.**

The language model reasons. The orchestrator manages context, memory, task
state, approvals and continuation. A small context window does not end the
session: the orchestrator checkpoints state, archives detail, rebuilds a fresh
context and continues while the model stays loaded.

## What is implemented

| Area | Modules | Verified in this repository |
|---|---|---|
| Continuous agent runtime | `aios/orchestrator.py`, `aios/context.py`, `aios/tasks.py`, `aios/protocol.py` | Automated tests with a deterministic scripted backend: repeated context rotation, requirement preservation, continuation after inference resets, crash recovery, approvals, blocker handling and model upgrade |
| Persistent external memory | `aios/memory.py` | SQLite with WAL, full synchronous commits and FTS5 search |
| Local inference | `aios/inference.py`, `aios/gguf.py`, `aios/tokenizer.py`, `aios/models.py` | Live `llama-server` smoke test and benchmark with Qwen2.5-0.5B-Instruct; GGUF metadata parsing; pinned SHA-256 model downloads |
| Controlled execution | `aios/executor.py`, `aios/policy.py` | Real subprocess tests: timeout, output archive and compression, approval binding, vague-reply rejection, scope protection, idempotency |
| Internet research | `aios/research.py` | Local HTTP server tests: untrusted-content wrapping, quarantine, SSRF blocking, verified downloads |
| OS construction | `aios/hardware.py`, `aios/catalog.py`, `aios/compat.py`, `aios/planner.py`, `aios/installer.py`, `aios/verifier.py` | 60-component catalog; plans for Debian, Arch, Fedora and independent bases; stage checkpoints; verification. The independent BusyBox base was constructed into a directory and verified 9/9 in the build sandbox |
| Recovery | `aios/recovery.py` | Diagnosis and repair of deliberately broken directory installations |
| Universal updater | `aios/updater/` | Package-manager adapters, source-built tracking and rebuilds, tar snapshots with rollback, configuration migrations; runs without any AI model |
| Interfaces | `aios/ui/` | Curses TUI, minimal local web chat and plain terminal fallback |
| CLI | `aios/__main__.py` | `chat`, `web`, `run`, `status`, `sessions`, `models`, `scan`, `plan`, `recover`, `updater`, `selfcheck`, `benchmark`, `shell` (emergency), `version` |
| Installer media | `image/`, `scripts/build-installer.sh` | Build pipeline and live overlay: Ubuntu live rootfs, hybrid BIOS/UEFI GRUB ISO, signed shim or custom Secure Boot keys, chat auto-start on tty1, `AIOSDATA` persistence, QEMU harness. 50 image tests pass. A sandbox boot-chain ISO boots under QEMU/KVM in BIOS, UEFI and UEFI Secure Boot (logs in `docs/evidence/qemu/`) |

Installer media pipeline: [image/](image/) and
[image/README.md](image/README.md). `image/build.sh` builds a hybrid
BIOS+UEFI ISO from an Ubuntu live rootfs with `casper`, a squashfs overlay,
llama.cpp, a verified model, the AI OS runtime and signed or custom Secure
Boot keys. The overlay starts the chat on tty1 and provides tty2/serial
emergency shells.

Verified in this sandbox: 50 image tests pass, and the sandbox boot-chain ISO
at `image/out/aios-1.0.0-sandbox-bootchain-amd64.iso` (58,556,416 bytes,
SHA-256 `67d73c19...a579`) boots in QEMU/KVM under SeaBIOS, OVMF UEFI and OVMF
UEFI Secure Boot in 8–9 s each (serial logs in `docs/evidence/qemu/`). That
image contains a real signed Ubuntu kernel, BusyBox initramfs and the signed
shim/GRUB chain; it prints `AIOS_LIVE_READY` and the AI OS banner. It does
**not** contain the live rootfs, AI runtime, llama.cpp or a model.

The full live image build (`debootstrap`, `squashfs`, model, inference runtime)
and booting it to the chat were not run in this sandbox. See
[Limitations](#honest-limitations) below.

## Quick start

Requirements: Linux x86-64, Python 3.11 or newer, `unittest` (standard
library). Optional: `llama-server` from llama.cpp, `gpg`, `dpkg-deb`, `curl`.

```sh
# 1. Check the environment
python3 -m aios selfcheck

# 2. Install a local model (auto selects the strongest tier that fits RAM)
python3 -m aios models list
python3 -m aios models download auto

# 3. Start a session (auto-selects TUI, web or terminal UI)
python3 -m aios chat

# Or serve the minimal local web chat
python3 -m aios web --host 127.0.0.1 --port 8080

# One non-interactive turn
python3 -m aios run "Build a lightweight Linux gaming system using i3, NVIDIA drivers, Steam, Proton, and minimal background services."

# Print a plan without executing it
python3 -m aios plan "Build a minimal command-line system called MiniOS" --mode rootfs --target-root /mnt/aios-target

# Inspect persistent state, diagnose an existing system, manage models
python3 -m aios status
python3 -m aios recover --target-root /mnt/target
python3 -m aios benchmark --model qwen2.5-3b-instruct-q4km

# Emergency recovery shell (the chat is the normal interface)
python3 -m aios shell -c "lsblk"

# Universal updater on the generated system (no AI model needed)
aios-updater status
aios-updater update
```

Install as commands with `pip install -e .`, which provides `aios` and
`aios-updater`. Without installing, use `python3 -m aios` and
`python3 -m aios.updater.cli`.

Environment variables: `AIOS_STATE_DIR`, `AIOS_MEMORY_DB`, `AIOS_MODELS_DIR`,
`AIOS_MODEL`, `AIOS_LLAMA_SERVER`, `AIOS_LLAMA_DIR`, `AIOS_LLAMA_URL`,
`AIOS_CTX_SIZE`, `AIOS_SEARXNG_URL`, `AIOS_BUSYBOX`. See
[docs/OPERATIONS.md](docs/OPERATIONS.md).

## Repository layout

```
aios/                 platform source (Python standard library only)
  memory.py           persistent SQLite + FTS5 memory
  tasks.py            dependency-aware task graph
  context.py          token budget, context assembly, proactive rotation
  inference.py        llama-server backend, one-shot fallback, scripted test backend
  models.py           model registry, hardware fit, verified downloads
  gguf.py, tokenizer.py
  protocol.py, prompts.py, orchestrator.py
  executor.py, policy.py
  research.py
  hardware.py, catalog.py, compat.py, planner.py, installer.py, verifier.py, recovery.py
  updater/            standalone universal maintenance utility
  ui/                 terminal, curses TUI and local web chat
  __main__.py         CLI entry point
image/                installer media build pipeline, overlay, Secure Boot scripts, QEMU harness
  out/                sandbox boot-chain ISO, SHA-256 and manifest (not a full installer)
tests/                automated unittest suite
docs/                 architecture, selection matrix, milestones, tests, security, benchmarks, operations, ADRs
scripts/              helper scripts
pyproject.toml        package metadata and console scripts
```

## Testing

```sh
python3 -m unittest discover -s tests
```

Current result in the build sandbox: **464 tests, all pass, 1 skipped**.
`unittest` reports 28.3 s. The same suite runs in CI on Python 3.11 and 3.12
(`.github/workflows/ci.yml`); `make test` and `scripts/run-tests.sh` run it
locally. The skipped test is the optional xorriso layout
check for a built ISO (`xorriso` is not installed on `PATH` in the sandbox).
Tests use real SQLite databases, real subprocesses, real archives, a local
HTTP server and a deterministic scripted model backend for orchestration
flows. Per-module counts:

| Test module | Tests | Covers |
|---|---:|---|
| `tests/test_agent.py` | 21 | Continuous runtime, context rotation, crash recovery, approvals, installation, research isolation, model upgrade |
| `tests/test_catalog.py` | 39 | Catalog validation, compatibility resolution, hardware fit |
| `tests/test_executor.py` | 24 | Command execution, compression, timeout, approvals, idempotency |
| `tests/test_hardware.py` | 16 | Hardware and disk inspection |
| `tests/test_inference_core.py` | 29 | GGUF parser, tokenizer, model registry, protocol parser, task graph, context manager |
| `tests/test_installer.py` | 18 | Stage execution, checkpoints, pause/resume, crash recovery, verification |
| `tests/test_planner.py` | 64 | Partitioning, stages, generated files, checks, estimates, dual-boot safeguards |
| `tests/test_policy.py` | 17 | Risk classification, natural-language approvals, scope protection |
| `tests/test_recovery.py` | 31 | Offline diagnosis, repair planning, approval-gated repairs, data protection |
| `tests/test_research.py` | 28 | Untrusted-content isolation, SSRF protection, verified downloads |
| `tests/test_ui.py` | 30 | UI selection, terminal streaming, TUI state logic, web API |
| `tests/test_updater.py` | 58 | Manifest, adapters, snapshots, rollback, source rebuilds, migrations, CLI |
| `tests/test_verifier.py` | 23 | All verification check types |
| `tests/test_image.py` | 50 | Media build scripts, model verification, manifest, GRUB, overlay, Secure Boot scripts, QEMU harness |
| `tests/test_cli.py` | 16 | CLI subcommands, approvals over CLI, real orchestrator behind web API, independent rootfs install |

See [docs/ACCEPTANCE_TESTS.md](docs/ACCEPTANCE_TESTS.md) for the mapping of
the 30 specification acceptance tests to tests and current status (17 pass,
11 partial, 2 not run). The full live installer image booting into the chat,
physical hardware, GPU acceleration and real root-only package-manager
installs are listed as not verified or partially verified there.

## Honest limitations

These items are implemented in code but were **not** exercised end to end in
the build sandbox (no root, no `debootstrap`/`mksquashfs`, 2 vCPU, about
3.9 GiB RAM, no GPU):

- Real disk installation: partitioning, `mkfs`, LUKS, `debootstrap`,
  `pacstrap`, `dnf --installroot`, `chroot`, `grub-install`. Plans, command
  generation and verification logic are tested; the privileged commands were
  not run.
- The full live AI OS image (`image/build.sh` end to end) and booting it to
  the tty1 chat with llama.cpp inference inside the VM. Only the hybrid
  boot-chain ISO in `image/out/` was booted in QEMU (BIOS, UEFI, UEFI Secure
  Boot all pass), and that image has no live rootfs or AI model.
- Physical hardware: USB boot, real BIOS/UEFI/Secure Boot firmware, Wi-Fi,
  custom-key Secure Boot with enrolled keys (key generation and `sbverify`
  signing were tested; booting with enrolled keys was not).
- GPU acceleration (`-ngl` auto-detection for CUDA, ROCm, Vulkan). The
  benchmark machine is CPU-only.
- Models larger than Qwen2.5-0.5B-Instruct. The 1.5B, 3B, 7B and 14B tiers
  are registered with verified sizes and SHA-256 digests but were not
  benchmarked here.
- Real `apt`/`pacman`/`dnf`/`apk` upgrades, real `btrfs`/`zfs` snapshots, and
  booting a repaired system. Adapters, command generation, tar snapshot and
  rollback, migrations and repairs were tested with injected runners and real
  directory installations.
- Live web search depends on the chosen backend. Configure a SearXNG instance
  with `AIOS_SEARXNG_URL`; an offline index of official documentation is the
  fallback.
- The TUI was verified through pure state/rendering unit tests and a curses
  smoke import, not by viewing the screen in a real terminal.

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Technology selection matrix](docs/TECH_SELECTION.md)
- [Milestones and status](docs/MILESTONES.md)
- [Acceptance tests](docs/ACCEPTANCE_TESTS.md)
- [Security](docs/SECURITY.md)
- [Benchmarks](docs/BENCHMARKS.md)
- [Operations guide](docs/OPERATIONS.md)
- [Installer media guide](image/README.md)
- [Architecture decision records](docs/adr/)
- QEMU boot evidence: [BIOS](docs/evidence/qemu/bios.log),
  [UEFI](docs/evidence/qemu/uefi.log),
  [UEFI Secure Boot](docs/evidence/qemu/uefi-secureboot.log)

Licence: MIT.
