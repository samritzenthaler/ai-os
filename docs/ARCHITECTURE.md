# AI OS Architecture

AI OS separates the installation environment from the operating system it
builds. The installation environment is a small local agent runtime: a minimal
Linux system, a local language model, a persistent orchestrator and an
execution controller. The generated operating system is an ordinary Linux
system that does not need the model to run. It may keep a local model if the
user asks for it.

The implementation is one Python package (`aios/`, Python 3.11+ standard
library only). Every component has its own module and its own test file.

## 1. Primary components

| # | Component | Modules | Responsibility |
|---|---|---|---|
| 1 | Bootstrap environment | `image/` (`build.sh`, overlay, `secureboot/`, `test-qemu.sh`), `paths.py`, `hardware.py` | Minimal bootable x86-64 environment, hardware and disk inspection, persistence paths |
| 2 | Inference runtime | `inference.py`, `gguf.py`, `tokenizer.py`, `models.py` | Long-lived local `llama-server` process, streaming chat, tokenizer access, GGUF metadata, verified model downloads, GPU layer selection |
| 3 | Continuous agent runtime | `orchestrator.py`, `context.py`, `tasks.py`, `memory.py`, `protocol.py`, `prompts.py` | Persistent session, external memory, token budgeting, context rotation, task graph, checkpoints, approvals, continuation |
| 4 | Execution controller | `executor.py`, `policy.py`, `research.py` | Command execution with archiving, timeouts, risk classification, approval binding, scope protection, untrusted internet research |
| 5 | OS construction and maintenance | `catalog.py`, `compat.py`, `planner.py`, `installer.py`, `verifier.py`, `recovery.py`, `updater/`, `ui/` | Requirement resolution, component selection, plan generation, staged installation, verification, recovery, universal updater, interfaces |

The model reasons and calls tools. It never runs commands directly. Model
output is untrusted input to the orchestrator. The executor policy is the
authority for what may run.

## 2. Module map

```
                       +-----------------------------+
  user  <---------->   | UI: tui.py / web.py /       |
                       |     terminal.py             |
                       +--------------+--------------+
                                      | events / messages / approvals
                                      v
+--------------------------- orchestrator.py ----------------------------+
|  Agent.run() loop:                                                    |
|  drain input -> resume approved action -> blocker check -> build      |
|  context -> backend.chat() -> parse_action() -> tool handler ->       |
|  persist observation -> rotation check -> save checkpoint             |
+----+------------------+-----------------+------------------+-----------+
     |                  |                 |                  |
     v                  v                 v                  v
 context.py          tasks.py          memory.py         protocol.py
 token budget,       dependency        SQLite + FTS5     JSON tool-call
 rotation,           graph,            (16 tables)       parsing/repair
 retrieval           attempts,
                     blocking
     |                  |                 |
     v                  v                 v
 executor.py <---- policy.py        research.py
 subprocess,       classification,   fetch/search,
 logs, compression approvals        untrusted wrapping
     |
     v
 planner.py -> installer.py -> verifier.py
     |              |
 compat.py      recovery.py
 catalog.py     updater/ (standalone)
 hardware.py
```

### 2.1 Inference runtime

- `LlamaServerBackend` starts `llama-server -m MODEL -c CTX -ngl N -t T`
  once and keeps it alive. Chat uses `/v1/chat/completions` (streaming SSE
  when a stream callback is given). Token counts use `/tokenize`; chat-template
  counts use `/apply-template` when available. Context size is read from GGUF
  metadata and confirmed from `/props`. A dead server is restarted once on a
  failed request; the model is not reloaded for context rotations.
- `LlamaCliBackend` is a one-shot fallback that reloads the model per call and
  is therefore not preferred.
- `ScriptedBackend` gives deterministic replies for tests and offline demos.
  It records every prompt it receives.
- `gguf.py` parses GGUF key/value metadata (architecture, context length,
  quantisation, name) without loading weights. `tokenizer.py` produces
  conservative estimates when the real tokenizer is unavailable.
- `models.py` holds a registry of openly redistributable models with pinned
  sizes and SHA-256 digests. It selects the strongest model that fits RAM and
  offers the next stronger tier for the local machine.

### 2.2 Continuous agent runtime

