# Benchmarks and Measurements

All numbers below were measured on 2026-12-26 in the build sandbox. Nothing in
this file is estimated unless it is marked as an estimate. The planner's
size and duration figures in plans are labelled estimates and are not repeated
here as measurements.

## Environment

| Item | Value |
|---|---|
| Host CPU exposed to sandbox | AMD Ryzen 7 3800X 8-Core Processor, 2 vCPU available |
| RAM | 3910 MiB total (about 3.8 GiB); no swap |
| Architecture / OS | x86-64, Ubuntu 24.04.5 LTS container, kernel 7.0.0-38-generic |
| Python | 3.12.3 |
| GPU | None visible; `detect_acceleration()` returned CPU only (no CUDA, ROCm or Vulkan devices) |
| Disk | 7.8 GiB workspace filesystem |
| Inference engine | llama.cpp `llama-server`, version 1.2.0-dev (build 13718, commit 5595b906d), CPU build |
| Model | Qwen2.5-0.5B-Instruct Q4_K_M, 491,400,032 bytes (468.6 MiB), Apache-2.0, SHA-256 `74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db` (verified) |
| Network | None used during inference; model already downloaded |

## Local inference benchmark

Command:

```sh
AIOS_STATE_DIR=/tmp/aios-docs-state python3 -m aios benchmark \
  --model qwen2.5-0.5b-instruct-q4km \
  --models-dir /tmp/models \
  --llama-server /tmp/llama/llama-b13718/llama-server \
  --context-size 2048 --runs 2 --max-tokens 64 --json
```

Prompt: system "You are a concise Linux systems engineer.", user "Explain in
three sentences how to configure GRUB for dual boot Linux."
Settings: temperature 0.2, max_tokens 64, context 2048, threads 2, GPU layers
auto (resolved to CPU: `gpu_layers: "auto"`, acceleration `cpu`).

| Measurement | Value |
|---|---|
| Server start to `/health` ready (includes model load) | 1.85 s |
| Context size reported by `/props` | 2048 tokens |
| Tokenizer check (prompt text tokenized by `/tokenize`) | 15 tokens |
| Run 1 | 55 completion tokens, 36 prompt tokens, 2.904 s → **18.94 completion tok/s**, 31.33 total tok/s |
| Run 2 | 64 completion tokens, 36 prompt tokens, 3.292 s → **19.44 completion tok/s**, 30.37 total tok/s |
| Streaming | 54 and 64 streamed chunks; stream callback worked |
| Whole benchmark command wall time | 8.65 s (includes load, both runs, shutdown) |

This is the only tier that could run in the sandbox. The machine has 2 vCPU
and about 3.9 GiB RAM, so the default 3B model and larger tiers were not
benchmarked. No measured numbers exist here for Qwen2.5-1.5B, 3B, 7B or 14B.
Their file sizes, minimum RAM and context limits are registry metadata, not
measured performance.

## Test suite

```sh
time python3 -m unittest discover -s tests
```

| Measurement | Value |
|---|---|
| Tests | 398 |
| Result | OK (all pass) |
| `unittest` reported time | 29.155 s |
| Wall clock | 30.636 s |

The suite uses real SQLite, real subprocesses, real archives and a local HTTP
server; orchestration tests use the deterministic scripted backend, so these
numbers do not measure model latency.

## End-to-end construction without a model (independent base)

Real directory build in the sandbox, measured separately from the unit suite:

```sh
# planner.build_plan(..., base="independent", mode="rootfs") followed by
# InstallEngine.execute_plan(plan) with CommandExecutor and Verifier
```

| Step | Measured |
|---|---:|
| Plan generation | 0.014 s |
| Install into a directory rootfs (includes HTTPS download and SHA-256 verification of busybox-static) | 2.46 s |
| Verification checks | 9 of 9 passed |
| Result status | `completed`, verified |

The resulting tree is a directory rootfs with BusyBox and applets, `/init`,
`/etc/inittab`, `/etc/os-release`, `fstab`, reference GRUB config and an
updater manifest. It has no kernel or bootloader in `rootfs` mode and was not
booted.

The earlier scripted-agent CLI run (`aios run` with scripted actions:
inspect, make_plan, install_os, respond) built the same independent base via
the full orchestrator, recorded 8 completed tasks, 2 automatic context
rotations, and reported `install_status.verified = true` with 9/9 checks.

## QEMU boot-chain measurements

Measured on 2026-12-26 in the same sandbox (2 vCPU, 3910 MiB RAM, KVM
available), guest RAM 1024 MiB, firmware and QEMU extracted into `/tmp`:
QEMU 8.2.2, OVMF 2024.02, GRUB 2.12, SeaBIOS.

| Mode | Result | Time to `AIOS_LIVE_READY` on serial | Firmware / chain |
|---|---|---:|---|
| BIOS | PASS | 8 s | SeaBIOS → GRUB → signed Ubuntu kernel → BusyBox initramfs |
| UEFI | PASS | 9 s | OVMF (Microsoft-enrolled variables) → signed shim → signed GRUB → signed kernel |
| UEFI Secure Boot | PASS | 9 s | OVMF Secure Boot enabled; serial log shows "EFI stub: UEFI Secure Boot is enabled" and kernel lockdown |

Sandbox boot-chain ISO: `image/out/aios-1.0.0-sandbox-bootchain-amd64.iso`,
58,556,416 bytes, SHA-256
`67d73c1945a881b27fc05ee28a4e513c7cabc7ae4fbd4d2c1fca7bc16987a579`.
Serial logs are in `docs/evidence/qemu/`. This ISO has no live rootfs, AI
runtime, llama.cpp or model, so these numbers are **boot-chain timings only**
and not full installer boot times. Test suite: 464 tests in 28.3 s (1 skipped).

## Real-model agent smoke (not an acceptance pass)

Qwen2.5-0.5B-Instruct Q4_K_M on CPU only (2 vCPU) was also run through the
real orchestrator with `aios run` (context 4096, real `llama-server`, no
scripted responses) on 2026-12-26. The run **timed out after 220 s (exit
124)**. The 0.5B model repeated `inspect_system`, emitted template text such
as `"mode":"disk|rootfs"` as arguments, produced invalid JSON that the
protocol repair loop correctly rejected, and made 5 automatic context
rotations before the timeout. This is evidence that rotation and malformed
action repair work with a real model, but the 0.5B tier is **not a reliable
planner** for real operating system construction. The default 3B tier was not
tested in this sandbox (not enough RAM and disk) and its real-model task
completion rate is therefore unverified.

## Not measured (do not treat as numbers)

- Inference speed on any GPU (CUDA, ROCm, Vulkan) or on an 8 GB physical
  machine with the 3B default model.
- RAM usage or KV-cache usage per model. No RSS measurement was recorded.
- 1.5B, 3B, 7B and 14B inference speed, load time or quality.
- Full live installer image size, full-image boot time, USB write time, disk
  install duration, download volume for real Debian/Arch/Fedora installs.
  Planner estimates are labelled estimates. The 58.6 MB sandbox boot-chain
  ISO size is measured, but it is not a usable installer.
- Recovery success rate and real update durations.
- Context rotation overhead in wall-clock time with a real model. Rotation
  behaviour, token budgets and model-load counts are verified by automated
  tests instead.
