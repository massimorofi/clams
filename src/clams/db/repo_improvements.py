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

Content identity lives in two additive columns (029): ``content_hash`` is a
stable sha256 over the normalized improvement content
(:func:`content_hash_for`: target, kind, title and detail, whitespace-collapsed
and case-folded), so identical content always hashes identically and any
content change changes the hash; ``last_analyzed_at`` is the UTC timestamp of
the last time that content was produced or rewritten (intake at insert,
compaction merge at :func:`update_detail`) or last consumed by the analysis
pass (:func:`mark_analyzed`, which also fills in a hash a legacy row is
missing). :func:`insert_proposal` computes
both when the caller does not pass them, and :func:`backfill_content_hashes`
fills them onto rows collected before the migration — ``ensure_schema`` runs
it after growing the columns, so an upgraded store is hashed without a
separate step (SQL cannot compute sha256, hence the Python-side backfill).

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

import hashlib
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
# plus the two lineage columns added by migrations/027_improvement_lineage.sql
# and the two content-identity columns added by
# migrations/029_improvement_content_hash.sql.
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
    content_hash    TEXT NOT NULL DEFAULT '',
    last_analyzed_at TEXT,
    UNIQUE(target, title)
)
"""

# Same names as 024 so a migrated database does not grow a second copy.
_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS {TABLE}_status ON {TABLE}(status, id DESC)",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_fingerprint ON {TABLE}(fingerprint)",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_content_hash ON {TABLE}(content_hash)",
)

def now_s() -> str:
    """UTC timestamp, millisecond precision, comparable as text."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


#: Field separator for the hashed content: a control character that cannot
#: appear in normalized proposal text, so field boundaries are unambiguous.
CONTENT_SEPARATOR = "\x1f"


def normalize_improvement_content(title: Any, detail: Any,
                                  kind: Any = "", target: Any = "") -> str:
    """The canonical text a proposal's content hashes over.

    Each field (target, kind, title, detail) is whitespace-collapsed and
    case-folded — the same normalization the analyzer's dedupe key applies —
    and the fields are joined with :data:`CONTENT_SEPARATOR`
    so no re-bracketing of one proposal's text can spell another's.
    """
    fields = (target, kind, title, detail)
    return CONTENT_SEPARATOR.join(
        " ".join(str(field or "").split()).casefold() for field in fields)


