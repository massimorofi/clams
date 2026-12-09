"""The server-rendered Improvements screen over the improvement records.

``GET /improvements/ui`` lists *every* improvement record — the same merged
listing :mod:`clams.api.improvements_api` exposes at ``GET /api/improvements``:
the queued proposals from :mod:`clams.db.repo_improvements` (each carrying a
``target`` — ``clams`` | ``claudio`` — and a ``kind``, its type:
``enhancement`` | ``bugfix``) and the Claudio learnings from
:mod:`clams.db.repo_learnings` (each carrying a ``status`` — ``pending`` |
``blocked`` | ``done`` — and, while blocked, the specific ``block_reason``
recorded at the blocked transition). Every rendered row shows its status; a
blocked learning shows its ``block_reason`` next to the status badge.

Two working filters narrow the list, applied server-side from query
parameters so they work with JavaScript disabled:

* ``?target=clams|claudio`` keeps the records whose target matches — a
  proposal's own ``target``; a learning belongs to the Claudio project
  (``claudio``) and is typed ``learning``;
* ``?type=<kind>`` keeps the records whose type matches — a proposal's
  ``kind``, or ``learning`` for the synced learnings.

The filter bar renders one ``<select>`` per filter, offering every value
present in the unfiltered listing plus ``all``; selecting a value and
submitting the plain GET form re-renders the list narrowed to the matching
records.

Each pending learning is still rendered with the two actions the operator can
take on it (``Create skill`` / ``Create issue``) and a project selector
(``Claudio`` | ``Clams``); a done learning renders in its done state with the
controls replaced by a ``Done`` marker.

Two ways to trigger an action, one flow behind both:

* the page's inline script POSTs the task-2 endpoint
  ``POST /api/improvements/actions`` and flips the item to its done state
  in place, without a reload;
* with JavaScript disabled the plain form POSTs to
  ``POST /improvements/ui/action``, which runs the very same
  :func:`clams.improvements.actions.apply_action` and redirects back to the
  view — where the item now renders done.

Auth mirrors the API (Bearer header via :func:`clams.api.auth.check_auth`)
with one addition a browser needs: the operator token may also arrive as a
``token`` query parameter (or form field), because a browser cannot attach
an ``Authorization`` header to a plain navigation. The page template lives
next to this module (``templates/improvements.html`` inside the package) and
is filled by simple placeholder substitution — no template engine dependency.
"""
from __future__ import annotations

import hmac
import html
import logging
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlencode

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..db import repo_improvements, repo_learnings
from ..improvements import actions
from .auth import check_auth

log = logging.getLogger("clams.api.improvements_ui")

#: Where the template lives: the package copy ships with this module and
#: wins; the repository-root ``templates/`` copy stays as the historical
#: fallback for a checkout that predates the package copy.
TEMPLATE_NAME = "improvements.html"

#: The two routes this module owns.
UI_PATH = "/improvements/ui"
UI_ACTION_PATH = "/improvements/ui/action"

#: The project selector's options, spelled as the action endpoint expects.
PROJECT_OPTIONS = ("Claudio", "Clams")

#: A learning is a Claudio-agent lesson: it belongs to the ``claudio`` target
#: and is typed ``learning`` — the two values the screen's target and type
#: filters match it on (proposals filter on their own ``target``/``kind``).
LEARNING_TARGET = "claudio"
LEARNING_TYPE = "learning"


# ------------------------------------------------------------- template

def _template_text() -> str:
    """The page template, from the package copy or the repo checkout."""
    candidates = [Path(__file__).resolve().parent / "templates" / TEMPLATE_NAME,
                  Path(__file__).resolve().parents[3] / "templates" / TEMPLATE_NAME,
                  Path.cwd() / "templates" / TEMPLATE_NAME]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise RuntimeError(f"improvements UI template not found: tried "
                       f"{', '.join(str(c) for c in candidates)}")


# ------------------------------------------------------- record model

def build_records(proposals: List[dict], learnings: List[dict]) -> List[dict]:
    """One normalized record per improvement, newest first.

    Both listing shapes collapse onto ``{record, id, title, target, type,
    status, source, block_reason, created_at}``: a proposal brings its own
    ``target`` and ``kind`` (its type); a learning is a Claudio lesson, so
    its target is ``claudio`` and its type is ``learning``. Absorbed
    proposals (``superseded_by`` names a successor) left the queue listing
    and are not shown.
    """
    records: List[dict] = []
    for p in proposals:
        if str(p.get("superseded_by") or ""):
            continue
        records.append({
            "record": "proposal",
            "id": int(p.get("id") or 0),
            "title": str(p.get("title") or ""),
            "target": str(p.get("target") or "").strip().lower(),
            "type": str(p.get("kind") or "").strip().lower(),
            "status": str(p.get("status") or repo_improvements.STATUS_PENDING),
            "source": str(p.get("source") or ""),
            "block_reason": None,
            "created_at": str(p.get("created_at") or ""),
        })
    for l in learnings:
        reason = str(l.get("block_reason") or "").strip()
        records.append({
            "record": "learning",
            "id": int(l.get("id") or 0),
            "title": str(l.get("text") or ""),
            "target": LEARNING_TARGET,
            "type": LEARNING_TYPE,
            "status": str(l.get("status") or repo_learnings.STATUS_PENDING),
            "source": str(l.get("source") or ""),
            "block_reason": reason or None,
            "created_at": str(l.get("created_at") or ""),
        })
    records.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
    return records


