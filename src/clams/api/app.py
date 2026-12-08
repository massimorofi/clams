"""FastAPI app: read-only DB views + the commands inbox + SSE + built SPA.

The API never mutates domain tables: reads use a per-request read-only
connection; the only write is INSERT into ``commands`` via its own connection.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.middleware.cors import CORSMiddleware

from .. import ops_runner
from ..claudio_client import (ClaudioClient, ClaudioUnavailable,
                              SessionNotFound)
from ..db import (repo_alerts, repo_commands, repo_events, repo_executors,
                  repo_github_events, repo_outbox, repo_projects,
                  repo_questions, repo_runtime, repo_tasks, repo_workflows,
                  connect)
from ..db import outbox_view, repo_handoffs, repo_progress
from ..db.conn import db_integrity_ok, utcnow_s
from ..fixgate import FailureReason, render_rejection_cause
from ..github.webhooks import (DEFAULT_MAX_BODY_BYTES, WebhookError,
                               process_webhook_body)
from . import service_probe
from .auth import check_auth
from .context_api import context_payload, reset_session
from .improvements_api import register_improvements_routes
from .improvements_ui import register_improvements_ui
from .memory_api import register_memory_routes
from .sse import event_stream

API_PREFIX = "/api/v1"

#: Workflow statuses that mean "this workflow is finished". ``workflows`` has
#: no ``finished_at`` column (and ``migrations/**`` is out of scope here), so
#: the API *derives* it for these states, mirroring the rule migration 018
#: used to backfill tasks: the last time the row changed is the best available
#: proxy for when it stopped. Non-terminal workflows report ``finished_at``
#: as None rather than a guess.
TERMINAL_WORKFLOW_STATUSES = ("done", "failed", "blocked", "cancelled")

#: Non-secret display names for the agents behind the ``executors`` registry.
#: Joined from server-side configuration only (``Settings`` + ``config/clams.yaml``
#: ``agents:``); the URLs and tokens sitting next to those labels in the same
#: config are never returned by the API.
DEFAULT_AGENT_LABELS = {"planner": "Claudio-P (planner)",
                        "executor": "Claudio-E (executor)"}

#: Text-level secret scrubber for anything that is returned as *raw payload
#: text* (the list ``preview``, and ``payload_text`` of a non-JSON payload).
#: ``outbox_view`` redacts the parsed object; these patterns are the second
#: line of defence so an opaque payload can never carry a credential out of
#: the API. Key vocabulary is reused from ``outbox_view.SECRET_KEY_RE``.
_SECRET_PAIR_RE = re.compile(
    r'("(?:' + outbox_view.SECRET_KEY_RE.pattern + r')"\s*:\s*")([^"]*)(")',
    re.IGNORECASE)
_BEARER_RE = re.compile(r'((?:authorization\s*[:=]\s*)?bearer\s+)(\S{6,})',
                        re.IGNORECASE)


class CommandBody(BaseModel):
    kind: str
    target: Optional[str] = None
    payload: dict = Field(default_factory=dict)
    issued_by: str = "api"


class HandoffDispositionBody(BaseModel):
    """Operator disposition of a handoff: queued as a command, never applied
    to domain state by the API."""

    status: str
    disposition: str = ""
    note: str = ""
    issued_by: str = "operator"


class OpsRunBody(BaseModel):
    """Body for ``POST /api/v1/ops/run``: an allowlisted id + optional target.

    There is deliberately no field that could carry a command, argv, script or
    path: the operation id and (for ``logs``/``healthcheck``) a target name
    taken from a closed set are the only inputs. See ``clams.ops_runner``.
    """

    operation_id: str
    target: Optional[str] = None


class ContextResetBody(BaseModel):
    """Optional body of ``POST /workflows/{id}/context/reset``.

    ``scope`` targets one session scope (``planner``, ``task:<id>``); the
    default is the workflow-level session. ``all_scopes`` rolls every scope the
    workflow has allocated.
    """
    reason: str = "api_reset"
    scope: Optional[str] = None
    all_scopes: bool = False


def create_app(settings, *, claudio_p: Optional[ClaudioClient] = None,
               claudio_e: Optional[ClaudioClient] = None) -> FastAPI:
    app = FastAPI(title="Clams v2", version="2.0.0", docs_url=None,
                  redoc_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:8200", "http://localhost:8200"],
        allow_methods=["*"], allow_headers=["*"])

    def ro_dep() -> Iterator[sqlite3.Connection]:
        conn = connect(settings.db_path, read_only=True, check_same_thread=False)
        try:
            yield conn
        finally:
            conn.close()

    def writer_dep() -> Iterator[sqlite3.Connection]:
        # the API's ONLY write target: commands
        conn = connect(settings.db_path, check_same_thread=False)
        try:
            yield conn
        finally:
            conn.close()

    def context_writer_dep() -> Iterator[sqlite3.Connection]:
        """Second write target: session bookkeeping only.

        ``POST /workflows/{id}/context/reset`` needs to move ``session_gen`` /
        ``session_ref`` (``context_sessions`` + the ``workflows`` tier-2 cache).
        It is a separate dependency so the "commands is the only write path"
        invariant stays greppable, and the reset path is still forbidden from
        touching ``context_events`` (see ``context_api.reset_session``).
        """
        conn = connect(settings.db_path, check_same_thread=False)
        try:
            yield conn
        finally:
            conn.close()

    @app.middleware("http")
    async def auth_gate(request: Request, call_next):
        path = request.url.path
        if path.startswith(API_PREFIX) and request.method != "OPTIONS":
            # EventSource cannot set headers: the SSE route also accepts the
            # bearer token as a ?token= query parameter.
            if (path == f"{API_PREFIX}/events" and "token" in request.query_params
                    and request.query_params["token"] == settings.api_token):
                return await call_next(request)
            err = check_auth(request, settings.api_token)
            if err is not None:
                return err
        return await call_next(request)

    # ------------------------------------------------------------- health
    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "version": "2.0.0"}

    @app.get("/readyz")
    def readyz(ro: sqlite3.Connection = Depends(ro_dep)):
        try:
            ok = db_integrity_ok(ro)
        except Exception:  # noqa: BLE001
            ok = False
        return {"status": "ready" if ok else "degraded", "db": ok}

    # ------------------------------------------------------------- reads
    @app.get(f"{API_PREFIX}/overview")
    def overview(ro: sqlite3.Connection = Depends(ro_dep)):
        return {
            "workflows": repo_workflows.counts_by_status(ro),
            "tasks": repo_tasks.counts_by_status(ro),
            "success_rate": _success_rate(ro),
            "executors": _executor_entries(ro, settings),
            "alerts": [dict(r) for r in repo_alerts.list_open(ro)],
            "paused": repo_runtime.is_paused(ro),
            "paused_by": repo_runtime.paused_by(ro),
            "outbox": repo_outbox.counts(ro),
            # single source of truth for "how long until an executor counts as
            # gone", so the SPA stops hardcoding its own 60s guess
            "executor_offline_after_s": service_probe.executor_offline_after_s(settings),
        }

    @app.get(f"{API_PREFIX}/services")
    def services(ro: sqlite3.Connection = Depends(ro_dep)):
        """Live liveness of every compose container the UI lists.

        Never a 500: a probe that blows up degrades to a 'down' row.
        """
        try:
            rows = service_probe.probe_all(settings, ro)
        except Exception:  # noqa: BLE001 - the panel must always render
            rows = service_probe.degraded_rows(settings)
        return {"probed_at": utcnow_s(), "services": rows}

    @app.get(f"{API_PREFIX}/workflows")
    def workflows(status: Optional[str] = None,
                  ro: sqlite3.Connection = Depends(ro_dep)):
        if status:
            rows = _workflow_rows(ro, "w.status=?", (status,))
        else:
            rows = _workflow_rows(ro, "", ())
        return rows

    @app.get(f"{API_PREFIX}/workflows/{{workflow_id}}")
    def workflow_detail(workflow_id: str,
                        ro: sqlite3.Connection = Depends(ro_dep)):
        wf = repo_workflows.get_workflow(ro, workflow_id)
        if wf is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        tasks = repo_tasks.list_tasks(ro, workflow_id)
        detail = _workflow_row(dict(wf), ro)
        detail["tasks"] = [_task_summary(t) for t in tasks]
        return detail

    @app.get(f"{API_PREFIX}/tasks/{{task_id}}")
    def task_detail(task_id: str, ro: sqlite3.Connection = Depends(ro_dep)):
        t = repo_tasks.get_task(ro, task_id)
        if t is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        d = dict(t)
        d["brief"] = json.loads(t["brief_json"])
        d["depends_on"] = json.loads(t["depends_on"])
        d["result"] = json.loads(t["result_json"]) if t["result_json"] else None
        # explicit clock fields: started_at (migration 002, stamped on
        # dispatched->running) and finished_at (migration 018, stamped on a
        # terminal transition). None = "not yet", never a guess.
        d["started_at"] = _col(t, "started_at")
        d["finished_at"] = _col(t, "finished_at")
        d["duration_s"] = _span_s(d["started_at"], d["finished_at"])
        d.pop("lease_token", None)      # never surface a lease credential
        return d

    @app.get(f"{API_PREFIX}/tasks/{{task_id}}/transcript")
    def task_transcript(task_id: str,
                        ro: sqlite3.Connection = Depends(ro_dep)):
        t = repo_tasks.get_task(ro, task_id)
        if t is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        ref = t["session_ref"]
        if not ref:
            return {"messages": []}
        client = claudio_e or claudio_p
        if client is None:
            return JSONResponse({"error": "claudio not configured"},
                                status_code=502)
        try:
            return {"messages": client.session_messages(ref)}
        except SessionNotFound:
            # `detail` (not `error`): the frontend surfaces this text
            return JSONResponse(
                {"detail": "transcript no longer available — the agent "
                           "session was pruned or predates session "
                           "persistence"},
                status_code=410)
        except ClaudioUnavailable as exc:
            return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.get(f"{API_PREFIX}/questions")
    def questions(status: str = "open",
                  ro: sqlite3.Connection = Depends(ro_dep)):
        if status == "open":
            return [dict(r) for r in repo_questions.list_open(ro)]
        rows = ro.execute(
            "SELECT * FROM questions WHERE status=? ORDER BY question_id",
            (status,)).fetchall()
        return [dict(r) for r in rows]

    @app.get(f"{API_PREFIX}/projects")
    def projects(ro: sqlite3.Connection = Depends(ro_dep)):
        return [dict(r) for r in repo_projects.list_projects(ro)]

    # ------------------------------------------------- worker narration (ro)
    @app.get(f"{API_PREFIX}/handoffs")
    def handoffs(status: Optional[str] = None,
                 workflow_id: Optional[str] = None,
                 task_id: Optional[str] = None,
                 kind: Optional[str] = None,
                 limit: int = 100,
                 ro: sqlite3.Connection = Depends(ro_dep)):
        """Operator visibility: handoff history, newest first (read-only)."""
        rows = repo_handoffs.list_handoffs(
            ro, status=status, workflow_id=workflow_id, task_id=task_id,
            kind=kind, limit=max(1, min(limit, 500)))
        return {"counts": repo_handoffs.counts_by_status(ro),
                "handoffs": [h.as_dict() for h in rows]}

    @app.get(f"{API_PREFIX}/handoffs/{{handoff_id}}")
    def handoff_detail(handoff_id: int, progress_limit: int = 50,
                       ro: sqlite3.Connection = Depends(ro_dep)):
        """One handoff + the worker progress around it + its audit trail."""
        h = repo_handoffs.get_handoff(ro, handoff_id)
        if h is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        progress = repo_progress.progress_rows_to_dicts(
            repo_progress.list_progress(ro, h.task_id, h.attempt_no,
                                        limit=max(1, min(progress_limit, 500))))
        trail = [dict(r) for r in ro.execute(
            "SELECT event_id, scope, ref, level, message, data, ts FROM events "
            "WHERE data LIKE ? ORDER BY event_id",
            (f'%"handoff_id": {handoff_id}%',)).fetchall()]
        return {**h.as_dict(), "progress": progress, "audit": trail}

    @app.get(f"{API_PREFIX}/tasks/{{task_id}}/progress")
    def task_progress(task_id: str, attempt_no: Optional[int] = None,
                      after_id: int = 0, limit: int = 200,
                      ro: sqlite3.Connection = Depends(ro_dep)):
        """Fenced worker progress for a task (read-only, ascending)."""
        if repo_tasks.get_task(ro, task_id) is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        rows = repo_progress.list_progress(
            ro, task_id, attempt_no, after_id=after_id,
            limit=max(1, min(limit, 500)))
        return {"task_id": task_id,
                "attempt_no": attempt_no,
                "last_seq": (repo_progress.last_seq(ro, task_id, attempt_no)
                             if attempt_no is not None else None),
                "progress": repo_progress.progress_rows_to_dicts(rows)}

    @app.post(f"{API_PREFIX}/handoffs/{{handoff_id}}/dispose", status_code=202)
    def dispose_handoff(handoff_id: int, body: HandoffDispositionBody,
                        writer: sqlite3.Connection = Depends(writer_dep)):
        """Queue an operator disposition through the command inbox.

        The API does not write handoff state: it inserts a ``dispose_handoff``
        command and the planner applies the transition when it drains the
        inbox, so the Planner stays the only domain-state writer.
        """
        try:
            cid = repo_handoffs.enqueue_disposition(
                writer, handoff_id, body.status,
                issued_by=body.issued_by or "operator",
                disposition=body.disposition, note=body.note)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return {"command_id": cid, "status": "new", "handoff_id": handoff_id}

    # -------------------------------------------------------------- outbox
    # Read-only views of the delivery outbox, built on the helpers in
    # ``clams.db.outbox_view`` (previews + redaction live there, so the API
    # cannot accidentally return an un-redacted payload).
    @app.get(f"{API_PREFIX}/outbox")
    def outbox(limit: int = outbox_view.MAX_LIST_ROWS,
               status: Optional[str] = None,
               ro: sqlite3.Connection = Depends(ro_dep)):
        """GET /api/v1/outbox - newest-first outbox previews.

        ``limit`` defaults to 20 and is hard-capped at
        ``outbox_view.MAX_LIST_ROWS``; rows carry a short ``preview`` and never
        the payload itself. Read-only: nothing here can mutate the outbox.
        """
        effective = _clamp_outbox_limit(limit)
        rows = outbox_view.list_recent(ro, effective)
        # defence in depth: a preview is raw payload text, so scrub any
        # credential that happens to sit inside the visible window
        for r in rows:
            r["preview"] = _scrub_secret_text(r.get("preview"))
        if status:
            rows = [r for r in rows if r["status"] == status]
        return {
            "items": rows,
            "count": len(rows),
            "limit": effective,
            "max_limit": outbox_view.MAX_LIST_ROWS,
            "order": "newest_first",
            "status_filter": status,
            "totals": repo_outbox.counts(ro),
        }

    @app.get(f"{API_PREFIX}/outbox/{{outbox_id}}")
    def outbox_item(outbox_id: int,
                    ro: sqlite3.Connection = Depends(ro_dep)):
        """GET /api/v1/outbox/{outbox_id} - one row, full payload, redacted.

        Secret-looking payload values (token/secret/password/api_key, ...) are
        replaced with ``outbox_view.REDACTED`` and the text is capped at
        ``outbox_view.MAX_PAYLOAD_CHARS`` before it leaves this process.
        """
        row = outbox_view.detail(ro, outbox_id)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        # ``payload_text`` is the raw column when the payload is not valid JSON
        # (so outbox_view could not redact it structurally): scrub it here.
        row["payload_text"] = _scrub_secret_text(row.get("payload_text"))
        row["payload"] = _scrub_payload(row.get("payload"))
        return row

    # ---------------------------------------------------------- config
    @app.get(f"{API_PREFIX}/config")
    def config(ro: sqlite3.Connection = Depends(ro_dep)):
        """Effective runtime settings + the editable schema, so the UI form
        is generated from the same registry the planner enforces."""
        from ..config import EDITABLE_SETTINGS, get_settings
        from ..db.conn import get_runtime_state
        s = get_settings()
        overrides = json.loads(
            get_runtime_state(ro, "settings_overrides") or "{}")
        effective = {k: getattr(s, k) for k in EDITABLE_SETTINGS}
        for k, v in overrides.items():
            effective[k] = v          # planner-applied overrides win
        return {"editable": EDITABLE_SETTINGS, "effective": effective,
                "overrides": overrides,
                # UI integration: where the SPA is publicly served, so links
                # built outside it (GitHub comments, alerts) can point back.
                # Deliberately NOT in ``editable`` - a URL change needs a
                # restart - and never paired with any token.
                "claudio_ui_url": settings.claudio_ui_url,
                "ui": {"claudio_ui_url": settings.claudio_ui_url,
                       "outbox_max_rows": outbox_view.MAX_LIST_ROWS,
                       "outbox_preview_chars": outbox_view.PREVIEW_CHARS}}

    @app.get(f"{API_PREFIX}/prompts")
    def prompts_catalog(ro: sqlite3.Connection = Depends(ro_dep)):
        """Prompt templates: built-in defaults + operator overrides.
        Edits go back through POST /commands kind=prompt_patch."""
        from ..prompts import catalog
        return {"prompts": catalog(ro)}

    # ---------------------------------------------------------- commands
    @app.post(f"{API_PREFIX}/commands", status_code=202)
    def post_command(body: CommandBody,
                     writer: sqlite3.Connection = Depends(writer_dep)):
        try:
            cid = repo_commands.insert_command(
                writer, body.kind, body.payload, body.issued_by, body.target)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return {"command_id": cid, "status": "new"}

    @app.get(f"{API_PREFIX}/commands/{{command_id}}")
    def get_command(command_id: int,
                    ro: sqlite3.Connection = Depends(ro_dep)):
        row = repo_commands.get(ro, command_id)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        d = dict(row)
        d["payload"] = json.loads(d["payload"]) if d["payload"] else {}
        d["result"] = json.loads(d["result"]) if d["result"] else None
        return d

    # ----------------------------------------------------------- webhooks
    @app.post("/webhooks/github", status_code=202)
    async def github_webhook(request: Request,
                             writer: sqlite3.Connection = Depends(writer_dep)):
        """GitHub webhook receiver: authenticate, bound, normalize, enqueue.

        Authentication IS the HMAC-SHA256 signature: GitHub cannot present the
        operator bearer token, so this route deliberately sits outside the
        ``/api/v1`` bearer gate and ``X-Hub-Signature-256`` is the credential
        (plus the repository allowlist). An unsigned delivery is never trusted.

        On success the API writes exactly two rows and nothing else: the durable
        ``github_events`` ledger row (normalized, bounded, redacted — never the
        raw payload) and one ``github_event`` command-inbox record that the
        planner drains. A rejected delivery — oversized body, missing or invalid
        signature, unsupported (event, action), repository not allowlisted —
        answers 4xx and enqueues no work. A redelivered ``delivery_id`` is a
        no-op: one ledger row, one command, ever.
        """
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > DEFAULT_MAX_BODY_BYTES:
            # refuse before the body is ever buffered
            return JSONResponse(
                {"error": "BodyTooLargeError",
                 "detail": f"declared body of {declared} bytes exceeds the "
                           f"{DEFAULT_MAX_BODY_BYTES}-byte limit"},
                status_code=413)
        raw = await request.body()
        try:
            record = process_webhook_body(
                settings.github_webhook_secret, raw,
                request.headers.get("x-hub-signature-256"),
                request.headers.get("x-github-delivery"),
                request.headers.get("x-github-event"),
                max_bytes=DEFAULT_MAX_BODY_BYTES,
                allowed_repos=settings.github_allowed_repos)
        except WebhookError as exc:
            # the reason only: never the body, the signature or the secret
            return JSONResponse(exc.as_dict(), status_code=exc.status_code)
        is_new, command_id = repo_github_events.record_delivery(writer, record)
        if not is_new:
            return JSONResponse(
                {"delivery_id": record.delivery_id, "status": "duplicate",
                 "event_action": record.event_action, "command_id": None},
                status_code=200)
        return {"delivery_id": record.delivery_id, "status": "new",
                "event_action": record.event_action, "repo": record.repo,
                "pr_number": record.pr_number, "check_id": record.check_id,
                "command_id": command_id}

    @app.get(f"{API_PREFIX}/github_events")
    def github_events(state: Optional[str] = None, limit: int = 50,
                      ro: sqlite3.Connection = Depends(ro_dep)):
        """Operator visibility into webhook intake (read-only, bearer-gated)."""
        return {"counts": repo_github_events.counts_by_state(ro),
                "events": [dict(r) for r in
                           repo_github_events.list_events(ro, state, limit)]}

    # ------------------------------------------------------------ ops panel
    # Read-only operator actions, executed from a hard-coded allowlist in
    # ``clams.ops_runner``: each id maps to a fixed argv list, targets come
    # from a closed set, nothing is ever passed through a shell, output is
    # byte-capped and secret-redacted, and the run has a bounded timeout.
    # Auth is enforced by the ``auth_gate`` middleware above (every
    # ``API_PREFIX`` path requires the bearer token).
    @app.get(f"{API_PREFIX}/ops")
    def list_ops():
        """The approved operator operations and their closed target sets."""
        return {"operations": ops_runner.catalog(),
                "max_output_bytes": ops_runner.MAX_OUTPUT_BYTES,
                "timeout_seconds": ops_runner.DEFAULT_TIMEOUT_SECONDS}

    @app.post(f"{API_PREFIX}/ops/run")
    def post_ops_run(body: OpsRunBody):
        """Run one allowlisted operation and return its bounded output."""
        try:
            return ops_runner.run_operation(body.operation_id, body.target)
        except ops_runner.OperationNotAllowed as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

    # ------------------------------------------------------- workflow context
    @app.get(f"{API_PREFIX}/workflows/{{workflow_id}}/context")
    def workflow_context(workflow_id: str, render: bool = True,
                         limit: int = 200,
                         ro: sqlite3.Connection = Depends(ro_dep)):
        """The workflow's context events, the rendered capsule and the
        ``context_usage`` rollup. Read-only: nothing here writes."""
        payload = context_payload(ro, settings, workflow_id,
                                   render=render, limit=limit)
        if payload is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return payload

    @app.post(f"{API_PREFIX}/workflows/{{workflow_id}}/context/reset")
    def workflow_context_reset(
            workflow_id: str, body: Optional[ContextResetBody] = None,
            writer: sqlite3.Connection = Depends(context_writer_dep)):
        """Roll the workflow's session over (``session_gen`` +1 per scope).

        Append-only is a hard rule: no ``context_events`` row is inserted,
        updated or deleted here.
        """
        body = body or ContextResetBody()
        result = reset_session(writer, settings, workflow_id,
                               reason=body.reason, scope=body.scope,
                               all_scopes=body.all_scopes)
        if result is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return result

    # --------------------------------------------------------------- SSE
    @app.get(f"{API_PREFIX}/events")
    def events(request: Request, max_events: int = 0):
        header = request.headers.get("last-event-id")
        conn = connect(settings.db_path, read_only=True, check_same_thread=False)

        def gen():
            try:
                start = int(header) if header and header.isdigit() \
                    else repo_events.max_event_id(conn)
                yield from event_stream(conn, last_event_id=start,
                                        max_events=max_events)
            finally:
                conn.close()

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # ------------------------------------------------------- memory management
    # /api/v1/memory/*: reads on ro_dep, mutations on writer_dep, dry-run-first
    # and audited with scope="memory". Backed by clams.memory (store + decay);
    # nothing here re-implements SQL or the decay rule.
    register_memory_routes(app, settings, ro_dep=ro_dep, writer_dep=writer_dep)

    # --------------------------------------------------- improvement queue
    # Registered before the SPA catch-all so /api/improvements is not swallowed
    # by the static handler; it reuses check_auth and the deps above.
    register_improvements_routes(app, settings, ro_dep=ro_dep,
                                 writer_dep=writer_dep)
    register_improvements_ui(app, settings, ro_dep=ro_dep,
                             writer_dep=writer_dep)

    # --------------------------------------------------------------- SPA
    spa = Path(settings.spa_dir)
    if spa.exists():
        @app.get("/{path:path}", include_in_schema=False)
        def spa_route(path: str):
            target = (spa / path).resolve()
            root = spa.resolve()
            if path and target.is_file() and str(target).startswith(str(root)):
                # a direct GET /index.html must revalidate too — same stale-
                # bundle failure mode as the fallback branch below; hashed
                # assets keep their default caching (filename changes per build)
                if target.name == "index.html":
                    return FileResponse(target,
                                        headers={"Cache-Control": "no-cache"})
                return FileResponse(target)
            index = root / "index.html"
            if index.exists():
                # no-cache (revalidate every load): index.html references a
                # content-hashed bundle, so revalidating it is enough to pick
                # up a new build — and without it browsers heuristically cache
                # index.html and keep running a stale bundle across rebuilds
                # (the operator's tab missed the c0aa147 deploy this way).
                return FileResponse(index,
                                    headers={"Cache-Control": "no-cache"})
            return JSONResponse({"error": "spa not built"}, status_code=404)

    return app


def _success_rate(ro: sqlite3.Connection) -> float:
    row = ro.execute(
        "SELECT SUM(status='success') s, COUNT(*) n FROM tasks "
        "WHERE status IN ('success','failed')").fetchone()
    if not row or not row["n"]:
        return 0.0
    return round((row["s"] or 0) / row["n"], 4)


def _task_summary(t) -> dict:
    return {
        "task_id": t["task_id"], "sequence_index": t["sequence_index"],
        "title": t["title"], "status": t["status"], "attempt": t["attempt"],
        "depends_on": json.loads(t["depends_on"]),
        "commit_sha": t["commit_sha"], "branch": t["branch"],
        "gh_issue_number": t["gh_issue_number"],
        # clock: started_at (migration 002, set on dispatched->running) and
        # finished_at (migration 018, set on a terminal transition).
        # None = not started / not finished.
        "started_at": _col(t, "started_at"),
        "finished_at": _col(t, "finished_at"),
    }


# ------------------------------------------------------------------ helpers
def _col(row, key: str, default=None):
    """Value of ``key`` from a sqlite3.Row, ``default`` if the column is absent.

    Older databases (pre-002/018) may not have started_at/finished_at; the API
    reports None instead of 500ing.
    """
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _span_s(start, end):
    """Whole seconds between two UTC ISO timestamps, or None if either is unset."""
    if not start or not end:
        return None
    try:
        a = datetime.strptime(str(start)[:19], "%Y-%m-%d %H:%M:%S")
        b = datetime.strptime(str(end)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    return max(0, int((b - a).total_seconds()))


def _scrub_secret_text(text):
    """Mask credential *values* inside raw payload text before it is returned.

    ``outbox_view`` redacts the parsed payload object; this covers the paths
    that hand back text (a list ``preview``, ``payload_text`` for a payload
    that is not valid JSON). Never raises: an unparseable value is returned
    unchanged rather than dropping the row.
    """
    if not isinstance(text, str) or not text:
        return text
    try:
        out = _SECRET_PAIR_RE.sub(
            lambda m: m.group(1) + outbox_view.REDACTED + m.group(3), text)
        out = _BEARER_RE.sub(
            lambda m: m.group(1) + outbox_view.REDACTED, out)
        return out
    except re.error:  # pragma: no cover - defensive
        return text


def _scrub_payload(value):
    """Apply :func:`_scrub_secret_text` to every string in a payload object."""
    if isinstance(value, str):
        return _scrub_secret_text(value)
    if isinstance(value, dict):
        return {k: _scrub_payload(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_payload(v) for v in value]
    return value


def _clamp_outbox_limit(limit) -> int:
    """Same clamp ``outbox_view.list_recent`` applies, echoed back to the client."""
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = outbox_view.MAX_LIST_ROWS
    return max(1, min(wanted, outbox_view.MAX_LIST_ROWS))


def _agent_labels(settings) -> dict:
    """executor_id -> non-secret agent label, joined from server-side config.

    Sources are ``Settings.executor_id`` and the ``agents:`` block of
    ``config/clams.yaml`` (an optional ``label:`` per role). Only labels are
    read: the ``url:``/token values that live next to them in the same config
    are never exposed through the API.
    """
    labels = dict(DEFAULT_AGENT_LABELS)
    try:
        agents = (settings.load_projects_yaml() or {}).get("agents") or {}
    except Exception:  # noqa: BLE001 - unreadable config file must not break reads
        agents = {}
    if isinstance(agents, dict):
        for role, cfg in agents.items():
            label = cfg.get("label") if isinstance(cfg, dict) else None
            if isinstance(label, str) and label.strip():
                labels[str(role)] = label.strip()
    out = {"planner": labels["planner"], "executor": labels["executor"]}
    executor_id = str(getattr(settings, "executor_id", "") or "")
    if executor_id:
        out[executor_id] = labels["executor"]
    return out


def _executor_entries(ro: sqlite3.Connection, settings) -> list[dict]:
    """``executors`` rows + a non-secret ``agent_label`` (config-joined)."""
    labels = _agent_labels(settings)
    entries = []
    for r in repo_executors.list_executors(ro):
        d = dict(r)
        d["agent_label"] = labels.get(str(d.get("executor_id")),
                                      labels["executor"])
        entries.append(d)
    return entries


#: Workflow projection: the row plus the owning repository (``projects.repo``)
#: and a derived ``finished_at``. ``workflows`` has no finished_at column; for a
#: terminal workflow it is the latest task finish time, falling back to
#: ``updated_at`` (migration 018's backfill rule). Non-terminal -> None.
_WORKFLOW_SQL = """
SELECT w.*, p.repo AS repository,
       CASE WHEN w.status IN ({marks})
            THEN COALESCE((SELECT MAX(t.finished_at) FROM tasks t
                           WHERE t.workflow_id = w.workflow_id), w.updated_at)
       END AS finished_at
  FROM workflows w
  LEFT JOIN projects p ON p.project_id = w.project_id
