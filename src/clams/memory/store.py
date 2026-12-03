"""Storage access + validation rules for durable project memory.

The persistence layer every caller (CLI today, the ``/api/v1/memory/*`` API
next) goes through: create (``learn`` upsert with tombstone revival), read
(``get`` / ``list_memories`` / ``project_stats``) and update/delete (``pin`` /
``unpin`` / ``release`` / ``restore`` / ``hard_delete``), enforcing the rules
the memory-management spec defines:

* ``recall``/default list views filter ``released_at IS NULL``;
* re-release of a tombstone and restore of a live row are idempotent no-ops;
* pinning a tombstone and restoring onto a colliding live key are conflicts;
* hard delete refuses pinned rows unless ``force``;
* ``learn`` on a tombstoned ``(project_key, kind, key)`` revives it: clears
  ``released_*``, refreshes ``value``/``tokens``/``updated_at`` and resets
  ``confidence`` to 1.0 (a fresh promotion is a fresh fact).

No HTTP here; conflicts/not-found surface as exceptions the API maps to
409/404. Audit events (``scope="memory"``) are the caller's job: every
function returns the ids/counts it needs.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any, Iterable, Optional, Sequence

from ..db.conn import immediate, utcnow_s
from .decay import col, ensure_schema, epoch_to_s, evaluate

__all__ = [
    "DEFAULT_LIST_LIMIT",
    "DEFAULT_PURGE_OLDER_THAN_DAYS",
    "MAX_LIST_LIMIT",
    "MemoryConflict",
    "MemoryNotFound",
    "dedupe",
    "get",
    "hard_delete",
    "learn",
    "list_memories",
    "pin",
    "project_stats",
    "purge_tombstones",
    "release",
    "restore",
    "unpin",
]

#: ``limit`` default / ceiling for list views (spec: default 100, max 500).
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500

#: ``purge_tombstones`` default retention for tombstones (spec: 30 days).
DEFAULT_PURGE_OLDER_THAN_DAYS = 30


class MemoryNotFound(KeyError):
    """No memory row with that id (API: 404)."""


class MemoryConflict(ValueError):
    """The mutation is legal in isolation but illegal for this row's state
    (pin a tombstone, restore onto a colliding live key, delete a pinned
    row without force) (API: 409)."""


def _now_epoch(now: Optional[float]) -> float:
    return time.time() if now is None else float(now)


def _now_s(now: Optional[float]) -> str:
    return epoch_to_s(now) if now is not None else utcnow_s()


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_key": row["project_key"],
        "kind": row["kind"],
        "key": row["key"],
        "value": row["value"],
        "tokens": int(row["tokens"] or 0),
        "workflow_id": row["workflow_id"],
        "confidence": float(col(row, "confidence", 1.0)),
        "last_decay": col(row, "last_decay"),
        "pinned": int(col(row, "pinned", 0)),
        "pinned_at": col(row, "pinned_at"),
        "pinned_by": col(row, "pinned_by"),
        "released_at": col(row, "released_at"),
        "released_by": col(row, "released_by"),
        "release_reason": col(row, "release_reason"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _with_decay(row: Any, ev: Any) -> dict[str, Any]:
    out = _to_dict(row)
    out.update({"decayed_confidence": round(ev.decayed_confidence, 6),
                "days_untouched": round(ev.days, 2),
                "periods_applied": ev.periods,
                "would_drop": ev.would_drop})
    return out


def _fetch(conn: sqlite3.Connection, memory_id: int) -> Any:
    row = conn.execute("SELECT * FROM project_memories WHERE id=?",
                       (memory_id,)).fetchone()
    if row is None:
        raise MemoryNotFound(f"memory {memory_id} not found")
    return row


# ------------------------------------------------------------------- create
def learn(conn: sqlite3.Connection, project_key: str, kind: str, key: str,
          value: str, *, tokens: int = 0, workflow_id: Optional[str] = None,
          now: Optional[float] = None) -> dict[str, Any]:
    """Promote a durable fact: upsert on ``(project_key, kind, key)``.

    A live row is updated in place (value/tokens/workflow_id/updated_at);
    a tombstoned row is **revived** (``released_*`` cleared, ``confidence``
    reset to 1.0); a missing row is created at full confidence.
    """
    project_key = _require_text(project_key, "project_key")
    kind = _require_text(kind, "kind")
    key = _require_text(key, "key")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("value must be a non-empty string")
    tokens = int(tokens)
    if tokens < 0:
        raise ValueError("tokens must be >= 0")
    ensure_schema(conn)
    ts = _now_s(now)
    with immediate(conn):
        row = conn.execute(
            "SELECT id, released_at FROM project_memories "
            "WHERE project_key=? AND kind=? AND key=?",
            (project_key, kind, key)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO project_memories (project_key, kind, key, value,"
                " tokens, workflow_id, created_at, updated_at, confidence,"
                " last_decay) VALUES(?,?,?,?,?,?,?,?,1.0,?)",
                (project_key, kind, key, value, tokens, workflow_id,
                 ts, ts, ts))
            return {"id": cur.lastrowid, "created": True,
                    "updated": False, "revived": False}
        if row["released_at"] is not None:
            conn.execute(
                "UPDATE project_memories SET value=?, tokens=?, workflow_id=?,"
                " updated_at=?, confidence=1.0, last_decay=?, released_at=NULL,"
                " released_by=NULL, release_reason=NULL WHERE id=?",
                (value, tokens, workflow_id, ts, ts, row["id"]))
            return {"id": row["id"], "created": False,
                    "updated": True, "revived": True}
        conn.execute(
            "UPDATE project_memories SET value=?, tokens=?, workflow_id=?,"
            " updated_at=? WHERE id=?",
            (value, tokens, workflow_id, ts, row["id"]))
        return {"id": row["id"], "created": False,
                "updated": True, "revived": False}


# --------------------------------------------------------------------- read
def get(conn: sqlite3.Connection, memory_id: int, *,
        now: Optional[float] = None,
        include_decay_preview: bool = True) -> dict[str, Any]:
    """One memory row, with its decay evaluation when requested."""
    ensure_schema(conn)
    row = _fetch(conn, memory_id)
    if not include_decay_preview:
        return _to_dict(row)
    return _with_decay(row, evaluate([row], _now_epoch(now))[0])


def list_memories(conn: sqlite3.Connection, project: Optional[str] = None, *,
                  kind: Optional[str] = None, q: Optional[str] = None,
                  include_released: bool = False,
                  limit: int = DEFAULT_LIST_LIMIT, offset: int = 0,
                  include_decay_preview: bool = True,
                  now: Optional[float] = None) -> list[dict[str, Any]]:
    """List memories; released (tombstoned) rows are hidden unless asked.

    ``project`` ``None``/``"*"`` spans every project; ``q`` is a LIKE on
    key/value; ``limit`` is clamped to :data:`MAX_LIST_LIMIT`.
    """
    limit, offset = int(limit), int(offset)
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    limit = min(limit, MAX_LIST_LIMIT)
    ensure_schema(conn)
    where: list[str] = []
    params: list[Any] = []
    if project and project != "*":
        where.append("project_key=?")
        params.append(project)
    if kind:
        where.append("kind=?")
        params.append(kind)
    if q:
        where.append("(key LIKE ? OR value LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    if not include_released:
        where.append("released_at IS NULL")
    sql = "SELECT * FROM project_memories"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    if not include_decay_preview:
        return [_to_dict(r) for r in rows]
    evals = evaluate(rows, _now_epoch(now))
    return [_with_decay(r, ev) for r, ev in zip(rows, evals)]


def project_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """One row per project: live/tombstoned/pinned counts, live tokens, span."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT project_key,"
        " SUM(CASE WHEN released_at IS NULL THEN 1 ELSE 0 END) AS live,"
        " SUM(CASE WHEN released_at IS NOT NULL THEN 1 ELSE 0 END)"
        "   AS tombstoned,"
        " SUM(CASE WHEN released_at IS NULL AND pinned=1 THEN 1 ELSE 0 END)"
        "   AS pinned,"
        " SUM(CASE WHEN released_at IS NULL THEN tokens ELSE 0 END) AS tokens,"
        " MIN(updated_at) AS first_updated, MAX(updated_at) AS last_updated"
        " FROM project_memories GROUP BY project_key ORDER BY project_key"
    ).fetchall()
    projects = [{"project_key": r["project_key"], "live": r["live"],
                 "tombstoned": r["tombstoned"], "pinned": r["pinned"],
                 "tokens": r["tokens"], "first_updated": r["first_updated"],
                 "last_updated": r["last_updated"]} for r in rows]
    total = {k: sum(p[k] for p in projects)
             for k in ("live", "tombstoned", "pinned", "tokens")}
    return {"projects": projects, "total": total}


