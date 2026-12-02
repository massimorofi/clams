"""``improvement_proposals``: the single canonical self-improvement queue.

One module owns this table. It is created by ``migrations/024_improvement_proposals.sql``;
:func:`ensure_schema` below reproduces that DDL verbatim as a fallback for a
database that predates the migration, and nothing else may create the table.
(There used to be a second copy under ``clams.api.repo_improvements`` with a
slightly different shape, and :mod:`clams.improvements.analyzer` resolved a
repository by name at runtime, so which schema you got was an accident of import
order. That module is now a DDL-free re-export of this one.)

Every operation the three consumers need lives here:

* the API (``clams.api.improvements_api``) — :func:`list_proposals`,
  :func:`get_proposal`, :func:`counts_by_status`, :func:`mark_accepted`,
  :func:`delete_proposals`
* the planner command (``clams.planner.improvements_command``) —
  :func:`list_by_status`, :func:`mark_filed`, :func:`delete_by_status`
* the analyzer (``clams.improvements.analyzer``) — :func:`insert_proposal`,
  :func:`list_proposals`

Statuses form a one-way pipeline::

    pending -> accepted -> filed
    pending -> refused   (deleted by the command)

``filed`` is terminal: a filed proposal carries ``issue_url`` and is never
re-filed, which is what makes the command safe to run on every planner cycle.

Dedupe is ``target`` + ``title`` (the ``UNIQUE`` guard in 024). A repeat
proposal returns ``None`` instead of an id so callers count it as a duplicate;
``fingerprint`` (``sha1(target|normalised title)``, computed by the analyzer) is
kept as a second, case-insensitive guard for rows written before the constraint.

Write helpers deliberately do **not** commit: connections are opened with
``isolation_level=None`` (autocommit), and ``drain_commands`` calls into this
module inside its ``BEGIN IMMEDIATE``, where a stray COMMIT would end the
transaction early and break the planner's atomicity.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

TABLE = "improvement_proposals"

#: Queue states. ``pending`` awaits triage, ``accepted`` awaits filing,
#: ``filed`` has an issue, ``refused`` is awaiting deletion.
STATUS_PENDING = "pending"
STATUS_ACCEPTED = "accepted"
STATUS_FILED = "filed"
STATUS_REFUSED = "refused"

#: The decision a ``set_decision`` call may record.
DECIDABLE_STATUSES = (STATUS_ACCEPTED, STATUS_REFUSED)

# Verbatim copy of the CREATE TABLE in migrations/024_improvement_proposals.sql.
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id   TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    target        TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    detail        TEXT NOT NULL DEFAULT '',
    fingerprint   TEXT NOT NULL DEFAULT '',
    evidence_json TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    issue_url     TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    decided_at    TEXT,
    UNIQUE(target, title)
)
"""

# Same names as 024 so a migrated database does not grow a second copy.
_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS {TABLE}_status ON {TABLE}(status, id DESC)",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_fingerprint ON {TABLE}(fingerprint)",
)

def now_s() -> str:
    """UTC timestamp, millisecond precision, comparable as text."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the queue table/indexes if they are missing.

    Statement-by-statement (never ``executescript``) so it is safe to call
    inside ``drain_commands``' BEGIN IMMEDIATE: executescript commits the open
    transaction implicitly.
    """
    conn.execute(SCHEMA)
    for ddl in _INDEXES:
        conn.execute(ddl)
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")}
    for name, ddl in (("issue_url", " TEXT NOT NULL DEFAULT ''"),
                      ("decided_at", " TEXT")):
        if name not in cols:
            # A queue created by the pre-migration API copy predates these.
            conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name}{ddl}")


def as_dict(row: Any) -> dict:
    """One proposal with ``evidence_json`` decoded into ``evidence``."""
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


def _outcome(ids: Iterable[int], changed: list[int]) -> dict:
    requested = list(dict.fromkeys(int(i) for i in (ids or [])))
    return {"requested": len(requested),
            "changed": len(changed),
            "changed_ids": changed,
            "not_found": [i for i in requested if i not in changed]}


# -------------------------------------------------------------------- writes
def insert_proposal(conn: sqlite3.Connection, title: str, kind: str,
                    target: str, source: str = "", fingerprint: str = "",
                    *, workflow_id: str = "", detail: str = "",
                    evidence: Any = None, status: str = STATUS_PENDING,
                    created_at: Optional[str] = None) -> Optional[int]:
    """Queue one proposal; ``None`` when ``target``+``title`` is already stored.

    The positional order matches the analyzer's call site
    (``conn, title, kind, target, source, fingerprint, ...``). Dedupe is checked
    before the insert (so a database created before 024, which has no UNIQUE
    constraint, still dedupes) and again by catching the ``UNIQUE`` violation.
    """
    if fingerprint:
        if conn.execute(f"SELECT id FROM {TABLE} WHERE fingerprint=?",
                        (fingerprint,)).fetchone() is not None:
            return None
    if conn.execute(f"SELECT id FROM {TABLE} WHERE target=? AND title=?",
                    (target, title)).fetchone() is not None:
        return None
    try:
        cur = conn.execute(
            f"INSERT INTO {TABLE}(target, kind, title, detail, source,"
            " workflow_id, fingerprint, evidence_json, status, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (target, kind, title, detail, source, workflow_id, fingerprint,
             json.dumps(evidence) if evidence is not None else None,
             status, created_at or now_s()))
    except sqlite3.IntegrityError:
        return None
    return int(cur.lastrowid)


def set_decision(conn: sqlite3.Connection, ids: Iterable[int],
                 status: str) -> dict:
    """Record a triage decision on the given proposals.

    ``status`` is ``accepted`` or ``refused``; ``decided_at`` is stamped and only
    the listed ids are touched. Returns the outcome (requested/changed counts,
    the changed ids and the ones that were not in the queue).
    """
    if status not in DECIDABLE_STATUSES:
        raise ValueError(f"not a decision status: {status!r}")
    present = _existing_ids(conn, ids)
    if present:
        marks = ",".join("?" * len(present))
        conn.execute(
            f"UPDATE {TABLE} SET status=?, decided_at=?"
            f" WHERE id IN ({marks})",
            [status, now_s(), *present])
    return _outcome(ids, present)


def mark_accepted(conn: sqlite3.Connection, ids: Iterable[int]) -> dict:
    """Set ``status='accepted'`` on the given proposals."""
    return set_decision(conn, ids, STATUS_ACCEPTED)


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


def delete_proposals(conn: sqlite3.Connection, ids: Iterable[int]) -> dict:
    """Remove the given proposals from the queue; returns the outcome."""
    present = _existing_ids(conn, ids)
    if present:
        marks = ",".join("?" * len(present))
        conn.execute(f"DELETE FROM {TABLE} WHERE id IN ({marks})", present)
    return _outcome(ids, present)
