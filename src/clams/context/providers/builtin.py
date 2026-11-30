"""BuiltinContextProvider — the default, SQLite-backed context store.

Append-only on purpose: there is no update or delete-an-event method, only
``purge(workflow_id)`` for retention. ``seq`` is strictly monotonic per
workflow and allocated inside a ``BEGIN IMMEDIATE`` transaction, so the single
writer (the planner) can never publish two events with the same ``(workflow_id,
seq)`` and the UNIQUE index makes a violation loud rather than silent. The
planner replays or truncates a workflow's context by ``seq``, which is the whole
reason the log is append-only.

Storage note: migration ``021_context_events.sql`` already created a
``context_events`` table, but its ``CHECK (kind IN
('turn','tool','summary','compact','recall','memory','error'))`` predates the
context-event vocabulary this package defines (objective|decision|change|...)
and ``migrations/**`` is out of scope here. So this provider owns its own
``context_events_v2`` table, created idempotently on first use, and a follow-up
migration should widen the CHECK and fold the two together. ``project_memories``
from migration ``018`` is reused as-is for ``learn()``.

Every write goes through :class:`clams.context.events.ContextEvent`, which
scrubs secret-looking text before it is persisted.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Optional

from ...db.conn import immediate, utcnow_s
from ..events import ContextEvent, KINDS

__all__ = ["BuiltinContextProvider", "EVENT_TABLE", "ensure_schema"]

#: Owns this table (see module docstring for why it is not ``context_events``).
EVENT_TABLE = "context_events_v2"

_KIND_CHECK = ", ".join(f"'{k}'" for k in KINDS)

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {EVENT_TABLE} (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  workflow_id  TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
  task_id      TEXT,
  seq          INTEGER NOT NULL,
  kind         TEXT NOT NULL CHECK (kind IN ({_KIND_CHECK})),
  title        TEXT NOT NULL,
  body         TEXT NOT NULL DEFAULT '',
  tokens       INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT,
  created_at   TEXT NOT NULL,
  UNIQUE (workflow_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_ctxv2_wf_seq  ON {EVENT_TABLE} (workflow_id, seq);
CREATE INDEX IF NOT EXISTS idx_ctxv2_wf_kind ON {EVENT_TABLE} (workflow_id, kind);
CREATE INDEX IF NOT EXISTS idx_ctxv2_task    ON {EVENT_TABLE} (task_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the event table if absent. Idempotent, safe on every open."""
    for stmt in _SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)


