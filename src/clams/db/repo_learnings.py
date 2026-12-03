"""``claudio_learnings``: the Claudio learnings raised by the two agents.

The improvements listing is a *data source* over these learnings: every
learning the Claudio Executor or the Claudio Planner recorded must show up
there, whichever agent produced it. It used to aggregate neither source and
returned an empty list even when learnings existed (the reported case: 6
executor + 4 planner learnings, listing empty). :func:`aggregate_improvements`
is the fixed source: it merges both agent sources into one newest-first list
where every item exposes ``id``, ``source`` (``executor`` | ``planner``),
``text`` and ``status`` (``pending`` | ``done``).

The table is created by :func:`ensure_schema` (the same in-code DDL pattern
:mod:`clams.db.repo_improvements` uses as its fallback), so a database that
predates the learnings feature grows the table on first API boot.

Write helpers deliberately do **not** commit: connections are opened with
``isolation_level=None`` (autocommit), and callers may run inside a larger
transaction where a stray COMMIT would break atomicity.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Optional

TABLE = "claudio_learnings"

#: The two Claudio agents that record learnings.
SOURCE_EXECUTOR = "executor"
SOURCE_PLANNER = "planner"
SOURCES = (SOURCE_EXECUTOR, SOURCE_PLANNER)

#: A learning awaits action while ``pending``; ``done`` once it has been applied.
STATUS_PENDING = "pending"
STATUS_DONE = "done"
STATUSES = (STATUS_PENDING, STATUS_DONE)

#: Kept verbatim in sync with ``migrations/026_learnings_external_id.sql``.
#: ``UNIQUE(source, external_id)`` is the dedupe guard for externally-sourced
#: learnings; SQLite UNIQUE treats NULLs as distinct, so rows with a NULL
#: ``external_id`` (every row predating the column, and any internal learning)
#: are never deduped against each other.
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL CHECK (source IN ('{SOURCE_EXECUTOR}', '{SOURCE_PLANNER}')),
    external_id TEXT,
    text        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT '{STATUS_PENDING}'
                CHECK (status IN ('{STATUS_PENDING}', '{STATUS_DONE}')),
    created_at  TEXT NOT NULL,
    UNIQUE(source, external_id)
)
"""

_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS {TABLE}_status ON {TABLE}(status, id DESC)",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_source ON {TABLE}(source, id DESC)",
)


def now_s() -> str:
    """UTC timestamp, millisecond precision, comparable as text."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the learnings table/indexes if they are missing.

    Statement-by-statement (never ``executescript``) so it is safe to call
    inside an open transaction.
    """
    conn.execute(SCHEMA)
    for ddl in _INDEXES:
        conn.execute(ddl)


def _validate(source: str, status: str, text: str) -> tuple[str, str, str]:
    source = str(source or "").strip().lower()
    if source not in SOURCES:
        raise ValueError(f"unknown learning source {source!r}: "
                         f"expected one of {list(SOURCES)}")
    status = str(status or "").strip().lower()
    if status not in STATUSES:
        raise ValueError(f"unknown learning status {status!r}: "
                         f"expected one of {list(STATUSES)}")
    text = str(text or "").strip()
    if not text:
        raise ValueError("learning text must not be empty")
    return source, status, text


def _norm_external_id(external_id: Optional[str]) -> Optional[str]:
    external_id = str(external_id).strip() if external_id is not None else ""
    return external_id or None


def insert_learning(conn: sqlite3.Connection, source: str, text: str,
                    status: str = STATUS_PENDING,
                    created_at: Optional[str] = None,
                    external_id: Optional[str] = None) -> int:
    """Record one learning from one of the two Claudio agents; returns its id.

    ``external_id`` is the caller's external dedupe key: a repeat of the same
    ``(source, external_id)`` pair raises ``sqlite3.IntegrityError`` (the
    ``UNIQUE(source, external_id)`` constraint). A NULL/empty ``external_id``
    never conflicts, so internal learnings stay undeduped.
    """
    source, status, text = _validate(source, status, text)
    cur = conn.execute(
        f"INSERT INTO {TABLE}(source, external_id, text, status, created_at)"
        " VALUES(?,?,?,?,?)",
        (source, _norm_external_id(external_id), text, status,
         created_at or now_s()))
    return int(cur.lastrowid)


def insert_learning_once(conn: sqlite3.Connection, source: str, text: str,
                         external_id: str, status: str = STATUS_PENDING,
                         created_at: Optional[str] = None) -> Optional[int]:
    """Deduplicated insert: ``ON CONFLICT(source, external_id) DO NOTHING``.

    Returns the new row's id, or ``None`` when a learning with the same
    ``(source, external_id)`` already exists (nothing was inserted).
    ``external_id`` is required: NULL external ids never conflict, so a
    dedupe insert without one would silently degrade to a plain insert.
    """
    source, status, text = _validate(source, status, text)
    external_id = _norm_external_id(external_id)
    if external_id is None:
        raise ValueError("external_id is required for a deduplicated insert")
    cur = conn.execute(
        f"INSERT INTO {TABLE}(source, external_id, text, status, created_at)"
        " VALUES(?,?,?,?,?)"
        " ON CONFLICT(source, external_id) DO NOTHING",
        (source, external_id, text, status, created_at or now_s()))
    return int(cur.lastrowid) if cur.rowcount else None


def get_learning(conn: sqlite3.Connection, learning_id: int) -> Optional[dict]:
    """One learning by id, or ``None`` when it does not exist."""
    row = conn.execute(
        f"SELECT id, source, external_id, text, status, created_at"
        f" FROM {TABLE} WHERE id=?",
        (int(learning_id),)).fetchone()
    return dict(row) if row is not None else None


def set_status(conn: sqlite3.Connection, learning_id: int,
               status: str) -> bool:
    """Move one learning to ``status``; False when the id is unknown."""
    status = str(status or "").strip().lower()
    if status not in STATUSES:
        raise ValueError(f"unknown learning status {status!r}: "
                         f"expected one of {list(STATUSES)}")
    cur = conn.execute(f"UPDATE {TABLE} SET status=? WHERE id=?",
                       (status, int(learning_id)))
    return cur.rowcount > 0


def list_learnings(conn: sqlite3.Connection, status: Optional[str] = None,
                   source: Optional[str] = None,
                   limit: Optional[int] = None) -> list[dict]:
    """Learnings newest first; ``status``/``source`` ``None`` means no filter."""
    sql = f"SELECT id, source, external_id, text, status, created_at" \
          f" FROM {TABLE}"
    clauses: list[str] = []
    params: list[object] = []
    if status:
        clauses.append("status=?")
        params.append(str(status))
    if source:
        clauses.append("source=?")
        params.append(str(source))
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def aggregate_improvements(conn: sqlite3.Connection,
                           status: Optional[str] = None) -> list[dict]:
    """The improvements data source: every learning from *both* agents.

    Merges the executor and the planner learnings into one newest-first list
    of ``{id, source, text, status, created_at}`` items. ``status=None``
    means every status; pass ``pending`` or ``done`` to filter.
    """
    items: list[dict] = []
    for agent_source in SOURCES:
        items.extend(list_learnings(conn, status=status, source=agent_source))
    items.sort(key=lambda d: (str(d.get("created_at") or ""), int(d["id"])),
               reverse=True)
    return items
