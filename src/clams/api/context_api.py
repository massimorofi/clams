

"""Workflow context + memory rollups, shared by the HTTP API and the ``clams`` CLI.

Both surfaces must agree exactly (the CLI's ``--json`` is asserted against the
endpoint payload in ``tests/integration/test_context_api.py``), so every number
produced here is computed once, in this module, from the stored rows.

Two event tables are in play and both are read:

``context_events``     migration 017. The original log: ``kind`` is the
                       *runtime* vocabulary (``turn``/``tool``/``compact``/...),
                       token accounting lives in ``tokens``/``wire_bytes`` and
                       free-form extras in ``meta_json``.
``context_events_v2``  :mod:`clams.context.providers.builtin`. The durable
                       *context* vocabulary (``objective``/``decision``/
                       ``change``/``checkpoint``/...), with ``title``/``body``
                       and ``payload_json``. This is what the capsule renders.

Nothing here deletes or updates an event row. The reset path rolls the *session*
over (see :func:`reset_session`); the append-only log is never touched.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from ..context.capsule import build_capsule, count_tokens
from ..context.events import ContextEvent, ContextEventError
from ..context.sessions import PLANNER_SCOPE, SessionRegistry, ensure_schema
from ..db.conn import utcnow_s

#: Migration 017 (runtime event log).
LEGACY_EVENT_TABLE = "context_events"
#: The builtin provider's durable event log (created idempotently on first use).
DURABLE_EVENT_TABLE = "context_events_v2"

#: Events that represent a prompt actually being sent, i.e. a session *touch*.
#: ``turn`` is the legacy marker; anything carrying ``cold_start`` in its payload
#: is counted too, because that flag is only written by the session allocator.
TOUCH_KINDS: frozenset[str] = frozenset({"turn"})

DEFAULT_EVENT_LIMIT = 200

__all__ = ["context_payload", "reset_session", "read_events", "count_events",
           "usage_rollup", "render_capsule", "table_exists",
           "LEGACY_EVENT_TABLE", "DURABLE_EVENT_TABLE", "DEFAULT_EVENT_LIMIT"]


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone()
    return row is not None


def _loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {"raw": str(raw)}
    return data if isinstance(data, dict) else {"value": data}


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _norm_durable(row: sqlite3.Row) -> dict[str, Any]:
    """One ``context_events_v2`` row as a transport dict."""
    keys = row.keys()
    meta = ContextEvent.loads_payload(row["payload_json"]
                                       if "payload_json" in keys else None)
    return {
        "id": _int(row["id"]),
        "workflow_id": row["workflow_id"],
        "task_id": row["task_id"] if "task_id" in keys else None,
        "seq": _int(row["seq"]),
        "kind": row["kind"],
        "title": row["title"] if "title" in keys else "",
        "body": (row["body"] or "") if "body" in keys else "",
        "tokens": _int(row["tokens"]) if "tokens" in keys else 0,
        "wire_bytes": 0,
        "meta": meta,
        "created_at": (row["created_at"] or "") if "created_at" in keys else "",
        "source": DURABLE_EVENT_TABLE,
    }


def _norm_legacy(row: sqlite3.Row) -> dict[str, Any]:
    """One migration-017 ``context_events`` row as a transport dict."""
    keys = row.keys()
    meta = _loads(row["meta_json"] if "meta_json" in keys else None)
    title = str(meta.get("title") or meta.get("summary")
                or f"{row['kind']} #{row['seq']}")
    body = str(meta.get("body") or meta.get("detail") or "")
    return {
        "id": _int(row["id"]),
        "workflow_id": row["workflow_id"],
        "task_id": row["task_id"] if "task_id" in keys else None,
        "seq": _int(row["seq"]),
        "kind": row["kind"],
        "title": title,
        "body": body,
        "tokens": _int(row["tokens"]) if "tokens" in keys else 0,
        "wire_bytes": _int(row["wire_bytes"]) if "wire_bytes" in keys else 0,
        "meta": meta,
        "created_at": (row["created_at"] or "") if "created_at" in keys else "",
        "source": LEGACY_EVENT_TABLE,
    }


def read_events(conn: sqlite3.Connection, workflow_id: str, *,
                limit: int = DEFAULT_EVENT_LIMIT) -> list[dict[str, Any]]:
    """Both event logs for one workflow, oldest first (newest ``limit`` each)."""
    out: list[dict[str, Any]] = []
    limit = max(1, int(limit))
    if table_exists(conn, DURABLE_EVENT_TABLE):
        rows = conn.execute(
            f"SELECT * FROM {DURABLE_EVENT_TABLE} WHERE workflow_id=? "
            "ORDER BY seq DESC LIMIT ?", (workflow_id, limit)).fetchall()
        out.extend(_norm_durable(r) for r in rows)
    if table_exists(conn, LEGACY_EVENT_TABLE):
        rows = conn.execute(
            f"SELECT * FROM {LEGACY_EVENT_TABLE} WHERE workflow_id=? "
            "ORDER BY seq DESC LIMIT ?", (workflow_id, limit)).fetchall()
        out.extend(_norm_legacy(r) for r in rows)
    out.sort(key=lambda e: (e["created_at"], e["source"], e["seq"]))
    return out


def count_events(conn: sqlite3.Connection, workflow_id: str) -> dict[str, int]:
    """Row counts per event table. Used to prove a reset changed no rows."""
    counts: dict[str, int] = {}
    for table in (LEGACY_EVENT_TABLE, DURABLE_EVENT_TABLE):
        counts[table] = 0
        if table_exists(conn, table):
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE workflow_id=?",
                (workflow_id,)).fetchone()
            counts[table] = _int(row["n"])
    counts["total"] = sum(v for k, v in counts.items() if k != "total")
    return counts


def _token_split(ev: dict[str, Any]) -> tuple[int, int, int]:
    """``(input, output, cached)`` for one event.

    The explicit ``meta`` keys win; a bare ``tokens`` column is the context that
    reached the model, so it counts as *input*. Anything not instrumented
    contributes 0 rather than a guess.
    """
    meta = ev.get("meta") or {}
    has_input = meta.get("input_tokens") is not None
    inp = _int(meta.get("input_tokens")) if has_input else _int(ev.get("tokens"))
    return inp, _int(meta.get("output_tokens")), _int(meta.get("cached_tokens"))


def _is_touch(ev: dict[str, Any]) -> bool:
    """True when the event represents a prompt actually being sent."""
    return ev.get("kind") in TOUCH_KINDS or "cold_start" in (ev.get("meta") or {})


def _is_cold_start(ev: dict[str, Any]) -> bool:
    return bool((ev.get("meta") or {}).get("cold_start"))


def _empty_rollup() -> dict[str, Any]:
    return {"events": 0, "input_tokens": 0, "output_tokens": 0,
            "cached_tokens": 0, "touches": 0, "cold_starts": 0,
            "session_reuse_rate": 0.0}


def _accumulate(bucket: dict[str, Any], ev: dict[str, Any]) -> None:
    inp, out, cached = _token_split(ev)
    bucket["events"] += 1
    bucket["input_tokens"] += inp
    bucket["output_tokens"] += out
    bucket["cached_tokens"] += cached
    if _is_touch(ev):
        bucket["touches"] += 1
        if _is_cold_start(ev):
            bucket["cold_starts"] += 1


def _finish(bucket: dict[str, Any]) -> dict[str, Any]:
    """Close a bucket: reuse rate = non-cold touches / all touches."""
    touches = bucket["touches"]
    bucket["session_reuse_rate"] = (
        round((touches - bucket["cold_starts"]) / touches, 4) if touches else 0.0)
    return bucket


def usage_rollup(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-task and per-workflow token rollup over already-read events.

    ``per_task`` is keyed by ``task_id``; events with no ``task_id`` (the
    workflow-level ones: objective, plan, checkpoint) are counted in
    ``per_workflow`` only, which is why the two can differ.
    """
    per_task: dict[str, dict[str, Any]] = {}
    workflow = _empty_rollup()
    for ev in events:
        _accumulate(workflow, ev)
        task_id = ev.get("task_id")
        if task_id:
            bucket = per_task.setdefault(str(task_id), _empty_rollup())
            _accumulate(bucket, ev)
    return {"per_task": {k: _finish(v) for k, v in sorted(per_task.items())},
            "per_workflow": _finish(workflow)}


