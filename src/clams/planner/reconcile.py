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
import json
import logging
import sqlite3
from typing import Any, Optional

from ..db import (immediate, repo_events, repo_tasks, repo_workflows,
                  utcnow_s)

log = logging.getLogger("clams.planner.reconcile")

__all__ = ["apply_replanned_plan", "carry_forward_commits",
           "stop_stale_siblings"]

#: How much of ``tasks.error_log`` is copied into the supersede event payload.
#: Enough to see the failing command / gate output, small enough that a replan
#: over a dozen superseded rows cannot bloat the events table.
ERROR_LOG_EXCERPT_CHARS = 400

#: Statuses whose tasks are still live: a task in one of these states whose
#: prerequisite work was superseded must be stopped, not left waiting on a
#: row that will never succeed (#314).
LIVE_STATUSES = ("pending", "ready", "dispatched", "running", "waiting_input")


def _deps_of(row: Any) -> list[int]:
    try:
        return [int(d) for d in json.loads(row["depends_on"] or "[]")]
    except (TypeError, ValueError):
        return []


def _superseded_rows(before: dict[str, Any], stale: list[str]) -> list[Any]:
    """Pre-flip rows this replan actually superseded.

    A row already terminal ``success`` records delivered work (never
    superseded), and an already-``cancelled`` row was superseded by an
    earlier replan; neither starts a new carry-forward or sibling stop.
    """
    out = []
    for task_id in stale:
        row = before.get(task_id)
        if row is not None and row["status"] not in ("success", "cancelled"):
            out.append(row)
    return out


def _successor_by_seq(conn: sqlite3.Connection, workflow_id: str,
                      created: list[str]) -> dict[int, str]:
    """Old sequence slot -> the *newly created* task now holding it.

    A replan that renames a task drops the old title (stale -> cancelled) and
    creates the new one on the same plan slot: the created task sitting on
    the superseded row's old ``sequence_index`` is what continues its work,
    so it is the superseding task (#314).
    """
    created_set = set(created)
    holders: dict[int, str] = {}
    for r in repo_tasks.list_tasks(conn, workflow_id):
        if r["task_id"] in created_set:
            holders[r["sequence_index"]] = r["task_id"]
    return holders


def _eligible_commits(row: Any) -> list[dict[str, Any]]:
    """The commits one superseded row hands on, oldest first.

    Two sources, in order: the ``prior_commits`` the row itself inherited from
    an earlier supersede, then the commit the row produced. Without the first,
    a chain of replans loses everything but the last link — A is superseded
    into B (A's commit lands on B), B is superseded into C, and C would see
    only B's work while A's silently disappears. Entries are ``{commit_sha,
    inherited}``, deduped, empty shas dropped.
    """
    try:
        brief = json.loads(row["brief_json"])
    except (TypeError, ValueError):
        brief = {}
    inherited = brief.get("prior_commits") if isinstance(brief, dict) else None
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    pairs = [(str(s), True) for s in (inherited or [])]
    pairs.append((str(row["commit_sha"] or ""), False))
    for sha, was_inherited in pairs:
        sha = sha.strip()
        if sha and sha not in seen:
            seen.add(sha)
            out.append({"commit_sha": sha, "inherited": was_inherited})
    return out


def carry_forward_commits(conn: sqlite3.Connection, workflow_id: str,
                          before: dict[str, Any], stale: list[str],
                          created: list[str]) -> list[dict[str, str]]:
    """Hand a superseded task's eligible commits to its superseding task.

    *Eligible* means the predecessor actually produced a commit
    (``commit_sha`` non-empty) or inherited one through an earlier supersede
    (see :func:`_eligible_commits`), and its work was not delivered as
    ``success`` (delivered work is already on the integration ref and needs no
    carry). The commit is appended to the superseding task's stored brief as
    ``prior_commits`` — the planner-side record that this task continues
    work a cancelled predecessor left behind — and one task-scoped event
    names the source. Returns one record per carried commit.
    """
    holders = _successor_by_seq(conn, workflow_id, created)
    carried: list[dict[str, str]] = []
    for row in _superseded_rows(before, stale):
        eligible = _eligible_commits(row)
        if not eligible:
            continue
        into = holders.get(row["sequence_index"])
        if into is None:
            continue
        target = repo_tasks.get_task(conn, into)
        if target is None:
            continue
        try:
            brief = json.loads(target["brief_json"])
        except (TypeError, ValueError):
            brief = {}
        if not isinstance(brief, dict):
            brief = {}
        prior = [str(s) for s in (brief.get("prior_commits") or [])]
        missing = [item for item in eligible
                   if item["commit_sha"] not in prior]
        if not missing:
            continue
        prior.extend(item["commit_sha"] for item in missing)
        brief["prior_commits"] = prior
        conn.execute("UPDATE tasks SET brief_json=?, updated_at=? "
                     "WHERE task_id=?",
                     (json.dumps(brief), utcnow_s(), into))
        for item in missing:
            sha = item["commit_sha"]
            repo_events.append_event(
                conn, "task", into, "info",
                f"carried forward commit {sha[:12]} from superseded task "
                f"'{row['title']}'",
                {"superseded_task_id": row["task_id"], "commit_sha": sha,
                 "inherited": item["inherited"],
                 "reason": "supersede_carry_forward"})
            carried.append({"superseded_task_id": row["task_id"],
                            "into_task_id": into, "commit_sha": sha,
                            "inherited": item["inherited"]})
    return carried