# ------------------------------------------------------------------- update
def pin(conn: sqlite3.Connection, memory_id: int, *,
        actor: Optional[str] = None,
        now: Optional[float] = None) -> dict[str, Any]:
    """Pin a live memory (exempt from decay and ``decay_prune``).

    Pinning a tombstone is a conflict; pinning a pinned row is an idempotent
    no-op (``changed: false``).
    """
    ensure_schema(conn)
    ts = _now_s(now)
    with immediate(conn):
        row = _fetch(conn, memory_id)
        if row["released_at"] is not None:
            raise MemoryConflict(
                f"memory {memory_id} is released; restore it before pinning")
        if int(col(row, "pinned", 0)):
            return {"id": memory_id, "pinned": True, "changed": False}
        conn.execute(
            "UPDATE project_memories SET pinned=1, pinned_at=?, pinned_by=?"
            " WHERE id=?", (ts, actor, memory_id))
    return {"id": memory_id, "pinned": True, "changed": True}


def unpin(conn: sqlite3.Connection, memory_id: int, *,
          actor: Optional[str] = None,
          now: Optional[float] = None) -> dict[str, Any]:
    """Clear a pin; the decay clock restarts from now."""
    ensure_schema(conn)
    ts = _now_s(now)
    with immediate(conn):
        row = _fetch(conn, memory_id)
        if not int(col(row, "pinned", 0)):
            return {"id": memory_id, "pinned": False, "changed": False}
        conn.execute(
            "UPDATE project_memories SET pinned=0, pinned_at=NULL,"
            " pinned_by=NULL, last_decay=? WHERE id=?", (ts, memory_id))
    return {"id": memory_id, "pinned": False, "changed": True}