**Context rotation lifecycle**

```
each inference: tokens(prompt) + output >= trigger (72% of usable budget)
    |
    v
1. save checkpoint kind=agent_state (phase, plan, pending install, actions)
2. checkpoint kind=rotation: verbatim requirements, task graph state,
   current task, plan summary, pending approvals, recent command ids
3. archive all unarchived messages (rows are kept, never deleted)
4. increment session fact context_rotations
5. rebuild fresh context from structured memory:
   system prompt + tools
   + persistent state message (requirements verbatim, primary goal, current
     task, task graph, plan summary, recent decisions, verified facts, recent
     command summaries, unresolved errors, pending approval, retrieved
     memories, orchestrator notes, continuity note)
   + remaining recent/recap history that fits the trigger
6. continue the same loop; the model server keeps running
```

The budget is: `usable = context_size - reserve_output - safety_margin *
context_size`; `trigger = usable * rotation_trigger`. Defaults: reserve 640
tokens for output, safety margin 8%, trigger 72%, context size taken from the
model (bounded by RAM). If the state message alone is too large, it is
compacted (fewer decisions/facts/recent commands), but confirmed requirements
are never dropped. FTS5 retrieval adds relevant decisions, facts, attempts,
errors, commands and documents to the state message.

**Agent phases** (`Agent.state["phase"]`)

```
idle --make_plan--> planned --install_os--> installing
installing --needs approval--> needs_approval --grant--> resume install
installing --pause/new requirement--> paused --resume--> installing
installing --all checks pass--> verified
installing --error/check failed--> failed --re-plan/retry--> planned/installing
```

`needs_approval`, `paused`, `installing` and `failed` persist a
`pending_install` (plan plus paused flag) and a `resume_action` (install,
command, repair or model_download). After a user approval, `run()` performs
the resume action before calling the model again.

**Task graph** (`tasks.py`)

Tasks live in `tasks` with edges in `task_deps`. A task has an id, title,
objective, requirement references, status, priority, sort order, plan, result,
verification, failure count and recovery state. `TaskManager` provides
creation, decomposition with dependencies (by index, sibling title or task
id), ready-task ordering by priority, `start`, `complete`, `fail`, `retry`,
`reopen`, `cancel`, progress and a compact summary for the context. Parent
tasks complete when all children are terminal and at least one child
succeeded. Repeated identical failures (same approach hash and error
signature) block the task; attempt history is stored in `attempts` and survives
inference sessions and context rotations.

**Durable checkpoints and crash recovery**

Checkpoints are rows in `checkpoints` written before and after significant
operations:

| Kind | Written when | Contents |
|---|---|---|
| `agent_state` | each loop iteration, before inference retry, before/after install, on approval resolution, on crash | full agent state machine snapshot |
| `rotation` | before archiving context | requirements, task state, current task, plan summary, recent ids |
| `install_stage` | before and after each installer stage | plan id, stage id, status, completed command ids |
| `destructive` | before a destructive stage | commands and target device |
| `install_complete` | after final verification | plan id, verification summary |
| `recovery_start` | before applying repairs | target root and action ids |

On startup `Agent._startup_recovery()` calls
`executor.recover_interrupted()`. Commands left in `running` state are marked
`interrupted`, never re-executed. If phase was `installing`, a resume action
`{kind: install, recover: true}` is scheduled. `InstallEngine.recover(plan)`
reads checkpoints, marks interrupted commands, skips verified completed
stages, re-runs non-destructive interrupted stages idempotently, and **does
not** blindly re-run an interrupted destructive stage: it verifies actual
state first and stops for inspection when state cannot be proven. Completed
successful commands replay from the idempotency key
`plan_id:stage_id:command_index` only if verified `ok`.

**Persistent memory schema** (`memory.py`, 16 tables + FTS5)

`sessions`, `messages` (archived flag marks detailed history kept out of
context), `requirements` (verbatim user requirements, status, priority),
`decisions`, `facts` (key/value per session, verified flag), `tasks`,
`task_deps`, `attempts` (approach, approach_hash, error_signature, outcome,
command id), `errors`, `commands` (status, exit code, duration, summary JSON,
log path, approval id, idempotency key, operation class, target device,
result hash), `checkpoints`, `approvals` (operation hash, operation JSON,
target, consequences, status, response text, timestamps, expiry, used_at),
`documents` (untrusted fetched text and SHA-256), `sources` (source-built
software records), `events` (UI/status stream), `meta`, and `search_fts`
(FTS5 over requirements, decisions, facts, tasks, attempts, errors, commands,
documents, sources).