def stop_stale_siblings(conn: sqlite3.Connection, workflow_id: str,
                        before: dict[str, Any], stale: list[str],
                        created: list[str]) -> list[str]:
    """Cancel live tasks whose prerequisite work was superseded (#314).

    A task waiting on a superseded predecessor can never run: its dep slot
    holds a cancelled row (or the slot was refilled by unrelated work), so
    leaving it live strands the workflow. Such siblings are cancelled —
    cascading down the ladder — each with an event naming the superseded
    dependency. A superseded row that has a positional successor (a created
    task took its slot, see :func:`carry_forward_commits`) does NOT stop its
    dependents: the successor continues the work in the same slot and they
    keep waiting on it. Independent tasks (no dependency on superseded
    work) are untouched.
    """
    holders = _successor_by_seq(conn, workflow_id, created)
    queue = [row for row in _superseded_rows(before, stale)
             if holders.get(row["sequence_index"]) is None]
    seen = {row["task_id"] for row in queue}
    stopped: list[str] = []
    while queue:
        row = queue.pop(0)
        for other in before.values():
            if (other["task_id"] == row["task_id"]
                    or other["task_id"] in seen
                    or other["status"] not in LIVE_STATUSES
                    or row["sequence_index"] not in _deps_of(other)):
                continue
            seen.add(other["task_id"])
            current = repo_tasks.get_task(conn, other["task_id"])
            if current is None or current["status"] not in LIVE_STATUSES:
                continue
            conn.execute("UPDATE tasks SET status='cancelled', updated_at=? "
                         "WHERE task_id=?", (utcnow_s(), other["task_id"]))
            repo_events.append_event(
                conn, "task", other["task_id"], "warn",
                f"stopped: superseded dependency '{row['title']}'",
                {"superseded_task_id": row["task_id"],
                 "reason": "superseded_dependency"})
            stopped.append(other["task_id"])
            queue.append(other)
    return stopped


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
         'carried_forward': [{superseded_task_id, into_task_id, commit_sha}],
         'stopped_siblings': [task_id, ...],     # live tasks stopped by #314
         'rescued_by_gate_evidence': [task_id, ...],  # #417 cancelled -> success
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

        # #417: a row the flip just sent to 'cancelled' may carry gate
        # evidence attesting the work was complete (the 2f2eeece case: gate
        # output said clean worktree / branch head / tests pass, the row
        # said cancelled, and the commit dangled on the branch). Reconcile
        # the fresh cancellations against that evidence *before* any of the
        # supersede bookkeeping below treats them as dropped work; rescued
        # rows return to 'success' and leave every cancelled/superseded
        # list here. ``clams.planner.cancellation`` is resolved at call time
        # for the same import-shape reason as the projection below.
        cancellation = __import__("clams.planner.cancellation",
                                   fromlist=["rescue_cancelled_with_gate_evidence"])
        rescued = cancellation.rescue_cancelled_with_gate_evidence(
            conn, cancelled, before)
        if rescued:
            rescued_set = set(rescued)
            cancelled = [t for t in cancelled if t not in rescued_set]
            superseded = [t for t in superseded if t not in rescued_set]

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

        # Supersede aftermath (#314): a superseded task's eligible commits
        # are carried to the task that continues its slot, and live tasks
        # whose prerequisite was superseded (with no successor) are stopped
        # instead of being left to wait on a cancelled row forever.
        carried = carry_forward_commits(conn, workflow_id, before, cancelled,
                                        created)
        stopped = stop_stale_siblings(conn, workflow_id, before, cancelled,
                                      created)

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
                                    "count": len(superseded)},
                                "carried_forward": len(carried),
                                "stopped_siblings": stopped,
                                "rescued_by_gate_evidence": rescued}
        if actor:
            data["actor"] = actor
        repo_events.append_event(
            conn, "workflow", workflow_id,
            "warn" if (cancelled or superseded or stopped) else "info",
            f"replan: reused {len(reused)}, created {len(created)}, "
            f"cancelled {len(cancelled)}",
            data)

        # GitHub mirror: a cancelled task keeps its row *and* its sub-issue
        # number, so the sub-issue has to be closed explicitly or it sits open
        # on the board claiming work the replan dropped. Guarded - projection
        # is best-effort and a workflow without gh_issue_number / project
        # config must not raise here. Stopped siblings are cancellations too,
        # so their sub-issues close with them.
        _project_superseded(conn, workflow_id, cancelled + stopped)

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
            "carried_forward": carried, "stopped_siblings": stopped,
            "rescued_by_gate_evidence": rescued,
            "reused_count": len(reused), "created_count": len(created),
            "cancelled_count": len(cancelled)}
