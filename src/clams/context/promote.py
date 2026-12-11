"""Promote a finished workflow's durable facts into project memory.

The tier-1 context log (``context_events_v2``) belongs to one workflow and
dies with it (retention is the provider's ``purge``). ``project_memories`` is
the durable cross-workflow layer the builtin provider ``recall()``s from:
when a workflow reaches a terminal state, the small facts worth keeping for
the next workflow on the same project are promoted here — one
:class:`ContextEvent` per fact:

* the goal and its outcome (``kind=objective``),
* every convention/decision learned along the way (read back from the
  workflow's own tier-1 log, kinds preserved),
* the last consistent checkpoint sha (``kind=checkpoint``), when there is one,
* the repo/base ref the work lands on (``kind=decision``).

Every write goes through :meth:`BuiltinContextProvider.learn`, whose upsert
is keyed by ``(project_key, kind, key)``: re-promoting the same workflow
updates its rows instead of duplicating them, so the terminal hook is safe to
re-run. Keys are deterministic (workflow id + fact), never timestamps, which
is what makes that dedupe work.

Like the improvements analyzer this is a side effect of a workflow that has
already reached its verdict, so :func:`promote_workflow_memory` **never
raises**: anything that goes wrong is logged and swallowed, never propagated
to the planner.

Transaction note: the planner's terminal hooks run after the review
transaction commits (``clams.planner.review.review_side_effects``), so
``learn`` normally owns its own commit. The hooks are still reentrancy-safe:
:class:`_ReentrantConn` swallows the provider's transaction control when an
outer transaction happens to be open, so the upsert joins it instead of
raising "cannot start a transaction within a transaction" — the same
discipline ``clams.db.repo_improvements`` documents for writes made from
inside the planner's transaction (a stray COMMIT there would end it early
and break the planner's atomicity).
"""
from __future__ import annotations

import json
import logging
from typing import Any

from .events import ContextEvent
from .providers.builtin import EVENT_TABLE, BuiltinContextProvider

log = logging.getLogger("clams.context.promote")

__all__ = ["promote_workflow_memory"]

#: Tier-1 kinds that count as "conventions learned" for promotion.
_CONVENTION_KINDS = ("convention", "decision")


class _ReentrantConn:
    """Connection facade making ``immediate()`` reentrancy-safe.

    The mode is decided once, at construction: when the underlying
    connection already holds a transaction, the transaction-control
    statements (``BEGIN``/``COMMIT``/``ROLLBACK``) are swallowed so the
    provider's upsert joins the caller's transaction; every other statement
    passes through untouched. With no transaction open at construction
    everything passes through and the provider commits as usual.

    Deciding per-statement instead (re-reading ``in_transaction`` on every
    call) is broken in the outside case: the provider's own ``BEGIN``
    executes, which flips ``in_transaction`` to True, and its ``COMMIT`` is
    then swallowed — leaving the transaction open on the caller's
    connection. The mode must be the one observed before the provider's
    first statement runs.
    """

    __slots__ = ("_conn", "_outer_open")

    def __init__(self, conn: Any):
        self._conn = conn
        self._outer_open = bool(conn.in_transaction)

    def execute(self, sql: str, parameters: Any = ()):  # noqa: ANN201
        head = (sql or "").strip().upper()
        if self._outer_open and head.startswith(
                ("BEGIN", "COMMIT", "ROLLBACK")):
            return None
        return self._conn.execute(sql, parameters)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def promote_workflow_memory(conn, workflow_id: str, settings) -> None:
    """Promote ``workflow_id``'s durable facts into ``project_memories``.

    Returns silently when ``settings.memory_promote`` is off (promotion is
    opt-in per deployment) or when the workflow/project cannot be resolved.
    Never raises: a promotion failure is logged and forgotten, it must never
    break ``review_workflow`` or the planner cycle.
    """
    try:
        _promote(conn, workflow_id, settings)
    except Exception:  # noqa: BLE001 - promotion must never reach the planner
        log.exception("memory promotion failed for workflow %s", workflow_id)


def _promote(conn, workflow_id: str, settings) -> None:
    if not workflow_id or not getattr(settings, "memory_promote", False):
        return
    wf = conn.execute(
        "SELECT * FROM workflows WHERE workflow_id=?",
        (workflow_id,)).fetchone()
    if wf is None:
        return
    provider = BuiltinContextProvider(_ReentrantConn(conn), settings)
    project_key = provider.project_key_for(workflow_id)
    if not project_key:
        return
    for event, key in _facts(conn, wf, workflow_id, project_key):
        provider.learn(project_key, event, key=key)


def _facts(conn, wf, workflow_id: str,
           project_key: str) -> list[tuple[ContextEvent, str]]:
    """The ``(event, memory_key)`` pairs to learn: one per small durable fact."""
    facts: list[tuple[ContextEvent, str]] = []

    goal = " ".join((wf["goal"] or "").split())[:300]
    facts.append((ContextEvent(
        kind="objective",
        title=f"workflow {workflow_id} outcome",
        body=f"Goal: {goal}. Outcome: {wf['status']}.",
        workflow_id=workflow_id),
        f"workflow:{workflow_id}:outcome"))

    sha = _checkpoint_sha(conn, wf, workflow_id)
    if sha:
        facts.append((ContextEvent(
            kind="checkpoint",
            title=f"workflow {workflow_id} checkpoint",
            body=f"Last consistent commit: {sha}.",
            workflow_id=workflow_id),
            f"workflow:{workflow_id}:checkpoint"))

    base_ref = _base_ref(conn, workflow_id)
    facts.append((ContextEvent(
        kind="decision",
        title=f"workflow {workflow_id} base ref",
        body=f"Work for {project_key} lands on {base_ref}.",
        workflow_id=workflow_id),
        f"workflow:{workflow_id}:base-ref"))

    placeholders = ",".join("?" * len(_CONVENTION_KINDS))
    for r in conn.execute(
            f"SELECT kind, title, body FROM {EVENT_TABLE} "
            f"WHERE workflow_id=? AND kind IN ({placeholders}) "
            "ORDER BY seq", (workflow_id, *_CONVENTION_KINDS)):
        facts.append((ContextEvent(kind=r["kind"], title=r["title"],
                                   body=r["body"] or "",
                                   workflow_id=workflow_id),
                      f"workflow:{workflow_id}:{r['kind']}:{r['title']}"))
    return facts


def _checkpoint_sha(conn, wf, workflow_id: str) -> str:
    """The workflow's last consistent commit.

    Prefer the tier-2 cache on the ``workflows`` row; fall back to the newest
    successful task's commit sha, because the terminal hook runs inside the
    apply transaction — before ``record_result`` (which advances the cache
    after that transaction commits) has had its say.
    """
    cached = (wf["checkpoint_sha"] or "") if "checkpoint_sha" in wf.keys() else ""
    if cached:
        return cached
    row = conn.execute(
        "SELECT commit_sha FROM tasks WHERE workflow_id=? AND status='success' "
        "AND commit_sha IS NOT NULL AND commit_sha != '' "
        "ORDER BY sequence_index DESC LIMIT 1", (workflow_id,)).fetchone()
    return row["commit_sha"] if row else ""


def _base_ref(conn, workflow_id: str) -> str:
    """The workflow's base branch: the first task brief that names one, else
    'main' (same rule as the integration request)."""
    for t in conn.execute(
            "SELECT brief_json FROM tasks WHERE workflow_id=? "
            "ORDER BY sequence_index", (workflow_id,)):
        try:
            brief = json.loads(t["brief_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(brief, dict) and brief.get("base_ref"):
            return str(brief["base_ref"])
    return "main"
