# ADR 0002 — SQLite with FTS5 for persistent memory

Status: accepted

## Context

The agent must survive context rotations, inference restarts and process
crashes. It needs structured, queryable state: verbatim user requirements,
decisions, facts, a task dependency graph, attempts, errors, command results,
approvals, checkpoints, downloaded documents and source-built software.
Summaries written by the model are not trustworthy as the only record, and
vector retrieval would add another model and RAM cost.

## Decision

Use a single SQLite database (`memory.sqlite3`) with WAL mode,
`synchronous=FULL`, foreign-key checking and 16 normal tables plus one FTS5
table (`search_fts`). Store timestamps as epoch seconds. Store structured
JSON in text columns only for lists and summaries; keep identity, status,
hash and outcome fields as columns. Write checkpoints into the same database.
Raw evidence (messages, requirements, documents, command logs) is preserved;
archiving only sets a flag.

## Consequences

- One file is easy to back up, inspect and move. Transactions make
  requirement/task/checkpoint updates atomic.
- Combined updates to multiple tables are not wrapped in one explicit
  transaction everywhere, so a crash can leave a few redundant rows; the
  checkpoint state machine tolerates this and recovery inspects actual state.
- BM25 keyword retrieval misses synonyms. Critical state is always included in
  the context, so retrieval quality is not a correctness dependency.
- Semantic retrieval is deferred until measured benefits justify a model or
  index dependency.
