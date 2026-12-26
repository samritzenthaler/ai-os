# ADR 0004 — Qwen2.5-Instruct GGUF tiers with 3B as the default bundle

Status: accepted

## Context

The installer targets x86-64 machines with 8 GB RAM. The model must be
redistributable, good at instruction following and tool use, practical on CPU,
and available in quantised GGUF form. Larger models reason better but may not
fit, load slowly or leave no RAM for the OS and KV cache.

## Decision

Bundle **Qwen2.5-3B-Instruct Q4_K_M** (Apache-2.0, 2,104,932,768 bytes) with a
runtime context capped at 8192 tokens on 6–12 GB machines. Register tiers
0.5B (tests/low RAM), 1.5B, 3B, 7B and 14B with pinned file size and SHA-256
from the Hugging Face API. Select the strongest tier that fits RAM; offer the
next stronger tier during a blocked task with an approval-gated download and
hot switch. Keep all inference local.

## Consequences

- 8 GB feasibility is a budget argument, not a benchmark: 3B Q4_K_M (~2 GB)
  plus KV cache and the live OS fit in 8 GB. Only the 0.5B tier was benchmarked
  in the sandbox (18.9–19.4 tok/s on 2 vCPU). 3B/7B/14B performance and
  quality remain unmeasured.
- Qwen2.5 has an Apache-2.0 licence suitable for redistribution. The 7B and
  14B files use bartowski GGUF repackagings of the same Qwen weights.
- Pinning hashes and sizes means a changed upstream file fails verification
  and must be re-pinned deliberately.
- Users can switch models with `AIOS_MODEL` or the `aios models` commands.
