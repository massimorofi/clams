"""The improvement *action* flow: one pending learning -> a real artifact.

``GET /api/improvements`` is the aggregated improvements listing: queued
proposals plus every Claudio learning from both agents
(:mod:`clams.db.repo_learnings`). A learning is the actionable half of that
data source — it carries ``status`` ``pending`` | ``done`` — and this module is
what moves one of them out of the queue for good.

An action is ``(improvement id, action type, target GitHub project)``:

``create_skill``
    Write a ``skills/<slug>/SKILL.md`` draft into the target project through
    the GitHub contents API.
``create_issue``
    Open a ``self-improvement`` issue in the target project's repository.
``dismiss``
    Close the learning out without creating anything (bulk Refuse): it goes
    to ``done`` so the next sync does not resurrect it, and no GitHub call
    is made.

The two projects are ``Claudio`` and ``Clams``; they resolve through the same
target -> repository map the planner's ``file_improvements`` command uses, so
one deployment configures one set of destinations.

Order matters and is fixed by the flow: **create first, then mark done**. A
creation that fails (bad credentials, GitHub error, no configured client)
raises before anything is written, so the learning stays ``pending`` and the
operator can retry it; only a delivered artifact closes the improvement.

Marking done is itself gated on a **verify-before-done rerun**
(:func:`clams.db.repo_learnings.mark_done_verified`): the command that
originally failed and produced the learning is saved on the row as its
``invocation``, and every close-out reruns it first. The learning reaches
``done`` only when that rerun now exits 0 (or when the learning saved no
invocation to rerun); a rerun that still fails raises :class:`ActionError`
(409), leaves the learning ``pending`` — the action stays open for retry —
and records the failed verification outcome on the row.

Every external call goes through :data:`client_factory`, resolved lazily and
replaceable by tests, so importing this module never needs a network and never
needs ``httpx`` installed. The API action endpoint is operator-initiated and
must report the created artifact back in its response, which is why it drives
the client directly (as the CLI does) instead of routing through the planner's
outbox relay.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Optional

from ..db import repo_events, repo_learnings

log = logging.getLogger("clams.improvements.actions")

#: What an operator can do with a pending improvement. The first two create
#: a GitHub artifact; ``dismiss`` closes the learning out without one (the
#: bulk Refuse flow — the learning must not resurrect on the next sync, so it
#: goes to ``done`` rather than being deleted).
ACTION_CREATE_SKILL = "create_skill"
ACTION_CREATE_ISSUE = "create_issue"
ACTION_DISMISS = "dismiss"
ACTIONS = (ACTION_CREATE_SKILL, ACTION_CREATE_ISSUE, ACTION_DISMISS)

#: The two GitHub projects an improvement can be actioned against.
PROJECT_CLAUDIO = "claudio"
PROJECT_CLAMS = "clams"
PROJECTS = (PROJECT_CLAUDIO, PROJECT_CLAMS)

#: How each project is spelled back to the caller.
PROJECT_LABELS = {PROJECT_CLAUDIO: "Claudio", PROJECT_CLAMS: "Clams"}

#: Repository each project maps to. Same destinations as
#: :mod:`clams.planner.improvements_command`, kept as a copy here so the API
#: action path does not import the planner.
REPO_FOR_PROJECT: dict[str, str] = {
    PROJECT_CLAUDIO: "massimorofi/claudio",
    PROJECT_CLAMS: "massimorofi/clams",
}

#: Label every created issue carries.
ISSUE_LABEL = "self-improvement"

#: Where a created skill lands inside the target repository.
SKILL_PATH_TEMPLATE = "skills/{slug}/SKILL.md"

#: Longest issue/skill title we are willing to derive from a learning.
TITLE_MAX_CHARS = 100

#: Module-level injection point, same convention as
#: :mod:`clams.improvements.analyzer`: ``None`` means "build the production
#: client at call time", tests assign a stub here.
client_factory: Optional[Callable[[Any], Any]] = None


class ActionError(Exception):
    """An action that could not be performed. ``status`` is the HTTP code."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------- validation

def normalize_action(action: Any) -> str:
    """Canonical action type; :class:`ActionError` (422) when unknown."""
    value = str(action or "").strip().lower().replace("-", "_").replace(" ", "_")
    if value not in ACTIONS:
        raise ActionError(f"unknown action {action!r}: expected one of "
                          f"{list(ACTIONS)}", status=422)
    return value


