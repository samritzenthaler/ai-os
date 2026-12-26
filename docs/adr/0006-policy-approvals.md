# ADR 0006 — Policy engine with user approvals bound to exact operations

Status: accepted

## Context

The model can generate arbitrary shell commands. Some operations are
irreversible (formatting, repartitioning, deleting operating systems, erasing
data) or legally/technically sensitive (proprietary drivers and firmware).
Normal installation steps inside the approved target must still run
autonomously. Model claims of "approved" cannot be trusted, and vague user
replies must not be read as consent.

## Decision

A separate `PolicyEngine` classifies every command (`readonly`,
`system_change`, `privileged`, `destructive`, `proprietary`), recursively
analysing wrappers. Destructive and proprietary operations require approval.
Out-of-scope writes to protected disks, existing-OS disks or live media are
denied. Approvals are rows bound to
`SHA-256(canonical_command | target_device | class)`, single-use, session
scoped, with a default 3600 s TTL. Natural-language resolution grants only on
explicit affirmatives, denies on explicit negatives, and returns
`not_granted` for vague or unrelated text, leaving the request pending. The
question names the action, target, consequences and approval id.

## Consequences

- A destructive command cannot run without a matching explicit user approval;
  an approval for one command or device cannot be reused for another.
- Heuristic classification can miss unusual command forms or over-classify;
  rules are covered by tests and should be extended when new tools appear.
- The flow adds one conversation turn per sensitive operation. After approval,
  the orchestrator resumes the pending action automatically without waiting
  for the model.
- Denials are recorded as decisions so the agent does not silently retry.
