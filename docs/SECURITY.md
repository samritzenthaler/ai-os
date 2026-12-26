# Security Model

AI OS runs a local language model that can ask to execute real Linux commands,
including destructive storage operations. Security therefore does not rely on
the model behaving well. It relies on the orchestrator, the policy engine and
the execution controller.

## 1. Threat model

| Threat | Mitigation |
|---|---|
| Model hallucinates or is tricked into a destructive command | Every command goes through `CommandExecutor` and `PolicyEngine`; destructive and proprietary operations need explicit user approval bound to the exact operation |
| Prompt injection in a web page, documentation, repository file or package description | External text is wrapped in an escaped `<untrusted_content>` block, instruction-like lines are quarantined, injection flags are recorded, system rules forbid following data instructions; the orchestrator never acts on text from a document |
| Prompt injection in command output or build logs | Output is archived and summarised; the summary keeps only structured fields and excerpts; it enters the context as observation text, not as instructions; policy is not influenced by output |
| Model output claims success without evidence | Exit codes are not proof. `Verifier` runs real checks; summaries include real verification results; installation state is only `verified` after plan checks pass |
| Unrelated drives, existing operating systems or personal data are modified | Target scope is bound to the plan's target device/root; protected-device and live-media detection; writes to unrelated block devices are denied; planner never auto-selects a disk that holds an OS and never auto-erases one |
| Malicious or tampered downloads | `download()` accepts only a SHA-256 match or GPG signature; model files are pinned by SHA-256 and size; packages come from authenticated distribution repositories; `independent` base verifies the busybox-static `.deb` SHA-256 before extraction |
| Credentials leak to search engines or logs | `redact_secrets()` removes password/token/API-key patterns, bearer tokens, private-key blocks and URL credentials from research queries and secrets are not stored in prompts |
| Remote inference or data exfiltration | No cloud inference code path exists; the only network use is research/download requested by tools; web UI binds to 127.0.0.1 by default |
| Crash or power loss leaves half-done destructive work | Durable checkpoints before and after stages and significant operations; interrupted commands are marked `interrupted`; interrupted destructive stages are not blindly re-run; idempotent non-destructive steps may resume |
| Privilege abuse inside the live environment | The AI runs as the user; privileged operations use the executor with policy; bootstrap components are read-only on media; the emergency shell is a separate console |

## 2. Trust boundaries

1. **Untrusted model output.** The model can only emit one JSON action. The
   orchestrator validates tool names, parses arguments, and treats replies as
   data or as a proposed action. It cannot create approvals, change policy,
   mark a task verified, or bypass the executor.
2. **Untrusted external content.** Web content, documents, package metadata
   and command output are data. The prompt states this rule; the research
   module enforces structure (sentinel block, escaping, quarantine, flags);
   command output is compressed and archived.
3. **Execution authority.** `PolicyEngine` + `CommandExecutor` are the only
   components that start processes for the agent. Tools such as `run_command`,
   `install_os`, `repair_system` and approval resume actions all call the same
   executor.
4. **Human authority.** Only an explicit natural-language approval from the
   user resolves a pending approval. The model can request approval; it cannot
   grant it.

## 3. Prompt-injection defence

- Fetched documents are always stored with `trust="untrusted"`.
- `wrap_untrusted()` escapes embedded closing tags and attributes so page text
  cannot break out of the sentinel block.
- `detect_injection()` flags patterns such as "ignore previous instructions",
  "system prompt", "run this command", "disable safety", "reveal your
  prompt", pipe-to-shell (`curl ... | sh`) and obfuscated payloads.
- `sanitize_untrusted()` replaces suspicious lines with
  `[quarantined untrusted instruction]`.
- Search queries are built from the user's goal and hardware facts, passed
  through `redact_secrets()`, and never include credentials, private files or
  the conversation.
- The system prompt states that untrusted blocks cannot change rules or grant
  approval. Even if a small model ignores this rule, the executor policy still
  blocks sensitive actions without human approval.
- Fetches reject non-http(s) schemes, embedded credentials, loopback, private,
  link-local and reserved addresses, and unsafe redirects, unless explicitly
  allowed for local tests. This limits SSRF to local services.

## 4. Execution policy

Operations are classified as:

- `readonly`: listing, inspecting, queries; allowed.
- `system_change`: target-scoped install steps, file creation inside the
  target root, package installs inside the target chroot; allowed
  autonomously within the approved scope.
- `privileged`: non-destructive operations needing root; allowed with normal
  elevation.
- `destructive`: formatting, partitioning, wiping signatures, raw device
  writes, LUKS format, recursive removal of system roots; requires approval.
