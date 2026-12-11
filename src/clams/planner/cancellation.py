"""Cancellation discipline: an explicit reason, and gate evidence gets the
last word (#416, #417).

Two failures this module closes, both from the same postmortem
(workflow ``c6c6dc12``, task ``2f2eeece``):

* **#416 — no stated reason.** A task landed on ``cancelled`` and the audit
  trail recorded only *that* it was cancelled, never *why*. Every
  cancellation this module records carries an explicit reason string,
  written into the event payload at the point of cancellation under
  ``cancellation_reason`` — the key the postmortem report reads
  (:mod:`clams.postmortem.report`). A caller that has no reason (a legacy
  command payload) still gets a non-empty placeholder, so the postmortem
  can distinguish "no reason was given" from "no reason was ever captured".

* **#417 — cancelled despite passing gates.** A task whose gate reports
  attest the work was complete (clean worktree, branch head commit, tests
  passing) was recorded ``cancelled`` anyway, leaving committed work
  dangling. Before a task is recorded cancelled, its status is reconciled
  against the gate evidence on record (``task_attempts`` rows and the
  task's stored ``result_json``): a task whose gates actually passed is
  recorded ``success`` instead of ``cancelled``.

Gate evidence, in order of authority:

1. a ``task_attempts`` row with ``status='success'`` — the state machine
   applied a gated success for that attempt;
2. a ``task_attempts`` row with an empty ``failure_class`` — per
   ``repo_attempts.classify_failure`` that is exactly a gated success;
3. the task's stored ``result_json``: an explicit ``gate_passed`` flag, or
   a non-empty ``evidence.checks`` list in which every check passed.

Stdlib + repo-layer only (sqlite3/json), like the rest of the planner's
reconcile machinery: nothing here imports pydantic, httpx or
``clams.github``.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from ..db import repo_attempts, repo_events, repo_tasks, utcnow_s

__all__ = ["DEFAULT_CANCELLATION_REASON", "extract_cancellation_reason",
           "gate_evidence_passed", "reconcile_before_cancel",
           "rescue_cancelled_with_gate_evidence"]

#: Recorded instead of an empty reason, so a postmortem finding is never
#: blank and always says whether a reason was captured at all.
DEFAULT_CANCELLATION_REASON = "no explicit reason recorded"


def extract_cancellation_reason(payload: Optional[dict[str, Any]],
                                *, issuer: str = "") -> str:
    """The explicit reason a cancel command carried, never empty.

    ``payload["reason"]`` is the operator-facing field (set by the API /
    CLI when someone cancels a task or workflow). Whitespace-only or
    missing reasons fall back to :data:`DEFAULT_CANCELLATION_REASON` so
    the captured string is always non-empty.
    """
    reason = str((payload or {}).get("reason") or "").strip()
    if reason:
        return reason
    issuer = str(issuer or "").strip()
    return (f"{DEFAULT_CANCELLATION_REASON} (cancelled by {issuer})"
            if issuer else DEFAULT_CANCELLATION_REASON)


def _attempts_gate_passed(row: Any) -> bool:
    """True when one attempt row records a gated success.

    ``status='success'`` is the applied verdict; an empty ``failure_class``
    is ``classify_failure``'s signature for ``outcome == success and
    gate_passed``. Either alone is enough: the row is append-only evidence
    that the gate accepted this attempt's work.
    """
    if str(row["status"] or "") == "success":
        return True
    return not str(row["failure_class"] or "").strip()


def _result_json_gate_passed(raw: Any) -> bool:
    """True when the task's stored result carries passing gate evidence."""
    if raw in (None, ""):
        return False
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(result, dict):
        return False
    if result.get("gate_passed") is True:
        return True
    evidence = result.get("evidence")
    checks = evidence.get("checks") if isinstance(evidence, dict) else None
    if not isinstance(checks, list) or not checks:
        return False
    return all(isinstance(c, dict) and c.get("ok") for c in checks)


def gate_evidence_passed(conn: sqlite3.Connection, task_id: str) -> bool:
    """Whether the gate evidence on record attests this task's work passed.

    Reads only: ``task_attempts`` (append-only history) then the task's
    ``result_json``. A task with no recorded evidence at all has *not*
    passed — absence of evidence is not evidence of passing gates.
    """
    try:
        attempts = list(repo_attempts.get_attempts(conn, task_id))
    except sqlite3.Error:
        attempts = []
    if any(_attempts_gate_passed(a) for a in attempts):
        return True
    row = repo_tasks.get_task(conn, task_id)
    if row is None:
        return False
    return _result_json_gate_passed(row["result_json"])


