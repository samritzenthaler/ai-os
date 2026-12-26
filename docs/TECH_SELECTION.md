# Technology Selection Matrix

Each choice is recorded here with the alternatives considered, the reason for
the choice, the trade-offs and the licence. Decisions that shaped the
architecture are also in `docs/adr/`.

## 1. Implementation language and runtime

| Candidate | Licence | Verdict |
|---|---|---|
| Python 3.11+ standard library | PSF-2.0 | **Chosen** |
| Go standard library | BSD-3-Clause | Rejected: static binaries are attractive for bootstrap, but SQLite, FTS5, HTTP server, curses TUI and HTML parsing need third-party modules or extra build steps; slower iteration |
| Rust | MIT/Apache-2.0 | Rejected: too much build infrastructure for a single repository; bootstrap media can still include prebuilt static helpers |
| Bash + jq | GPL-3.0 / MIT | Rejected: unsafe for durable structured state, JSON parsing, task graphs and tests |

Rationale: one dependency-free codebase runs on the installer media and on
generated systems that include Python. No package install is needed to start
the agent. Python has `sqlite3` with FTS5, `http.server`, `curses`,
`html.parser`, `tarfile`, `subprocess` and `unittest` in the standard library.

Trade-offs: Python uses more RAM than Go or Rust and needs a Python
interpreter. The generated independent BusyBox base does not include Python by
default; its manifest records `python_required: false` and the updater can be
invoked from a host with `--root` or after adding Python.

## 2. Persistent memory

| Candidate | Licence | Verdict |
|---|---|---|
| SQLite 3 + FTS5 (stdlib `sqlite3`) | Public domain | **Chosen** |
| JSON files | — | Rejected: no transactions, weak concurrency, linear search |
| Embedded vector database (LanceDB, Chroma, sqlite-vec) | varies | Deferred: semantic retrieval adds model downloads and RAM cost. FTS5 BM25 retrieval was measured as enough for structured state; semantic retrieval is an optional future addition when measured benefit justifies the cost |
| Key-value store (Redis, LMDB) | varies | Rejected: no SQL query, extra service or native dependency |

Rationale: one file, WAL mode, `synchronous=FULL` for crash resistance,
structured tables for requirements, tasks, attempts, commands, approvals and
checkpoints, plus an FTS5 index for retrieval. Original evidence is kept
verbatim so summaries can be checked against sources.

Trade-offs: keyword retrieval misses synonyms; the state message always
carries critical state (requirements, task graph) so retrieval is an
enhancement, not a dependency. FTS5 must be compiled into the interpreter;
`selfcheck` reports it.

## 3. Inference runtime

| Candidate | Licence | Verdict |
|---|---|---|
| llama.cpp `llama-server` (HTTP) | MIT | **Chosen** |
| Ollama | MIT | Rejected as a dependency: larger service, model format management duplicated, harder to bundle minimal media; still usable through an external OpenAI-compatible URL if needed |
| llama-cpp-python | MIT | Rejected: native build per platform, no separate process isolation, model reload on rotation risk |
| Cloud AI APIs | — | Rejected: violates local-only requirement |

Rationale: `llama-server` is a single process, provides `/v1/chat/completions`
with streaming, `/tokenize`, `/apply-template`, `/props` and `/health`, and
keeps the model loaded between context rotations. GGUF metadata is parsed by
`aios/gguf.py`, so context length is known before loading. GPU layers are
enabled automatically when `nvidia-smi`, `rocm-smi` or `/dev/dri` is detected;
CPU is the default. `llama-cli` is a one-shot fallback and is not preferred
because it reloads the model per call.

Trade-offs: one HTTP hop per inference; server flags must match the bundled
llama.cpp version. A broken server is restarted once and the request retried.

## 4. Local model selection

All listed models are Apache-2.0, redistributable and stored as GGUF Q4_K_M.
Sizes and SHA-256 digests were read from the Hugging Face API and pinned in
`aios/models.py`.

| Tier | Model | File size | Min RAM | Recommended RAM | Native context | Status |
|---|---|---:|---:|---:|---:|---|
| 0.5B | Qwen2.5-0.5B-Instruct | 491,400,032 B (468.6 MiB) | 1 GB | 2 GB | 32768 | Benchmarked in sandbox; smoke tests only |
| 1.5B | Qwen2.5-1.5B-Instruct | 1,117,320,736 B (1065 MiB) | 2 GB | 4 GB | 32768 | Registered, not benchmarked |
| 3B | Qwen2.5-3B-Instruct | 2,104,932,768 B (2007 MiB) | 4 GB | 6 GB | 32768 | **Default bundle** for the 8 GB target; not benchmarked in sandbox |
| 7B | Qwen2.5-7B-Instruct (bartowski GGUF) | 4,683,074,240 B (4466 MiB) | 12 GB | 16 GB | 32768 | Upgrade tier; not benchmarked |
| 14B | Qwen2.5-14B-Instruct (bartowski GGUF) | 8,988,110,976 B (8572 MiB) | 16 GB | 24 GB | 32768 | Upgrade tier; not benchmarked |

Rationale: Qwen2.5-Instruct has strong instruction following and tool use per
parameter, a permissive licence and broad quantisation support. The default
3B Q4_K_M model leaves room for the installer OS, KV cache and a 8192-token
runtime context on an 8 GB machine. The runtime offers the next stronger tier
when RAM permits, with an approval-gated verified download and hot switch of
the local server. `select_model(ram_mb)` picks the strongest tier that fits;
`stronger_model(current, ram_mb)` returns the next tier.