class BuiltinContextProvider:
    """The default provider: durable, local, no network, never selected away."""

    name = "builtin"

    def __init__(self, conn: sqlite3.Connection,
                 settings: Optional[Any] = None, *,
                 ensure: bool = True):
        self.conn = conn
        self.settings = settings
        if ensure:
            ensure_schema(conn)

    # ------------------------------------------------------------- settings
    def _setting(self, name: str, default: Any) -> Any:
        if self.settings is None:
            return default
        return getattr(self.settings, name, default)

    @property
    def memory_promote(self) -> bool:
        """CLAMS_MEMORY_PROMOTE: durable recall is off unless explicitly on."""
        return bool(self._setting("memory_promote", False))

    # ----------------------------------------------------------------- append
    def append(self, event: ContextEvent) -> ContextEvent:
        """Validate, scrub and append one event. Returns the stored copy.

        The row is committed before this returns; nothing here can leave a
        half-written event behind (single statement inside BEGIN IMMEDIATE).
        """
        if not event.workflow_id:
            raise ValueError("context event needs a workflow_id")
        clean = event.scrub()
        row = clean.to_row()
        created = clean.created_at or utcnow_s()
        with immediate(self.conn):
            cur = self.conn.execute(
                f"SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM {EVENT_TABLE} "
                "WHERE workflow_id=?", (clean.workflow_id,))
            seq = cur.fetchone()["next"]
            self.conn.execute(
                f"INSERT INTO {EVENT_TABLE}"
                "(workflow_id, task_id, seq, kind, title, body, tokens, "
                " payload_json, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (clean.workflow_id, clean.task_id, seq, clean.kind,
                 clean.title, clean.body, clean.approx_tokens,
                 clean.payload_json, created))
        return ContextEvent(
            kind=clean.kind, title=clean.title, body=clean.body,
            workflow_id=clean.workflow_id, task_id=clean.task_id,
            payload=clean.payload, seq=seq, created_at=created,
            body_truncated=clean.body_truncated)

    # ----------------------------------------------------------------- recent
    def recent(self, workflow_id: str, kinds: Optional[Iterable[str]] = None,
               limit: int = 20) -> list[ContextEvent]:
        """The newest ``limit`` events of ``workflow_id``, oldest first.

        ``kinds`` narrows by kind; an empty/None ``kinds`` means every kind.
        """
        wanted = [k for k in (kinds or []) if k in KINDS]
        params: list[Any] = [workflow_id]
        clause = ""
        if wanted:
            clause = " AND kind IN (" + ",".join("?" * len(wanted)) + ")"
            params.extend(wanted)
        params.append(max(0, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM {EVENT_TABLE} WHERE workflow_id=?{clause} "
            "ORDER BY seq DESC LIMIT ?", params).fetchall()
        return [ContextEvent.from_row(r) for r in reversed(rows)]

    # ----------------------------------------------------------------- recall
    def recall(self, workflow_id: str, query: str = "", *,
               limit: int = 5) -> list[ContextEvent]:
        """Durable project memory relevant to ``query``.

        Returns ``[]`` unless ``settings.memory_promote`` is on: promoting
        memory across workflows is opt-in, and a disabled promotion must read
        as "nothing to recall", never as an error.
        """
        if not self.memory_promote:
            return []
        project_key = self.project_key_for(workflow_id)
        params: list[Any] = []
        where = []
        if project_key:
            where.append("project_key=?")
            params.append(project_key)
        if query:
            where.append("(key LIKE ? OR value LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.append(max(0, int(limit)))
        rows = self.conn.execute(
            "SELECT * FROM project_memories" + clause +
            " ORDER BY updated_at DESC, id DESC LIMIT ?", params).fetchall()
        return [ContextEvent(
            kind=r["kind"] if r["kind"] in KINDS else "convention",
            title=r["key"], body=r["value"],
            workflow_id=r["workflow_id"] or workflow_id,
            payload={"project_key": r["project_key"], "promoted": True,
                     "tokens": r["tokens"]},
            seq=r["id"], created_at=r["updated_at"]) for r in rows]

    # ------------------------------------------------------------------ learn
    def learn(self, project_key: str, event: ContextEvent, *,
              key: Optional[str] = None) -> None:
        """Promote ``event`` into durable project memory (idempotent upsert).

        Keyed by ``(project_key, kind, key)`` so re-promoting the same fact
        updates it instead of duplicating it.
        """
        project_key = project_key or self.project_key_for(event.workflow_id)
        if not project_key:
            raise ValueError("learn() needs a project_key (unknown workflow)")
        memory_key = (key or event.title).strip()
        clean = event.scrub()
        now = utcnow_s()
        with immediate(self.conn):
            self.conn.execute(
                "INSERT INTO project_memories"
                "(project_key, kind, key, value, tokens, workflow_id, "
                " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(project_key, kind, key) DO UPDATE SET "
                "  value=excluded.value, tokens=excluded.tokens, "
                "  workflow_id=excluded.workflow_id, updated_at=excluded.updated_at",
                (project_key, clean.kind, memory_key, clean.body or clean.title,
                 clean.approx_tokens, clean.workflow_id, now, now))

    # ------------------------------------------------------------------ purge
    def purge(self, workflow_id: str, *, older_than_days: Optional[int] = None
              ) -> int:
        """Retention. Drop a workflow's events (or just the old ones).

        This is the only DELETE in the package: retention is a lifecycle
        operation on a whole workflow, not an edit of the append-only log.
        """
        sql = f"DELETE FROM {EVENT_TABLE} WHERE workflow_id=?"
        params: list[Any] = [workflow_id]
        if older_than_days is not None:
            sql += " AND created_at < strftime('%Y-%m-%d %H:%M:%S', " \
                   "'now', ?)"
            params.append(f"-{int(older_than_days)} seconds")
        with immediate(self.conn):
            return self.conn.execute(sql, params).rowcount

    # ----------------------------------------------------------------- helpers
    def project_key_for(self, workflow_id: str) -> Optional[str]:
        """``projects.repo`` (owner/name) for a workflow, or None."""
        row = self.conn.execute(
            "SELECT p.repo FROM workflows w JOIN projects p "
            "ON p.project_id = w.project_id WHERE w.workflow_id=?",
            (workflow_id,)).fetchone()
        return row["repo"] if row else None

    def count(self, workflow_id: Optional[str] = None) -> int:
        sql = f"SELECT COUNT(*) AS n FROM {EVENT_TABLE}"
        params: tuple[Any, ...] = ()
        if workflow_id:
            sql += " WHERE workflow_id=?"
            params = (workflow_id,)
        return self.conn.execute(sql, params).fetchone()["n"]

    def last_seq(self, workflow_id: str) -> int:
        return self.conn.execute(
            f"SELECT COALESCE(MAX(seq), 0) AS s FROM {EVENT_TABLE} "
            "WHERE workflow_id=?", (workflow_id,)).fetchone()["s"]
