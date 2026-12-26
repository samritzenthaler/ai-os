# Operations Guide

This guide describes how to operate AI OS today and how the main flows behave.
Commands that need root (disk partitioning, `debootstrap`, `grub-install`) must
be run as root on a real machine. Directory rootfs mode works unprivileged.

## 1. Start and boot flow

On the installation media, the agent runtime starts automatically after
networking and hardware initialisation. The first screen asks what operating
system to build. The interface is chosen by `aios/ui/__init__.py`:

| Condition | Interface |
|---|---|
| stdout is not a terminal | plain streaming terminal |
| `DISPLAY` or `WAYLAND_DISPLAY` is unset | full-screen curses TUI |
| Graphics present and at least 4096 MB RAM | local web chat at `http://127.0.0.1:8080` |
| Graphics present and less than 4096 MB RAM | curses TUI |

The emergency shell is the text console (`Ctrl+Alt+F2`), a normal login
shell, or `aios shell` (use `aios shell -c "lsblk"` for one command). It is
independent of the chat.

Without the media, run from a checkout:

```sh
python3 -m aios selfcheck          # environment and model readiness
python3 -m aios chat               # auto UI
python3 -m aios chat --ui terminal # plain terminal
python3 -m aios web --port 8080    # local browser UI
```

## 2. Sessions and persistence

State lives under `AIOS_STATE_DIR` (default `~/.local/state/aios`):
`memory.sqlite3` plus `logs/` with command and llama-server logs. The same
active session is reused across invocations unless `--new-session` or
`--session ID` is given. `aios status` shows requirements, tasks, plan,
install status, rotations, pending approvals and memory statistics.

Crashes, power loss, context rotations and inference restarts do not end the
session. Restarting the agent or resending a message resumes the same
persistent task state. Use `aios run "..." --no-message` to continue a session
without adding a new requirement.

## 3. Designing a system

You can give a complete request in one sentence, or build it over several
messages. Examples:

- "Build a lightweight Linux gaming system using i3, NVIDIA drivers, Steam,
  Proton, and minimal background services."
- "Build a minimal command-line system called MiniOS from scratch."
- "Install a Debian server with SSH and nftables, no desktop."
- "Build a KDE Plasma workstation on Arch called Atlas."

The agent calls `inspect_system`, researches where needed, resolves
components, then calls `make_plan`. A plan shows OS name, base, target,
components, display server, GPU driver, stage list, verification check count,
approvals required, warnings/compromises and labelled estimates (download MB,
installed MB, duration range). Progress percentages are never estimated; only
real stage events update progress.

Inspect a plan without running the agent:

```sh
python3 -m aios plan "Build a lightweight Linux gaming system using i3, NVIDIA drivers, Steam, Proton" \
  --mode rootfs --target-root /tmp/aios-plan-preview
```

Uses a safe disk automatically when possible; otherwise pass
`--target-device /dev/sdX`. `--mode rootfs` builds into a directory.

## 4. Disk installation approvals

Before any destructive or proprietary operation, the agent stops at a safe
checkpoint and asks in natural language. The prompt names the exact action,
target device, consequences and approval id. For example:

```
APPROVAL REQUIRED
Approve: mkfs.ext4 /dev/sdb2
Target device: /dev/sdb2
Consequences: ...
Reply 'yes' to approve or 'no' to decline.
```

- Reply with an explicit yes (`yes`, `approve`, `confirm`, `go ahead`,
  `proceed`, `do it`) or no.
- Vague replies (`ok whatever`, `maybe`, `fine`) do not grant approval; the
  request stays pending.
- Approval is bound to the exact command, target device and operation class
  and is single-use. If the agent later needs a different destructive command,
  it asks again.
- Declining records the decision; the agent must not retry that operation.

Typical approval points: whole-disk erase (`erase_disk`), free-space
repartitioning (`repartition`), formatting, LUKS format, NVIDIA proprietary
driver or non-free firmware installation, `fsck` in recovery, bootloader
device writes.

## 5. Pause, resume, cancel and requirement changes

- In the web UI: Pause / Resume / Cancel buttons. In the terminal: `/pause`,
  `/resume`, `/cancel`. Or call `agent.pause()` / `resume()` / `cancel()` via
  the API.