def render_capsule(conn: sqlite3.Connection, settings: Any, workflow_id: str, *,
                   limit: int = DEFAULT_EVENT_LIMIT) -> dict[str, Any]:
    """The budgeted capsule for one workflow, rendered read-only.

    Only ``context_events_v2`` rows feed the capsule: its sections are written
    in the durable vocabulary (``objective``/``decision``/``change``/...), and a
    legacy ``turn`` row has no place in any of them. Rows that fail validation
    are skipped rather than failing the request.
    """
    budget = int(getattr(settings, "context_budget_tokens", 24000) or 24000)
    events: list[ContextEvent] = []
    skipped = 0
    if table_exists(conn, DURABLE_EVENT_TABLE):
        rows = conn.execute(
            f"SELECT * FROM {DURABLE_EVENT_TABLE} WHERE workflow_id=? "
            "ORDER BY seq ASC LIMIT ?", (workflow_id, max(1, int(limit)))).fetchall()
        for row in rows:
            try:
                events.append(ContextEvent.from_row(row))
            except ContextEventError:
                skipped += 1
    cap = build_capsule(events, budget, settings=settings, memories=[],
                        workflow_id=workflow_id)
    return {
        "text": cap.text,
        "tokens": _int(cap.tokens) or count_tokens(cap.text),
        "budget_tokens": _int(cap.budget_tokens),
        "truncated": bool(cap.truncated),
        "dropped_entries": _int(cap.dropped_entries),
        "sections": [{"name": name, "lines": list(lines)}
                     for name, lines in cap.sections],
        "event_count": len(events),
        "skipped_events": skipped,
    }