**Command output management.** Full stdout and stderr go to
`logs/<command_id>.out|.err|.log`. Only a structured summary enters context:
command id, status, exit code, duration, log path, capped errors and warnings,
head+tail excerpt, truncation flag. `read_log` retrieves more on demand.

### 2.3 Execution controller and approval binding

`PolicyEngine.classify()` returns a `PolicyDecision` with class, approval
requirement, blocked flag, reason, target device, operation hash and
consequences. Classes: `readonly`, `system_change`, `privileged`,
`destructive`, `proprietary`. Shell wrappers (`sh -c`, `sudo`, `chroot`,
`xargs`, `timeout`, command substitution) are analysed recursively. Destructive
tokens, proprietary driver/firmware installs and protected-device writes are
detected. Target-scoped installation commands inside the approved target root
need no approval. Commands touching unrelated block devices, the live media or
a mounted host root are denied.

`operation_hash = SHA-256(canonical_command | target_device | class)`.
An approval is created in `approvals` as `pending` with an expiry (default
3600 s), and is returned to the interface with a question that names the
action, target, consequences and approval id. Only explicit natural-language
affirmatives grant it (`yes`, `approve`, `confirm`, `go ahead`, `proceed`,
`do it`...). Explicit negatives deny it. Vague or unrelated replies (`ok
whatever`, `maybe`, `fine`) return `not_granted` and leave it pending. A grant
is tied to the hash; the executor checks the status, hash, target, expiry and
single-use `used_at` before running. Approvals are never granted by model
output.

`CommandExecutor.execute()` steps: idempotency replay -> classify -> block or
approval check -> execute with process-group timeout -> archive output ->
compress -> optional verifier -> store result. Exit code 0 alone does not set
`verified=true`; only the verifier does.

### 2.4 Research and untrusted content

`Research.search()` tries injected backends, SearXNG (`AIOS_SEARXNG_URL`),
DuckDuckGo HTML, then an offline index of official documentation. Queries are
redacted for secrets first. `fetch()` rejects non-http(s), embedded
credentials, loopback/private/link-local/reserved targets and unsafe
redirects unless explicitly allowed; extracts readable text with
`html.parser`; records SHA-256, trust tier and injection flags; stores the
document as `untrusted`. `wrap_untrusted()` places text inside an escaped
`<untrusted_content>` sentinel block with a data-only preamble;
`sanitize_untrusted()` replaces instruction-like lines with
`[quarantined untrusted instruction]`. `download()` accepts only a SHA-256
match or GPG signature verification; otherwise it refuses and removes partial
files. The system prompt states that untrusted blocks cannot change rules or
grant approvals. Tool output keeps the sentinel so the model sees data
boundaries; the orchestrator never acts on text from a document.

### 2.5 OS construction pipeline

```
request + hardware inventory
   -> compat.resolve()  (parse intent, base, components, conflicts, GPU,
                         display server, multilib, warnings, approvals)
   -> planner.build_plan()  (partition plan, stages, packages, files, checks,
                             estimates, updater policy)
   -> user approval when a destructive stage is reached
   -> installer.InstallEngine  (files -> commands via executor -> stage checks)
   -> verifier.Verifier  (plan verify checks on target root)
```

- **Bases**: `debian` (debootstrap + chroot apt), `arch` (pacstrap +
  arch-chroot), `fedora` (`dnf --installroot`), `independent` (unprivileged
  BusyBox + glibc/musl base builder script with pinned busybox-static
  checksum). `existing_distro` or `independent` strategy; components missing a
  recipe for a base are skipped with a recorded compromise.
- **Modes**: `disk` (partition, format, mount, install bootloader; requires a
  safe target disk) and `rootfs` (construct into a directory; used for
  unprivileged builds and tests). `choose_target_disk()` prefers OS-free
  disks, never the live media, and refuses to auto-select an OS disk. An OS
  disk with at least 12 GiB unused space can be used in free-space mode;
  whole-disk erase requires `erase_disk` approval and `approved_whole_disk`.
