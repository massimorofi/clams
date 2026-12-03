"""Durable project memory over HTTP: ``/api/v1/memory/*``.

The operator surface the memory-management spec defines on top of the
persistence layer (``clams.memory.store`` / ``clams.memory.decay``): reads on
the per-request read-only connection, mutations on the writer connection,
``MemoryNotFound`` -> 404, ``MemoryConflict`` -> 409, ``ValueError`` -> 400.

Two rules shape every route here:

* **dry-run first** — ``release`` and ``compact`` default ``dry_run`` to true;
  the caller must send ``"dry_run": false`` to write (the UI's preview ->
  confirm flow is the API's happy path). Dry runs write nothing and append
  no audit event.
* **audited** — every *applied* mutation appends exactly one
  ``repo_events.append_event(conn, "memory", <project_key or "global">, ...)``
  row, and best-effort provider mirroring (purge for release/delete, learn
  for restore) runs after the SQLite commit: a mirror failure never fails
  the request, it lands as ``mirror.ok=false`` in the audit data.

No decay math and no SQL here: the endpoints call the shared modules so the
CLI and the API can never drift. Spec: ``todo/memory_management_specs.md``.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any, List, Optional

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..context.events import KINDS, ContextEvent
from ..context.providers import build_provider
from ..db import repo_events
from ..db.conn import connect
from ..memory import decay, store
from ..memory.decay import (MEMORY_DECAY_DAYS, MEMORY_DECAY_FACTOR,
                            MEMORY_DROP_BELOW, epoch_to_s)
from ..memory.store import MemoryConflict, MemoryNotFound

log = logging.getLogger("clams.api.memory")

API_PREFIX = "/api/v1"
EVENT_SCOPE = "memory"

#: Compact ops in their canonical order (P1+P2; ``consolidate`` is P3).
COMPACT_OPS = ("decay_prune", "dedupe", "purge_tombstones")
#: ``GET /memory/list?sort=`` vocabulary.
LIST_SORTS = ("confidence", "size", "age")
#: Per-row overhead added to ``LENGTH(value)`` for the bytes estimate.
ROW_OVERHEAD_BYTES = 100
#: ``created_at`` growth buckets reported by stats (weeks).
GROWTH_WEEKS = 12
#: Sentinel distinguishing "provider call failed" from a legitimate ``None``
#: return inside :class:`ResilientProvider` (whose ``_call`` hands back the
#: ``default`` on any failure / open breaker).
_MIRROR_UNSET = object()


class MemoryReleaseBody(BaseModel):
    """``POST /memory/release``: soft-delete one or many (tombstone)."""
    ids: List[int] = Field(default_factory=list)
    reason: str = "api_release"
    dry_run: bool = True


class MemoryDeleteBody(BaseModel):
    """``DELETE /memory/{id}``: the only immediate mutation."""
    reason: Optional[str] = None
    force: bool = False


class MemoryCompactBody(BaseModel):
    """``POST /memory/compact``: ordered ops, dry-run by default."""
    ops: Optional[List[str]] = None
    dry_run: bool = True
    project: Optional[str] = None
    params: dict = Field(default_factory=dict)


def register_memory_routes(app: FastAPI, settings, *, ro_dep,
                           writer_dep) -> None:
    """Add the ``/api/v1/memory/*`` routes to ``app``.

    Must be called before the SPA catch-all. The memory columns the store
    layer adds lazily are landed once here (writer connection) so the
    read-only connections can serve ``SELECT *`` without DDL.
    """
    _ensure_memory_schema(settings)

    # ------------------------------------------------------------- reads
    @app.get(f"{API_PREFIX}/memory/projects")
    def memory_projects(ro: sqlite3.Connection = Depends(ro_dep)):
        """One row per project: live/tombstoned/pinned counts, tokens, span."""
        return store.project_stats(ro)

    @app.get(f"{API_PREFIX}/memory/list")
    def memory_list(project: str = "*", kind: Optional[str] = None,
                    q: Optional[str] = None, include_released: bool = False,
                    include_decay_preview: bool = True,
                    limit: int = store.DEFAULT_LIST_LIMIT, offset: int = 0,
                    sort: Optional[str] = None,
                    ro: sqlite3.Connection = Depends(ro_dep)):
        """Memories with filters, an optional sort and the decay preview.

        ``sort``: ``confidence`` (decayed value, best first), ``size``
        (tokens, biggest first), ``age`` (oldest ``updated_at`` first). The
        decay numbers come from the shared ``decay.evaluate``, so this can
        never drift from the CLI's ``--list`` preview.
        """
        try:
            if sort is not None and sort not in LIST_SORTS:
                raise ValueError(f"unknown sort {sort!r}: expected one of "
                                 f"{list(LIST_SORTS)}")
            limit, offset = int(limit), int(offset)
            if limit < 1 or offset < 0:
                raise ValueError("limit must be >= 1 and offset >= 0")
            if sort:
                rows = store.list_memories(
                    ro, project, kind=kind, q=q,
                    include_released=include_released,
                    limit=store.MAX_LIST_LIMIT, offset=0,
                    include_decay_preview=True)
                if sort == "confidence":
                    rows.sort(key=lambda r: (-r["decayed_confidence"],
                                             r["id"]))
                elif sort == "size":
                    rows.sort(key=lambda r: (-r["tokens"], r["id"]))
                else:
                    rows.sort(key=lambda r: (r["updated_at"] or "", r["id"]))
                rows = rows[offset:offset + min(limit, store.MAX_LIST_LIMIT)]
                if not include_decay_preview:
                    for r in rows:
                        for k in ("decayed_confidence", "days_untouched",
                                  "periods_applied", "would_drop"):
                            r.pop(k, None)
            else:
                rows = store.list_memories(
                    ro, project, kind=kind, q=q,
                    include_released=include_released,
                    limit=limit, offset=offset,
                    include_decay_preview=include_decay_preview)
        except ValueError as exc:
            return _error(exc, 400)
        return {"memories": rows, "count": len(rows), "project": project,
                "kind": kind, "q": q,
                "include_released": include_released,
                "include_decay_preview": include_decay_preview,
                "sort": sort, "limit": limit, "offset": offset}

    @app.get(f"{API_PREFIX}/memory/stats")
    def memory_stats(ro: sqlite3.Connection = Depends(ro_dep)):
        """Global rollup: totals, per-project / per-kind, space accounting,
        the decay rule echo and the provider mirror block."""
        return {
            "totals": _totals(ro),
            "by_project": store.project_stats(ro),
            "by_kind": _by_kind(ro),
            "space": {**_space(ro), "growth": _growth(ro)},
            "decay_rule": {"factor": MEMORY_DECAY_FACTOR,
                           "every_days": MEMORY_DECAY_DAYS,
                           "drop_below": MEMORY_DROP_BELOW},
            "mirror": _mirror_block(settings),
        }

    @app.get(f"{API_PREFIX}/memory/{{memory_id}}")
    def memory_detail(memory_id: int, include_decay_preview: bool = True,
                      ro: sqlite3.Connection = Depends(ro_dep)):
        """One memory row + its decay evaluation. 404 unknown id."""
        try:
            return store.get(ro, memory_id,
                             include_decay_preview=include_decay_preview)
        except (MemoryNotFound, MemoryConflict, ValueError) as exc:
            return _store_error(exc)

    # --------------------------------------------------------- mutations
    @app.post(f"{API_PREFIX}/memory/release")
    def memory_release(body: MemoryReleaseBody,
                       writer: sqlite3.Connection = Depends(writer_dep)):
        """Soft-delete ids (tombstone). ``dry_run`` defaults to true."""
        ids = [int(i) for i in (body.ids or [])]
        if not ids:
            return _error("release needs at least one id", 400)
        if body.dry_run:
            plan = {"released": [], "already": [], "not_found": [],
                    "tokens": 0}
            for memory_id in ids:
                row = _row(writer, memory_id)
                if row is None:
                    plan["not_found"].append(memory_id)
                elif row["released_at"] is not None:
                    plan["already"].append(memory_id)
                else:
                    plan["released"].append(memory_id)
                    plan["tokens"] += int(row["tokens"] or 0)
            return {"dry_run": True, "count": len(plan["released"]), **plan}
        try:
            res = store.release(writer, ids, reason=body.reason, actor="api")
        except ValueError as exc:
            return _error(exc, 400)
        audit_event_id = None
        if res["released"]:
            rows = [_row(writer, mid) for mid in res["released"]]
            mirror = _mirror_rows(settings, writer, "purge", rows)
            data = {"ids": res["released"], "count": len(res["released"]),
                    "reason": body.reason,
                    "tokens_freed": sum(int(r["tokens"] or 0) for r in rows),
                    "already": res["already"],
                    "not_found": res["not_found"], "mirror": mirror}
            audit_event_id = repo_events.append_event(
                writer, EVENT_SCOPE, _ref_of(rows), "info",
                "memory_released", data)
        return {"dry_run": False, "count": len(res["released"]), **res,
                "audit_event_id": audit_event_id}

    @app.post(f"{API_PREFIX}/memory/compact")
    def memory_compact(body: MemoryCompactBody,
                       writer: sqlite3.Connection = Depends(writer_dep)):
        """Run compact ops (``decay_prune``, ``dedupe``, ``purge_tombstones``)
        in the given order. ``dry_run`` defaults to true; an applied run
        returns the affected ids (the UI's Undo needs them) and appends
        exactly one audit event."""
        ops = ([str(op) for op in body.ops] if body.ops is not None
               else list(COMPACT_OPS))
        if not ops:
            return _error("compact needs at least one op", 400)
        for op in ops:
            if op not in COMPACT_OPS:
                return _error(f"unknown compact op {op!r}: expected a subset "
                              f"of {list(COMPACT_OPS)}", 400)
        params = dict(body.params or {})
        project = body.project or params.get("scope")
        dry = bool(body.dry_run)
        reports: dict[str, Any] = {}
        ids: dict[str, list] = {}
        try:
            if "decay_prune" in ops:
                rep = decay.apply_prune(
                    writer, project, dry_run=dry, tombstone=True,
                    actor="compact:decay_prune",
                    factor=float(params.get("factor", MEMORY_DECAY_FACTOR)),
                    every_days=int(params.get("every_days",
                                              MEMORY_DECAY_DAYS)),
                    drop_below=float(params.get("drop_below",
                                                MEMORY_DROP_BELOW)))
                dropped = [e["id"] for e in rep["dropped"]]
                reports["decay_prune"] = {
                    "count": rep["count"], "rule": rep["rule"],
                    "dropped": dropped,
                    "kept": [e["id"] for e in rep["kept"]],
                    "skipped": [e["id"] for e in rep["skipped"]],
                    "entries": rep["entries"]}
                ids["decay_prune"] = dropped
            if "dedupe" in ops:
                rep = store.dedupe(writer, project, dry_run=dry,
                                   actor="compact:dedupe")
                reports["dedupe"] = {"groups": rep["groups"],
                                     "released": rep["released"],
                                     "kept": rep["kept"],
                                     "tokens": rep["tokens"],
                                     "entries": rep["entries"]}
                ids["dedupe"] = rep["released"]
            if "purge_tombstones" in ops:
                rep = store.purge_tombstones(
                    writer, project,
                    older_than_days=int(params.get(
                        "older_than_days",
                        store.DEFAULT_PURGE_OLDER_THAN_DAYS)),
                    dry_run=dry)
                reports["purge_tombstones"] = {
                    "rows_deleted": rep["rows_deleted"],
                    "tokens_freed": rep["tokens_freed"],
                    "bytes_freed": rep["bytes_freed"],
                    "older_than_days": rep["older_than_days"],
                    "cutoff": rep["cutoff"], "entries": rep["entries"]}
                ids["purge_tombstones"] = rep["ids"]
        except ValueError as exc:
            return _error(exc, 400)

        purge_rep = reports.get("purge_tombstones", {})
        freed = {"tokens": int(purge_rep.get("tokens_freed", 0)),
                 "bytes": int(purge_rep.get("bytes_freed", 0))}
        audit_event_id = None
        if not dry:
            mirror: dict[str, Any] = {"provider": None}
            purge_entries = purge_rep.get("entries", [])
            if purge_entries and _mirror_provider_name(settings):
                mirror = _mirror_rows(settings, writer, "purge",
                                      purge_entries)
            data = {"ops": ops, "per_op": {op: len(ids[op]) for op in ops},
                    "ids": ids, "freed": freed, "mirror": mirror}
            ref = project if project and project != "*" else "global"
            audit_event_id = repo_events.append_event(
                writer, EVENT_SCOPE, ref, "warn", "memory_compacted", data)
        return {"dry_run": dry, "ops": ops, "project": project,
                "reports": reports, "ids": ids, "freed": freed,
                "audit_event_id": audit_event_id}

    @app.delete(f"{API_PREFIX}/memory/{{memory_id}}")
    def memory_delete(memory_id: int, body: Optional[MemoryDeleteBody] = None,
                      writer: sqlite3.Connection = Depends(writer_dep)):
        """Hard delete (the only immediate mutation). Refuses pinned rows
        with 409 unless ``force=true``."""
        body = body or MemoryDeleteBody()
        try:
            row = _fetch_or_raise(writer, memory_id)
            res = store.hard_delete(writer, memory_id, reason=body.reason,
                                    force=body.force)
        except (MemoryNotFound, MemoryConflict, ValueError) as exc:
            return _store_error(exc)
        mirror = _mirror_rows(settings, writer, "purge", [row])
        data = {"id": memory_id, "key": row["key"],
                "tokens": res["tokens_freed"], "reason": body.reason,
                "mirror": mirror}
        audit_event_id = repo_events.append_event(
            writer, EVENT_SCOPE, row["project_key"], "warn",
            "memory_deleted", data)
        return {**res, "audit_event_id": audit_event_id}

    @app.post(f"{API_PREFIX}/memory/{{memory_id}}/pin")
    def memory_pin(memory_id: int,
                   writer: sqlite3.Connection = Depends(writer_dep)):
        """Pin a live memory (exempt from decay). 409 if tombstoned."""
        try:
            res = store.pin(writer, memory_id, actor="api")
        except (MemoryNotFound, MemoryConflict, ValueError) as exc:
            return _store_error(exc)
        audit_event_id = None
        if res["changed"]:
            row = _row(writer, memory_id)
            audit_event_id = repo_events.append_event(
                writer, EVENT_SCOPE, row["project_key"], "info",
                "memory_pinned", {"id": memory_id, "key": row["key"]})
        return {**res, "audit_event_id": audit_event_id}

    @app.post(f"{API_PREFIX}/memory/{{memory_id}}/unpin")
    def memory_unpin(memory_id: int,
                     writer: sqlite3.Connection = Depends(writer_dep)):
        """Clear a pin; the decay clock restarts from now."""
        try:
            res = store.unpin(writer, memory_id, actor="api")
        except (MemoryNotFound, MemoryConflict, ValueError) as exc:
            return _store_error(exc)
        audit_event_id = None
        if res["changed"]:
            row = _row(writer, memory_id)
            audit_event_id = repo_events.append_event(
                writer, EVENT_SCOPE, row["project_key"], "info",
                "memory_unpinned", {"id": memory_id, "key": row["key"]})
        return {**res, "audit_event_id": audit_event_id}

    @app.post(f"{API_PREFIX}/memory/{{memory_id}}/restore")
    def memory_restore(memory_id: int,
                       writer: sqlite3.Connection = Depends(writer_dep)):
        """Restore a released memory (fresh decay window). 409 if a live row
        already holds the same unique key."""
        try:
            res = store.restore(writer, memory_id, actor="api")
        except (MemoryNotFound, MemoryConflict, ValueError) as exc:
            return _store_error(exc)
        audit_event_id = None
        if res["changed"]:
            row = _row(writer, memory_id)
            mirror = _mirror_rows(settings, writer, "learn", [row])
            audit_event_id = repo_events.append_event(
                writer, EVENT_SCOPE, row["project_key"], "info",
                "memory_restored",
                {"id": memory_id, "key": row["key"], "mirror": mirror})
        return {**res, "audit_event_id": audit_event_id}


# ------------------------------------------------------------------- schema
def _ensure_memory_schema(settings) -> None:
    """Land the lazily-added memory columns once, on a writer connection.

    The read-only request connections cannot ALTER; doing the idempotent
    ``ensure_schema`` at mount time keeps every read on ``ro_dep`` a plain
    SELECT (same first-use pattern the CLI follows).
    """
    try:
        conn = connect(settings.db_path)
        try:
            decay.ensure_schema(conn)
        finally:
            conn.close()
    except sqlite3.Error:  # pragma: no cover - degraded, reads will 500
        log.exception("could not ensure the project_memories schema")


# ------------------------------------------------------------------ errors
def _error(message: Any, status: int) -> JSONResponse:
    return JSONResponse({"error": str(message)}, status_code=status)


def _store_error(exc: Exception) -> JSONResponse:
    """MemoryNotFound -> 404, MemoryConflict -> 409, ValueError -> 400."""
    if isinstance(exc, MemoryNotFound):
        return _error(exc.args[0] if exc.args else "not found", 404)
    if isinstance(exc, MemoryConflict):
        return _error(exc, 409)
    return _error(exc, 400)


# ------------------------------------------------------------------- rows
def _row(conn: sqlite3.Connection, memory_id: int) -> Optional[Any]:
    return conn.execute("SELECT * FROM project_memories WHERE id=?",
                        (memory_id,)).fetchone()


def _fetch_or_raise(conn: sqlite3.Connection, memory_id: int) -> Any:
    row = _row(conn, memory_id)
    if row is None:
        raise MemoryNotFound(f"memory {memory_id} not found")
    return row


def _ref_of(rows: List[Any]) -> str:
    """Audit ref: the shared project_key, or ``global`` across projects."""
    projects = {r["project_key"] for r in rows}
    return projects.pop() if len(projects) == 1 else "global"


# ------------------------------------------------------------------ stats
def _totals(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT COUNT(*) AS total,"
        " SUM(CASE WHEN released_at IS NULL THEN 1 ELSE 0 END) AS live,"
        " SUM(CASE WHEN released_at IS NOT NULL THEN 1 ELSE 0 END)"
        "   AS tombstoned,"
        " SUM(CASE WHEN released_at IS NULL AND pinned=1 THEN 1 ELSE 0 END)"
        "   AS pinned,"
        " COALESCE(SUM(CASE WHEN released_at IS NULL THEN tokens END), 0)"
        "   AS tokens_live,"
        " COALESCE(SUM(CASE WHEN released_at IS NOT NULL THEN tokens END), 0)"
        "   AS tokens_tombstoned,"
        " COALESCE(SUM(CASE WHEN released_at IS NULL AND pinned=1"
        " THEN tokens END), 0) AS tokens_pinned,"
        " COALESCE(SUM(LENGTH(value)), 0) AS value_bytes"
        " FROM project_memories").fetchone()
    return {"rows": int(row["total"] or 0), "live": int(row["live"] or 0),
            "tombstoned": int(row["tombstoned"] or 0),
            "pinned": int(row["pinned"] or 0),
            "tokens": int(row["tokens_live"] or 0),
            "tokens_live": int(row["tokens_live"] or 0),
            "tokens_tombstoned": int(row["tokens_tombstoned"] or 0),
            "tokens_pinned": int(row["tokens_pinned"] or 0),
            "bytes": int(row["value_bytes"] or 0)}


def _by_kind(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT kind, COUNT(*) AS rows,"
        " SUM(CASE WHEN released_at IS NULL THEN 1 ELSE 0 END) AS live,"
        " COALESCE(SUM(tokens), 0) AS tokens,"
        " COALESCE(SUM(LENGTH(value)), 0) AS bytes"
        " FROM project_memories GROUP BY kind ORDER BY kind").fetchall()
    return [{"kind": r["kind"], "rows": int(r["rows"]),
             "live": int(r["live"]), "tokens": int(r["tokens"]),
             "bytes": int(r["bytes"])} for r in rows]


def _space(conn: sqlite3.Connection) -> dict[str, Any]:
    """Bytes + DB share. ``share`` is null when the pragmas are unavailable."""
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(value)), 0) AS vb"
        " FROM project_memories").fetchone()
    rows_n, value_bytes = int(row["n"] or 0), int(row["vb"] or 0)
    memory_bytes = value_bytes + rows_n * ROW_OVERHEAD_BYTES
    db_bytes: Optional[int] = None
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        if page_count and page_size:
            db_bytes = int(page_count) * int(page_size)
    except sqlite3.Error:
        db_bytes = None
    share = round(memory_bytes / db_bytes, 6) if db_bytes else None
    return {"memory_bytes": memory_bytes, "value_bytes": value_bytes,
            "row_overhead_bytes": ROW_OVERHEAD_BYTES, "rows": rows_n,
            "db_bytes": db_bytes, "share": share}


def _growth(conn: sqlite3.Connection, weeks: int = GROWTH_WEEKS,
            now: Optional[float] = None) -> list[dict[str, Any]]:
    """``created_at`` bucketed by week for the last ``weeks`` weeks."""
    now = time.time() if now is None else float(now)
    start = now - weeks * 7 * 86400
    rows = conn.execute(
        "SELECT CAST(strftime('%s', created_at) AS INTEGER) AS e,"
        " COUNT(*) AS n FROM project_memories GROUP BY e").fetchall()
    buckets = [0] * weeks
    for r in rows:
        if r["e"] is None:
            continue
        idx = int((int(r["e"]) - start) // (7 * 86400))
        if 0 <= idx < weeks:
            buckets[idx] += int(r["n"])
    return [{"week_start": epoch_to_s(start + i * 7 * 86400)[:10],
             "week_end": epoch_to_s(start + (i + 1) * 7 * 86400)[:10],
             "count": buckets[i]} for i in range(weeks)]


# ----------------------------------------------------------------- mirror
def _mirror_provider_name(settings) -> Optional[str]:
    """Configured mirror name, or None when mirroring is off.

    ``off`` and ``claudio`` (the default) mean "builtin only": the mirror
    blocks report ``{"provider": null}`` and nothing is attempted.
    """
    choice = str(getattr(settings, "context_provider", "claudio")
                 or "claudio").strip().lower()
    return None if choice in ("", "off", "claudio") else choice


def _mirror_block(settings) -> dict[str, Any]:
    return {"provider": _mirror_provider_name(settings)}


def _mirror_call(settings, conn: sqlite3.Connection, action: str,
                 row: Any) -> Optional[dict[str, Any]]:
    """One best-effort provider call after the SQLite commit.

    ``purge`` mirrors a release/delete, ``learn`` mirrors a restore. Routed
    through the same guarded :class:`ResilientProvider` the planner uses:
    time-boxed, breaker-guarded, never raises into the request.
    """
    name = _mirror_provider_name(settings)
    if name is None:
        return None
    try:
        provider = build_provider(conn, settings)
        resilient = provider.mirror
        if resilient is None:
            return {"provider": name, "ok": True, "attempted": False}
        if action == "learn":
            kind = row["kind"] if row["kind"] in KINDS else "convention"
            title = " ".join(str(row["key"]).split())[:200]
            event = ContextEvent.build(kind, title, str(row["value"]),
                                       workflow_id=row["workflow_id"] or "")
            result = resilient._call("learn", row["project_key"], event,
                                     key=row["key"], default=_MIRROR_UNSET)
        else:
            result = resilient._call(
                "purge", row["workflow_id"] or f"memory:{row['id']}",
                default=_MIRROR_UNSET)
        if result is _MIRROR_UNSET:
            return {"provider": name, "ok": False,
                    "error": f"{action} mirror failed "
                             f"(provider unavailable or circuit open)"}
        return {"provider": name, "ok": True}
    except Exception as exc:  # noqa: BLE001 - mirroring never fails the call
        return {"provider": name, "ok": False, "error": str(exc)}


def _mirror_rows(settings, conn: sqlite3.Connection, action: str,
                 rows: List[Any]) -> dict[str, Any]:
    """Mirror a set of rows; aggregate into one block for the audit data."""
    name = _mirror_provider_name(settings)
    if name is None:
        return {"provider": None}
    results = [_mirror_call(settings, conn, action, r) for r in rows]
    failed = [r for r in results if r and not r.get("ok")]
    if failed:
        return {"provider": name, "ok": False,
                "error": failed[0].get("error"),
                "failures": len(failed), "count": len(rows)}
    return {"provider": name, "ok": True, "count": len(rows)}
