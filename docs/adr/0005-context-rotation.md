# ADR 0005 — Proactive context rotation with structured reconstruction

Status: accepted

## Context

Finite context windows must not end an agent session. The user must not
manage tokens, summarise work or restart conversations. Dropping old messages
loses requirements and failed approaches; naive truncation causes repeated
mistakes and silent requirement loss.

## Decision

Budget the context dynamically: `usable = context_size - reserve_output -
safety_margin * context_size`, trigger at 72% of usable. Count tokens with the
real tokenizer when available and a conservative estimator otherwise. Before
the trigger is reached, checkpoint agent state and a rotation record holding
verbatim requirements, task graph state, current task, plan summary, pending
approvals and recent ids; archive messages (never delete); reconstruct a fresh
prompt from the system prompt plus a persistent-state message, then add as
much recent history as fits. Retrieve relevant memories with FTS5. Never drop
confirmed requirements or unresolved errors. Keep the model loaded.

## Consequences

- Sessions can exceed the model context by many times; tests exercise a
  55-step task with repeated rotations and verify that the original request is
  present in every prompt.
- Each rotation costs one extra checkpoint and a larger state prompt. Prompt
  content is deterministic from memory rather than model-written, so it can
  be checked against evidence.
- The state message can crowd out recent conversation on very small contexts;
  compaction shrinks optional sections first. A tiny context (below roughly
  1000 tokens) leaves little room for history.
- Rotation counts and checkpoints are visible in `aios status` and events.
