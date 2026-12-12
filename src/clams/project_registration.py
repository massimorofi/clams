"""Registration-time validation for GitHub project registration.

A project row binds a repository to a GitHub Projects V2 board, and the
executor later moves cards on that board by node id / field id / option id.
Registering a repo that does not exist, a board the Clams token cannot see, or
a board whose Status field lacks the options the projection writes, used to
succeed silently and only fail at dispatch time. This module turns those into
registration-time failures: every check runs *before* any DB write, and the
raised :class:`ProjectRegistrationError` names the repo and the exact failure.

Three checks, each a small function taking an injectable GitHub client so
unit tests can stub responses without network access (pass a
``GitHubClient(token, transport=httpx.MockTransport(...))`` or any object
exposing ``get_repo`` / ``get_project_v2``):

1. :func:`check_repo_access`      — ``GET /repos/{repo}`` must return 200.
2. :func:`resolve_project_v2`     — the node id must resolve to a ProjectV2.
3. :func:`check_status_field`     — the project must have a Status field
   containing every option in :data:`EXPECTED_STATUS_OPTIONS`.

:func:`validate_project_registration` runs all three;
:func:`register_project` is the single write path: validate, then upsert.

The same checks re-run over *already-registered* rows:
:func:`revalidate_projects` flags drift (repo renamed/deleted, board
deleted, Status options renamed after registration) and legacy rows (rows
inserted before validation existed, so the board ids were never resolved),
each as a persistent warning event. :func:`revalidate_projects_if_due`
is the throttled sweep-start entry point the intake poller calls.

Policy on a missing client: when the planner runs without a GitHub client
(no CLAMS_GITHUB_TOKEN) — or with a minimal client that does not expose the
validation API — there is no transport to validate against and the GitHub
checks are skipped; a full ``GitHubClient`` always triggers them. The
``adhoc`` command's synthetic local project is not a GitHub registration and
is deliberately not validated.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Optional

from .db import repo_events, repo_projects
from .db.conn import get_runtime_state, set_runtime_state
from .github.client import GitHubError

log = logging.getLogger("clams.registration")

#: Status option names every registered board must provide; the projection
#: and intake move cards between exactly these.
EXPECTED_STATUS_OPTIONS = ("Backlog", "Ready", "In progress", "In review",
                           "Done")

STATUS_FIELD_NAME = "Status"


class ProjectRegistrationError(ValueError):
    """Registration refused; the message names the repo and the failure."""


def supports_registration_validation(gh: Any) -> bool:
    """True when ``gh`` exposes the validation API (get_repo/get_project_v2).

    A planner wired with a minimal client (board resolution only) cannot
    answer these checks; a full GitHubClient always can.
    """
    return gh is not None and hasattr(gh, "get_repo") and \
        hasattr(gh, "get_project_v2")


def check_repo_access(gh: Any, repo: str) -> dict:
    """Require ``GET /repos/{repo}`` (with the Clams token) to return 200.

    Raises ProjectRegistrationError naming the repo and distinguishing
    not-found (404) from inaccessible (401/403).
    """
    try:
        return gh.get_repo(repo)
    except GitHubError as exc:
        if exc.status == 404:
            raise ProjectRegistrationError(
                f"repo {repo!r} not found on GitHub (HTTP 404) — "
                "check the repo name") from exc
        if exc.status in (401, 403):
            raise ProjectRegistrationError(
                f"repo {repo!r} is not accessible with the configured "
                f"Clams token (HTTP {exc.status}) — grant the token access "
                "to the repository") from exc
        raise ProjectRegistrationError(
            f"repo {repo!r}: GitHub returned HTTP {exc.status}") from exc


def resolve_project_v2(gh: Any, repo: str, gh_project_node_id: str) -> dict:
    """Require ``gh_project_node_id`` to resolve to a ProjectV2 board.

    Returns the client's project info (node_id, status_field_id, options).
    """
    if not gh_project_node_id:
        raise ProjectRegistrationError(
            f"repo {repo!r}: gh_project_node_id is required to register a "
            "project (set gh_project_node_id or gh_board_url)")
    info = gh.get_project_v2(gh_project_node_id)
    if not info:
        raise ProjectRegistrationError(
            f"repo {repo!r}: gh_project_node_id {gh_project_node_id!r} does "
            "not resolve to a GitHub ProjectV2 board — it may be a classic "
            "project, deleted, or invisible to the Clams token")
    return info


def check_status_field(repo: str, gh_project_node_id: str,
                       info: dict,
                       expected: tuple[str, ...] = EXPECTED_STATUS_OPTIONS
                       ) -> dict:
    """Require the resolved project to have a Status field with every
    expected option; the error names the missing options."""
    if not info.get("status_field_id"):
        raise ProjectRegistrationError(
            f"repo {repo!r}: project {gh_project_node_id!r} has no "
            f"{STATUS_FIELD_NAME!r} field — add it to the board")
    options = info.get("options") or {}
    missing = [name for name in expected if name not in options]
    if missing:
        raise ProjectRegistrationError(
            f"repo {repo!r}: the {STATUS_FIELD_NAME} field on project "
            f"{gh_project_node_id!r} is missing expected options: "
            f"{', '.join(repr(m) for m in missing)} "
            f"(board has: {', '.join(sorted(options)) or 'none'})")
    return info


def validate_project_registration(gh: Any, repo: str,
                                  gh_project_node_id: Optional[str]) -> Optional[dict]:
    """Run all three registration checks; return the project info.

    Returns None when ``gh`` cannot perform the checks (see module policy).
    Raises ProjectRegistrationError with a message naming the repo and the
    failure on any rejected check.
    """
    if not supports_registration_validation(gh):
        return None
    check_repo_access(gh, repo)
    info = resolve_project_v2(gh, repo, gh_project_node_id)
    check_status_field(repo, gh_project_node_id, info)
    return info


def register_project(conn, repo: str, *, gh: Any = None,
                     gh_project_node_id: Optional[str] = None,
                     status_field_id: Optional[str] = None,
                     ready_option_id: Optional[str] = None,
                     enabled: bool = True) -> int:
    """Validate, then insert/update the project row — the single write path
    for GitHub project registration. No DB write happens on a rejected
    registration."""
    info = validate_project_registration(gh, repo, gh_project_node_id)
    if info:
        # the board is the source of truth for the ids we just verified
        status_field_id = status_field_id or info.get("status_field_id")
        ready_option_id = ready_option_id or \
            (info.get("options") or {}).get("Ready")
    return repo_projects.upsert_project(
        conn, repo,
        gh_project_node_id=gh_project_node_id,
        status_field_id=status_field_id,
        ready_option_id=ready_option_id,
        enabled=enabled)


# ---------------------------------------------------------------------------
# Re-validation of already-registered projects (issue #407)
# ---------------------------------------------------------------------------

#: runtime_state key holding the epoch-seconds of the last re-validation pass.
REVALIDATION_TS_KEY = "project_revalidation_last_ts"

#: Minimum seconds between sweep-start re-validation passes. Override via the
#: ``project_revalidate_interval_s`` attribute on ``settings`` (when present)
#: or the CLAMS_PROJECT_REVALIDATE_INTERVAL_S environment variable; ``0``
#: means re-validate on every sweep.
DEFAULT_REVALIDATE_INTERVAL_S = 3600
REVALIDATE_INTERVAL_ENV = "CLAMS_PROJECT_REVALIDATE_INTERVAL_S"


def _revalidate_interval(settings) -> int:
    """Resolve the re-validation interval: settings attr > env > default.
    Non-numeric or negative values fall back to the default."""
    value = getattr(settings, "project_revalidate_interval_s", None)
    if value is None:
        raw = (os.environ.get(REVALIDATE_INTERVAL_ENV) or "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError:
                log.warning("invalid %s=%r; using default %d",
                            REVALIDATE_INTERVAL_ENV, raw,
                            DEFAULT_REVALIDATE_INTERVAL_S)
    if value is None:
        return DEFAULT_REVALIDATE_INTERVAL_S
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_REVALIDATE_INTERVAL_S
    return value if value >= 0 else DEFAULT_REVALIDATE_INTERVAL_S


def revalidate_project(gh, proj) -> list[dict]:
    """Re-run the registration checks for one registered project row.

    Returns a list of findings (empty when the row is healthy). Two kinds:

    * ``legacy`` — the row predates registration validation: it is
      board-linked but the board ids (``status_field_id`` /
      ``ready_option_id``) were never resolved at insert time.
    * ``drift`` — the repo or board no longer passes the registration
      checks (repo renamed/deleted, board deleted or invisible, Status
      options renamed).

    Read-only: findings are reported, never repaired, and no row is
    disabled here — that stays the board-sweep failure path's job.
    """
    findings: list[dict] = []
    repo = proj["repo"]
    node = proj["gh_project_node_id"]
    if node:
        missing = [name for name in ("status_field_id", "ready_option_id")
                   if not proj[name]]
        if missing:
            findings.append({
                "repo": repo, "kind": "legacy",
                "error": "row predates registration validation: board-linked "
                         f"but missing {', '.join(missing)}"})
    if supports_registration_validation(gh):
        try:
            check_repo_access(gh, repo)
            if node:
                info = resolve_project_v2(gh, repo, node)
                check_status_field(repo, node, info)
        except (ProjectRegistrationError, GitHubError) as exc:
            findings.append({"repo": repo, "kind": "drift",
                             "error": str(exc)})
    return findings


def revalidate_projects(conn, gh, *, enabled_only: bool = True) -> list[dict]:
    """Re-validate every registered project row and flag the unhealthy ones.

    Each finding is appended to the persistent events log (scope
    ``project``, level ``warning``) so drift and legacy rows surface the
    same way registration-time typos do. Returns the findings.
    """
    findings: list[dict] = []
    for proj in repo_projects.list_projects(conn, enabled_only=enabled_only):
        findings.extend(revalidate_project(gh, proj))
    for f in findings:
        repo_events.append_event(
            conn, "project", f["repo"], "warning",
            f"project re-validation flagged {f['repo']} ({f['kind']}): "
            f"{f['error']}",
            data={"repo": f["repo"], "kind": f["kind"], "error": f["error"]})
    return findings


def revalidate_projects_if_due(conn, gh, settings=None, *,
                               now: Optional[float] = None) -> Optional[list]:
    """Throttled re-validation pass for the intake sweep start.

    Returns the findings when a pass ran, or ``None`` when it is not due
    yet (or ``gh`` cannot perform the checks — the same policy as
    registration). The timestamp of the last pass persists in
    runtime_state, so planner restarts do not re-probe early.
    """
    if not supports_registration_validation(gh):
        return None
    interval = _revalidate_interval(settings)
    if now is None:
        now = time.time()
    raw = get_runtime_state(conn, REVALIDATION_TS_KEY)
    try:
        last = float(raw) if raw else 0.0
    except ValueError:
        last = 0.0
    if raw and (now - last) < interval:
        return None
    set_runtime_state(conn, REVALIDATION_TS_KEY, str(int(now)))
    return revalidate_projects(conn, gh)