def release(conn: sqlite3.Connection, ids: Sequence[int], *,
            reason: Optional[str] = None, actor: Optional[str] = None,
            now: Optional[float] = None) -> dict[str, Any]:
    """Soft-delete one or many memories (tombstone; nothing is lost).

    Re-releasing a tombstone is an idempotent no-op (``already``); unknown ids
    are reported, not raised.
    """
    ids = list(ids)
    if not ids:
        raise ValueError("release() needs at least one id")
    ensure_schema(conn)
    ts = _now_s(now)
    released: list[int] = []
    already: list[int] = []
    not_found: list[int] = []
    with immediate(conn):
        for memory_id in ids:
            row = conn.execute(
                "SELECT released_at FROM project_memories WHERE id=?",
                (memory_id,)).fetchone()
            if row is None:
                not_found.append(memory_id)
            elif row["released_at"] is not None:
                already.append(memory_id)
            else:
                conn.execute(
                    "UPDATE project_memories SET released_at=?, released_by=?"
                    ", release_reason=? WHERE id=?",
                    (ts, actor, reason, memory_id))
                released.append(memory_id)
    return {"released": released, "already": already, "not_found": not_found}


def restore(conn: sqlite3.Connection, memory_id: int, *,
            actor: Optional[str] = None,
            now: Optional[float] = None) -> dict[str, Any]:
    """Bring a released memory back: clears ``released_*``, resets confidence
    to 1.0 and restarts the decay window (``last_decay`` = now).

    Restoring a live row is an idempotent no-op; restoring when a *live* row
    already holds the same ``(project_key, kind, key)`` is a conflict.
    """
    ensure_schema(conn)
    ts = _now_s(now)
    with immediate(conn):
        row = _fetch(conn, memory_id)
        if row["released_at"] is None:
            return {"id": memory_id, "restored": True, "changed": False}
        clash = conn.execute(
            "SELECT id FROM project_memories WHERE project_key=? AND kind=?"
            " AND key=? AND id!=? AND released_at IS NULL",
            (row["project_key"], row["kind"], row["key"],
             memory_id)).fetchone()
        if clash is not None:
            raise MemoryConflict(
                f"a live memory ({clash['id']}) already holds "
                f"({row['project_key']}, {row['kind']}, {row['key']})")
        conn.execute(
            "UPDATE project_memories SET released_at=NULL, released_by=NULL,"
            " release_reason=NULL, confidence=1.0, last_decay=? WHERE id=?",
            (ts, memory_id))
    return {"id": memory_id, "restored": True, "changed": True}


# ------------------------------------------------------------------- delete
def hard_delete(conn: sqlite3.Connection, memory_id: int, *,
                reason: Optional[str] = None,
                force: bool = False) -> dict[str, Any]:
    """Delete the row outright (the only immediate mutation).

    Refuses pinned rows unless ``force``; unknown ids raise
    :class:`MemoryNotFound`.
    """
    ensure_schema(conn)
    with immediate(conn):
        row = _fetch(conn, memory_id)
        if int(col(row, "pinned", 0)) and not force:
            raise MemoryConflict(
                f"memory {memory_id} is pinned; delete it with force=true")
        tokens_freed = int(row["tokens"] or 0)
        conn.execute("DELETE FROM project_memories WHERE id=?", (memory_id,))
    return {"deleted": True, "id": memory_id, "reason": reason,
            "tokens_freed": tokens_freed}


# ------------------------------------------------------------------ compact
def _normalize_value(value: Any) -> str:
    """Whitespace-collapsed, case-folded ``value``: the dedupe collision key."""
    return " ".join(str(value or "").split()).casefold()