def filter_records(records: List[dict], target: str = "",
                   type_: str = "") -> List[dict]:
    """Narrow ``records`` by target and by type; empty means no constraint."""
    shown = records
    if target:
        want = target.strip().lower()
        shown = [r for r in shown if r["target"] == want]
    if type_:
        want = type_.strip().lower()
        shown = [r for r in shown if r["type"] == want]
    return shown


# ------------------------------------------------------------- filters

def _filter_select(name: str, values, current: str) -> str:
    """One ``<select name="{name}">``: every present value plus ``all``."""
    cur = (current or "").strip().lower()
    options = ['<option value=""' + ("" if cur else " selected") + ">all</option>"]
    seen = set()
    for value in sorted(v for v in values if v):
        if value in seen:
            continue
        seen.add(value)
        options.append(f'<option value="{html.escape(value)}"'
                       + (" selected" if value == cur else "")
                       + f">{html.escape(value)}</option>")
    if cur and cur not in seen:
        options.append(f'<option value="{html.escape(cur)}" selected>'
                       f"{html.escape(cur)}</option>")
    return (f'<label for="filter-{name}">{name}</label>'
            f'<select name="{name}" id="filter-{name}" data-filter="{name}">'
            + "".join(options) + "</select>")


def render_filters(all_records: List[dict], target: str = "", type_: str = "",
                   token: str = "") -> str:
    """The GET form with the target and type selects, preserving the token."""
    token_field = (f'<input type="hidden" name="token" '
                   f'value="{html.escape(token)}">' if token else "")
    return ('<form method="get" action="' + UI_PATH + '" class="filters" '
            'id="improvements-filters" data-improvements-filters>'
            + token_field
            + _filter_select("target", (r["target"] for r in all_records),
                             target)
            + _filter_select("type", (r["type"] for r in all_records), type_)
            + '<button type="submit" class="apply-filters">Filter</button>'
            + "</form>")


# ------------------------------------------------------------- rendering

def render_item(record: dict, token: str = "") -> str:
    """One ``<li>`` per learning: controls when pending, Done when done."""
    learning_id = record["id"]
    status = record["status"]
    done = status == repo_learnings.STATUS_DONE
    text = html.escape(record["title"])
    source = html.escape(record["source"])

    if done:
        controls = '<span class="done-state" data-done>Done</span>'
    else:
        action_target = UI_ACTION_PATH
        if token:
            action_target = f"{UI_ACTION_PATH}?{urlencode({'token': token})}"
        options = "".join(
            f'<option value="{html.escape(p)}">{html.escape(p)}</option>'
            for p in PROJECT_OPTIONS)
        controls = (
            f'<form method="post" action="{action_target}" class="action-form" '
            f'data-improvement-form>'
            f'<input type="hidden" name="id" value="{learning_id}">'
            f'<select name="project" aria-label="Project for improvement '
            f'{learning_id}">{options}</select>'
            f'<button type="submit" name="action" value="create_skill" '
            f'class="create-skill">Create skill</button>'
            f'<button type="submit" name="action" value="create_issue" '
            f'class="create-issue">Create issue</button>'
            f'</form>')

    block_reason = ""
    if status == repo_learnings.STATUS_BLOCKED and record.get("block_reason"):
        reason = html.escape(record["block_reason"])
        block_reason = (f'<span class="block-reason" '
                        f'data-block-reason="{reason}">Blocked: {reason}</span>')

    classes = "improvement done" if done else "improvement"
    return (f'<li class="{classes}" data-record="learning" '
            f'data-id="{learning_id}" '
            f'data-status="{html.escape(status)}" '
            f'data-target="{html.escape(record["target"])}" '
            f'data-type="{html.escape(record["type"])}">'
            f'<div class="improvement-body">'
            f'<span class="improvement-text">{text}</span>'
            f'<span class="meta">'
            f'<span class="badge source">{source}</span>'
            f'<span class="badge status status-{html.escape(status)}">'
            f'{html.escape(status)}</span></span>{block_reason}</div>'
            f'<div class="improvement-actions">{controls}</div></li>')


