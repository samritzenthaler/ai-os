# Acceptance Tests

Specification acceptance tests are mapped below to implementing modules and
automated tests. Status meanings:

- **PASS** — automated tests pass with real execution in the sandbox.
- **PARTIAL** — the logic is implemented and automated tests pass, but a
  material part (booting, root-only installs, hardware, real package
  managers) was not run.
- **NOT RUN** — no verification was possible in this sandbox.

Test methodology:

- Orchestration tests use `ScriptedBackend` (deterministic, records every
  prompt) with real SQLite memory, real subprocess execution, real files and
  real verification. Rotations, crash recovery, approvals and continuation
  are therefore exercised without a live model.
- Policy, executor, research, verifier, updater and recovery tests use real
  files, real shells, real tar and local HTTP servers; privileged operations
  use injected runners.
- Live inference is verified separately with real `llama-server` and
  Qwen2.5-0.5B-Instruct on CPU (`docs/BENCHMARKS.md`). The full test suite
  does not require a model download.
- Image tests (`tests/test_image.py`, 50 tests) check build scripts, overlay
  units, model verification, manifest, Secure Boot scripts and the QEMU
  harness. Boot tests 1–3 were run separately with `image/test-qemu.sh` against
  the sandbox boot-chain ISO in `image/out/`; serial logs are in
  `docs/evidence/qemu/`.
- Per-file counts: `test_agent` 21, `test_catalog` 39, `test_cli` 16,
  `test_executor` 24, `test_hardware` 16, `test_image` 50,
  `test_inference_core` 29, `test_installer` 18, `test_planner` 64,
  `test_policy` 17, `test_recovery` 31, `test_research` 28, `test_ui` 30,
  `test_updater` 58, `test_verifier` 23. Total **464**, all pass, 1 skipped
  (optional xorriso layout check for a built ISO; xorriso is not on `PATH`).

