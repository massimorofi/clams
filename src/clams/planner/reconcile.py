"""Non-destructive replan: fold a new plan into the existing task set.

Both replan entry points (``clams.planner.plan.plan_workflow`` and
``clams.planner.commands._apply_plan``) used to delete every task of a
workflow and re-insert the new plan. That minted a brand-new ``task_id`` on
every replan, so the outbox key ``gh:gh_subissue:<task_id>:created`` looked
unseen and GitHub issued a duplicate sub-issue for work that already had one.

This module is the single place that turns a *planned* list of plain dicts into
DB writes: it delegates the identity-preserving merge to
``repo_tasks.reconcile_plan``, appends one summary event, and hands the
superseded task ids to the GitHub projection so their sub-issues get closed.

A replan has a second, subtler consequence this module is responsible for
(§8): a row that was ``failed`` or ``blocked`` is rewritten to ``cancelled``
by the reconciler, so the visible failure disappears from the tasks table.
The audit trail is the only place left where "this attempt failed, and here is
why" survives, so the planner side writes one ``task``-scoped ``warn`` event
per superseded terminal row - carrying the pre-flip evidence (previous status,
``error_log`` excerpt, attempt/max_attempts, workflow id) - while it still
holds the pre-flip row. ``success`` rows are never superseded: they record
delivered work and must survive a replan untouched.

Deliberately import-light: it imports nothing from pydantic, ``clams.github``
or ``clams.planner.plan`` (the latter would import the planner's LLM/prompt
machinery into every caller of a replan). Callers build the ``brief`` dict
themselves (``plan.build_brief``) and pass plain dicts in. The one exception is
the projection call below, which is resolved at *call* time (``__import__``,
not an ``import`` statement) so this module keeps its import-time shape while a
replan still mirrors cancellations to GitHub.

Entry dict keys understood by ``reconcile_plan``:
    title, objective, acceptance, brief, depends_on, max_attempts,
    sequence_index (optional - see ``_with_sequence_indices``).
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
from typing import Any, Optional

from ..db import immediate, repo_events, repo_tasks, repo_workflows

log = logging.getLogger("clams.planner.reconcile")

__all__ = ["apply_replanned_plan"]

#: How much of ``tasks.error_log`` is copied into the supersede event payload.
#: Enough to see the failing command / gate output, small enough that a replan
#: over a dozen superseded rows cannot bloat the events table.
ERROR_LOG_EXCERPT_CHARS = 400


def excerpt(text: Optional[str], limit: int = ERROR_LOG_EXCERPT_CHARS) -> str:
    """First ``limit`` chars of ``text``, whitespace-normalised.

    ``error_log`` is capped at 4000 chars on write; an event payload repeats
    only the head, which is where the failing step is.
    """
    if not text:
        return ""
    flat = " ".join(str(text).split())
    return flat[:limit]


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _with_sequence_indices(
        planned: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give every entry a 1-based ``sequence_index`` in plan order.

    ``tasks`` has UNIQUE(workflow_id, sequence_index) and ``depends_on``
    values *are* sequence indices, so the ladder must be exactly 1..N with no
    duplicates. ``reconcile_plan`` renumbers in two passes (matched rows
    first, then fresh ones) and resolves a collision by parking the current
    holder on a scratch index - correct but it would scatter the plan across
    negative slots and invert the intended order. Assigning the index here,
    from the plan's own order, means each entry lands on the slot its
    dependencies point at, and reconcile_plan still vacates/parks whatever
    stale row was sitting on it.
    """
    out: list[dict[str, Any]] = []
    for i, entry in enumerate(planned or [], start=1):
        e = dict(entry)
        if e.get("sequence_index") is None:
            e["sequence_index"] = i
        out.append(e)
    return out


def _supersede_snapshot(conn: sqlite3.Connection,
                        workflow_id: str) -> dict[str, Any]:
    """Every current row, keyed by task_id, captured *before* the flip."""
    return {r["task_id"]: r for r in repo_tasks.list_tasks(conn, workflow_id)}


def _supersede_payload(row: Optional[Any], workflow_id: str,
                       task_id: str) -> dict[str, Any]:
    """Pre-flip evidence for one superseded terminal row."""
    if row is None:
        # Defensive: the id came back from reconcile_plan, so the row exists.
        # If it ever does not, still emit the event with what is known.
        return {
            "workflow_id": workflow_id,
            "task_id": task_id,
            "previous_status": "",
            "new_status": "cancelled",
            "reason": "superseded_by_replan",
            "error_log_excerpt": "",
            "attempt": 0,
            "max_attempts": 0,
        }
    return {
        "workflow_id": workflow_id,
        "task_id": task_id,
        "title": row["title"],
        "previous_status": row["status"],
        "new_status": "cancelled",
        "reason": "superseded_by_replan",
        "error_log_excerpt": excerpt(row["error_log"]),
        "attempt": _int(row["attempt"]),
        "max_attempts": _int(row["max_attempts"]),
    }


@contextlib.contextmanager
def _transaction(conn):
    """Own a transaction unless the caller already holds one.

    ``reconcile_plan`` documents that the caller owns the transaction; this
    helper lets ``apply_replanned_plan`` be either the outer writer or a
    participant without nesting ``BEGIN IMMEDIATE`` (which SQLite rejects).
    """
    if getattr(conn, "in_transaction", False):
        yield
    else:
        with immediate(conn):
            yield