- Pause takes effect at the next safe stage boundary; the installer stops,
  saves a checkpoint and returns `paused`. The agent waits and resumes the
  same plan when resumed.
- If you send a new requirement while a plan is in progress, the message is
  saved as an active requirement. The orchestrator creates a task "Adapt
  installation to updated requirement", computes a component/package diff with
  the compatibility resolver, records a decision, pauses the running
  installation at the next stage boundary and tells the agent to adapt. The
  agent typically updates the plan or applies additive changes, then resumes
  from checkpoints. Removals and destructive changes still need approval.

## 6. Recovery mode

Boot the AI OS media, attach or mount the affected installation, and ask in
natural language: "Diagnose and repair my existing operating system." Or use
the CLI:

```sh
python3 -m aios recover --target-root /mnt/target
python3 -m aios recover --target-root /mnt/target --apply
```

Diagnosis is read-only: OS release, kernel, init, fstab fields, optional
`blkid` UUID check, bootloader config and kernel reference, broken symlinks,
package database, display stack, accounts, logs, space, manifest. Repairs are
listed before applying. Safe repairs (fstab rewrite with invalid lines
commented out, symlink repair, config restore, package reinstall in chroot)
run without approval; `fsck` and bootloader device writes require approval.
Each repair is verified after it runs. Personal files are not modified.

From the chat, the agent uses the `diagnose_system` and `repair_system` tools.
Environment facts and the snapshot manifest are used when present.

## 7. Universal updater

The generated system gets `/etc/aios/system.json`, a launcher at
`/usr/local/sbin/aios-updater` and (for distro bases) Python 3. The updater
never imports the model, orchestrator or executor. Without installing the
package, run `python3 -m aios.updater.cli`.

```sh
aios-updater status
aios-updater check
aios-updater update
aios-updater update --security-only --no-snapshot
aios-updater snapshot create --label pre-upgrade
aios-updater snapshot list
aios-updater snapshot rollback <snapshot-id>
aios-updater source list
aios-updater source rebuild [name]
aios-updater migrate
aios-updater auto
aios-updater ui          # text menu
aios-updater gui         # zenity/kdialog if available
```

Global options: `--root PATH` (operate on another root, e.g. a mounted target)
and `--json`. Exit codes: 0 success, 1 error or unsupported operation, 2 usage.

Behaviour:

- `status` prints OS name, base, policy, adapter, capabilities, snapshot list
  and source-built records. Unsupported operations are marked `false`/reported
  rather than faked.
- `check`/`update` use the adapter for the manifest's package manager
  (`apt-get`, `pacman`, `dnf`, `apk`). A snapshot is taken before applying
  updates unless `--no-snapshot`.
- Update policy in the manifest: `notify` (default; `check` reports, explicit
  `update` applies), `manual`, `auto` and `security`. `aios-updater auto`
  applies only for `auto`/`security`.
- Source-built software: records in `source_built` keep name, version, source
  URL, build commands, dependencies, installed files, checksum and strategy
  (`rebuild`, `always`, `manual`, `never`). When a dependency changes or the
  strategy requires it, `update` rebuilds with the recorded commands in a
  temporary build directory and updates the manifest. Failures stop the
  rebuild for that item and are reported.
- Snapshots: `auto` selects btrfs/zfs if detected, otherwise tar. Tar snapshots
  archive `<root>/etc` and `<root>/var/lib/aios` into
  `<root>/var/backups/aios/`. A safety snapshot is made before rollback.
  Configuration and updater state roll back; package binaries do not.
- Migrations: scripts in `<root>/etc/aios/migrations/*.sh` run once in sorted
  order with `ROOT`/`AIOS_ROOT` set; applied ids are stored in
  `<root>/var/lib/aios/migrations.json`. A failure stops further migrations.

## 8. Models

```sh
python3 -m aios models list
python3 -m aios models download auto
python3 -m aios models download qwen2.5-3b-instruct-q4km
python3 -m aios models verify qwen2.5-3b-instruct-q4km
python3 -m aios models select
```

Selection by RAM (recommended thresholds): 14B at 24 GB, 7B at 16 GB, 3B at
6 GB, 1.5B at 4 GB, 0.5B at 2 GB. The default bundle is
`qwen2.5-3b-instruct-q4km`. Downloads verify size and SHA-256 before rename;
`--force` overrides a RAM-fit refusal. The model registry file
`models.json` is written next to the models.

