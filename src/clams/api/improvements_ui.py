"""The server-rendered improvements UI over the aggregated learnings.

``GET /improvements/ui`` renders *every* learning the improvements API
returns — all executor and planner items, pending and done — from the same
data source :mod:`clams.api.improvements_api` exposes
(:func:`clams.db.repo_learnings.aggregate_improvements`). Each pending
learning is rendered with the two actions the operator can take on it
(``Create skill`` / ``Create issue``) and a project selector
(``Claudio`` | ``Clams``); a done learning renders in its done state with
the controls replaced by a ``Done`` marker.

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
an ``Authorization`` header to a plain navigation. The template lives in
``templates/improvements.html`` at the repository root and is filled by
simple placeholder substitution — no template engine dependency.
"""
from __future__ import annotations

import hmac
import html
import logging
import sqlite3
from pathlib import Path
from typing import List, Optional
from urllib.parse import parse_qsl, urlencode

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..db import repo_learnings
from ..improvements import actions
from .auth import check_auth

log = logging.getLogger("clams.api.improvements_ui")

#: Where the template lives, relative to the repository root.
TEMPLATE_NAME = "improvements.html"

#: The two routes this module owns.
UI_PATH = "/improvements/ui"
UI_ACTION_PATH = "/improvements/ui/action"

#: The project selector's options, spelled as the action endpoint expects.
PROJECT_OPTIONS = ("Claudio", "Clams")


# ------------------------------------------------------------- template

def _template_text() -> str:
    """The page template, from the repo checkout or the working directory."""
    candidates = [Path(__file__).resolve().parents[3] / "templates" / TEMPLATE_NAME,
                  Path.cwd() / "templates" / TEMPLATE_NAME]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise RuntimeError(f"improvements UI template not found: tried "
                       f"{', '.join(str(c) for c in candidates)}")


# ------------------------------------------------------------- rendering

def render_item(item: dict, token: str = "") -> str:
    """One ``<li>`` per learning: controls when pending, Done when done."""
    learning_id = int(item.get("id") or 0)
    status = str(item.get("status") or repo_learnings.STATUS_PENDING)
    done = status == repo_learnings.STATUS_DONE
    text = html.escape(str(item.get("text") or ""))
    source = html.escape(str(item.get("source") or ""))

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

    classes = "improvement done" if done else "improvement"
    return (f'<li class="{classes}" data-id="{learning_id}" '
            f'data-status="{html.escape(status)}">'
            f'<div class="improvement-body">'
            f'<span class="improvement-text">{text}</span>'
            f'<span class="meta">'
            f'<span class="badge source">{source}</span>'
            f'<span class="badge status status-{html.escape(status)}">'
            f'{html.escape(status)}</span></span></div>'
            f'<div class="improvement-actions">{controls}</div></li>')


def render_page(items: List[dict], token: str = "", error: str = "") -> str:
    """The full HTML page: every learning rendered, newest first."""
    rows = "\n".join(render_item(item, token) for item in items) \
        or '<li class="empty">No improvements recorded.</li>'
    error_html = (f'<div class="error">{html.escape(error)}</div>'
                  if error else "")
    return (_template_text()
            .replace("{{ROWS}}", rows)
            .replace("{{COUNT}}", str(len(items)))
            .replace("{{ERROR}}", error_html))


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
                             error: str = "",
                             ro: sqlite3.Connection = Depends(ro_dep)):
        err = check_auth(request, settings.api_token)
        if err is not None and not _authorized(request, settings, token):
            return err
        items = repo_learnings.aggregate_improvements(ro, None)
        return HTMLResponse(render_page(items, token=token, error=error))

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