def content_hash_for(title: Any, detail: Any,
                     kind: Any = "", target: Any = "") -> str:
    """Stable sha256 (hex) of one proposal's normalized content.

    Identical content always produces the identical hash; any change to any
    hashed field produces a different one. This is content identity, not
    dedupe: two proposals with the same content hash the same even when they
    live in different rows (the row-level dedupe stays ``target``+``title``).
    """
    seed = normalize_improvement_content(title, detail, kind, target)
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the queue table/indexes if they are missing.

    Statement-by-statement (never ``executescript``) so it is safe to call
    inside ``drain_commands``' BEGIN IMMEDIATE: executescript commits the open
    transaction implicitly.
    """
    conn.execute(SCHEMA)
    # Columns first, indexes second: a queue that predates 029 has no
    # content_hash column yet, and its index may only be built after the
    # guard below has added it.
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")}
    for name, ddl in (("issue_url", " TEXT NOT NULL DEFAULT ''"),
                      ("decided_at", " TEXT"),
                      # 027's lineage columns: a queue that predates them keeps
                      # its rows valid by taking the same empty defaults.
                      ("superseded_by", " TEXT NOT NULL DEFAULT ''"),
                      ("source_ids_json", " TEXT NOT NULL DEFAULT '[]'"),
                      # 029's content-identity columns: same contract, and
                      # the backfill below fills the hash in (SQL cannot
                      # compute sha256, so it happens here in Python).
                      ("content_hash", " TEXT NOT NULL DEFAULT ''"),
                      ("last_analyzed_at", " TEXT")):
        if name not in cols:
            # A queue created by the pre-migration API copy predates these.
            conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name}{ddl}")
    for ddl in _INDEXES:
        conn.execute(ddl)
    backfill_content_hashes(conn)


def backfill_content_hashes(conn: sqlite3.Connection) -> int:
    """Hash every collected improvement that has no ``content_hash`` yet.

    Rows written before 029 (by the migration's ALTER default, or by a queue
    that predates the columns entirely) carry the empty string; each gets the
    same hash :func:`insert_proposal` would have computed, and
    ``last_analyzed_at`` falls back to the row's ``created_at`` — the content
    has not been rewritten since it was collected. Returns the number of rows
    backfilled; a second call is a no-op.
    """
    rows = conn.execute(
        f"SELECT id, target, kind, title, detail FROM {TABLE}"
        " WHERE content_hash=''").fetchall()
    for row in rows:
        conn.execute(
            f"UPDATE {TABLE} SET content_hash=?,"
            " last_analyzed_at=COALESCE(last_analyzed_at, created_at)"
            " WHERE id=?",
            (content_hash_for(row["title"], row["detail"], row["kind"],
                              row["target"]), row["id"]))
    conn.execute(f"UPDATE {TABLE}"
                 " SET last_analyzed_at=created_at"
                 " WHERE last_analyzed_at IS NULL")
    return len(rows)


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
    # Content identity (029): '' / None when the row predates the columns and
    # nothing has ensured the schema yet.
    d.setdefault("content_hash", "")
    d.setdefault("last_analyzed_at", None)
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
                    source_ids: Optional[Iterable[str]] = None,
                    content_hash: Optional[str] = None,
                    last_analyzed_at: Optional[str] = None) -> Optional[int]:
    """Queue one proposal; ``None`` when ``target``+``title`` is already stored.

    The positional order matches the analyzer's call site
    (``conn, title, kind, target, source, fingerprint, ...``). Dedupe is checked
    before the insert (so a database created before 024, which has no UNIQUE
    constraint, still dedupes) and again by catching the ``UNIQUE`` violation.

    ``superseded_by``/``source_ids`` carry the compaction lineage (027): the
    successor reference on an absorbed improvement, and the successor's list of
    consolidated source ids. Both default to empty, so a plain intake keeps the
    pre-lineage shape.

    ``content_hash``/``last_analyzed_at`` carry the content identity (029):
    the sha256 of the normalized content and the timestamp of its last
    analysis. Left unset they are derived — the hash from the stored
    target/kind/title/detail, the timestamp from ``created_at`` — so every
    intake row is hashed without the caller having to remember.
    """
    if fingerprint:
        if conn.execute(f"SELECT id FROM {TABLE} WHERE fingerprint=?",
                        (fingerprint,)).fetchone() is not None:
            return None
    if conn.execute(f"SELECT id FROM {TABLE} WHERE target=? AND title=?",
                    (target, title)).fetchone() is not None:
        return None
    created = created_at or now_s()
    if content_hash is None:
        content_hash = content_hash_for(title, detail, kind, target)
    if last_analyzed_at is None:
        last_analyzed_at = created
    try:
        cur = conn.execute(
            f"INSERT INTO {TABLE}(target, kind, title, detail, source,"
            " workflow_id, fingerprint, evidence_json, status, created_at,"
            " superseded_by, source_ids_json, content_hash, last_analyzed_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (target, kind, title, detail, source, workflow_id, fingerprint,
             json.dumps(evidence) if evidence is not None else None,
             status, created, superseded_by or "",
             json.dumps([str(s) for s in source_ids]) if source_ids
             else "[]", content_hash, last_analyzed_at))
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
    -- identity, status, lineage -- is left untouched. The content changed,
    so the content hash is recomputed over the new text and
    ``last_analyzed_at`` is re-stamped: the row was just analyzed and merged.
    """
    detail = str(detail or "")
    row = conn.execute(
        f"SELECT target, kind, title FROM {TABLE} WHERE id=?",
        (int(proposal_id),)).fetchone()
    if row is None:
        return False
    cur = conn.execute(
        f"UPDATE {TABLE} SET detail=?, content_hash=?, last_analyzed_at=?"
        " WHERE id=?",
        (detail,
         content_hash_for(row["title"], detail, row["kind"], row["target"]),
         now_s(), int(proposal_id)))
    return cur.rowcount > 0


def mark_analyzed(conn: sqlite3.Connection,
                  items: Iterable[tuple[int, str]], *,
                  analyzed_at: str) -> int:
    """Stamp the analysis pass onto the given proposals.

    ``items`` is an iterable of ``(proposal_id, analyzed_content_hash)``
    pairs: each row's ``last_analyzed_at`` becomes ``analyzed_at``, and a row
    still missing its ``content_hash`` (a legacy row the backfill never
    reached) is filled with the hash that was just analyzed. A row whose hash
    is already stored keeps it — the hash tracks the content, which has not
    changed since the pass read it. Returns the number of rows stamped.
    """
    rows = [(str(analyzed_at), str(digest or ""), int(proposal_id))
            for proposal_id, digest in items]
    if not rows:
        return 0
    conn.executemany(
        f"UPDATE {TABLE} SET last_analyzed_at=?,"
        " content_hash=CASE WHEN content_hash='' THEN ? ELSE content_hash END"
        " WHERE id=?", rows)
    return len(rows)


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
