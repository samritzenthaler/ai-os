# ADR 0008 — Universal updater as a standalone, package-manager-neutral tool

Status: accepted

## Context

Generated systems must be maintainable without a language model. They may be
Debian-family, Arch, Fedora or independent, may contain distribution packages
and independently compiled software, and may or may not support filesystem
snapshots. The specification requires one maintenance interface that reports
unsupported operations honestly and tracks source builds for rebuilds.

## Decision

Implement `aios/updater/` as a standard-library-only package that imports no
inference, orchestrator or executor module (enforced by a test). It reads a
JSON manifest at `/etc/aios/system.json`. Package-manager adapters for apt,
pacman, dnf and apk declare capabilities and generate commands; a null adapter
reports unsupported. Source-built records keep version, URL, build commands,
dependencies, installed files, checksum and strategy; rebuilds run when
dependencies change. Snapshots use tar of configuration and updater state by
default, with btrfs/zfs command generation when detected. Migrations are
one-shot shell scripts recorded in state. CLI, text UI and optional
zenity/kdialog GUI are included.

## Consequences

- Updates, rollbacks, migrations and source rebuilds work without loading the
  model, saving RAM and avoiding model dependency for maintenance.
- Tar rollback restores configuration and updater state, not package
  binaries; btrfs/zfs paths were only tested through injected runners.
- Real package-manager upgrades and rebuilding large upstream projects were
  not executed in the sandbox; the generated independent base lacks Python
  until added.
- Honest capability reporting means some operations return "unsupported"
  instead of being emulated.