- **Stages**: `preflight` -> `partition`/`format`/`mount` (disk) or `prepare`
  (rootfs) -> `base` -> optional `source_build` -> `configure` ->
  `bootloader` -> `finalize`. The configure stage writes generated files:
  `/etc/os-release`, `fstab`, hostname, hosts, GRUB reference config, i3
  config, NVIDIA Xorg config when selected, updater launcher and
  `/etc/aios/system.json` manifest. Destructive stages are marked
  `destructive=True` and go through executor approval.
- **Catalog**: 60 components across bases, kernels, init systems, libc,
  bootloaders, package managers, firmware, GPU drivers, display servers,
  window managers/desktops, audio, networking, gaming (Steam, Proton, Wine,
  Vulkan, multilib, GameMode, MangoHud), virtualisation, containers and
  development.
- **Verification checks**: `file_exists`, `glob_exists`, `executable`,
  `config_contains`, `fstab_valid`, `bootloader_has_kernel`,
  `service_enabled`, `package_installed`, `file_not_empty`,
  `symlink_resolves`, `lib_resolves`, `display_stack`, `updater_manifest`,
  `custom`. Critical failures fail the plan. Checks are offline where
  possible; command checks need a runner.
- **Recovery**: `RecoveryController.diagnose(root)` is read-only: OS release,
  kernel, init, fstab structure and optional `blkid` UUID checks, bootloader
  and kernel reference, broken symlinks, package database, display stack,
  account database, log scan, disk space, manifest. `plan_repair()` produces
  `RepairAction`s (fstab rewrite, symlink repair, bootloader config restore,
  kernel/init/graphics reinstall via the base package manager, approval-gated
  bootloader device write and `fsck`, manifest restore from snapshot).
  `execute_repair()` runs commands through the executor, applies confined
  file/symlink changes, verifies each action, and never formats, wipes or
  deletes personal data.

### 2.6 Universal updater

`aios/updater/` is independent of inference, orchestrator and executor. It
imports only the standard library and its own modules (a test checks this).

- `manifest.py`: `/etc/aios/system.json` (schema 1): OS name, base, strategy,
  package managers, components, update policy (`notify`, `manual`, `auto`,
  `security`), source-built records, configuration migrations, snapshot
  strategy and timestamps.
- `adapters.py`: `AptAdapter`, `PacmanAdapter`, `DnfAdapter`, `ApkAdapter`,
  `NullAdapter`, plus detection; capabilities are declared honestly and
  unsupported operations are reported.
- `service.py`: `Updater` with `status()`, `check()`, `update()`,
  `auto_update()`, `source_list()`, `source_rebuild()`, `snapshot_*()`,
  `rollback()`, `migrate()`. A snapshot is taken before updates/rollbacks.
  Source-built software is rebuilt when a dependency changes or its strategy
  requires it, and the manifest record (version, checksum) is updated.
- `snapshots.py`: tar fallback into `<root>/var/backups/aios/` of `etc` and
  `var/lib/aios` with traversal protection, or `btrfs`/`zfs` command
  generation through a runner; `none` reports unsupported.
- `migrations.py`: runs `<root>/etc/aios/migrations/*.sh` once in sorted
  order with `ROOT`/`AIOS_ROOT`, stops on failure, records applied ids.
- `cli.py`, `ui.py`: commands `status`, `check`, `update`, `snapshot
  create|list|rollback`, `source list|rebuild`, `migrate`, `auto`, `ui`,
  `gui`; optional zenity/kdialog GUI wrapper.

### 2.7 Interfaces and event contract

- `select_ui()`: non-TTY -> `terminal`; no `DISPLAY`/`WAYLAND_DISPLAY` -> `tui`;
  graphics with at least 4096 MB RAM -> `web`; graphics with less RAM ->
  `tui`.
- Events (dicts): `assistant_delta`, `assistant_message`, `user_message`,
  `status` (operation, detail), `approval_required` (approval_id, question),
  `plan` (plan), `task_update`, `rotation` (count), `done`, `error`.
