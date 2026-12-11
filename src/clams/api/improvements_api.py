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
    ``source`` (``executor`` | ``planner``), ``text``, ``status``
    (``pending`` | ``blocked`` | ``done``) and ``block_reason`` — the
    non-empty reason a ``blocked`` learning carries (``None`` otherwise).
``POST /api/improvements/decisions``
    ``{"ids": [...], "decision": "accept"|"refuse"}`` — accepting is atomic
    per suggestion: the GitHub issue is created *first* (routed by type: a
    ``clams`` proposal files in the Clams repository, a ``claudio`` one in the
    Claudio repository, populated from the suggestion) and only a suggestion
    whose issue exists is marked ``accepted`` and leaves the pending queue. A
    creation failure answers 502 and leaves that suggestion ``pending`` so the
    operator can retry it; refuse deletes them. With no GitHub client
    configured the decision is recorded and the planner's ``file_improvements``
    command files through the outbox relay. An unknown decision is a 422 and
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
``GET|POST /api/improvements/analyze``
    The handler behind the Analysis button: three passes over the collected
    queue. (1) The **incremental** analysis
    (:mod:`clams.improvements.analysis`) selects only the improvements added
    or changed since the previous successful run (per-item content hash),
    records the analyzed hash for every item it processes and applies its
    consolidations idempotently, so re-running over an unchanged backlog
    produces zero new proposals and leaves the stored results untouched.
    The whole store run holds an exclusive **queue lock**
    (``runtime_state.improvements_analysis_running``): while a pass runs,
    decisions, actions and further analyses are refused with 409, because
    the passes rewrite queue rows and deciding on a row the same pass is
    about to absorb is a conflict. A lock older than twice the analysis
    timeout is treated as stale, and a boot clears it.
    (2) The deterministic compaction
    (:func:`clams.improvements.compaction.compact_queue`) folds duplicate
    and related *queued* rows into successors with auditable lineage
    (``superseded_by``/``source_ids``), which is what makes the pending
    listing itself compact. (3) The semantic consolidation
    (:mod:`clams.improvements.consolidate`) asks the planner agent to first
    understand each proposal on its own and then relate them by meaning —
    similar rows group, a subsuming row absorbs what it already covers, and
    conflicting rows are flagged for a human instead of merged — and applies
    the grouping it returns through the same lineage writes; only member ids
    are taken from the reply, and anything it cannot honour becomes a
    warning. Answers the compacted list (``improvements``), this run's new
    ``proposals``, the analyzed ``selected`` keys, the pass counters, the
    ``queue_compaction`` and ``consolidation`` stage reports (the latter
    including the structured ``conflicts`` and per-proposal
    ``understanding``), and a merged ``warnings`` list.
``GET /api/improvements/analysis-status``
    ``{"running": bool, "started_at": str}`` — whether an analysis pass
    currently holds the queue lock. The improvements UI polls this so the
    edit lock survives a page reload.

Every applied decision appends a domain event to ``events`` exactly as the
planner does for workflows, tasks and questions; that table is what the SSE
stream tails, so the UI refreshes without polling.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, List, Optional, Tuple

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..db import repo_events, repo_learnings
from ..db.conn import connect, get_runtime_state, immediate, set_runtime_state
from ..improvements import actions
from ..improvements import analysis as backlog_analysis
from ..improvements.analyzer import analysis_timeout_s
from ..improvements.compaction import compact_queue
from ..improvements.consolidate import consolidate_queue
from . import repo_improvements as repo
from .auth import check_auth

log = logging.getLogger("clams.api.improvements")

#: Query value that means "do not filter by status".
ALL_STATUSES = ("all", "*")
DECISIONS = ("accept", "refuse")
EVENT_SCOPE = "improvement"

#: The Analysis button's route: one incremental compaction pass over the
#: collected queue (the wire shape mirrors the improvements UI's expectations:
#: ``improvements`` is the compacted list, ``source_ids`` the merge lineage).
ANALYZE_PATH = "/api/improvements/analyze"