def normalize_project(project: Any) -> str:
    """Canonical project key; :class:`ActionError` (422) when unknown."""
    value = str(project or "").strip().lower()
    if value not in PROJECTS:
        raise ActionError(f"unknown project {project!r}: expected one of "
                          f"{sorted(PROJECT_LABELS.values())}", status=422)
    return value


def resolve_repo(project: str, settings: Any = None) -> str:
    """GitHub ``owner/repo`` for a project.

    ``settings.improvement_repos`` (a ``{"claudio": ..., "clams": ...}`` map)
    overrides the built-in destinations when present, so a deployment can point
    the two projects at forks without a code change.
    """
    override = getattr(settings, "improvement_repos", None) or {}
    if isinstance(override, dict) and override.get(project):
        return str(override[project])
    return REPO_FOR_PROJECT[project]


def build_client(settings: Any) -> Any:
    """The GitHub client used for the external call, or ``None``.

    ``None`` means no credentials are configured, which the caller turns into a
    503 rather than silently pretending the artifact was created.
    """
    if client_factory is not None:
        return client_factory(settings)
    from ..github.client import GitHubClient
    token = str(getattr(settings, "github_token", "") or "")
    if not token:
        return None
    return GitHubClient(token,
                        api_base=getattr(settings, "github_api_base",
                                         "https://api.github.com"),
                        graphql_base=getattr(settings, "github_graphql_base",
                                             "https://api.github.com/graphql"))


# ---------------------------------------------------------------- rendering

