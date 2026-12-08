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

Policy on a missing client: when the planner runs without a GitHub client
(no CLAMS_GITHUB_TOKEN) — or with a minimal client that does not expose the
validation API — there is no transport to validate against and the GitHub
checks are skipped; a full ``GitHubClient`` always triggers them. The
``adhoc`` command's synthetic local project is not a GitHub registration and
is deliberately not validated.
"""
from __future__ import annotations

from typing import Any, Optional

from .db import repo_projects
from .github.client import GitHubError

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