#: Where the UI can ask whether an analysis pass currently holds the queue.
ANALYSIS_STATUS_PATH = "/api/improvements/analysis-status"

#: ``runtime_state`` key holding the analysis lock: a JSON
#: ``{"started_at": <iso>}`` while a pass runs, empty when the queue is free.
#: The lock exists because the analysis rewrites queue rows (merges absorb
#: them): deciding on a row the same pass is about to absorb is a conflict,
#: so decisions, actions and further analyses are refused while it runs.
ANALYSIS_LOCK_KEY = "improvements_analysis_running"


class AnalysisLocked(Exception):
    """Raised inside the store passes when another pass already holds the
    queue; the endpoint answers 409."""

    def __init__(self, started_at: str):
        super().__init__(f"improvement analysis started at {started_at}")
        self.started_at = started_at


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _lock_running(conn: sqlite3.Connection, settings) -> Tuple[bool, str]:
    """Whether an analysis pass currently holds the queue.

    A lock older than its own staleness horizon is treated as stale — a
    pass whose process died mid-run must not lock the queue forever — and
    reported as free (the next analyze acquires the lock afresh and
    overwrites the stamp). The horizon is frozen into the stamp at
    acquisition (``stale_after`` seconds): the running pass bounded its LLM
    request by the timeout in effect when it started, and the editable
    setting can change mid-pass — recomputing the horizon from the live
    value would let a timeout decrease declare a running pass stale and
    admit a second one over the same rows. Stamps written before the field
    existed fall back to the live computation.
    """
    raw = get_runtime_state(conn, ANALYSIS_LOCK_KEY)
    if not raw:
        return False, ""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    started = str(data.get("started_at") or "")
    if not started:
        return True, ""
    try:
        stamp = datetime.fromisoformat(started.replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (TypeError, ValueError):
        age = float("inf")
    try:
        stale_after = float(data.get("stale_after"))
        if stale_after <= 0:
            raise ValueError
    except (TypeError, ValueError):
        stale_after = analysis_timeout_s(settings, conn) * 2 + 120
    return age <= stale_after, started


def _acquire_lock(conn: sqlite3.Connection, settings) -> str:
    """Take the analysis lock atomically (check + stamp in one transaction).

    Raises :class:`AnalysisLocked` when a fresh lock is already held, so two
    operators clicking Analyze at once never run two passes over the queue.
    The stamp freezes the staleness horizon (twice the effective analysis
    timeout plus two minutes) next to ``started_at`` and the stamp is
    returned, so the release can be a compare-and-clear.
    """
    with immediate(conn):
        running, started = _lock_running(conn, settings)
        if running:
            raise AnalysisLocked(started)
        stamp = _utc_now_iso()
        set_runtime_state(conn, ANALYSIS_LOCK_KEY, json.dumps({
            "started_at": stamp,
            "stale_after": analysis_timeout_s(settings, conn) * 2 + 120,
        }))
        return stamp


def _release_lock(conn: sqlite3.Connection, stamp: str, *,
                  attempts: int = 5, backoff_s: float = 1.0) -> None:
    """Compare-and-clear: release only the lock this pass wrote.

    A pass whose lock went stale must not wipe the stamp of the pass that
    took it over: if the stored ``started_at`` is no longer this pass's
    stamp, the lock belongs to someone else and stays.

    Retries with a short backoff on contention: the release is a single
    write, but a concurrent writer holding the DB lock (the planner's
    review path, another pass) can make the first attempt fail with
    ``database is locked``. Giving up on the first failure used to leave
    the queue locked for the whole staleness horizon (live finding: 22
    minutes of "Analysis in progress" in the UI after one contended
    release), so a few retries are worth the bounded delay.
    """
    for i in range(attempts):
        try:
            with immediate(conn):
                raw = get_runtime_state(conn, ANALYSIS_LOCK_KEY)
                try:
                    held = str(json.loads(raw or "").get("started_at") or "")
                except (TypeError, ValueError, AttributeError):
                    held = ""
                if held == stamp:
                    set_runtime_state(conn, ANALYSIS_LOCK_KEY, "")
            return
        except Exception:  # noqa: BLE001 - a stuck lock goes stale on its own
            if i == attempts - 1:
                log.warning("could not release the improvement analysis lock "
                            "after %d attempts; it will go stale on its own",
                            attempts)
            else:
                time.sleep(backoff_s)


def _locked_response(started_at: str) -> JSONResponse:
    msg = ("an improvement analysis pass is running"
           + (f" (since {started_at})" if started_at else "")
           + "; the queue is locked for decisions and actions until "
             "it completes")
    # ``detail`` as well as ``error``: the SPA's send() surfaces ``detail``
    # (the file's convention for SPA-consumed failures), and without it the
    # operator sees a bare "Conflict" instead of the reason and the retry.
    return JSONResponse(
        {"error": msg, "detail": msg,
         "analysis_running": True, "started_at": started_at},
        status_code=409)


def _decide_active(conn: sqlite3.Connection, ids: List[int],
                   decision: str) -> dict:
    """Record an accept/refuse decision guarded against a concurrent pass.

    The endpoint's lock check is seconds stale by the time the write lands
    (a pass can start right after the check): the write runs inside one
    transaction and skips rows an analysis pass absorbed meanwhile —
    accepting an absorbed row would resurrect it beside its successor,
    and deleting one would dangle the successor's lineage. Absorbed ids
    surface as ``not_found``.
    """
    ids = [int(i) for i in ids]
    if not ids:
        return {"requested": 0, "changed": 0, "changed_ids": [],
                "not_found": []}
    marks = ",".join("?" * len(ids))
    with immediate(conn):
        live = [r["id"] for r in conn.execute(
            f"SELECT id FROM {repo.TABLE} WHERE id IN ({marks})"
            " AND COALESCE(superseded_by,'')=''", ids)]
        if decision == "refuse":
            repo.delete_proposals(conn, live)
        else:
            repo.mark_accepted(conn, live)
    return {"requested": len(ids), "changed": len(live),
            "changed_ids": live,
            "not_found": [i for i in ids if i not in live]}


class DecisionBody(BaseModel):
    ids: List[int] = Field(default_factory=list)
    decision: str = ""


class ActionBody(BaseModel):
    id: int = 0
    action: str = ""
    project: str = ""


# ------------------------------------------------- accept flow -> GitHub issue

def render_proposal_issue_body(proposal: dict) -> str:
    """Issue body for an accepted proposal: its detail plus provenance."""
    detail = str(proposal.get("detail") or "").strip()
    title = str(proposal.get("title") or "").strip()
    target = str(proposal.get("target") or "").strip().lower()
    lines = [detail or title, "", "---",
             f"Improvement proposal #{proposal.get('id')} "
             f"({proposal.get('kind') or 'improvement'}) for "
             f"{actions.PROJECT_LABELS.get(target, target)}."]
    workflow_id = proposal.get("workflow_id") or ""
    if workflow_id:
        lines.append(f"Raised from workflow `{workflow_id}`.")
    return "\n".join(lines).strip()


def file_accepted_issue(client, settings, proposal: dict) -> dict:
    """Open one GitHub issue for an accepted proposal, routed by its type.

    A ``clams`` proposal opens in the Clams repository and a ``claudio`` one in
    the Claudio repository (the same target -> repository map the action flow
    uses, overridable through ``settings.improvement_repos``). The issue title
    and body are populated from the accepted suggestion itself.
    """
    target = str(proposal.get("target") or "").strip().lower()
    repo_name = actions.resolve_repo(target, settings)
    title = actions.title_of(proposal.get("title") or "")
    body = render_proposal_issue_body(proposal)
    response = client.create_issue(repo_name, title, body,
                                   [actions.ISSUE_LABEL]) or {}
    number = response.get("number")
    return {"kind": "issue", "target": target, "repo": repo_name,
            "number": number, "title": title,
            "url": response.get("html_url")
            or (f"https://github.com/{repo_name}/issues/{number}"
                if number else "")}


def accept_atomically(conn, settings, client, proposal_ids) -> dict:
    """Accept each proposal only after its GitHub issue actually exists.

    The order is fixed: create the issue first, and only once GitHub returned
    it move the proposal to ``accepted`` and then ``filed`` (so the planner's
    ``file_improvements`` command does not file it a second time). A proposal
    whose creation failed — a GitHub error, an unrecognised target, or a
    response without an issue — is left ``pending`` and reported in
    ``errors``; the other proposals still land, so one bad suggestion never
    sinks the batch. Returns ``{"outcome", "filed", "errors"}`` where
    ``outcome`` has the same shape as the repository write helpers.
    """
    requested = list(dict.fromkeys(int(i) for i in (proposal_ids or [])))
    changed: List[int] = []
    filed: List[dict] = []
    errors: List[dict] = []
    missing: List[int] = []
    for pid in requested:
        proposal = repo.get_proposal(conn, pid)
        if proposal is None:
            missing.append(pid)
            continue
        target = str(proposal.get("target") or "").strip().lower()
        if target not in actions.PROJECTS:
            errors.append({"id": pid,
                           "error": f"no GitHub repository for target "
                                    f"{target!r}: left pending"})
            continue
        try:
            result = file_accepted_issue(client, settings, proposal)
        except Exception as exc:  # the issue does not exist -> stay pending
            log.warning("could not file accepted proposal %s: %s", pid, exc)
            errors.append({"id": pid, "error": str(exc)})
            continue
        if not (result.get("number") or result.get("url")):
            errors.append({"id": pid,
                           "error": "GitHub returned no issue: left pending"})
            continue
        # The issue exists now, but the endpoint's lock check is seconds
        # stale by this point: an analysis pass that started while the
        # GitHub call was in flight may have absorbed this row meanwhile.
        # Land the flip atomically, guarded on the row still being a live
        # pending proposal; an absorbed row is reported, not resurrected
        # (the orphan issue is unavoidable given the external call).
        with immediate(conn):
            cur = conn.execute(
                f"UPDATE {repo.TABLE} SET status=?, decided_at=?"
                f" WHERE id=? AND COALESCE(superseded_by,'')=''"
                f" AND status=?",
                (repo.STATUS_ACCEPTED, repo.now_s(), pid,
                 repo.STATUS_PENDING))
            if cur.rowcount == 0:
                errors.append({"id": pid,
                               "error": "no longer a live pending proposal "
                                        "(absorbed by an analysis pass or "
                                        "already decided); the created "
                                        "issue is orphaned"})
                continue
            repo.mark_filed(conn, pid, result.get("url") or "")
        changed.append(pid)
        filed.append(result)
    outcome = {"requested": len(requested), "changed": len(changed),
               "changed_ids": changed, "not_found": missing}
    return {"outcome": outcome, "filed": filed, "errors": errors}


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
        running, started = _lock_running(writer, settings)
        if running:
            return _locked_response(started)

        decision = str(body.decision or "").strip().lower()
        if decision not in DECISIONS:
            return JSONResponse(
                {"error": f"unknown decision '{body.decision}': "
                          f"expected one of {list(DECISIONS)}"},
                status_code=422)

        ids = [int(i) for i in (body.ids or [])]
        filed: list = []
        errors: list = []
        if decision == "accept":
            client = actions.build_client(settings)
            if client is None:
                # No GitHub credentials configured: record the decision and
                # let the planner's file_improvements command file the issues
                # through the outbox relay (the only path to GitHub there).
                log.info("no GitHub client configured; accepted proposals "
                         "left for the file_improvements command")
                outcome = _decide_active(writer, ids, "accept")
            else:
                # Acceptance is atomic per suggestion: the issue is created
                # first and only a suggestion whose issue exists leaves the
                # pending queue; a failure answers 502 and stays pending.
                result = accept_atomically(writer, settings, client, ids)
                outcome, filed, errors = (result["outcome"], result["filed"],
                                          result["errors"])
        else:
            outcome = _decide_active(writer, ids, "refuse")

        event_id = None
        if outcome["changed"]:
            event_id = repo_events.append_event(
                writer, EVENT_SCOPE,
                ",".join(str(i) for i in outcome["changed_ids"]), "info",
                f"{outcome['changed']} improvement proposal(s) {decision}ed",
                {"decision": decision, "ids": outcome["changed_ids"],
                 "not_found": outcome["not_found"],
                 "filed": [f["url"] for f in filed]})

        if errors:
            message = (f"issue creation failed for {len(errors)} of "
                       f"{outcome['requested']} proposal(s); they remain "
                       f"pending: "
                       + "; ".join(f"#{e['id']}: {e['error']}" for e in errors))
            return JSONResponse(
                {"error": message, "detail": message,
                 "decision": decision,
                 "requested": outcome["requested"],
                 "accepted": outcome["changed"],
                 "refused": 0,
                 "changed": outcome["changed"],
                 "changed_ids": outcome["changed_ids"],
                 "not_found": outcome["not_found"],
                 "filed": filed,
                 "failed": errors,
                 "event_id": event_id},
                status_code=502)

        return {"decision": decision,
                "requested": outcome["requested"],
                "accepted": outcome["changed"] if decision == "accept" else 0,
                "refused": outcome["changed"] if decision == "refuse" else 0,
                "changed": outcome["changed"],
                "changed_ids": outcome["changed_ids"],
                "not_found": outcome["not_found"],
                "filed": filed,
                "event_id": event_id}

    @app.api_route(ANALYZE_PATH, methods=["GET", "POST"])
    async def analyze_improvements(request: Request,
                                   writer: sqlite3.Connection = Depends(writer_dep)):
        """The Analysis button: the three consolidation passes over the queue.

        GET and POST run the same passes (the button posts an empty body);
        any other verb is a 405 from FastAPI. In order: (1) the incremental
        analysis — only improvements added or changed since the previous
        successful run are selected, their analyzed content hash is recorded,
        and the consolidations are applied idempotently; (2) the
        deterministic queue compaction — duplicate/related queued rows fold
        into successors with auditable lineage; (3) the semantic
        consolidation — the planner agent understands each survivor and
        groups them by meaning (similar, subsumption with a named
        subsumer) while flagging conflicts, and the validated grouping is
        applied through the same lineage writes. An unchanged backlog yields
        zero new consolidations, and every stage failure or dropped planner
        group is merged into the ``warnings`` list — nothing is ever silent.
        The store run holds the queue lock: a second analyze while one is
        running answers 409, as do decisions and actions.

        A POST carrying a JSON body with an ``improvements`` array instead
        compacts the POSTED records (they win over the stored queue) and
        answers the consolidated list plus counters without touching the
        store — the reference engine's posted-records mode. A malformed JSON
        body is a 400. The blocking store passes run in a worker thread so
        the planner round-trips never stall the event loop.
        """
        err = check_auth(request, settings.api_token)
        if err is not None:
            return err
        try:
            posted = await _posted_records(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if posted is not None:
            # the grouping is O(n^2) pairwise similarity on caller-supplied
            # records: keep it off the event loop, same as the store passes
            return await run_in_threadpool(
                backlog_analysis.compact_records, posted)
        try:
            return await run_in_threadpool(_store_passes, writer, settings)
        except AnalysisLocked as exc:
            return _locked_response(exc.started_at)

    @app.get(ANALYSIS_STATUS_PATH)
    def analysis_status(request: Request,
                        writer: sqlite3.Connection = Depends(writer_dep)):
        """Whether an analysis pass currently holds the queue. The UI locks
        editing on this and re-checks it after a reload, so a refresh in the
        middle of a pass cannot smuggle edits past the lock."""
        err = check_auth(request, settings.api_token)
        if err is not None:
            return err
        running, started = _lock_running(writer, settings)
        return {"running": running, "started_at": started}

    def _store_passes(writer: sqlite3.Connection, settings) -> dict:
        """The three store passes behind the endpoint (runs in a worker
        thread; the LLM round-trips block). The queue lock is held for the
        whole run — acquired atomically up front (a fresh lock already held
        raises :class:`AnalysisLocked`), released however the passes end
        via compare-and-clear, so a pass whose lock went stale cannot wipe
        the lock of the pass that took it over."""
        stamp = _acquire_lock(writer, settings)
        try:
            return _store_passes_locked(writer, settings)
        finally:
            _release_lock(writer, stamp)

    def _store_passes_locked(writer: sqlite3.Connection, settings) -> dict:
        """The passes themselves, running under the analysis lock."""
        result = backlog_analysis.analyze_backlog(writer)
        queue_result = compact_queue(writer)
        semantic = consolidate_queue(writer, settings)
        response = result.as_response()
        response["queue_compaction"] = {
            "compacted": len(queue_result.compacted),
            "absorbed": queue_result.absorbed,
            "duplicates": queue_result.duplicates,
            "merges": queue_result.merges,
            "error": queue_result.error,
        }
        response["consolidation"] = semantic.as_response()
        warnings = list(response.get("warnings") or [])
        if queue_result.error:
            warnings.append(queue_result.error)
        warnings.extend(semantic.warnings)
        if semantic.error:
            warnings.append(semantic.error)
        response["warnings"] = warnings
        return response


    @app.post("/api/improvements/actions")
    def action_improvement(request: Request, body: ActionBody,
                           writer: sqlite3.Connection = Depends(writer_dep)):
        err = check_auth(request, settings.api_token)
        if err is not None:
            return err
        running, started = _lock_running(writer, settings)
        if running:
            return _locked_response(started)
        try:
            return actions.apply_action(writer, settings, body.id, body.action,
                                        body.project)
        except actions.ActionError as exc:
            log.info("improvement action rejected: %s", exc)
            return JSONResponse({"error": str(exc)}, status_code=exc.status)


async def _posted_records(request: Request) -> Optional[List[Any]]:
    """Decode the optional ``{"improvements": [...]}`` body of the analyze
    endpoint. Returns the posted list when the body carries one (posted
    records win over the stored queue), ``None`` when it does not — empty
    body, non-object JSON, or no ``improvements`` array — which means "run
    the passes over the store". Raises ``ValueError`` on malformed JSON; the
    endpoint answers 400 (the reference engine's contract)."""
    raw = await request.body()
    if not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid JSON body: {exc}") from exc
    if isinstance(payload, dict) and isinstance(payload.get("improvements"),
                                                 list):
        return payload["improvements"]
    return None


def _ensure_queue(settings) -> None:
    """Create the queue tables on boot so reads never hit a missing table."""
    try:
        conn = connect(settings.db_path, check_same_thread=False)
        try:
            repo.ensure_schema(conn)
            repo_learnings.ensure_schema(conn)
            backlog_analysis.ensure_schema(conn)
            # The analysis lock is process-local work: a pass can only run
            # in this API process, so a stamp left by a previous (crashed or
            # restarted) boot is always stale. Clear it so the queue is not
            # locked out until the staleness horizon.
            set_runtime_state(conn, ANALYSIS_LOCK_KEY, "")
        finally:
            conn.close()
    except Exception as exc:  # a broken DB must not stop the API from booting
        log.warning("improvement queue schema not ensured: %s", exc)