| # | Specification test | Implementing modules | Verification | Status |
|---:|---|---|---|---|
| 1 | BIOS boot into AI chat | `image/`, `aios/ui/`, `aios/orchestrator.py` | QEMU/KVM SeaBIOS boot of the sandbox boot-chain ISO PASS in 8 s: signed kernel + BusyBox initramfs print `AIOS_LIVE_READY` and the AI OS banner (`docs/evidence/qemu/bios.log`). Chat auto-start and chat logic are tested in `test_ui`/`test_cli`, but the full live image with the chat was not built or booted | PARTIAL |
| 2 | UEFI boot into AI chat | `image/`, `aios/hardware.py`, `aios/ui/` | QEMU/KVM OVMF UEFI boot of the sandbox boot-chain ISO PASS in 9 s (`docs/evidence/qemu/uefi.log`). UEFI detection is tested; the full live image with the chat was not booted | PARTIAL |
| 3 | Supported Secure Boot configurations | `image/secureboot/`, `aios/planner.py` | Signed chain boot-verified under OVMF Secure Boot (Microsoft-enrolled variables): serial log shows "EFI stub: UEFI Secure Boot is enabled" and kernel lockdown (`docs/evidence/qemu/uefi-secureboot.log`), PASS in 9 s. Custom keys generated and signed GRUB verified with `sbverify`; booting with enrolled custom keys and the full live image were not tested. Planner emits Secure Boot warnings and mokutil notes | PARTIAL |
| 4 | Local inference without cloud services | `aios/inference.py`, `aios/models.py`, `aios/gguf.py` | Live local `llama-server` run on CPU; backend has no cloud path; `test_inference_core` (29) checks backend selection, GGUF metadata, tokenizer, streaming, reload counting | PASS |
| 5 | CPU inference on an 8 GB RAM configuration | `aios/inference.py`, `aios/models.py` | CPU-only inference measured on 2 vCPU / 3.9 GiB with 0.5B: 18.9–19.4 tok/s; an 8 GB machine with the default 3B model was not available | PARTIAL |
| 6 | Compatible GPU acceleration | `aios/inference.py` (`detect_acceleration`, `-ngl`) | Detection code exists; no GPU in sandbox; not tested on CUDA/ROCm/Vulkan hardware | NOT RUN |
| 7 | Automatic context rotation | `aios/context.py`, `aios/orchestrator.py` | `test_agent.test_long_task_exceeds_context_window_many_times`; `test_inference_core.ContextManagerTests` (rotation archives, checkpoints, fresh reconstruction, tiny trigger) | PASS |
| 8 | Long-running tasks exceeding the model context window repeatedly | `aios/orchestrator.py`, `aios/context.py`, `aios/tasks.py` | 55-step tool task with 4096-token context and 55+ steps: at least 5 rotations, 58 inference calls, task completed, every prompt inside budget | PASS |
| 9 | Preservation of initial user requirements across context rotations | `aios/memory.py`, `aios/context.py` | Verbatim requirement asserted in every inference prompt and in every rotation checkpoint | PASS |
| 10 | Automatic continuation following inference session resets | `aios/orchestrator.py` | `test_inference_session_reset_continues_without_user_reentry`: three failed retries return `inference_failed`, state saved, a new backend/session continues the same task without user re-entry | PASS |
| 11 | Recovery after agent process crashes | `aios/orchestrator.py`, `aios/executor.py`, `aios/installer.py` | Hard `BaseException` crash mid-run; new agent resumes; running destructive command marked `interrupted`, never re-executed; completed command not repeated; interrupted install recovered from checkpoint | PASS |
| 12 | Persistent task and memory recovery | `aios/memory.py`, `aios/tasks.py` | Attempts, requirements, messages, checkpoints and task statuses asserted after crash and across new agent instances; FTS retrieval tested | PASS |
| 13 | Correct handling of oversized command output | `aios/executor.py`, `aios/context.py` | ~300 KB stdout + stderr: observation under 2600 chars, errors extracted, full log archived and readable with `read_log`, context stays small (`test_agent.test_oversized_command_output_is_archived_and_compressed`, `test_executor`) | PASS |
| 14 | Internet research with untrusted-content isolation | `aios/research.py`, `aios/orchestrator.py` | Local HTTP server tests (28): injection flags, escaped `<untrusted_content>` sentinel, quarantined instructions, SSRF blocking, refusal of unverified downloads; agent tool test | PASS |
| 15 | Verified command execution | `aios/verifier.py`, `aios/installer.py`, `aios/executor.py` | 23 verifier tests plus installer/agent tests: exit 0 is not proof; verifier verdict recorded separately; broken roots fail verification | PASS |
| 16 | Sensitive-operation approval enforcement | `aios/policy.py`, `aios/executor.py`, `aios/orchestrator.py` | 41 policy/executor tests plus agent approval flow: destructive/proprietary need approval, bound to exact command+target+class, single-use, TTL, vague replies not granted, denial cancels, out-of-scope denied | PASS |
| 17 | Construction of a minimal command-line Linux system | `aios/planner.py`, `aios/installer.py`, `aios/verifier.py` | Directory rootfs build: minimal test plan in `test_agent`; independent BusyBox base built for real in sandbox (9/9 checks). Not booted, no kernel | PARTIAL |
| 18 | Construction of an existing Linux distribution | `aios/planner.py`, `aios/installer.py`, `aios/catalog.py`, `aios/compat.py` | Debian/Arch/Fedora plans, packages, stages, checks and generated configs tested (64 planner tests); real debootstrap/pacstrap/dnf/chroot not run (no root) | PARTIAL |
| 19 | Construction of an independent Linux system | `aios/planner.py` independent builder, `aios/installer.py` | BusyBox+applet rootfs constructed into a directory with pinned busybox-static checksum; verified 9/9. Not bootable yet (no kernel/initramfs/QEMU test) | PARTIAL |
| 20 | Construction of a graphical desktop system | `aios/compat.py`, `aios/planner.py` | Desktop variants (XFCE default, KDE, GNOME, sway) resolve display server, packages, configs and checks; no real package install or graphical session | PARTIAL |
| 21 | Construction of an i3 gaming system | `aios/compat.py`, `aios/planner.py`, `aios/catalog.py` | Request resolves i3, X11, NVIDIA driver with approval, Steam, Proton, Wine, Vulkan, multilib, GameMode, MangoHud; i3 and NVIDIA Xorg configs generated; 83 checks; no real install | PARTIAL |
| 22 | Portable USB installation | `aios/hardware.py`, `aios/planner.py`, `image/` | Removable-disk detection and planner hints exist; overlay `AIOSDATA` persistence scripts are unit-tested; no USB image was built or booted | NOT RUN |
| 23 | Dual-boot installation | `aios/planner.py` | Tests: OS-free disk preferred, OS disk not auto-selected, free-space mode with approval, whole-disk erase requires `erase_disk` approval + warning, live media excluded. Real repartition not run | PARTIAL |
| 24 | Interrupted installation recovery | `aios/installer.py`, `aios/orchestrator.py` | Installer tests for crash mid-stage and interrupted destructive stage (requires inspection); agent test for recovery from `installing` checkpoint; re-run skips verified stages via idempotency | PASS |
| 25 | Bootloader installation and verification | `aios/planner.py`, `aios/verifier.py`, `aios/installer.py` | GRUB config generation, UEFI/BIOS install command generation, `bootloader_has_kernel` verification and reference config checks are tested; real `grub-install`/EFI boot not run | PARTIAL |
| 26 | Update management without the AI model | `aios/updater/` | 58 tests: adapter detection and command generation, capabilities/unsupported reporting, update flow with snapshot, migrations, CLI and text UI; import isolation test proves no AI module is loaded. Real apt/pacman/dnf/apk upgrades not run | PASS |
| 27 | Source-built software updates | `aios/updater/service.py`, `manifest.py` | Dependency-triggered rebuild plan, real `sh` build command execution into a temp root, manifest version/checksum update, failures reported; tested with small shell builds, not large upstream projects | PASS |
| 28 | Requested snapshot and rollback functionality | `aios/updater/snapshots.py`, `service.py` | Real tar snapshot, modify file, rollback restores original; safety snapshot before rollback; btrfs/zfs command generation with injected runner; real btrfs/zfs not run | PASS |
| 29 | Repair of deliberately broken test installations | `aios/recovery.py` | 31 tests: diagnose missing bootloader config, broken fstab, missing init, broken `/bin/sh`, missing kernel, manifest restore, approval-gated `fsck`/bootloader; post-repair verification. Directory installs, injected runner for privileged commands | PASS |
| 30 | Protection of unrelated user data | `aios/policy.py`, `aios/planner.py`, `aios/recovery.py` | Policy denies unrelated devices/protected disks; planner never auto-erases OS disks; recovery tests assert personal files untouched and no format/wipe commands without approval; executor approval binding tests | PASS |

## Summary

| Status | Count | Acceptance tests |
|---|---:|---|
| PASS | 17 | 4, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 24, 26, 27, 28, 29, 30 |
| PARTIAL | 11 | 1, 2, 3, 5, 17, 18, 19, 20, 21, 23, 25 |
| NOT RUN | 2 | 6, 22 |

Tests 1–3 are PARTIAL: the BIOS, UEFI and UEFI Secure Boot boot chain was
verified in QEMU/KVM with the sandbox boot-chain ISO, but the full live image
and the AI chat inside the booted image were not built or tested. Tests 5 and
17–21, 23 and 25 need root on a test host, a real target disk, larger models or
a bootable generated system; their software logic is covered by automated
tests. Test 6 needs a GPU. Test 22 needs a physical USB device or VM with the
full image. No test is recorded as passing unless real execution evidence
exists in this sandbox.