def _session_block(conn: sqlite3.Connection, wf: sqlite3.Row,
                   settings: Any) -> dict[str, Any]:
    """Session identity + mode for one workflow (read-only)."""
    keys = wf.keys()
    mode = ((wf["session_mode"] if "session_mode" in keys else None)
            or getattr(settings, "workflow_session_mode", "per_task"))
    block = {
        "session_mode": str(mode),
        "session_ref": (wf["session_ref"] or "") if "session_ref" in keys else "",
        "session_gen": _int(wf["session_gen"]) if "session_gen" in keys else 0,
        "checkpoint_sha": (wf["checkpoint_sha"] or "")
                          if "checkpoint_sha" in keys else "",
        "context_tokens": _int(wf["context_tokens"])
                          if "context_tokens" in keys else 0,
        "scopes": [],
        "rolled_overs": 0,
    }
    if table_exists(conn, "context_sessions"):
        rows = conn.execute(
            "SELECT * FROM context_sessions WHERE workflow_id=? ORDER BY scope",
            (wf["workflow_id"],)).fetchall()
        block["scopes"] = [{"scope": r["scope"], "session_ref": r["session_ref"],
                            "session_gen": _int(r["session_gen"]),
                            "reason": r["reason"] or "",
                            "rolled_overs": _int(r["rolled_overs"])}
                           for r in rows]
        for r in rows:
            if r["scope"] == PLANNER_SCOPE:
                block["rolled_overs"] = _int(r["rolled_overs"])
    return block


def _persisted_usage(conn: sqlite3.Connection,
                     workflow_id: str) -> Optional[dict[str, Any]]:
    """The planner-written ``context_usage`` row, when one exists."""
    if not table_exists(conn, "context_usage"):
        return None
    row = conn.execute(
        "SELECT * FROM context_usage WHERE workflow_id=?",
        (workflow_id,)).fetchone()
    if row is None:
        return None
    keys = row.keys()
    return {k: (_int(row[k]) if k not in ("workflow_id", "session_ref")
                else (row[k] or "")) for k in keys}


