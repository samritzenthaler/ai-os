# ADR 0001 — Python standard library, modular monolith

Status: accepted

## Context

AI OS needs one codebase that runs on the minimal installation media and on
systems built from it. It must provide persistent SQLite storage, an HTTP
server, a curses interface, HTML parsing, archive handling, subprocess control
and a test framework without a dependency installation step. The sandbox has a
prebuilt Python 3.12 and no Rust or Go toolchain.

## Decision

Implement the platform as one Python 3.11+ package (`aios/`) that uses only
the standard library. Keep components in separate modules with explicit
contracts (`docs/INTERFACES.md`) rather than separate processes or packages.
`sqlite3`, `http.server`, `curses`, `html.parser`, `tarfile`, `subprocess`,
`urllib` and `unittest` cover the needs.

## Consequences

- No third-party runtime dependencies to vendor or audit. The whole platform
  can start on any Linux with Python 3.11+.
- The agent, installer, updater and UI share typed dataclasses and are tested
  with one command (`python3 -m unittest discover -s tests`).
- Python has a larger memory footprint than a static Go/Rust binary. The
  installer media must ship Python, and the independent BusyBox base does not
  include it by default (`python_required: false` in its manifest).
- FTS5 support depends on how Python's SQLite is built. `aios selfcheck`
  reports it, and retrieval falls back to `LIKE` if FTS5 is missing.
