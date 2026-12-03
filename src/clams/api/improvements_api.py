"""The improvement-proposal queue over HTTP.

Mounted by :func:`clams.api.app.create_app` so it reuses the app's auth helper
(:func:`clams.api.auth.check_auth`) and its two connection dependencies:
``ro_dep`` for reads, ``writer_dep`` for the one write path (decisions).

Routes
------
``GET  /api/improvements?status=pending``
    The queue, newest first. ``status=all`` returns decided rows too. The
    listing is the improvements *data source*: it aggregates the queued
    proposals *and* every Claudio learning from both agents (the Claudio
    Executor and the Claudio Planner), each learning exposing ``id``,
    ``source`` (``executor`` | ``planner``), ``text`` and ``status``
    (``pending`` | ``done``).
``POST /api/improvements/decisions``
    ``{"ids": [...], "decision": "accept"|"refuse"}`` — accept marks the rows
    ``accepted``, refuse deletes them. An unknown decision is a 422 and
    touches nothing.
``POST /api/improvements/actions``
    ``{"id": 1, "action": "create_skill"|"create_issue"|"dismiss", "project": "Claudio"|"Clams"}``
    — the action flow over the aggregated learnings: create the skill or the
    GitHub issue in the target project, and only once that exists mark the
    improvement ``done`` so it leaves the pending listing. ``dismiss`` marks
    the learning ``done`` without creating anything (the bulk Refuse flow)
    and needs no ``project``. A failed creation answers 502 and leaves the
    improvement ``pending``; an unknown id is 404 and an already-actioned
    one is 409.

Every applied decision appends a domain event to ``events`` exactly as the
planner does for workflows, tasks and questions; that table is what the SSE
stream tails, so the UI refreshes without polling.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import List, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..db import repo_events, repo_learnings
from ..db.conn import connect
from ..improvements import actions
from . import repo_improvements as repo
from .auth import check_auth

log = logging.getLogger("clams.api.improvements")

#: Query value that means "do not filter by status".
ALL_STATUSES = ("all", "*")
DECISIONS = ("accept", "refuse")
EVENT_SCOPE = "improvement"


class DecisionBody(BaseModel):
    ids: List[int] = Field(default_factory=list)
    decision: str = ""


class ActionBody(BaseModel):
    id: int = 0
    action: str = ""
    project: str = ""


def register_improvements_routes(app: FastAPI, settings, *, ro_dep,
                                 writer_dep) -> None:
    """Add the ``/api/improvements`` routes to ``app``.

    Must be called before the SPA catch-all so ``GET /api/improvements`` is not
    swallowed by the static handler.
    """
    _ensure_queue(settings)

    @app.get("/api/improvements")
    def list_improvements(request: Request, status: str = repo.STATUS_PENDING,
                          ro: sqlite3.Connection = Depends(ro_dep)):
        err = check_auth(request, settings.api_token)
        if err is not None:
            return err
        want = None if str(status).lower() in ALL_STATUSES else status
        items = repo.list_proposals(ro, want)
        items += repo_learnings.aggregate_improvements(ro, want)
        items.sort(key=lambda d: (str(d.get("created_at") or ""), int(d["id"])),
                   reverse=True)
        return items

    @app.post("/api/improvements/decisions")
    def decide_improvements(request: Request, body: DecisionBody,
                            writer: sqlite3.Connection = Depends(writer_dep)):
        err = check_auth(request, settings.api_token)
        if err is not None:
            return err

        decision = str(body.decision or "").strip().lower()
        if decision not in DECISIONS:
            return JSONResponse(
                {"error": f"unknown decision '{body.decision}': "
                          f"expected one of {list(DECISIONS)}"},
                status_code=422)

        ids = [int(i) for i in (body.ids or [])]
        outcome = (repo.mark_accepted(writer, ids) if decision == "accept"
                   else repo.delete_proposals(writer, ids))

        event_id = None
        if outcome["changed"]:
            event_id = repo_events.append_event(
                writer, EVENT_SCOPE,
                ",".join(str(i) for i in outcome["changed_ids"]), "info",
                f"{outcome['changed']} improvement proposal(s) {decision}ed",
                {"decision": decision, "ids": outcome["changed_ids"],
                 "not_found": outcome["not_found"]})

        return {"decision": decision,
                "requested": outcome["requested"],
                "accepted": outcome["changed"] if decision == "accept" else 0,
                "refused": outcome["changed"] if decision == "refuse" else 0,
                "changed": outcome["changed"],
                "changed_ids": outcome["changed_ids"],
                "not_found": outcome["not_found"],
                "event_id": event_id}

    @app.post("/api/improvements/actions")
    def action_improvement(request: Request, body: ActionBody,
                           writer: sqlite3.Connection = Depends(writer_dep)):
        err = check_auth(request, settings.api_token)
        if err is not None:
            return err
        try:
            return actions.apply_action(writer, settings, body.id, body.action,
                                        body.project)
        except actions.ActionError as exc:
            log.info("improvement action rejected: %s", exc)
            return JSONResponse({"error": str(exc)}, status_code=exc.status)


def _ensure_queue(settings) -> None:
    """Create the queue table on boot so reads never hit a missing table."""
    try:
        conn = connect(settings.db_path, check_same_thread=False)
        try:
            repo.ensure_schema(conn)
            repo_learnings.ensure_schema(conn)
        finally:
            conn.close()
    except Exception as exc:  # a broken DB must not stop the API from booting
        log.warning("improvement queue schema not ensured: %s", exc)