def _project_superseded(conn: sqlite3.Connection, workflow_id: str,
                        stale: list[str]) -> int:
    """Close the sub-issues of the tasks this replan superseded (best effort).

    ``clams.github.projection`` is resolved at *call* time (``__import__``
    rather than an ``import`` statement) so this module keeps the import-light
    shape asserted by ``tests/unit/test_planner_reconcile.py`` while a replan
    still mirrors its cancellations to GitHub - an ``import clams.github`` here
    would pull ``httpx`` into every caller of a replan.

    Every failure is swallowed on purpose: a workflow with no
    ``gh_issue_number``, no project row, or no GitHub config at all must not
    turn an already-committed replan into a failed command. Returns the number
    of outbox rows enqueued (0 when there is nothing to mirror).
    """
    if not stale:
        return 0
    try:
        projection = __import__("clams.github.projection",
                                fromlist=["project_tasks_superseded"])
        return projection.project_tasks_superseded(conn, workflow_id, "",
                                                   stale)
    except Exception:  # noqa: BLE001 - mirroring must never fail a replan
        return 0


def apply_replanned_plan(conn: sqlite3.Connection, workflow_id: str,
                         planned: list[dict[str, Any]],
                         actor: Optional[str] = None, *,
                         repo: Optional[str] = None,
                         project: bool = True) -> dict[str, Any]:
    """Reconcile ``planned`` into ``workflow_id`` and log what it overrode.

    Never deletes a task: matched titles are updated in place (keeping
    ``task_id`` / ``gh_issue_number`` / ``status``), unmatched titles are
    inserted, and titles that disappeared are reported as cancelled -
    including rows already terminal ``failed``/``blocked`` (those flips are
    reported under ``superseded_terminal`` and get a per-task audit event
    carrying the pre-flip evidence). ``success`` rows are never rewritten.

    ``actor`` (e.g. the issuer of an apply_plan command) is recorded in the
    event payload for attribution; it does not change the summary message.

    ``repo`` (``"owner/name"``) is optional: when given, the workflow state is
    re-projected to GitHub after the swap (a no-op unless the workflow carries
    a ``gh_issue_number``).

    Owns a transaction unless the caller already holds one.

    Returns::

        {'created': [task_id, ...],      # brand new rows
         'reused': {plan_key: task_id},  # updated in place
         'cancelled': [task_id, ...],    # superseded, status -> cancelled
         'stale': [task_id, ...],        # alias of 'cancelled'
         'superseded_terminal': [task_id, ...],  # failed/blocked flips
         'reused_count': int, 'created_count': int, 'cancelled_count': int}
    """
    with _transaction(conn):
        before = _supersede_snapshot(conn, workflow_id)
        entries = _with_sequence_indices(planned)
        result: dict[str, Any] = repo_tasks.reconcile_plan(conn, workflow_id,
                                                           entries)
        created = list(result.get("created") or [])
        reused = dict(result.get("reused") or {})
        cancelled = list(result.get("stale") or [])
        superseded = list(result.get("superseded_terminal") or [])

        if superseded:
            log.info("workflow %s: replan superseded %d terminal task(s): %s",
                     workflow_id, len(superseded), ", ".join(superseded))
        for task_id in superseded:
            payload = _supersede_payload(before.get(task_id), workflow_id,
                                         task_id)
            repo_events.append_event(
                conn, "task", task_id, "warn",
                f"superseded by replan: {payload['previous_status']} "
                f"-> cancelled",
                payload)

        # One timeline line per replan, so the UI shows what the swap did
        # instead of the old "replaced N tasks with M" (which said nothing
        # about how much work was actually re-used). Who asked is kept in
        # data, not in the message, so the summary line stays
        # machine-comparable.
        data: dict[str, Any] = {"reused": len(reused), "created": len(created),
                                "cancelled": len(cancelled),
                                "created_ids": created,
                                "cancelled_ids": cancelled,
                                "superseded_terminal": {
                                    "ids": superseded,
                                    "count": len(superseded)}}
        if actor:
            data["actor"] = actor
        repo_events.append_event(
            conn, "workflow", workflow_id,
            "warn" if (cancelled or superseded) else "info",
            f"replan: reused {len(reused)}, created {len(created)}, "
            f"cancelled {len(cancelled)}",
            data)

        # GitHub mirror: a cancelled task keeps its row *and* its sub-issue
        # number, so the sub-issue has to be closed explicitly or it sits open
        # on the board claiming work the replan dropped. Guarded - projection
        # is best-effort and a workflow without gh_issue_number / project
        # config must not raise here.
        _project_superseded(conn, workflow_id, cancelled)

        if project and repo:
            wf = repo_workflows.get_workflow(conn, workflow_id)
            if wf is not None:
                # lazy on purpose: clams.github drags in httpx + the intake
                # poller, and this module is imported by the planner at startup
                projection = __import__("clams.github.projection",
                                         fromlist=["projection"])
                projection.project_workflow_state(conn, workflow_id, repo,
                                                  wf["status"])

    return {"created": created, "reused": reused, "cancelled": cancelled,
            "stale": cancelled, "superseded_terminal": superseded,
            "reused_count": len(reused), "created_count": len(created),
            "cancelled_count": len(cancelled)}
