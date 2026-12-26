# ADR 0003 — llama.cpp llama-server as the local inference runtime

Status: accepted

## Context

Inference must stay local, be redistributable and run on CPU by default with
optional GPU acceleration. The agent rotates contexts many times per session,
so reloading the model each time is unacceptable. The runtime must expose
tokenization for real token budgets and stream tokens to the interface.

## Decision

Run `llama-server` from llama.cpp (MIT) as one long-lived local process and
use its HTTP API: `/v1/chat/completions` (SSE streaming), `/tokenize`,
`/apply-template`, `/props` and `/health`. Start it once with model, context
size, threads and GPU layers. Keep it alive across context rotations; restart
only on death (one retry). A one-shot `llama-cli` backend exists as a
fallback but is not preferred. A deterministic scripted backend exists only
for tests.

## Consequences

- Model load time is paid once per session (measured 1.85 s for the 0.5B
  model on the sandbox CPU), and rotations do not reload it.
- `-ngl` auto-detection enables GPU layers on CUDA/ROCm/Vulkan hosts; this
  was not tested on GPU hardware here.
- llama.cpp server flags and GGUF chat-template behaviour depend on the
  bundled build (sandbox used build 13718). The backend handles template
  support failures by falling back to conservative message counting.
- One HTTP hop and JSON parsing per inference adds a small overhead.
- No Ollama or Python binding dependency. An external llama-server URL can be
  used with `AIOS_LLAMA_URL` or `--llama-url`.
