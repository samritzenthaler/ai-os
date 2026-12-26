# ADR 0007 — Multi-base installer with a shared staged pipeline

Status: accepted

## Context

The user may request an existing distribution (Debian, Arch, Fedora), a
desktop, a server, a gaming system or an independently constructed minimal
system. The specification forbids tying AI OS to one target distribution while
also requiring verified, reproducible stages, safe handling of existing
operating systems, and support for software outside distribution packages.

## Decision

Represent targets as a base plus a shared pipeline: preflight, partitioning
or prepare, base install, optional source builds, configure, bootloader,
finalize. Each base supplies its own real commands (debootstrap + chroot apt,
pacstrap + arch-chroot, dnf --installroot, or an unprivileged BusyBox rootfs
builder script with a pinned busybox-static digest). A 60-component catalog
maps components to apt/pacman/dnf/source package names and dependency rules.
A compatibility resolver interprets the request and hardware, chooses the
display stack and GPU driver, flags proprietary approvals and records
compromises. A verifier checks the resulting root with typed checks; stages
and commands use checkpoints and idempotency keys for crash recovery.

## Consequences

- Plans are testable without root by inspecting commands, generated files and
  checks; the independent builder can be run unprivileged into a directory.
- Real `debootstrap`, `pacstrap`, `dnf` and disk operations remain unverified
  in the sandbox and must be tested on a privileged host.
- Package names can drift between distribution releases; install failures are
  reported and can be repaired by the agent instead of assumed successful.
- The independent base favours minimalism over desktop support; unsupported
  components are skipped with explicit warnings.
