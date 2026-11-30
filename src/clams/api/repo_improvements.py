"""``improvement_proposals``: the self-improvement queue behind the API.

The table is created idempotently here (``IF NOT EXISTS``) rather than by a
numbered migration, because the queue is owned by this API surface: the
planner writes proposals through :mod:`clams.improvements.analyzer`, which
resolves a repository exposing ``insert_proposal``/``list_proposals``, and the
control-plane reads and decides them through ``/api/improvements``. A later
migration may claim the table verbatim without conflicting with this DDL.

Row identity follows the analyzer: ``fingerprint`` is
``sha1(target|normalised title)``, and ``insert_proposal`` returns ``None`` for
a fingerprint already present so the caller counts it as a duplicate instead
of an insert.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

TABLE = "improvement_proposals"

#: Queue states. Only ``pending`` rows are actionable; ``refuse`` deletes them.
STATUS_PENDING = "pending"
STATUS_ACCEPTED = "accepted"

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
    decided_at    TEXT
);
CREATE INDEX IF NOT EXISTS {TABLE}_status
    ON {TABLE}(status, id DESC);
CREATE INDEX IF NOT EXISTS {TABLE}_fingerprint
    ON {TABLE}(fingerprint);
"""


def now_s() -> str:
    """UTC timestamp, millisecond precision, comparable as text."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the queue table and its indexes if they are not there yet."""
    conn.executescript(SCHEMA)
    conn.commit()


def as_dict(row: Any) -> dict:
    """One proposal as the API returns it (JSON-safe, evidence decoded)."""
    d = dict(row) if not isinstance(row, dict) else dict(row)
    evidence = d.pop("evidence_json", None)
    d["evidence"] = json.loads(evidence) if evidence else []
    return d


# --------------------------------------------------------------------- reads
def list_proposals(conn: sqlite3.Connection,
                   status: Optional[str] = None,
                   limit: Optional[int] = None) -> list[dict]:
    """Proposals newest first; ``status=None`` means every status."""
    sql = f"SELECT * FROM {TABLE}"
    params: list[Any] = []
    if status:
        sql += " WHERE status=?"
        params.append(status)
    sql += " ORDER BY created_at DESC, id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [as_dict(r) for r in conn.execute(sql, params).fetchall()]


def get_proposal(conn: sqlite3.Connection, proposal_id: int) -> Optional[dict]:
    row = conn.execute(f"SELECT * FROM {TABLE} WHERE id=?",
                       (int(proposal_id),)).fetchone()
    return as_dict(row) if row else None


def counts_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        f"SELECT status, COUNT(*) n FROM {TABLE} GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def _existing_ids(conn: sqlite3.Connection,
                  ids: Iterable[int]) -> list[int]:
    """The subset of ``ids`` that is actually in the queue, in request order."""
    ordered: list[int] = []
    for raw in ids or []:
        pid = int(raw)
        if pid in ordered:
            continue
        ordered.append(pid)
    if not ordered:
        return []
    marks = ",".join("?" * len(ordered))
    present = {r["id"] for r in conn.execute(
        f"SELECT id FROM {TABLE} WHERE id IN ({marks})", ordered).fetchall()}
    return [pid for pid in ordered if pid in present]


# ------------------------------------------------------------------- writes
def insert_proposal(conn: sqlite3.Connection, title: str, kind: str,
                    target: str, source: str = "", fingerprint: str = "",
                    *, workflow_id: str = "", detail: str = "",
                    evidence: Any = None, status: str = STATUS_PENDING,
                    created_at: Optional[str] = None) -> Optional[int]:
    """Queue one proposal; ``None`` when its fingerprint is already stored."""
    if fingerprint:
        dup = conn.execute(f"SELECT id FROM {TABLE} WHERE fingerprint=?",
                           (fingerprint,)).fetchone()
        if dup is not None:
            return None
    cur = conn.execute(
        f"INSERT INTO {TABLE}(target, kind, title, detail, source, workflow_id,"
        " fingerprint, evidence_json, status, created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (target, kind, title, detail, source, workflow_id, fingerprint,
         json.dumps(evidence) if evidence is not None else None,
         status, created_at or now_s()))
    conn.commit()
    return int(cur.lastrowid)


def mark_accepted(conn: sqlite3.Connection, ids: Iterable[int]) -> dict:
    """Set ``status='accepted'`` on the given proposals."""
    present = _existing_ids(conn, ids)
    if present:
        marks = ",".join("?" * len(present))
        conn.execute(
            f"UPDATE {TABLE} SET status=?, decided_at=?"
            f" WHERE id IN ({marks})",
            [STATUS_ACCEPTED, now_s(), *present])
        conn.commit()
    return _outcome(ids, present)


def delete_proposals(conn: sqlite3.Connection, ids: Iterable[int]) -> dict:
    """Remove the given proposals from the queue."""
    present = _existing_ids(conn, ids)
    if present:
        marks = ",".join("?" * len(present))
        conn.execute(f"DELETE FROM {TABLE} WHERE id IN ({marks})", present)
        conn.commit()
    return _outcome(ids, present)


def _outcome(ids: Iterable[int], changed: list[int]) -> dict:
    requested = list(dict.fromkeys(int(i) for i in (ids or [])))
    return {"requested": len(requested),
            "changed": len(changed),
            "changed_ids": changed,
            "not_found": [i for i in requested if i not in changed]}