def _mark_success_on_gate_evidence(conn: sqlite3.Connection, task_id: str,
                                   reason: str, actor: str) -> None:
    """Record the task as ``success`` instead of letting it go cancelled.

    A direct UPDATE, not ``repo_tasks.transition``: the transition table
    forbids ``ready -> success`` and ``cancelled -> success``, and the
    whole point of the reconciliation is that the recorded verdict (gates
    passed) outranks wherever the status column currently sits. Same
    direct-write pattern the sibling reconciliations in
    :mod:`clams.planner.reconcile` use.
    """
    now = utcnow_s()
    conn.execute(
        "UPDATE tasks SET status='success', updated_at=?, finished_at=?, "
        "lease_token=NULL, lease_expires_at=NULL, executor_id=NULL "
        "WHERE task_id=?", (now, now, task_id))
    repo_events.append_event(
        conn, "task", task_id, "warn",
        f"not cancelled: gate evidence shows passing checks "
        f"(cancellation by {actor or 'operator'} rejected)",
        {"cancellation_reason": reason, "cancelled_by": actor,
         "reconciled_to": "success",
         "reason_reconciled": "gate_evidence_passed"})


def reconcile_before_cancel(conn: sqlite3.Connection, task_id: str, *,
                            reason: str, actor: str = "") -> str:
    """Decide and record the final status for a task about to be cancelled.

    The single choke point for "record this task as cancelled" (#417):
    the cancellation reason (#416) is captured here, the gate evidence is
    consulted here, and exactly one terminal status is written here.

    Returns the status the task now carries:

    * ``'success'`` — gate evidence attests the work passed; the task is
      recorded delivered, not cancelled, and a ``warn`` event says so;
    * ``'cancelled'`` — no passing evidence; the task transitions to
      ``cancelled`` and the ``info`` event carries the explicit
      ``cancellation_reason``;
    * the task's current status if it is already terminal (nothing is
      rewritten; a terminal row is never re-cancelled).
    """
    row = repo_tasks.get_task(conn, task_id)
    if row is None:
        raise KeyError(f"no task {task_id}")
    if row["status"] in repo_tasks.TERMINAL:
        return str(row["status"])
    reason = (reason or "").strip() or DEFAULT_CANCELLATION_REASON
    if gate_evidence_passed(conn, task_id):
        _mark_success_on_gate_evidence(conn, task_id, reason, actor)
        return "success"
    repo_tasks.transition(conn, task_id, "cancelled",
                          lease_token=None, lease_expires_at=None,
                          executor_id=None)
    repo_events.append_event(
        conn, "task", task_id, "info",
        f"cancelled by {actor or 'operator'}: {reason}",
        {"cancellation_reason": reason, "cancelled_by": actor})
    return "cancelled"


def rescue_cancelled_with_gate_evidence(
        conn: sqlite3.Connection, task_ids: list[str],
        before: Optional[dict[str, Any]] = None) -> list[str]:
    """Undo cancellations a replan just recorded over passing gate evidence.

    ``reconcile_plan`` flips out-of-plan ``failed``/``blocked``/live rows to
    ``cancelled`` in bulk; a row whose gate reports attest completed work
    must not go down with them (#417, the ``2f2eeece`` case: gate output
    said clean worktree / branch head / tests pass, the row said cancelled).
    For each id, rescue iff the pre-flip row (``before``, when given) was
    not already terminal ``cancelled``/``success`` *and* the gate evidence
    passed. Returns the rescued task ids; each gets the same ``warn`` event
    :func:`reconcile_before_cancel` writes.
    """
    rescued: list[str] = []
    for task_id in task_ids:
        if before is not None:
            prior = before.get(task_id)
            if prior is None or str(prior["status"]) in ("success",
                                                         "cancelled"):
                continue
        row = repo_tasks.get_task(conn, task_id)
        if row is None or row["status"] != "cancelled":
            continue
        if not gate_evidence_passed(conn, task_id):
            continue
        _mark_success_on_gate_evidence(
            conn, task_id, "superseded_by_replan", "replan")
        rescued.append(task_id)
    return rescued
