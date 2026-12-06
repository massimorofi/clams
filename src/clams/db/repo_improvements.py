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

Compaction lineage lives in two additive columns (027): ``superseded_by`` is
the successor reference on an absorbed improvement (``''`` when it stands on
its own), and ``source_ids_json`` is the successor's JSON array of consolidated
source ids (:func:`as_dict` decodes it into ``source_ids``, ``[]`` when unset).
:func:`insert_proposal` accepts both at creation and :func:`set_lineage`
updates them afterwards; rows written before 027 load with those empty
defaults.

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

# Verbatim copy of the CREATE TABLE in migrations/024_improvement_proposals.sql,
# plus the two lineage columns added by migrations/027_improvement_lineage.sql.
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
    superseded_by   TEXT NOT NULL DEFAULT '',
    source_ids_json TEXT NOT NULL DEFAULT '[]',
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
                      ("decided_at", " TEXT"),
                      # 027's lineage columns: a queue that predates them keeps
                      # its rows valid by taking the same empty defaults.
                      ("superseded_by", " TEXT NOT NULL DEFAULT ''"),
                      ("source_ids_json", " TEXT NOT NULL DEFAULT '[]'")):
        if name not in cols:
            # A queue created by the pre-migration API copy predates these.
            conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name}{ddl}")


def _decode_json_list(raw: Any) -> list:
    """Decode a stored JSON array, tolerating garbage: corrupt JSON, ``null``
    or a non-array value decodes to the empty list. One bad legacy row must
    never break every queue read (the reference engine's evidence decoder had
    the same fail-soft contract)."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def as_dict(row: Any) -> dict:
    """One proposal with ``evidence_json`` decoded into ``evidence`` and
    ``source_ids_json`` into ``source_ids``; both default to ``[]`` (garbage
    included), and ``superseded_by`` to ``''`` when the row predates the
    lineage columns."""
    d = dict(row) if not isinstance(row, dict) else dict(row)
    d["evidence"] = _decode_json_list(d.pop("evidence_json", None))
    d["source_ids"] = _decode_json_list(d.pop("source_ids_json", None))
    d.setdefault("superseded_by", "")
    return d


# --------------------------------------------------------------------- reads
def list_proposals(conn: sqlite3.Connection,
                   status: Optional[str] = None,
                   limit: Optional[int] = None) -> list[dict]:
    """Proposals newest first; ``status=None`` means every status.

    A status filter also hides the rows a compaction pass absorbed (their
    ``superseded_by`` names the successor): an absorbed proposal is no
    longer independently actionable, so it must not surface in the queue
    listing — the successor carries the merged lineage instead. The
    unfiltered (audit) view still lists every row; nothing is ever deleted.
    """
    sql = f"SELECT * FROM {TABLE}"
    params: list[Any] = []
    clauses: list[str] = []
    if status:
        clauses.append("status=?")
        params.append(status)
        clauses.append("superseded_by=''")
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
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
                    created_at: Optional[str] = None,
                    superseded_by: str = "",
                    source_ids: Optional[Iterable[str]] = None) -> Optional[int]:
    """Queue one proposal; ``None`` when ``target``+``title`` is already stored.

    The positional order matches the analyzer's call site
    (``conn, title, kind, target, source, fingerprint, ...``). Dedupe is checked
    before the insert (so a database created before 024, which has no UNIQUE
    constraint, still dedupes) and again by catching the ``UNIQUE`` violation.

    ``superseded_by``/``source_ids`` carry the compaction lineage (027): the
    successor reference on an absorbed improvement, and the successor's list of
    consolidated source ids. Both default to empty, so a plain intake keeps the
    pre-lineage shape.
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
            " workflow_id, fingerprint, evidence_json, status, created_at,"
            " superseded_by, source_ids_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (target, kind, title, detail, source, workflow_id, fingerprint,
             json.dumps(evidence) if evidence is not None else None,
             status, created_at or now_s(), superseded_by or "",
             json.dumps([str(s) for s in source_ids]) if source_ids
             else "[]"))
    except sqlite3.IntegrityError:
        return None
    return int(cur.lastrowid)


def set_lineage(conn: sqlite3.Connection, proposal_id: int, *,
                superseded_by: Optional[str] = None,
                source_ids: Optional[Iterable[str]] = None) -> bool:
    """Set the compaction lineage on one proposal; ``True`` when it exists.

    ``superseded_by`` names the successor that absorbed this improvement
    (``''`` clears the reference); ``source_ids`` is the successor's list of
    consolidated source ids (``[]`` clears it). A field left ``None`` is not
    touched, so callers can update one side of the lineage at a time.
    """
    assignments: list[str] = []
    params: list[Any] = []
    if superseded_by is not None:
        assignments.append("superseded_by=?")
        params.append(str(superseded_by))
    if source_ids is not None:
        assignments.append("source_ids_json=?")
        params.append(json.dumps([str(s) for s in source_ids]))
    if not assignments:
        return get_proposal(conn, proposal_id) is not None
    params.append(int(proposal_id))
    cur = conn.execute(
        f"UPDATE {TABLE} SET {', '.join(assignments)} WHERE id=?", params)
    return cur.rowcount > 0


def update_detail(conn: sqlite3.Connection, proposal_id: int,
                  detail: str) -> bool:
    """Replace one proposal's detail text; ``True`` when the row exists.

    Compaction (:mod:`clams.improvements.compaction`) folds a related group's
    bodies into its successor's detail this way; every other field of the row
    -- identity, status, lineage -- is left untouched.
    """
    cur = conn.execute(f"UPDATE {TABLE} SET detail=? WHERE id=?",
                       (str(detail or ""), int(proposal_id)))
    return cur.rowcount > 0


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
