# Internal module contracts

Python 3.11+ standard library only.  Tests use `unittest`.  Run everything from the
repository root: `python3 -m unittest discover -s tests`.

## Shared modules (owned by the integrator; do not edit)

- `aios/types.py`  dataclasses: `HardwareInventory`, `Disk`, `Partition`, `GPU`,
  `Component`, `PlannedStage`, `InstallPlan`, `CheckResult`, `VerificationResult`,
  `CommandResult`, `PolicyDecision`, `SearchResult`, `Document`, `DownloadResult`,
  `Resolution`.  All support `to_dict()` / `from_dict()`.
- `aios/util.py`   `canonical_json`, `canonical_command`, `sha256_text`,
  `sha256_file`, `redact_secrets`, `clip`.
- `aios/paths.py`  `state_dir()`, `logs_dir()`, `memory_db()`, `models_dir()`, `cache_dir()`.
- `aios/memory.py` `MemoryStore` (SQLite + FTS5).  Key methods: sessions, messages,
  requirements, decisions, facts, tasks (+deps, attempts), errors, commands
  (`start_command`, `finish_command`, `get_command`, `list_commands`,
  `find_idempotent`), checkpoints, approvals (`create_approval`, `get_approval`,
  `find_approval`, `set_approval_status`, `mark_approval_used`, `list_approvals`),
  documents, sources, events, `search`.

## Verification check specification

A check is a dict `{"type": <type>, ..., "critical": bool}`.  Implemented types:

- `file_exists`  `path` (relative to target root), optional `min_size`
- `glob_exists`  `pattern` (glob relative to root)
- `executable`   `path`, optional `run` (command in chroot) – file exists with exec bit
- `config_contains` `path`, `pattern` (regex)
- `fstab_valid`  `path` (default `etc/fstab`) – every non-comment line has 6 fields,
  root entry present, no `UUID=` entry that cannot be checked offline
- `bootloader_has_kernel` `path` (grub.cfg / loader entry), `pattern` optional
- `service_enabled` `unit`, optional `path` (default `etc/systemd/system/multi-user.target.wants`)
- `package_installed` `name` (checks `var/lib/dpkg/status` or `lib/apk/db/installed` or
  `var/lib/pacman/local` when no runner; else package manager query through runner)
- `file_not_empty` `path`
- `symlink_resolves` `path`
- `lib_resolves` `path`, `libs`: list[str] – binaries/libs present (offline check)
- `display_stack` `server`: `x11` | `wayland`
- `updater_manifest` `path` (default `etc/aios/system.json`) – valid JSON with required keys
- `custom` `command` (argv list; run through runner in chroot) `expect_exit`: 0

`Verifier(root, runner=None).verify(checks) -> VerificationResult`.
`runner` is a callable `(argv: list[str], timeout: int) -> tuple[int, str, str]` or an
object with `.run(argv, timeout=...)`; when `None`, command checks are skipped or
performed offline on the root.

## Plan stages

Each `PlannedStage.commands` item is a `str` (shell command) or `list[str]` (argv).
Commands run on the host; commands that operate inside the target root must include
the target root path explicitly (e.g. `["chroot", root, "apt-get", ...]`,
`debootstrap ... root mirror`).  `stage.files` maps root-relative paths to text
content.  `stage.verify_checks` run after the stage; `plan.verify_checks` run at
the end.  Destructive stages carry `destructive=True` and their commands require
approval through the executor policy.

## Executor

`aios.executor.CommandExecutor(store, session_id=..., logs_dir=..., policy=None,
runner=None, default_timeout=...)`:
`execute(command, *, task_id="", cwd=None, env=None, timeout=None, privileged=False,
operation_class=None, target_device=None, approval_id=None, idempotency_key="",
verifier=None, shell=None) -> CommandResult`.
`aios.policy.PolicyEngine` + `aios.policy.resolve_user_approval(store, approval_id,
text)` and `aios.policy.compute_operation_hash(command, target_device, operation_class)`.

## Catalog / compatibility

`aios.catalog.CATALOG` (list[Component]), `get_component(id)`, `all_components()`,
`find_by_category(cat)`, `package_names(component_id, base)`.
`aios.compat.resolve(request, inventory, *, base="auto", explicit_components=None,
encrypted=False) -> Resolution`.
`aios.hardware.inspect(...) -> HardwareInventory`.

## Planner

`aios.planner.build_plan(request, inventory, *, base="auto", target_device=None,
target_root="/mnt/aios-target", mode="disk", os_name=None, encrypted=False,
updater_policy="notify", approved_whole_disk=False, resolution=None) -> InstallPlan`.
Also `choose_target_disk(inventory, request="")` and `render_plan_summary(plan) -> str`.

## Installer / verifier / recovery

`aios.installer.InstallEngine(store, executor, session_id, verifier=None,
on_event=None, task_id="")` with `execute_plan(plan) -> InstallRunResult`,
`recover(plan) -> InstallRunResult`, `pause()`, `resume()`.
`aios.verifier.Verifier(root, runner=None)`.
`aios.recovery.RecoveryController(store, executor, session_id, runner=None)` with
`diagnose(target_root) -> RecoveryReport`, `plan_repair(report) -> list[RepairAction]`,
`execute_repair(actions, approvals=None) -> list[CommandResult]`.

## Updater (standalone, no AI model)

`aios.updater.cli.main(argv=None, runner=None) -> int`, `aios.updater.service.Updater`
with `--root` support for testing.  Manifest: `/etc/aios/system.json`.

## Agent / UI events

`aios.orchestrator.Agent`: `submit_user_message(text)`, `run(on_event=None,
stop_event=None)`, `resolve_approval(approval_id, text)`, `pause()`, `resume()`,
`cancel()`.  Events are dicts with `"type"` in: `assistant_delta` (text),
`assistant_message` (text), `user_message` (text), `status` (operation, detail),
`approval_required` (approval_id, question), `plan` (plan), `task_update` (task),
`rotation` (count), `done`, `error` (message).

## Ownership

Do not edit files outside your assigned list.  Do not run git commands.