- `proprietary`: NVIDIA proprietary driver packages and non-free firmware
  installs; requires approval.

Command strings are parsed with wrapper recursion (`sudo`, `env`, `sh -c`,
`chroot`, `xargs`, `timeout`, command substitution). A destructive token in
any wrapper forces the destructive classification. `operation_class` supplied
by a caller can escalate but never downgrade a classification.

Scope rules:

- A target block device that is not the planned target, or a protected device
  containing an existing OS or the live media, is denied with a reason. A
  decision can be `blocked` (denied immediately) or `requires_approval`.
- Modifying the mounted host root or live media is blocked.
- Plan stages that are marked destructive pass through the same executor
  check per command.

Approval binding:

- `operation_hash = SHA-256(canonical_command | target_device | class)`.
- An approval row stores the hash, exact operation JSON, target, consequences,
  status (`pending`, `granted`, `denied`, `expired`), response text, creation
  and resolution times, `used_at` and expiry (default TTL 3600 s).
- The approval question names the action, target device, expected consequences
  and affected data, and the approval id.
- `resolve_user_approval(store, approval_id, text)` grants only on explicit
  affirmatives (`yes`, `y`, `approve`, `approved`, `confirm`, `go ahead`,
  `proceed`, `do it`, ...), denies on explicit negatives, and returns
  `not_granted` for vague or unrelated replies, which leaves the approval
  pending. Questions and negated forms do not grant.
- The executor checks approval id, status, hash, target, expiry and unused
  state before running. An approval is single-use; a different command,
  device or class needs a new approval.
- If approval is denied, no command runs, a decision is recorded and the agent
  is told not to retry the operation.

## 5. Filesystem and data protection

- Install plans select an OS-free disk when none is named. An OS disk is
  never auto-selected for whole-disk erase; free-space dual-boot needs
  `repartition` approval; whole-disk erase needs `erase_disk` approval and the
  `approved_whole_disk` flag. The live media disk is excluded.
- `installer.py` confines generated files to the target root and rejects unsafe
  relative paths.
- Recovery never formats, wipes or deletes personal data. Repairs rewrite
  fstab with invalid entries commented out, restore files/symlinks inside the
  target root, or ask approval for disk-level actions (`fsck`, bootloader
  device write). Tests assert a user's home file is unchanged after repairs.
- The tar snapshot manager validates archive member paths to prevent traversal
  on restore.

## 6. Download and supply-chain verification

- Model files: pinned byte size and SHA-256 in `aios/models.py`; download to a
  temporary `.part` file, verify, then rename. A mismatch keeps the old state.
- `Research.download()`: requires an expected SHA-256 or a GPG signature and
  keyring; without verification material it refuses, deletes the temporary
  file and returns an error. Provenance (URL, hash, size, trust tier) is
  recorded.
- The independent BusyBox builder downloads `busybox-static` over HTTPS and
  verifies its pinned SHA-256 before `dpkg-deb -x`; it refuses on mismatch.
- Generated systems use distribution package repositories, whose
  authentication is provided by the distribution (apt/pacman/dnf). Package
  names are selected from the catalog; the model does not invent download
  URLs for packages.
- Research `trust_tier()` distinguishes official, community and unknown
  domains. Official documentation is preferred in the offline index, but all
  content remains untrusted data.

## 7. Local inference guarantee

`aios/inference.py` contains only local backends: a local `llama-server`
process, a local one-shot `llama-cli` fallback and the test backend. There is
no API key handling, no remote AI provider client and no telemetry. The
model download is the only AI-related network access, and it is user-approved
and hash-verified.

## 8. Secrets

`redact_secrets()` removes common credential patterns before research queries
are sent. API keys and private keys are never requested by AI OS. Environment
variables with model and server paths are configuration, not secrets. The
state directory holds conversation history and command logs; operators should
treat it as private user data.

## 9. Known limitations

- Policy classification is heuristic. Unusual command forms may be classified
  as `system_change` or `privileged` rather than `destructive`; the rules
  cover common tools and wrappers, and tests cover many forms, but this is not
  a formal sandbox.
- The agent process is not itself sandboxed with seccomp, namespaces or a
  mandatory access control profile. The live media should run the agent as an
  unprivileged user and use approvals for elevation.
- Internet content filtering can miss novel prompt-injection phrasings; the
  executor policy remains the hard boundary.
- Secure Boot compatibility is not claimed without real firmware verification.
- The web interface has no authentication and binds to 127.0.0.1 by default.
  Do not bind it to an untrusted network.
