"""Persistent external memory for the AI OS agent.

SQLite (with WAL and FTS5) stores structured, searchable records outside the
language-model context window.  Original evidence (messages, requirements,
command summaries, documents) is preserved so summaries can be checked against
their sources.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from .paths import memory_db
from .util import canonical_json

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    title TEXT DEFAULT '',
    kind TEXT DEFAULT 'install',
    active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    kind TEXT DEFAULT 'chat',
    archived INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS requirements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT DEFAULT 'user',
    status TEXT DEFAULT 'active',
    priority INTEGER DEFAULT 5,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_req_session ON requirements(session_id, status);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    decision TEXT NOT NULL,
    rationale TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS facts (
    session_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT DEFAULT '',
    verified INTEGER DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, key)
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    parent_id TEXT,
    title TEXT NOT NULL,
    objective TEXT DEFAULT '',
    requirements TEXT DEFAULT '[]',
    status TEXT DEFAULT 'pending',
    priority INTEGER DEFAULT 5,
    plan TEXT DEFAULT '[]',
    result TEXT DEFAULT '',
    verification TEXT DEFAULT '{}',
    failure_count INTEGER DEFAULT 0,
    recovery_state TEXT DEFAULT '{}',
    depth INTEGER DEFAULT 0,
    sort_order INTEGER DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id, status);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id TEXT NOT NULL,
    depends_on TEXT NOT NULL,
    PRIMARY KEY (task_id, depends_on)
);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    approach TEXT NOT NULL,
    approach_hash TEXT DEFAULT '',
    outcome TEXT DEFAULT 'unknown',
    command_id TEXT DEFAULT '',
    error_signature TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id);

CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    task_id TEXT DEFAULT '',
    signature TEXT NOT NULL,
    detail TEXT DEFAULT '',
    resolved INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    task_id TEXT DEFAULT '',
    command TEXT NOT NULL,
    cwd TEXT DEFAULT '',
    status TEXT DEFAULT 'running',
    exit_code INTEGER,
    started_at REAL NOT NULL,
    ended_at REAL,
    duration REAL DEFAULT 0,
    summary TEXT DEFAULT '{}',
    log_path TEXT DEFAULT '',
    approval_id TEXT DEFAULT '',
    idempotency_key TEXT DEFAULT '',
    operation_class TEXT DEFAULT 'readonly',
    target_device TEXT DEFAULT '',
    result_hash TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_commands_session ON commands(session_id, started_at);

CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    label TEXT DEFAULT '',
    state TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_session ON checkpoints(session_id, id);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    task_id TEXT DEFAULT '',
    operation_hash TEXT NOT NULL,
    operation TEXT NOT NULL,
    target_device TEXT DEFAULT '',
    consequences TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    response_text TEXT DEFAULT '',
    created_at REAL NOT NULL,
    resolved_at REAL,
    used_at REAL,
    expires_at REAL
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT DEFAULT '',
    content TEXT DEFAULT '',
    sha256 TEXT DEFAULT '',
    trust TEXT DEFAULT 'untrusted',
    injection_flags TEXT DEFAULT '[]',
    fetched_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT DEFAULT '',
    source_url TEXT DEFAULT '',
    build_commands TEXT DEFAULT '[]',
    dependencies TEXT DEFAULT '[]',
    installed_files TEXT DEFAULT '[]',
    checksum TEXT DEFAULT '',
    update_strategy TEXT DEFAULT 'rebuild',
    metadata TEXT DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(session_id, name)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    type TEXT NOT NULL,
    data TEXT DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, id);

CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    session_id UNINDEXED,
    kind UNINDEXED,
    ref_id UNINDEXED,
    title,
    content,
    tokenize = 'unicode61'
);
"""

_JSON_TASK_FIELDS = ("requirements", "plan", "verification", "recovery_state")
_JSON_COMMAND_FIELDS = ("summary",)