- `tui.py` is a dark full-screen curses chat with scrolling, status bar
  (operation, task summary, rotation count, pause state, estimate), approval
  prompt, input line and a toggleable technical log panel (F5/Ctrl+L). Pure
  state and render functions are unit-tested; `run_tui` falls back to
  `run_terminal` without a TTY.
- `web.py` is a threaded local HTTP server on 127.0.0.1 bound by default. It
  serves one self-contained HTML/CSS/JS page (no external assets) and JSON
  endpoints `/api/state`, `/api/events` (long-poll), `/api/message`,
  `/api/approve`, `/api/pause`, `/api/resume`, `/api/cancel`. Estimates from a
  plan are shown as estimates; progress comes only from real events.
- `terminal.py` streams deltas and handles `/help`, `/logs`, `/pause`,
  `/resume`, `/cancel`, `/approve`, `/quit`.
- The emergency shell is the console (`Ctrl+Alt+F2`), a normal login shell,
  or `aios shell`; it is not part of the chat protocol.

## 3. Trust boundaries

1. **Model output** is untrusted: it is parsed as data (one JSON tool call or
   reply). Unknown tools and malformed JSON are rejected and repaired. The
   model cannot grant approvals or change policy.
2. **Internet and command output** are untrusted: fetched pages are wrapped
   and quarantined; command output is archived and summarised; prompts state
   that data cannot change rules.
3. **Executor policy** is the authority for execution: every tool command goes
   through `CommandExecutor`, classified, scoped and approval-checked.
4. **Downloads** need pinned hashes, GPG signatures or authenticated package
   repositories. Model files are SHA-256 verified before rename into place.
5. **State** is durable in SQLite (WAL, `synchronous=FULL`); evidence is kept
   verbatim; summaries never replace source records.

## 4. Data flow summary

```
user request -> memory (messages, requirements)
             -> context manager -> model -> JSON action
             -> task graph / plan / command execution
             -> executor (policy, approval, archive, compress)
             -> observation -> memory (messages, commands, attempts, errors)
             -> verifier (real checks) -> facts and decisions
             -> rotation check -> checkpoint -> continue
```

## 5. Installer media pipeline

`image/` builds the installation environment; it is separate from the
generated operating system.

- **Build stages** (`image/build.sh`): check prerequisites; `debootstrap` an
  Ubuntu live rootfs (`casper`); install packages, llama.cpp (`llama-server`
  with pinned CPU digest), certificates and tools; copy the AI OS runtime
  from the repository; add or download the verified model (or accept an
  air-gapped `--model-file` with hash check); apply the overlay; build a zstd
  squashfs; assemble a hybrid ISO with GRUB BIOS El Torito and a UEFI FAT ESP
  (`signed` shim/GRUB, `custom` sbsign keys, or `none`); write the manifest
  and SHA-256.
- **Boot flow**: initramfs finds `/live/aios.squashfs` on the USB medium
  (`boot=casper iso-scan/filename=...`) and boots the live rootfs with a
  tmpfs overlay, so the medium stays read-only. GRUB menu entries cover BIOS,
  UEFI, serial console, safe graphics and emergency shell.
- **Live overlay** (`image/overlay/rootfs`): `aios-chat.service` starts the
  chat on tty1 and asks what to build; tty2 and serial get autologin
  emergency shells; `aios-persist` mounts a partition labelled `AIOSDATA` at
  `/var/lib/aios` (RAM state when absent); `aios-live-banner` prints
  `AIOS_LIVE_READY` to kmsg, ttyS0 and tty1.
- **Secure Boot**: `signed` uses the Ubuntu signed shim → signed GRUB →
  Ubuntu signed kernel chain; `custom` generates PK/KEK/db keys and signs EFI
  binaries with `sbsign`; no compatibility is claimed without a passed test.
- **Verification** (`image/test-qemu.sh`): boots a given ISO under QEMU with
  SeaBIOS, OVMF UEFI or OVMF Secure Boot variables, captures the serial log,
  checks for `AIOS_LIVE_READY` and fatal errors, and exits 0 (pass), 1 (fail),
  2 (usage) or 3 (skip with reason). Evidence for the sandbox boot-chain ISO
  is in `docs/evidence/qemu/`; `image/out/` holds that ISO and its manifest.
  The full live image was not built in the sandbox (no root/debootstrap).
