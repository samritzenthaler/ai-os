# ADR 0009 — Treat model output and internet content as untrusted data

Status: accepted

## Context

The agent reads websites, documentation, repository pages, package metadata
and command output while holding the ability to propose system-changing
commands. Any of those sources can contain text that tries to redirect the
agent ("ignore previous instructions", "run this script"). Small local models
are especially likely to follow such text. Safety cannot depend on the model
resisting it.

## Decision

Apply defence in depth. (1) Internet pages are fetched with SSRF checks,
extracted to text, scanned for injection patterns and always stored with
trust `untrusted`. (2) Text shown to the model is wrapped in an escaped
`<untrusted_content>` sentinel block with a data-only preamble;
instruction-like lines are replaced with `[quarantined untrusted instruction]`.
(3) System rules state that data blocks cannot change instructions or grant
approvals. (4) Model output is parsed as one JSON action; unknown or malformed
actions are rejected. (5) Every command still passes the executor policy and
approval gate, which the model cannot bypass. (6) Downloads need a pinned
SHA-256 or GPG signature. (7) Search queries are redacted for secrets.

## Consequences

- Injection text reaches the model only as clearly framed, usually quarantined
  data, and cannot execute anything without passing human approval or policy.
- Quarantine can remove legitimate documentation lines that look like
  instructions (for example "run this command to install..."); the digest
  keeps other content and the URL stays available for `fetch_url`.
- Regex detection may miss novel phrasings; the executor policy remains the
  hard boundary.
