"""Planner 'how to move forward' suggestion at the blocked transition.

When a workflow becomes blocked, the blocking step id and the failure cause
are recorded on the workflow record as ``block_reason``
(``repo_workflows.set_block_reason``). This module hands that recorded block
back to the Planner — through the same ``block_suggestion`` prompt the
operator can edit — and stores the reply on the workflow record as
``planner_suggestion``, alongside the block reason it was generated from.

Everything here is deliberately best-effort, following the terminal-hook
convention of :func:`clams.improvements.analyzer.analyze_on_terminal`: a
blocked workflow's suggestion is advice for the operator, never part of the
workflow's outcome. A missing client, an unreachable planner endpoint, an
empty reply or a crash are logged and swallowed — the block itself stands
untouched and the workflow still carries its ``block_reason``.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from .. import prompts
from ..db import repo_workflows

log = logging.getLogger("clams.suggestion")

#: Upper bound on the planner round-trip: a block suggestion is operator
#: advice, not task work, so it must not hold the review path open for the
#: unbounded planning timeout.
SUGGESTION_TIMEOUT_S = 60.0

#: Upper bound on the stored suggestion text — a rambling reply is kept to
#: the actionable head rather than dropped.
MAX_SUGGESTION_CHARS = 4000


def resolve_client(settings: Any, explicit: Any = None) -> Any:
    """One planner client for the suggestion request.

    ``explicit`` (the caller's live planner client, e.g. the one
    ``plan_workflow`` already holds) always wins; otherwise a client is built
    from ``settings.claudio_planner_url`` / ``claudio_planner_token`` and
    None is returned when no planner is configured.
    """
    if explicit is not None:
        return explicit
    from ..claudio_client import ClaudioClient

    url = str(getattr(settings, "claudio_planner_url", "") or "")
    if not url:
        return None
    token = str(getattr(settings, "claudio_planner_token", "") or "")
    return ClaudioClient(url, token, timeout=SUGGESTION_TIMEOUT_S)


def block_reason_of(conn, workflow_id: str) -> dict | None:
    """The workflow's recorded ``block_reason`` as ``{step_id, cause}``.

    Reads the JSON written at the blocked transition by
    ``repo_workflows.set_block_reason``. Returns None when the workflow is
    unknown or carries no block reason — there is nothing to review, and the
    suggestion is never invented from thin air.
    """
    wf = repo_workflows.get_workflow(conn, workflow_id)
    if wf is None:
        return None
    try:
        raw = (wf["block_reason_json"]
               if "block_reason_json" in wf.keys()  # noqa: SIM118
               else None)  # sqlite3.Row: `in row` tests values, not keys
    except AttributeError:  # pragma: no cover - plain dict in tests
        raw = getattr(wf, "block_reason_json", None)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    step_id = str(parsed.get("step_id") or "")
    cause = str(parsed.get("cause") or "")
    if not step_id and not cause:
        return None
    return {"step_id": step_id, "cause": cause}


def _reply_text(response: Any) -> str:
    """The suggestion text out of a chat reply (ChatResponse or bare str)."""
    raw = getattr(response, "final_output", None)
    if raw is None:
        raw = response if isinstance(response, str) else ""
    return str(raw).strip()


def suggest_how_to_proceed(conn, workflow_id: str, settings: Any, *,
                           client: Any = None) -> str | None:
    """Ask the Planner how to move forward on a blocked workflow.

    Invokes the Planner with the workflow's recorded ``block_reason``
    (blocking step id + cause), stores the reply on the workflow record as
    ``planner_suggestion`` and returns it. Returns None — storing nothing —
    when there is no block reason to review, no planner client is
    configured, or the planner call fails or replies empty. Never raises:
    the caller is the blocked transition itself and must not be disturbed
    by an advice round-trip going wrong.
    """
    try:
        return _suggest(conn, workflow_id, settings, client=client)
    except Exception:  # a suggestion must never break the block
        log.exception("planner block suggestion failed for workflow %s",
                      workflow_id)
        return None


def _suggest(conn, workflow_id: str, settings: Any, *,
             client: Any = None) -> str | None:
    reason = block_reason_of(conn, workflow_id)
    if reason is None:
        log.info("no block_reason on workflow %s; skipping planner suggestion",
                 workflow_id)
        return None
    cl = resolve_client(settings, client)
    if cl is None:
        log.info("no planner client configured; skipping block suggestion "
                 "for workflow %s", workflow_id)
        return None
    wf = repo_workflows.get_workflow(conn, workflow_id)
    goal = str(wf["goal"]) if wf is not None else ""
    prompt = prompts.render(conn, "block_suggestion", goal=goal,
                            step_id=reason["step_id"], cause=reason["cause"])
    try:
        response = cl.chat(prompt, approval_mode="off",
                           timeout=SUGGESTION_TIMEOUT_S)
    except TypeError:  # stubbed/legacy chat without the timeout kwarg
        response = cl.chat(prompt)
    suggestion = _reply_text(response)[:MAX_SUGGESTION_CHARS]
    if not suggestion:
        log.info("planner returned an empty block suggestion for workflow %s",
                 workflow_id)
        return None
    repo_workflows.set_planner_suggestion(conn, workflow_id, suggestion)
    log.info("planner block suggestion recorded for workflow %s (%d chars)",
             workflow_id, len(suggestion))
    return suggestion