class MemoryStore:
    """Thread-safe persistent store.  One instance can be shared by threads."""

    def __init__(self, path: str | Path | None = None):
        self.path = str(path or memory_db())
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(_SCHEMA)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._conn.commit()

    # -- low level ---------------------------------------------------------
    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return [dict(r) for r in cur.fetchall()]

    def _one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            row = cur.fetchone()
            return dict(row) if row else None

    def close(self) -> None:
        with self._lock:
            self._conn.commit()
            self._conn.close()

    def _tx(self):
        return _Transaction(self)

    # -- indexing ----------------------------------------------------------
    def _index(self, session_id: str, kind: str, ref_id: Any, title: str, content: str) -> None:
        text = content or ""
        if len(text) > 200_000:
            text = text[:200_000]
        self._exec("DELETE FROM search_fts WHERE kind=? AND ref_id=? AND session_id=?", (kind, str(ref_id), session_id))
        self._exec(
            "INSERT INTO search_fts(session_id, kind, ref_id, title, content) VALUES(?,?,?,?,?)",
            (session_id, kind, str(ref_id), title or "", text),
        )

    @staticmethod
    def _fts_query(query: str) -> str:
        tokens = re.findall(r"[A-Za-z0-9_./+\-]+", query or "")
        tokens = [t for t in tokens if len(t) >= 2][:24]
        if not tokens:
            return ""
        return " OR ".join('"' + t.replace('"', "") + '"' for t in tokens)

    def search(self, session_id: str, query: str, kinds: list[str] | None = None, limit: int = 8,
               include_other_sessions: bool = False) -> list[dict]:
        """Full-text retrieval over memories, ranked by BM25."""
        match = self._fts_query(query)
        if not match:
            return []
        params: list[Any] = [match]
        where = "search_fts MATCH ?"
        if not include_other_sessions:
            where += " AND session_id = ?"
            params.append(session_id)
        if kinds:
            where += " AND kind IN (%s)" % ",".join("?" for _ in kinds)
            params.extend(kinds)
        params.append(max(limit * 4, 20))
        try:
            rows = self._query(
                f"SELECT kind, ref_id, title, snippet(search_fts, 4, '<<', '>>', '...', 24) AS snippet, "
                f"bm25(search_fts) AS score, session_id FROM search_fts WHERE {where} "
                f"ORDER BY score LIMIT ?",
                params,
            )
        except sqlite3.OperationalError:
            # A malformed query can still trip FTS; fall back to LIKE.
            rows = self._query(
                "SELECT kind, ref_id, title, '' AS snippet, 0.0 AS score, session_id FROM search_fts "
                "WHERE content LIKE ? AND session_id = ? LIMIT ?",
                (f"%{query[:80]}%", session_id, limit),
            )
        return rows[:limit]

    # -- sessions ----------------------------------------------------------
    def create_session(self, title: str = "", kind: str = "install") -> str:
        sid = "s_" + uuid.uuid4().hex[:12]
        t = time.time()
        self._exec(
            "INSERT INTO sessions(id, created_at, updated_at, title, kind, active) VALUES(?,?,?,?,?,1)",
            (sid, t, t, title, kind),
        )
        return sid

    def get_or_create_active_session(self, kind: str = "install") -> str:
        row = self._one("SELECT id FROM sessions WHERE active=1 AND kind=? ORDER BY created_at DESC LIMIT 1", (kind,))
        if row:
            return row["id"]
        return self.create_session(kind=kind)

    def get_session(self, session_id: str) -> dict | None:
        return self._one("SELECT * FROM sessions WHERE id=?", (session_id,))

    def update_session(self, session_id: str, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE sessions SET {cols} WHERE id=?", (*fields.values(), session_id))

    def list_sessions(self, active_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM sessions" + (" WHERE active=1" if active_only else "") + " ORDER BY created_at DESC"
        return self._query(sql)

    # -- messages ----------------------------------------------------------
    def add_message(self, session_id: str, role: str, content: str, kind: str = "chat", archived: int = 0) -> int:
        t = time.time()
        cur = self._exec(
            "INSERT INTO messages(session_id, role, content, kind, archived, created_at) VALUES(?,?,?,?,?,?)",
            (session_id, role, content, kind, int(bool(archived)), t),
        )
        self.update_session(session_id)
        return int(cur.lastrowid)

    def recent_messages(self, session_id: str, limit: int = 20, include_archived: bool = False,
                        kinds: list[str] | None = None) -> list[dict]:
        sql = "SELECT * FROM messages WHERE session_id=?"
        params: list[Any] = [session_id]
        if not include_archived:
            sql += " AND archived=0"
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" for _ in kinds)
            params.extend(kinds)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = self._query(sql, params)
        rows.reverse()
        return rows

    def get_message(self, message_id: int) -> dict | None:
        return self._one("SELECT * FROM messages WHERE id=?", (message_id,))

    def all_messages(self, session_id: str, include_archived: bool = True) -> list[dict]:
        return self._query("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,))

    def archive_messages(self, session_id: str, before_id: int | None = None) -> int:
        """Archive (never delete) detailed messages.  Returns rows archived."""
        with self._lock:
            if before_id is None:
                cur = self._conn.execute("UPDATE messages SET archived=1 WHERE session_id=? AND archived=0", (session_id,))
            else:
                cur = self._conn.execute(
                    "UPDATE messages SET archived=1 WHERE session_id=? AND archived=0 AND id<=?",
                    (session_id, before_id),
                )
            self._conn.commit()
            return cur.rowcount

    def mark_message(self, message_id: int, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE messages SET {cols} WHERE id=?", (*fields.values(), message_id))

    # -- requirements ------------------------------------------------------
    def add_requirement(self, session_id: str, text: str, source: str = "user", priority: int = 5,
                        status: str = "active") -> int:
        t = time.time()
        cur = self._exec(
            "INSERT INTO requirements(session_id, text, source, status, priority, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (session_id, text, source, status, priority, t, t),
        )
        rid = int(cur.lastrowid)
        self._index(session_id, "requirement", rid, "Requirement", text)
        return rid

    def list_requirements(self, session_id: str, status: str | None = "active") -> list[dict]:
        if status:
            return self._query(
                "SELECT * FROM requirements WHERE session_id=? AND status=? ORDER BY priority DESC, id",
                (session_id, status),
            )
        return self._query("SELECT * FROM requirements WHERE session_id=? ORDER BY priority DESC, id", (session_id,))

    def update_requirement(self, req_id: int, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE requirements SET {cols} WHERE id=?", (*fields.values(), req_id))
        row = self._one("SELECT * FROM requirements WHERE id=?", (req_id,))
        if row:
            self._index(row["session_id"], "requirement", req_id, "Requirement", row["text"])

    def get_requirement(self, req_id: int) -> dict | None:
        return self._one("SELECT * FROM requirements WHERE id=?", (req_id,))

    # -- decisions ---------------------------------------------------------
    def add_decision(self, session_id: str, topic: str, decision: str, rationale: str = "") -> int:
        cur = self._exec(
            "INSERT INTO decisions(session_id, topic, decision, rationale, created_at) VALUES(?,?,?,?,?)",
            (session_id, topic, decision, rationale, time.time()),
        )
        did = int(cur.lastrowid)
        self._index(session_id, "decision", did, topic, f"{decision}. {rationale}")
        return did

    def list_decisions(self, session_id: str, limit: int = 50, status: str | None = None) -> list[dict]:
        if status:
            return self._query(
                "SELECT * FROM decisions WHERE session_id=? AND status=? ORDER BY id DESC LIMIT ?",
                (session_id, status, limit),
            )
        return self._query("SELECT * FROM decisions WHERE session_id=? ORDER BY id DESC LIMIT ?", (session_id, limit))

    # -- facts -------------------------------------------------------------
    def set_fact(self, session_id: str, key: str, value: Any, source: str = "", verified: bool = False) -> None:
        if not isinstance(value, str):
            value = canonical_json(value)
        self._exec(
            "INSERT INTO facts(session_id, key, value, source, verified, updated_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(session_id, key) DO UPDATE SET value=excluded.value, source=excluded.source, "
            "verified=excluded.verified, updated_at=excluded.updated_at",
            (session_id, key, value, source, int(bool(verified)), time.time()),
        )
        self._index(session_id, "fact", key, key, value)

    def get_fact(self, session_id: str, key: str, default: Any = None) -> Any:
        row = self._one("SELECT value FROM facts WHERE session_id=? AND key=?", (session_id, key))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (ValueError, TypeError):
            return row["value"]

    def list_facts(self, session_id: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for row in self._query("SELECT key, value FROM facts WHERE session_id=? ORDER BY updated_at", (session_id,)):
            try:
                out[row["key"]] = json.loads(row["value"])
            except (ValueError, TypeError):
                out[row["key"]] = row["value"]
        return out

    # -- tasks -------------------------------------------------------------
    def add_task(self, session_id: str, title: str, objective: str = "", parent_id: str | None = None,
                 requirements: list[Any] | None = None, priority: int = 5, deps: list[str] | None = None,
                 verification: dict | list | None = None, task_id: str | None = None,
                 status: str = "pending", depth: int | None = None, plan: list | None = None) -> str:
        tid = task_id or ("t_" + uuid.uuid4().hex[:10])
        if depth is None:
            if parent_id:
                parent = self.get_task(parent_id)
                depth = (parent["depth"] + 1) if parent else 0
            else:
                depth = 0
        t = time.time()
        max_order = self._one("SELECT COALESCE(MAX(sort_order), 0) AS m FROM tasks WHERE session_id=?", (session_id,))
        order = (max_order["m"] if max_order else 0) + 1
        verification_json = verification if isinstance(verification, str) else canonical_json(verification or {})
        self._exec(
            "INSERT INTO tasks(id, session_id, parent_id, title, objective, requirements, status, priority, plan, "
            "result, verification, failure_count, recovery_state, depth, sort_order, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?)",
            (
                tid, session_id, parent_id, title, objective,
                canonical_json(requirements or []), status, priority, canonical_json(plan or []), "",
                verification_json, "{}", depth, order, t, t,
            ),
        )
        for dep in deps or []:
            self.add_dependency(tid, dep)
        self._index(session_id, "task", tid, title, f"{objective} {' '.join(str(r) for r in (requirements or []))}")
        return tid

    def _task_row(self, row: dict | None) -> dict | None:
        if not row:
            return None
        for field in _JSON_TASK_FIELDS:
            try:
                row[field] = json.loads(row[field]) if row.get(field) else ({} if field == "verification" else [] if field != "recovery_state" else {})
            except (ValueError, TypeError):
                if field == "verification":
                    row[field] = {}
                elif field == "recovery_state":
                    row[field] = {}
                else:
                    row[field] = []
        row["deps"] = [r["depends_on"] for r in self._query("SELECT depends_on FROM task_deps WHERE task_id=?", (row["id"],))]
        return row

    def get_task(self, task_id: str) -> dict | None:
        return self._task_row(self._one("SELECT * FROM tasks WHERE id=?", (task_id,)))

    def list_tasks(self, session_id: str, status: str | None = None, include_children: bool = True) -> list[dict]:
        sql = "SELECT * FROM tasks WHERE session_id=?"
        params: list[Any] = [session_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        if not include_children:
            sql += " AND parent_id IS NULL"
        sql += " ORDER BY priority DESC, depth ASC, sort_order ASC"
        return [self._task_row(r) for r in self._query(sql, params)]

    def update_task(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        for f in _JSON_TASK_FIELDS:
            if f in fields and not isinstance(fields[f], str):
                fields[f] = canonical_json(fields[f])
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))
        row = self.get_task(task_id)
        if row:
            self._index(row["session_id"], "task", task_id, row["title"],
                        f"{row['objective']} {row['result']} {row['status']}")

    def delete_task(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM task_deps WHERE task_id=? OR depends_on=?", (task_id, task_id))
            self._conn.execute("DELETE FROM attempts WHERE task_id=?", (task_id,))
            self._conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            self._conn.commit()

    def add_dependency(self, task_id: str, depends_on: str) -> None:
        if task_id == depends_on:
            raise ValueError("A task cannot depend on itself")
        self._exec("INSERT OR IGNORE INTO task_deps(task_id, depends_on) VALUES(?,?)", (task_id, depends_on))

    def remove_dependency(self, task_id: str, depends_on: str) -> None:
        self._exec("DELETE FROM task_deps WHERE task_id=? AND depends_on=?", (task_id, depends_on))

    def task_children(self, parent_id: str) -> list[dict]:
        rows = self._query("SELECT * FROM tasks WHERE parent_id=? ORDER BY sort_order, created_at", (parent_id,))
        return [self._task_row(r) for r in rows]

    def add_attempt(self, task_id: str, approach: str, outcome: str = "unknown", command_id: str | None = None,
                    error_signature: str = "", detail: str = "", approach_hash: str = "") -> int:
        from .util import sha256_text

        cur = self._exec(
            "INSERT INTO attempts(task_id, approach, approach_hash, outcome, command_id, error_signature, detail, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (task_id, approach, approach_hash or sha256_text(approach.strip().lower()), outcome,
             command_id or "", error_signature, detail, time.time()),
        )
        aid = int(cur.lastrowid)
        task = self.get_task(task_id)
        if task:
            self._index(task["session_id"], "attempt", aid, f"Attempt: {task['title']}",
                        f"{approach} {outcome} {error_signature} {detail}")
        return aid

    def list_attempts(self, task_id: str) -> list[dict]:
        return self._query("SELECT * FROM attempts WHERE task_id=? ORDER BY id", (task_id,))

    def record_error(self, session_id: str, task_id: str, signature: str, detail: str = "") -> int:
        cur = self._exec(
            "INSERT INTO errors(session_id, task_id, signature, detail, created_at) VALUES(?,?,?,?,?)",
            (session_id, task_id, signature, detail, time.time()),
        )
        eid = int(cur.lastrowid)
        self._index(session_id, "error", eid, f"Error: {signature}", detail)
        return eid

    def list_errors(self, session_id: str, unresolved_only: bool = False) -> list[dict]:
        if unresolved_only:
            return self._query("SELECT * FROM errors WHERE session_id=? AND resolved=0 ORDER BY id", (session_id,))
        return self._query("SELECT * FROM errors WHERE session_id=? ORDER BY id", (session_id,))

    def resolve_errors(self, session_id: str, task_id: str | None = None) -> None:
        if task_id:
            self._exec("UPDATE errors SET resolved=1 WHERE session_id=? AND task_id=?", (session_id, task_id))
        else:
            self._exec("UPDATE errors SET resolved=1 WHERE session_id=?", (session_id,))

    # -- commands ----------------------------------------------------------
    def start_command(self, session_id: str, command: Any, cwd: str = "", task_id: str = "",
                      idempotency_key: str = "", operation_class: str = "readonly",
                      target_device: str = "", command_id: str | None = None) -> str:
        cid = command_id or ("c_" + uuid.uuid4().hex[:12])
        self._exec(
            "INSERT INTO commands(id, session_id, task_id, command, cwd, status, started_at, idempotency_key, "
            "operation_class, target_device) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cid, session_id, task_id, canonical_json(command) if isinstance(command, (list, tuple)) else str(command),
             cwd, "running", time.time(), idempotency_key, operation_class, target_device),
        )
        return cid

    def finish_command(self, command_id: str, status: str, exit_code: int | None = None,
                       summary: dict | None = None, log_path: str = "", duration: float = 0.0,
                       result_hash: str = "", approval_id: str = "") -> None:
        summary = summary or {}
        ended = time.time()
        row = self._one("SELECT * FROM commands WHERE id=?", (command_id,))
        started = row["started_at"] if row else ended
        self._exec(
            "UPDATE commands SET status=?, exit_code=?, ended_at=?, duration=?, summary=?, log_path=?, "
            "result_hash=?, approval_id=COALESCE(NULLIF(?, ''), approval_id) WHERE id=?",
            (status, exit_code, ended, duration or max(0.0, ended - started), canonical_json(summary), log_path,
             result_hash, approval_id, command_id),
        )
        if row:
            content = " ".join(str(v) for v in [
                row["command"], status, summary.get("summary", ""), " ".join(summary.get("errors", [])),
                " ".join(summary.get("warnings", [])),
            ])
            self._index(row["session_id"], "command", command_id, f"Command: {row['command'][:80]}", content)

    def get_command(self, command_id: str) -> dict | None:
        row = self._one("SELECT * FROM commands WHERE id=?", (command_id,))
        if row:
            try:
                row["summary"] = json.loads(row["summary"] or "{}")
            except (ValueError, TypeError):
                row["summary"] = {}
        return row

    def list_commands(self, session_id: str | None = None, task_id: str | None = None, status: str | None = None,
                      limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM commands WHERE 1=1"
        params: list[Any] = []
        if session_id:
            sql += " AND session_id=?"
            params.append(session_id)
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY started_at DESC LIMIT ?"
        params.append(limit)
        rows = self._query(sql, params)
        for row in rows:
            try:
                row["summary"] = json.loads(row["summary"] or "{}")
            except (ValueError, TypeError):
                row["summary"] = {}
        return rows

    def find_idempotent(self, session_id: str, idempotency_key: str, status: str = "ok") -> dict | None:
        return self._one(
            "SELECT * FROM commands WHERE session_id=? AND idempotency_key=? AND status=? ORDER BY started_at DESC LIMIT 1",
            (session_id, idempotency_key, status),
        )

    # -- checkpoints -------------------------------------------------------
    def create_checkpoint(self, session_id: str, kind: str, state: dict | None = None, label: str = "") -> int:
        cur = self._exec(
            "INSERT INTO checkpoints(session_id, kind, label, state, created_at) VALUES(?,?,?,?,?)",
            (session_id, kind, label, canonical_json(state or {}), time.time()),
        )
        return int(cur.lastrowid)

    def _cp_row(self, row: dict | None) -> dict | None:
        if not row:
            return None
        try:
            row["state"] = json.loads(row["state"] or "{}")
        except (ValueError, TypeError):
            row["state"] = {}
        return row

    def latest_checkpoint(self, session_id: str, kind: str | None = None) -> dict | None:
        if kind:
            row = self._one("SELECT * FROM checkpoints WHERE session_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                            (session_id, kind))
        else:
            row = self._one("SELECT * FROM checkpoints WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,))
        return self._cp_row(row)

    def list_checkpoints(self, session_id: str, limit: int = 50) -> list[dict]:
        rows = self._query("SELECT * FROM checkpoints WHERE session_id=? ORDER BY id DESC LIMIT ?", (session_id, limit))
        return [self._cp_row(r) for r in rows]

    # -- approvals ---------------------------------------------------------
    def create_approval(self, session_id: str, operation_hash: str, operation: dict, task_id: str = "",
                        target_device: str = "", consequences: str = "", expires_at: float | None = None) -> str:
        aid = "ap_" + uuid.uuid4().hex[:10]
        self._exec(
            "INSERT INTO approvals(id, session_id, task_id, operation_hash, operation, target_device, consequences, "
            "status, created_at, expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, session_id, task_id, operation_hash, canonical_json(operation), target_device, consequences,
             "pending", time.time(), expires_at),
        )
        return aid

    def get_approval(self, approval_id: str) -> dict | None:
        row = self._one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if row:
            try:
                row["operation"] = json.loads(row["operation"] or "{}")
            except (ValueError, TypeError):
                row["operation"] = {}
        return row

    def find_approval(self, session_id: str, operation_hash: str, status: str | None = None) -> dict | None:
        sql = "SELECT * FROM approvals WHERE session_id=? AND operation_hash=?"
        params: list[Any] = [session_id, operation_hash]
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT 1"
        row = self._one(sql, params)
        return self.get_approval(row["id"]) if row else None

    def list_approvals(self, session_id: str, status: str | None = None) -> list[dict]:
        sql = "SELECT id FROM approvals WHERE session_id=?"
        params: list[Any] = [session_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC"
        return [self.get_approval(r["id"]) for r in self._query(sql, params)]

    def set_approval_status(self, approval_id: str, status: str, response_text: str = "") -> None:
        self._exec(
            "UPDATE approvals SET status=?, response_text=?, resolved_at=? WHERE id=?",
            (status, response_text, time.time(), approval_id),
        )

    def mark_approval_used(self, approval_id: str) -> None:
        self._exec("UPDATE approvals SET used_at=? WHERE id=?", (time.time(), approval_id))

    # -- documents ---------------------------------------------------------
    def add_document(self, session_id: str, url: str, title: str, content: str, trust: str = "untrusted",
                     sha256: str = "", injection_flags: list[str] | None = None) -> int:
        cur = self._exec(
            "INSERT INTO documents(session_id, url, title, content, sha256, trust, injection_flags, fetched_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (session_id, url, title, content, sha256, trust, canonical_json(injection_flags or []), time.time()),
        )
        did = int(cur.lastrowid)
        self._index(session_id, "document", did, f"Document: {title or url}", f"{title} {content[:100000]}")
        return did

    def list_documents(self, session_id: str, limit: int = 50) -> list[dict]:
        return self._query("SELECT * FROM documents WHERE session_id=? ORDER BY id DESC LIMIT ?", (session_id, limit))

    def get_document(self, doc_id: int) -> dict | None:
        return self._one("SELECT * FROM documents WHERE id=?", (doc_id,))

    # -- source-built software --------------------------------------------
    def add_source(self, session_id: str, record: dict) -> int:
        name = record.get("name", "")
        t = time.time()
        fields = {
            "version": record.get("version", ""),
            "source_url": record.get("source_url", ""),
            "build_commands": canonical_json(record.get("build_commands", [])),
            "dependencies": canonical_json(record.get("dependencies", [])),
            "installed_files": canonical_json(record.get("installed_files", [])),
            "checksum": record.get("checksum", ""),
            "update_strategy": record.get("update_strategy", "rebuild"),
            "metadata": canonical_json(record.get("metadata", {})),
            "updated_at": t,
        }
        existing = self._one("SELECT id FROM sources WHERE session_id=? AND name=?", (session_id, name))
        if existing:
            cols = ", ".join(f"{k}=?" for k in fields)
            self._exec(f"UPDATE sources SET {cols} WHERE id=?", (*fields.values(), existing["id"]))
            rid = int(existing["id"])
        else:
            cur = self._exec(
                "INSERT INTO sources(session_id, name, created_at, updated_at) VALUES(?,?,?,?)",
                (session_id, name, t, t),
            )
            rid = int(cur.lastrowid)
            cols = ", ".join(f"{k}=?" for k in fields)
            self._exec(f"UPDATE sources SET {cols} WHERE id=?", (*fields.values(), rid))
        self._index(session_id, "source", rid, f"Source: {name}", f"{name} {fields['version']} {fields['source_url']}")
        return rid

    def list_sources(self, session_id: str | None = None) -> list[dict]:
        if session_id:
            rows = self._query("SELECT * FROM sources WHERE session_id=? ORDER BY name", (session_id,))
        else:
            rows = self._query("SELECT * FROM sources ORDER BY name")
        for row in rows:
            for f in ("build_commands", "dependencies", "installed_files", "metadata"):
                try:
                    row[f] = json.loads(row[f] or "[]")
                except (ValueError, TypeError):
                    row[f] = []
        return rows

    # -- events ------------------------------------------------------------
    def add_event(self, session_id: str, type_: str, data: dict | None = None) -> int:
        cur = self._exec(
            "INSERT INTO events(session_id, type, data, created_at) VALUES(?,?,?,?)",
            (session_id, type_, canonical_json(data or {}), time.time()),
        )
        return int(cur.lastrowid)

    def list_events(self, session_id: str, since_id: int = 0, limit: int = 200) -> list[dict]:
        rows = self._query(
            "SELECT * FROM events WHERE session_id=? AND id>? ORDER BY id LIMIT ?", (session_id, since_id, limit)
        )
        for row in rows:
            try:
                row["data"] = json.loads(row["data"] or "{}")
            except (ValueError, TypeError):
                row["data"] = {}
        return rows

    # -- misc --------------------------------------------------------------
    def stats(self) -> dict:
        tables = ["sessions", "messages", "requirements", "decisions", "tasks", "attempts", "commands",
                  "checkpoints", "approvals", "documents", "sources", "events"]
        out = {}
        for t in tables:
            row = self._one(f"SELECT COUNT(*) AS n FROM {t}")
            out[t] = row["n"] if row else 0
        out["db_bytes"] = Path(self.path).stat().st_size if self.path != ":memory:" and Path(self.path).exists() else 0
        return out


class _Transaction:
    """Context manager that commits or rolls back a group of writes."""

    def __init__(self, store: MemoryStore):
        self.store = store

    def __enter__(self):
        self.store._lock.acquire()
        return self.store

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.store._conn.commit()
            else:
                self.store._conn.rollback()
        finally:
            self.store._lock.release()
        return False