def slugify(text: str, learning_id: int) -> str:
    """Filesystem-safe skill slug derived from the learning text."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    slug = slug[:48].strip("-")
    return slug or f"improvement-{int(learning_id)}"


def title_of(text: str) -> str:
    """First line of a learning, bounded, used as issue/skill title."""
    line = str(text or "").strip().splitlines()[0].strip() if text else ""
    line = re.sub(r"\s+", " ", line)
    if len(line) > TITLE_MAX_CHARS:
        line = line[:TITLE_MAX_CHARS - 1].rstrip() + "…"
    return line or "Improvement"


def render_skill_markdown(learning: dict, project: str, slug: str) -> str:
    """The SKILL.md body created by ``create_skill``."""
    text = str(learning.get("text") or "").strip()
    lines = [
        "---",
        f"name: {slug}",
        f"description: {title_of(text)}",
        "---",
        "",
        f"# {title_of(text)}",
        "",
        text,
        "",
        "## Provenance",
        "",
        f"- Improvement #{learning.get('id')} "
        f"({learning.get('source') or 'unknown'} learning)",
        f"- Target project: {PROJECT_LABELS.get(project, project)}",
        f"- Recorded: {learning.get('created_at') or ''}",
        "",
    ]
    return "\n".join(lines)


def render_issue_body(learning: dict, project: str) -> str:
    """The issue body created by ``create_issue``."""
    text = str(learning.get("text") or "").strip()
    return "\n".join([
        text,
        "",
        "---",
        f"Improvement #{learning.get('id')} "
        f"({learning.get('source') or 'unknown'} learning) "
        f"actioned against {PROJECT_LABELS.get(project, project)}.",
    ])


# ----------------------------------------------------------------- actions

def create_skill(client: Any, repo: str, learning: dict, project: str) -> dict:
    """Create the skill artifact in ``repo``; returns its path and commit sha."""
    slug = slugify(learning.get("text") or "", int(learning["id"]))
    path = SKILL_PATH_TEMPLATE.format(slug=slug)
    content = render_skill_markdown(learning, project, slug)
    response = client.create_file(
        repo, path, content,
        f"Add skill {slug} from improvement #{learning['id']}") or {}
    commit = response.get("commit") or {}
    return {"kind": "skill", "repo": repo, "path": path,
            "slug": slug, "sha": (response.get("content") or {}).get("sha", ""),
            "commit_sha": commit.get("sha", ""),
            "url": commit.get("html_url")
            or f"https://github.com/{repo}/blob/HEAD/{path}"}


def create_issue(client: Any, repo: str, learning: dict,
                 project: str) -> dict:
    """Open the improvement issue in ``repo``; returns its number and URL."""
    title = title_of(learning.get("text") or "")
    response = client.create_issue(repo, title,
                                   render_issue_body(learning, project),
                                   [ISSUE_LABEL]) or {}
    number = response.get("number")
    return {"kind": "issue", "repo": repo, "number": number,
            "title": title,
            "url": response.get("html_url")
            or (f"https://github.com/{repo}/issues/{number}" if number else "")}


def _close_verified(conn, learning_id: int) -> dict:
    """Mark one learning done, but only after its rerun proves the lesson.

    Thin wrapper over :func:`clams.db.repo_learnings.mark_done_verified`:
    the saved original failing invocation is rerun first and the outcome is
    recorded on the row. Returns the ``{marked_done, status, verification}``
    outcome; a failed rerun leaves the learning exactly as it was.
    """
    return repo_learnings.mark_done_verified(conn, int(learning_id))


def _verification_blocked(learning_id: int, outcome: dict) -> ActionError:
    """The 409 raised when the verify-before-done rerun still fails.

    The learning stays ``pending`` — the action is left open for a retry
    once the fix really works — and the failed verification outcome has
    already been recorded on the row by the rerun.
    """
    verification = outcome.get("verification") or {}
    detail = str(verification.get("detail")
                 or "rerun of the original failing command did not succeed")
    return ActionError(f"improvement {learning_id} was not marked done: "
                       f"{detail}", status=409)


def apply_action(conn, settings: Any, learning_id: int, action: Any,
                 project: Any) -> dict:
    """Perform one action for one improvement, then mark it done.

    Returns ``{id, action, project, repo, status, result, verification,
    event_id}``. Raises :class:`ActionError`: 404 unknown improvement,
    409 already done, 409 the verify-before-done rerun of the original
    failing command still fails, 503 no configured client, 502 the creation
    call failed. In every failure case the learning is left ``pending`` and
    nothing was closed.

    ``dismiss`` needs no project and no GitHub client: it only marks the
    learning done, so it short-circuits before any external call. It is
    still subject to the verify-before-done rerun like every other close-out.
    """
    action_type = normalize_action(action)
    project_key = (None if action_type == ACTION_DISMISS
                   else normalize_project(project))

    repo_learnings.ensure_schema(conn)
    learning = repo_learnings.get_learning(conn, int(learning_id))
    if learning is None:
        raise ActionError(f"improvement {learning_id} not found", status=404)
    if learning.get("status") == repo_learnings.STATUS_DONE:
        raise ActionError(f"improvement {learning_id} is already done",
                          status=409)

    if action_type == ACTION_DISMISS:
        outcome = _close_verified(conn, int(learning_id))
        if not outcome["marked_done"]:
            raise _verification_blocked(learning_id, outcome)
        event_id = repo_events.append_event(
            conn, "improvement", str(int(learning_id)), "info",
            f"improvement {learning_id} dismissed",
            {"action": ACTION_DISMISS,
             "verification": outcome["verification"]})
        log.info("improvement %s dismissed", learning_id)
        return {"id": int(learning_id), "action": ACTION_DISMISS,
                "project": None, "repo": None,
                "status": repo_learnings.STATUS_DONE,
                "result": {"dismissed": True},
                "verification": outcome["verification"],
                "event_id": event_id}

    client = build_client(settings)
    if client is None:
        raise ActionError("no GitHub client configured: set CLAMS_GITHUB_TOKEN",
                          status=503)

    repo_name = resolve_repo(project_key, settings)
    try:
        if action_type == ACTION_CREATE_SKILL:
            result = create_skill(client, repo_name, learning, project_key)
        else:
            result = create_issue(client, repo_name, learning, project_key)
    except ActionError:
        raise
    except Exception as exc:  # the artifact does not exist -> stay pending
        raise ActionError(f"{action_type} on "
                          f"{PROJECT_LABELS[project_key]} failed: {exc}",
                          status=502) from exc

    # the artifact exists: the improvement leaves the queue only when the
    # rerun of the command that originally failed now succeeds as well
    outcome = _close_verified(conn, int(learning_id))
    if not outcome["marked_done"]:
        raise _verification_blocked(learning_id, outcome)

    event_id = repo_events.append_event(
        conn, "improvement", str(int(learning_id)), "info",
        f"improvement {learning_id} {action_type} on "
        f"{PROJECT_LABELS[project_key]}: {result.get('url') or result.get('path')}",
        {"action": action_type, "project": project_key, "repo": repo_name,
         "result": result, "verification": outcome["verification"]})
    log.info("improvement %s actioned: %s -> %s", learning_id, action_type,
             result.get("url") or result.get("path"))
    return {"id": int(learning_id), "action": action_type,
            "project": PROJECT_LABELS[project_key], "repo": repo_name,
            "status": repo_learnings.STATUS_DONE, "result": result,
            "verification": outcome["verification"],
            "event_id": event_id}