"""


def _workflow_rows(ro: sqlite3.Connection, where: str,
                   params: tuple) -> list[dict]:
    marks = ",".join("?" * len(TERMINAL_WORKFLOW_STATUSES))
    sql = _WORKFLOW_SQL.format(marks=marks)
    if where:
        sql += " WHERE " + where
    sql += " ORDER BY w.created_at"
    rows = ro.execute(sql, tuple(TERMINAL_WORKFLOW_STATUSES) + params).fetchall()
    return [_workflow_row(r, ro) for r in rows]


def _workflow_row(row, ro: sqlite3.Connection) -> dict:
    """One workflow as a dict, guaranteed to carry ``repository``/``finished_at``."""
    d = dict(row)
    d.setdefault("repository", None)
    d.setdefault("finished_at", None)
    if d.get("repository") is None and d.get("project_id") is not None:
        # detail path reads workflows directly (no join), so join here
        proj = ro.execute("SELECT repo FROM projects WHERE project_id=?",
                          (d["project_id"],)).fetchone()
        d["repository"] = proj["repo"] if proj else None
    if d.get("finished_at") is None and d.get("status") in TERMINAL_WORKFLOW_STATUSES:
        d["finished_at"] = _col(row, "updated_at")
    _add_failure_reason(d)
    _add_block_reason(d)
    return d


def _add_block_reason(d: dict) -> None:
    """Project the stored block reason onto a workflow dict.

    A blocked workflow always carries ``block_reason`` — ``{"step_id": ...,
    "cause": ...}``: where the run blocked (the blocking task/step id, or
    ``planning`` when no plan could be produced) and why — persisted on the
    workflow record at the blocked transition
    (``repo_workflows.set_block_reason``). For a row that blocked before the
    column existed it is derived from the structured failure reason
    (``blocking_task_id`` + ``detail``); with nothing to derive from the
    field is served empty rather than invented. The raw
    ``block_reason_json`` column is always dropped, and non-blocked
    workflows carry no ``block_reason`` at all.

    Alongside it a blocked workflow carries ``planner_suggestion`` — the
    Planner's 'how to move forward' text produced from the block reason at
    the blocked transition (``planner.suggestion.suggest_how_to_proceed``,
    stored by ``repo_workflows.set_planner_suggestion``). It is served only
    when non-empty (the Planner may have been unreachable when the block
    happened), and the raw column is dropped for every other status.
    """
    raw = d.pop("block_reason_json", None)
    suggestion = d.pop("planner_suggestion", None)
    if d.get("status") != "blocked":
        return
    reason = None
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            reason = {"step_id": str(parsed.get("step_id") or ""),
                      "cause": str(parsed.get("cause") or "")}
    if reason is None:
        fr = d.get("failure_reason") or {}
        reason = {"step_id": str(fr.get("blocking_task_id") or ""),
                  "cause": str(fr.get("detail") or "")}
    d["block_reason"] = reason
    if suggestion:
        d["planner_suggestion"] = str(suggestion)


def _add_failure_reason(d: dict) -> None:
    """Project the stored fix-verification failure onto a workflow dict.

    A failed workflow always carries ``failure_reason`` (the structured
    reason recorded by :mod:`clams.fixgate`: code, issue_ref, missing
    evidence kinds, rejected evidence) and a human-readable
    ``failure_message`` — when no reason was recorded (a workflow that
    failed before the gate existed, or through a path that records none)
    the fallback code ``failure_unspecified`` is served, so the field is
    never missing and never empty for a failure. A blocked workflow carries
    the reason recorded when planning failed (``plan_validation_failed``)
    when one exists, and nothing otherwise — blocked predates any verdict,
    so there is no fallback to invent. Other workflows carry neither field
    (the raw ``failure_reason_json`` column is dropped).

    When the failure was recorded with blocking details (the task/step whose
    failed evidence-gate check stranded the workflow, plus the gate's
    structured rejection records — criterion / expected / observed /
    evaluated_commit), the payload also carries ``blocking_task_id`` and
    ``blocking_cause``: the cause is rendered from the structured records at
    read time, never reconstructed from truncated executor narration.
    """
    raw = d.pop("failure_reason_json", None)
    status = d.get("status")
    if status not in ("failed", "blocked"):
        return
    reason = None
    if raw:
        try:
            reason = json.loads(raw)
        except (TypeError, ValueError):
            reason = None
    if not isinstance(reason, dict) or not reason.get("code"):
        if status == "blocked":
            return
        reason = {"code": "failure_unspecified"}
        if d.get("gh_issue_number"):
            reason["issue_ref"] = f"#{d['gh_issue_number']}"
    parsed = FailureReason.from_dict(reason)
    d["failure_reason"] = reason
    d["failure_message"] = parsed.render()
    if parsed.blocking_task_id:
        d["blocking_task_id"] = parsed.blocking_task_id
        d["blocking_cause"] = (
            render_rejection_cause(parsed.rejections,
                                   task_ref=parsed.blocking_task_id)
            or parsed.detail)
