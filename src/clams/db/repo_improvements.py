"""``improvement_proposals`` as the planner sees it: the decided queue.

The API surface (``clams.api.repo_improvements``) owns intake and triage —
inserting proposals and marking them ``accepted``/deleting refused ones. This
module owns the *planner* half: reading the decided rows the ``file_improvements``
command has to turn into GitHub work, and recording the outcome.

Statuses form a one-way pipeline::

    pending -> accepted -> filed
    pending -> refused   (deleted by the command)

``filed`` is terminal: a filed proposal carries ``issue_url`` and is never
re-filed, which is what makes the command safe to run on every planner cycle.

The table is created idempotently (``ensure_schema``) so a database migrated
before 025 still works; the DDL matches ``migrations/025_*.sql`` verbatim.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Optional

TABLE = "improvement_proposals"

#: Queue states. ``pending`` awaits triage, ``accepted`` awaits filing,
#: ``filed`` has an issue, ``refused`` is awaiting deletion.
STATUS_PENDING = "pending"
STATUS_ACCEPTED = "accepted"
STATUS_FILED = "filed"
STATUS_REFUSED = "refused"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    target        TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    detail        TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    workflow_id   TEXT NOT NULL DEFAULT '',
    fingerprint   TEXT NOT NULL DEFAULT '',
    evidence_json TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    created_at    TEXT NOT NULL,
    decided_at    TEXT,
    issue_url     TEXT NOT NULL DEFAULT ''
)
"""

_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS {TABLE}_status ON {TABLE}(status, id DESC)",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_fingerprint ON {TABLE}(fingerprint)",
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the queue table/indexes if they are missing.

    Statement-by-statement (never ``executescript``) so it is safe to call
    inside ``drain_commands``' BEGIN IMMEDIATE: executescript commits the
    open transaction implicitly.
    """
    conn.execute(SCHEMA)
    for ddl in _INDEXES:
        conn.execute(ddl)
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")}
    if "issue_url" not in cols:
        # A queue created by clams.api.repo_improvements predates issue_url.
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN issue_url"
                     " TEXT NOT NULL DEFAULT ''")


def as_dict(row: Any) -> dict:
    """One proposal with ``evidence_json`` decoded into ``evidence``."""
    d = dict(row) if not isinstance(row, dict) else dict(row)
    evidence = d.pop("evidence_json", None)
    d["evidence"] = json.loads(evidence) if evidence else []
    return d


# --------------------------------------------------------------------- reads
def list_by_status(conn: sqlite3.Connection, status: str,
                   limit: Optional[int] = None) -> list[dict]:
    """Proposals in ``status``, oldest first (FIFO filing)."""
    sql = f"SELECT * FROM {TABLE} WHERE status=? ORDER BY id ASC"
    params: list[Any] = [status]
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [as_dict(r) for r in conn.execute(sql, params).fetchall()]


def get_proposal(conn: sqlite3.Connection, proposal_id: int) -> Optional[dict]:
    row = conn.execute(f"SELECT * FROM {TABLE} WHERE id=?",
                       (int(proposal_id),)).fetchone()
    return as_dict(row) if row else None


# -------------------------------------------------------------------- writes
def insert_proposal(conn: sqlite3.Connection, title: str, kind: str,
                    target: str, *, source: str = "", workflow_id: str = "",
                    fingerprint: str = "", detail: str = "", evidence: Any = None,
                    status: str = STATUS_PENDING,
                    created_at: Optional[str] = None) -> int:
    """Store one proposal and return its id (planner-side seeding/writing)."""
    from datetime import datetime, timezone

    def _now() -> str:
        return (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
                + "Z")

    cur = conn.execute(
        f"INSERT INTO {TABLE}(target, kind, title, detail, source, workflow_id,"
        " fingerprint, evidence_json, status, created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (target, kind, title, detail, source, workflow_id, fingerprint,
         json.dumps(evidence) if evidence is not None else None,
         status, created_at or _now()))
    return int(cur.lastrowid)


def mark_filed(conn: sqlite3.Connection, proposal_id: int,
               issue_url: str) -> bool:
    """Record a created issue. Only an ``accepted`` row can be filed.

    The status guard is what keeps a redelivered outbox row (at-least-once
    delivery) from re-filing a proposal, and keeps ``pending``/``refused``
    rows from being flipped by a stray callback.
    """
    cur = conn.execute(
        f"UPDATE {TABLE} SET status=?, issue_url=? WHERE id=? AND status=?",
        (STATUS_FILED, issue_url, int(proposal_id), STATUS_ACCEPTED))
    return cur.rowcount > 0


def delete_by_status(conn: sqlite3.Connection, status: str) -> list[int]:
    """Delete every proposal in ``status``; returns the deleted ids."""
    ids = [r["id"] for r in conn.execute(
        f"SELECT id FROM {TABLE} WHERE status=? ORDER BY id", (status,))]
    if ids:
        marks = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM {TABLE} WHERE id IN ({marks})", ids)
    return ids


def delete_proposals(conn: sqlite3.Connection,
                     ids: Iterable[int]) -> list[int]:
    """Delete the given ids; returns the ones that were actually there."""
    ordered = list(dict.fromkeys(int(i) for i in (ids or [])))
    if not ordered:
        return []
    marks = ",".join("?" * len(ordered))
    present = {r["id"] for r in conn.execute(
        f"SELECT id FROM {TABLE} WHERE id IN ({marks})", ordered).fetchall()}
    kept = [pid for pid in ordered if pid in present]
    if kept:
        marks = ",".join("?" * len(kept))
        conn.execute(f"DELETE FROM {TABLE} WHERE id IN ({marks})", kept)
    return kept