def context_payload(conn: sqlite3.Connection, settings: Any, workflow_id: str, *,
                    render: bool = True,
                    limit: int = DEFAULT_EVENT_LIMIT) -> Optional[dict[str, Any]]:
    """The full ``GET /workflows/{id}/context`` body, or None if no workflow.

    Single implementation for the HTTP route and ``clams workflow context
    --json``, so the two cannot drift.
    """
    wf = conn.execute("SELECT * FROM workflows WHERE workflow_id=?",
                      (workflow_id,)).fetchone()
    if wf is None:
        return None
    events = read_events(conn, workflow_id, limit=limit)
    rollup = usage_rollup(events)
    session = _session_block(conn, wf, settings)
    usage = {
        "per_task": rollup["per_task"],
        "per_workflow": rollup["per_workflow"],
        "cold_start_count": rollup["per_workflow"]["cold_starts"],
        "session_reuse_rate": rollup["per_workflow"]["session_reuse_rate"],
        "event_counts": count_events(conn, workflow_id),
        "session_mode": session["session_mode"],
        "session_gen": session["session_gen"],
        "context_tokens": session["context_tokens"],
        "persisted": _persisted_usage(conn, workflow_id),
    }
    return {
        "workflow_id": workflow_id,
        "status": wf["status"] if "status" in wf.keys() else "",
        "session": session,
        "context_events": events,
        "context_usage": usage,
        "capsule": render_capsule(conn, settings, workflow_id, limit=limit)
                   if render else None,
    }


def reset_session(conn: sqlite3.Connection, settings: Any, workflow_id: str, *,
                  reason: str = "api_reset", scope: Optional[str] = None,
                  all_scopes: bool = False) -> Optional[dict[str, Any]]:
    """Invalidate a workflow's session(s). Returns None when the workflow is
    unknown.

    The rollover is *log-silent on purpose*: ``session_gen`` goes up by exactly 1
    per scope and a fresh ``session_ref`` is allocated, but **no** row is
    inserted, updated or deleted in either event table. The planner's own
    rollover (``ContextService.invalidate_session``) is the one that records a
    ``checkpoint`` event; an operator reset is a control-plane action and must
    not add a replay anchor the operator never asked for. The reason is kept on
    ``context_sessions.reason`` instead.
    """
    wf = conn.execute("SELECT workflow_id, session_gen FROM workflows "
                      "WHERE workflow_id=?", (workflow_id,)).fetchone()
    if wf is None:
        return None
    before = count_events(conn, workflow_id)
    gen_before = _int(wf["session_gen"])
    ensure_schema(conn)
    registry = SessionRegistry(conn, provider=None, settings=settings,
                               ensure=False)
    if all_scopes:
        scopes = [r.scope for r in registry.list_for_workflow(workflow_id)]
        scopes = scopes or [PLANNER_SCOPE]
    else:
        scopes = [registry.scope_for(scope)]
    records = [registry.invalidate_session(workflow_id, s, reason=reason)
               for s in scopes]
    planner = [r for r in records if r.scope == PLANNER_SCOPE]
    if planner:
        conn.execute(
            "UPDATE workflows SET session_ref=?, session_gen=? WHERE workflow_id=?",
            (planner[0].session_ref, planner[0].session_gen, workflow_id))
    after = count_events(conn, workflow_id)
    row = conn.execute("SELECT session_gen FROM workflows WHERE workflow_id=?",
                       (workflow_id,)).fetchone()
    return {
        "workflow_id": workflow_id,
        "reset": True,
        "reason": reason,
        "scopes": [r.as_dict() for r in records],
        "session_gen_before": gen_before,
        "session_gen_after": _int(row["session_gen"]) if row else gen_before,
        "session_ref": planner[0].session_ref if planner
                       else records[0].session_ref,
        "context_events_before": before,
        "context_events_after": after,
        "context_events_unchanged": before == after,
        "reset_at": utcnow_s(),
    }