def render_proposal_item(record: dict) -> str:
    """One ``<li>`` per proposal: title, target/kind badges and its status."""
    status = html.escape(record["status"])
    target = html.escape(record["target"])
    kind = html.escape(record["type"])
    return (f'<li class="improvement proposal" data-record="proposal" '
            f'data-id="{record["id"]}" '
            f'data-status="{status}" data-target="{target}" '
            f'data-type="{kind}">'
            f'<div class="improvement-body">'
            f'<span class="improvement-text">{html.escape(record["title"])}</span>'
            f'<span class="meta">'
            f'<span class="badge source">{html.escape(record["source"])}</span>'
            f'<span class="badge target">{target}</span>'
            f'<span class="badge kind">{kind}</span>'
            f'<span class="badge status status-{status}">{status}</span>'
            f'</span></div></li>')


def render_record(record: dict, token: str = "") -> str:
    """Dispatch one normalized record to its row renderer."""
    if record["record"] == "proposal":
        return render_proposal_item(record)
    return render_item(record, token)


def render_page(records: List[dict], all_records: Optional[List[dict]] = None,
                token: str = "", error: str = "", target: str = "",
                type_: str = "") -> str:
    """The full HTML page: the filtered records rendered, newest first.

    ``all_records`` is the unfiltered listing the filter selects offer their
    options from; it defaults to ``records`` (no filtering applied).
    """
    universe = all_records if all_records is not None else records
    rows = "\n".join(render_record(record, token) for record in records) or (
        '<li class="empty">No improvements match these filters.</li>'
        if (target or type_) else
        '<li class="empty">No improvements recorded.</li>')
    error_html = (f'<div class="error">{html.escape(error)}</div>'
                  if error else "")
    return (_template_text()
            .replace("{{ROWS}}", rows)
            .replace("{{COUNT}}", str(len(records)))
            .replace("{{ERROR}}", error_html)
            .replace("{{FILTERS}}",
                     render_filters(universe, target, type_, token)))


# ------------------------------------------------------------------ auth

def _authorized(request: Request, settings, supplied: str = "") -> bool:
    """Bearer header (the API's rule) or the operator token as a parameter."""
    if check_auth(request, settings.api_token) is None:
        return True
    token = str(getattr(settings, "api_token", "") or "")
    return bool(token) and bool(supplied) and hmac.compare_digest(supplied,
                                                                  token)


# ---------------------------------------------------------------- routes

def register_improvements_ui(app: FastAPI, settings, *, ro_dep,
                             writer_dep) -> None:
    """Add the ``/improvements/ui`` view and its no-JS action route to ``app``.

    Must be called before the SPA catch-all, exactly like
    :func:`clams.api.improvements_api.register_improvements_routes`.
    """
    @app.get(UI_PATH, include_in_schema=False)
    def improvements_ui_view(request: Request, token: str = "",
                             error: str = "", target: str = "",
                             improvement_type: str = Query("", alias="type"),
                             ro: sqlite3.Connection = Depends(ro_dep)):
        err = check_auth(request, settings.api_token)
        if err is not None and not _authorized(request, settings, token):
            return err
        records = build_records(repo_improvements.list_proposals(ro, None),
                                repo_learnings.aggregate_improvements(ro, None))
        shown = filter_records(records, target, improvement_type)
        return HTMLResponse(render_page(shown, records, token=token,
                                        error=error, target=target,
                                        type_=improvement_type))

    @app.post(UI_ACTION_PATH, include_in_schema=False)
    async def improvements_ui_action(request: Request,
                                     writer: sqlite3.Connection =
                                     Depends(writer_dep)):
        fields = dict(parse_qsl((await request.body()).decode("utf-8",
                                                              "replace")))
        supplied = request.query_params.get("token", "") or \
            fields.get("token", "")
        err = check_auth(request, settings.api_token)
        if err is not None and not _authorized(request, settings, supplied):
            return err

        query = {"token": supplied} if supplied else {}
        from .improvements_api import _lock_running
        running, started = _lock_running(writer, settings)
        if running:
            query["error"] = ("an improvement analysis pass is running"
                              + (f" (since {started})" if started else "")
                              + "; the queue is locked until it completes")
            return RedirectResponse(f"{UI_PATH}?{urlencode(query)}",
                                    status_code=303)
        try:
            actions.apply_action(writer, settings, int(fields.get("id") or 0),
                                 fields.get("action", ""),
                                 fields.get("project", ""))
        except actions.ActionError as exc:
            log.info("improvements UI action rejected: %s", exc)
            query["error"] = str(exc)
        except (TypeError, ValueError):
            query["error"] = "invalid action form submission"
        return RedirectResponse(f"{UI_PATH}?{urlencode(query)}" if query
                                else UI_PATH, status_code=303)