During a session the agent can offer the next stronger local model when a
task is blocked after repeated failures. The offer is an approval request; on
explicit approval the model is downloaded, verified, loaded by restarting
`llama-server` and inference continues. Previously failed approaches remain in
task history.

## 9. Logs and diagnostics

| Path | Content |
|---|---|
| `$AIOS_STATE_DIR/memory.sqlite3` | sessions, messages, requirements, tasks, attempts, commands, approvals, checkpoints, documents, sources, events |
| `$AIOS_STATE_DIR/logs/<command_id>.log` | full stdout/stderr and status for each executed command |
| `$AIOS_STATE_DIR/logs/llama-server.log` | llama-server output |
| `<target-root>/var/backups/aios/` | tar snapshots created on the target |
| `<target-root>/var/lib/aios/` | updater state (migrations, snapshots index) |

In the terminal, `/logs` shows recent status/command lines; `read_log` tool
and `aios status` provide details. `/api/state` and `/api/events` serve the same
data to the web UI.

## 10. Environment variables

| Variable | Purpose |
|---|---|
| `AIOS_STATE_DIR` | state and log directory |
| `AIOS_MEMORY_DB` | explicit memory database path |
| `AIOS_MODELS_DIR` | model directory |
| `AIOS_MODEL` | model id override for `chat`/`web`/`run` |
| `AIOS_LLAMA_SERVER` | path to `llama-server` binary |
| `AIOS_LLAMA_DIR` | directory containing `llama-server` |
| `AIOS_LLAMA_URL` | use an already running llama-server URL |
| `AIOS_CTX_SIZE` | override context window tokens |
| `AIOS_SEARXNG_URL` | SearXNG base URL for web search |
| `AIOS_BUSYBOX` | local BusyBox binary for the independent base builder |
| `AIOS_BUSYBOX_DEB_URL`, `AIOS_BUSYBOX_DEB_SHA256` | override package URL/digest for the independent builder |
| `AIOS_GPU_VULKAN=0` | disable Vulkan-based GPU layer auto-selection |
| `AIOS_ROOT` / `ROOT` | target root passed to migration scripts |

CLI flags such as `--model`, `--models-dir`, `--llama-server`,
`--llama-url`, `--context-size`, `--gpu-layers`, `--session`, `--db` take
precedence for that command.

## 11. Troubleshooting

| Symptom | Cause and action |
|---|---|
| `llama-server binary not found` | Install llama.cpp or set `AIOS_LLAMA_SERVER` / `AIOS_LLAMA_DIR` |
| `model ... is not installed` | `python3 -m aios models download auto` |
| `Inference failed after 3 attempts; state saved` | Server crashed or out of memory. State is checkpointed; fix the cause and rerun the same session; the agent continues |
| Plan error `no safe target disk available` | No OS-free disk found. Pass `--target-device /dev/sdX` explicitly or use `--mode rootfs` |
| `rootfs mode with the debian base ... needs root` | Debian/Arch/Fedora bases call debootstrap/pacstrap/dnf and chroot; run as root or use the independent base |
| `APPROVAL REQUIRED` keeps returning | Reply with an explicit yes or no; vague replies are rejected. Check `aios status` for pending approvals |
| Web search returns few results | DuckDuckGo HTML can block automated queries; point `AIOS_SEARXNG_URL` at a SearXNG instance, or rely on the offline official-docs index |
| `sqlite_fts5: false` in selfcheck | Python was built without FTS5; retrieval falls back to LIKE queries, but install a Python with SQLite FTS5 |
| Update says unsupported snapshot | Base filesystem is not btrfs/zfs and tar was disabled (`snapshot_strategy: none`); edit the manifest |
| Interrupted install | Rerun `install_os` or the agent recovers on next start; engine inspects state, skips verified stages and stops for inspection if a destructive stage was interrupted |
| Need to start over | Use `--new-session` for a fresh persistent session; old sessions stay in `aios sessions` |

## 12. Development checks

```sh
python3 -m unittest discover -s tests          # 464 tests (1 skipped)
python3 -m aios selfcheck --json
python3 -m aios benchmark --model qwen2.5-0.5b-instruct-q4km
```