def dedupe(conn: sqlite3.Connection, project: Optional[str] = None, *,
           dry_run: bool = False, actor: str = "compact:dedupe",
           now: Optional[float] = None) -> dict[str, Any]:
    """Release duplicate values within one ``(project_key, kind)``.

    Rows whose normalized ``value`` (whitespace/case-folded) collides form a
    group; the **newest by ``updated_at``** is kept (ties break on ``id``) and
    the rest are released (tombstoned) with ``release_reason="dedupe:<kept_id>"``.
    Live rows only; pinned rows are not exempt (a duplicate is a duplicate).
    Deterministic: groups are visited in sorted key order, so a dry run and
    the applied run over the same state report identical ids.
    """
    ensure_schema(conn)
    ts = _now_s(now)
    where = ["released_at IS NULL"]
    params: list[Any] = []
    if project and project != "*":
        where.insert(0, "project_key=?")
        params.append(project)
    rows = conn.execute(
        "SELECT * FROM project_memories WHERE " + " AND ".join(where) +
        " ORDER BY project_key, kind, updated_at DESC, id DESC",
        params).fetchall()
    groups: dict[tuple, list] = {}
    for row in rows:
        groups.setdefault((row["project_key"], row["kind"],
                           _normalize_value(row["value"])), []).append(row)

    kept: list[dict[str, Any]] = []
    released: list[dict[str, Any]] = []
    with immediate(conn):
        for group_key in sorted(groups):
            members = groups[group_key]
            if len(members) < 2:
                continue
            keep = members[0]
            kept.append({"id": keep["id"], "project_key": keep["project_key"],
                         "kind": keep["kind"], "key": keep["key"],
                         "tokens": int(keep["tokens"] or 0)})
            for dup in members[1:]:
                entry = {"id": dup["id"], "kept_id": keep["id"],
                         "project_key": dup["project_key"],
                         "kind": dup["kind"], "key": dup["key"],
                         "workflow_id": dup["workflow_id"],
                         "tokens": int(dup["tokens"] or 0)}
                released.append(entry)
                if not dry_run:
                    conn.execute(
                        "UPDATE project_memories SET released_at=?, "
                        " released_by=?, release_reason=? WHERE id=?",
                        (ts, actor, f"dedupe:{keep['id']}", dup["id"]))
    return {
        "dry_run": dry_run,
        "tombstone": True,
        "groups": len(kept),
        "kept": [k["id"] for k in kept],
        "released": [r["id"] for r in released],
        "entries": released,
        "count": len(released),
        "tokens": sum(r["tokens"] for r in released),
    }


def purge_tombstones(conn: sqlite3.Connection, project: Optional[str] = None,
                     *, older_than_days: int = DEFAULT_PURGE_OLDER_THAN_DAYS,
                     dry_run: bool = False,
                     now: Optional[float] = None) -> dict[str, Any]:
    """Hard-delete tombstones released more than ``older_than_days`` ago.

    The only compact op that deletes rows; reports ``rows_deleted``,
    ``tokens_freed`` and ``bytes_freed`` (``LENGTH(value)`` of the gone rows).
    Deterministic (ordered by ``released_at``, then ``id``), and ``dry_run``
    computes the identical report without writing.
    """
    ensure_schema(conn)
    older_than_days = int(older_than_days)
    if older_than_days < 0:
        raise ValueError("older_than_days must be >= 0")
    cutoff = epoch_to_s(_now_epoch(now) - older_than_days * 86400)
    where = ["released_at IS NOT NULL", "released_at < ?"]
    params: list[Any] = [cutoff]
    if project and project != "*":
        where.insert(0, "project_key=?")
        params.insert(0, project)
    rows = conn.execute(
        "SELECT id, project_key, kind, key, workflow_id, tokens,"
        " LENGTH(value) AS value_bytes FROM project_memories WHERE "
        + " AND ".join(where) + " ORDER BY released_at, id",
        params).fetchall()
    entries = [{"id": r["id"], "project_key": r["project_key"],
                "kind": r["kind"], "key": r["key"],
                "workflow_id": r["workflow_id"],
                "tokens": int(r["tokens"] or 0),
                "bytes": int(r["value_bytes"] or 0)} for r in rows]
    if not dry_run:
        with immediate(conn):
            for r in rows:
                conn.execute("DELETE FROM project_memories WHERE id=?",
                             (r["id"],))
    return {
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "cutoff": cutoff,
        "ids": [e["id"] for e in entries],
        "entries": entries,
        "rows_deleted": len(entries),
        "tokens_freed": sum(e["tokens"] for e in entries),
        "bytes_freed": sum(e["bytes"] for e in entries),
    }
