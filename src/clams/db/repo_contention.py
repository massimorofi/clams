"""Per-workflow file-contention store.

Records, for every in-flight workflow, the set of file paths its tasks
touch, so the planner can see which workflows are about to collide on the
same file *before* dispatching overlapping work. One row per
``(workflow_id, path)`` pair: the primary key makes ``record_touches``
idempotent (a task that re-reports the same path appends nothing), and
``clear(workflow_id)`` on workflow completion drops the whole entry so the
table only ever describes live claims.

``in_flight_file_sets`` answers "who is touching what right now": it joins
the touch rows against ``workflows`` and hides every workflow whose status
has ended its claim on files (see :data:`NOT_IN_FLIGHT_STATUSES`). A
workflow id with no ``workflows`` row is treated as in flight — the store
never invents a completion it did not see, and ``clear`` stays the only
removal path for it (same "no FK, survive deletion" stance as
``task_attempts`` in migrations/011: history outlives the row that
produced it, and a missing parent is not evidence of completion).

Schema lives here in Python (``ensure_schema``, statement-by-statement like
:func:`clams.db.repo_improvements.ensure_schema`, so it is safe inside a
caller's ``BEGIN IMMEDIATE``) rather than in a numbered ``migrations/*.sql``
file, and is registered with the db layer's init: :func:`clams.db.conn.migrate`
calls it in its Python-side fixups, so a migrated database always has the
table. Every public function also calls ``ensure_schema`` itself, keeping the
store usable against a connection that has not been migrated yet.

Stdlib only (sqlite3 + typing), matching the other repo_* modules: no
pydantic, fastapi, httpx or clams.contracts import may appear here.
"""
from __future__ import annotations

import sqlite3
from typing import Iterable, Union

TABLE = "workflow_contention"

#: Workflow statuses that end a workflow's claim on files: a workflow in one
#: of these states contributes nothing to :func:`in_flight_file_sets` until
#: it is cleared (or re-planned back to a live status). This mirrors
#: ``clams.planner.review.TERMINAL_WORKFLOW`` — the db layer must not import
#: the planner layer (the dependency runs the other way), so the vocabulary
#: is restated here; keep the two in sync. 'paused' is deliberately absent:
#: a paused workflow is expected to resume and still owns its paths.
NOT_IN_FLIGHT_STATUSES = ("done", "landed", "needs_landing", "failed",
                          "blocked", "cancelled")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
  workflow_id TEXT NOT NULL,
  path        TEXT NOT NULL,
  created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (workflow_id, path)
)
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the contention table if it is missing. Idempotent.

    Plain ``execute`` (never ``executescript``) so calling it inside an open
    ``BEGIN IMMEDIATE`` cannot commit the caller's transaction.
    """
    conn.execute(SCHEMA)


def record_touches(conn: sqlite3.Connection, workflow_id: str,
                   paths: Union[str, Iterable[str]]) -> int:
    """Record that *workflow_id*'s tasks touch *paths*.

    Accepts one path string or an iterable of them; empty/blank entries are
    skipped. Idempotent per path: re-recording a path the workflow already
    claims changes nothing (``ON CONFLICT DO NOTHING``, never DO UPDATE —
    same replay contract as ``repo_attempts.record_attempt``). Returns the
    number of newly recorded (workflow_id, path) rows.
    """
    ensure_schema(conn)
    if isinstance(paths, str):
        paths = [paths]
    inserted = 0
    for raw in paths:
        path = "" if raw is None else str(raw).strip()
        if not path:
            continue
        cur = conn.execute(
            f"INSERT INTO {TABLE}(workflow_id, path) VALUES(?, ?) "
            "ON CONFLICT(workflow_id, path) DO NOTHING",
            (workflow_id, path))
        inserted += cur.rowcount
    return inserted


def in_flight_file_sets(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """``workflow_id -> set of touched paths`` for workflows still in flight.

    Workflows whose status is in :data:`NOT_IN_FLIGHT_STATUSES` are excluded
    (their rows stay in the table until :func:`clear` runs); unknown
    workflow ids count as in flight. Workflows with no rows are absent from
    the mapping entirely.
    """
    ensure_schema(conn)
    marks = ",".join("?" * len(NOT_IN_FLIGHT_STATUSES))
    rows = conn.execute(
        f"SELECT c.workflow_id, c.path FROM {TABLE} c "
        "LEFT JOIN workflows w ON w.workflow_id = c.workflow_id "
        f"WHERE w.workflow_id IS NULL OR w.status NOT IN ({marks})",
        NOT_IN_FLIGHT_STATUSES).fetchall()
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(r["workflow_id"], set()).add(r["path"])
    return out


def clear(conn: sqlite3.Connection, workflow_id: str) -> int:
    """Drop every recorded path for *workflow_id* (call on completion).

    Returns the number of rows removed; 0 for a workflow that had no entry
    (already cleared or never recorded), so the call is replay-safe.
    """
    ensure_schema(conn)
    cur = conn.execute(
        f"DELETE FROM {TABLE} WHERE workflow_id=?", (workflow_id,))
    return cur.rowcount