Alternatives considered: Llama 3.2 (community licence restrictions and larger
minimal sizes), Mistral 7B (Apache-2.0 but weaker at small sizes), Phi-3
(MIT, weaker Linux tool use at the default size). Benchmarks were not run here
for 1.5B and larger due to RAM and disk limits; selecting 3B as the bundle is
a reasoned trade-off, not a measured claim. The registry can be edited to test
other models with `AIOS_MODEL` or the `aios models` commands.

Runtime context is bounded by RAM: 4096 tokens below 6 GB, 8192 below 12 GB,
16384 above, capped by the model's native context.

## 5. Bootstrap environment and installer media

| Candidate | Licence | Verdict |
|---|---|---|
| Minimal Debian/Ubuntu-based live rootfs + GRUB | various open-source | **Chosen** design: matches the `debian` base, signed shim/GRUB packages available for Secure Boot, familiar package tooling |
| Alpine Linux | MIT/GPL | Rejected for the agent live environment: musl constraints for Python/llama.cpp prebuilt binaries; still representable as a generated system (`apk`) |
| Arch-based live ISO | GPL | Rejected: rolling updates make a reproducible pinned installer image harder |
| Custom Linux From Scratch live image | — | Rejected: high maintenance cost for the live environment |

Media design: read-only bootstrap (squashfs), run from the USB drive to save
RAM, persistence partition for memory and installation state, signed GRUB
shim chain for Secure Boot (or custom enrolled keys), emergency recovery
shell, local `llama-server`, bundled Q4_K_M model, `aios` runtime. The media
is separate from the generated system. Image build assets live in `image/`;
image creation and boot verification were not run in the build sandbox.

## 6. Init, libc, package management for generated systems

| Concern | Debian base | Arch base | Fedora base | Independent base |
|---|---|---|---|---|
| Init | systemd | systemd | systemd | BusyBox `/init` + `/etc/inittab` + `rcS` |
| libc | glibc | glibc | glibc | glibc or musl (recipe-driven) |
| Package manager | apt / debootstrap | pacman / pacstrap | dnf --installroot | BusyBox + source recipes |
| Bootloader | GRUB (UEFI or BIOS) | GRUB | GRUB | reference config; initramfs/9p |
| Catalog packages | `apt` names | `pacman` names | `dnf` names | `source` recipes or none |

Rationale: reusing distribution tooling is more reliable than reimplementing
baselines. `independent` proves the system is not tied to one distribution.
Components without a recipe for the chosen base are skipped with an explicit
compromise note. Package compatibility is checked in the resolver (base, GPU
vendor, display server, 32-bit multilib, conflicts, proprietary flags).

## 7. Graphics and gaming stack

- Display selection: i3 and XFCE and Openbox -> X11; sway, KDE Plasma and
  GNOME -> Wayland; gaming without an explicit desktop prefers a light X11
  setup. NVIDIA proprietary driver is selected when requested or when an
  NVIDIA GPU is present for a graphical purpose, and always carries a
  proprietary approval entry; an open-source request selects `nouveau` with a
  performance compromise note.
- Gaming: Steam, Proton, Wine, Vulkan loaders/drivers, 32-bit multilib,
  GameMode, MangoHud, PipeWire audio. Mesa is installed for open drivers.
- 32-bit libraries are added only when Steam/Wine/Proton are requested.

## 8. Snapshots and rollback

| Strategy | How | Availability |
|---|---|---|
| tar (default fallback) | archive `<root>/etc` and `<root>/var/lib/aios` under `<root>/var/backups/aios/`; restore extracts with traversal protection | works on any filesystem; tested for real |
| btrfs | generate `btrfs subvolume snapshot` commands through a runner | only when root is btrfs and `btrfs` exists; command generation tested with injected runner |
| zfs | generate `zfs snapshot` commands through a runner | only when detected; not exercised on real pools |
| none | reports unsupported | — |

Snapshots cover configuration and updater state plus source-built metadata,
not package binaries. Package updates themselves rely on the package manager's
rollback story. This limitation is reported honestly in the updater output.

## 9. Interfaces

| Candidate | Verdict |
|---|---|
| Plain terminal streaming | **Chosen fallback**: works over serial console, no TTY assumptions beyond stdin |
| Curses full-screen TUI | **Chosen for no-graphics TTY**: standard library, dark palette, full keyboard control, small footprint |
| Local web chat (`http.server` + inline HTML/CSS/JS) | **Chosen for graphics**: no external assets or dependencies, streaming via long-poll, works in any browser, 127.0.0.1 by default |
| Desktop toolkit (GTK/Qt) | Rejected: large dependencies on minimal media |

## 10. Test framework and CI

`unittest` (stdlib) with one test module per component and deterministic
`ScriptedBackend` for orchestration. Real subprocesses, real SQLite, real tar,
real shell migrations and a local HTTP server are used where possible. A live
llama.cpp benchmark is separate from the unit suite. Total licence footprint:
MIT for AI OS code, Apache-2.0 for Qwen2.5 models, MIT for llama.cpp, PSF-2.0
for Python, plus the licences of any generated-system packages selected by
the user.
