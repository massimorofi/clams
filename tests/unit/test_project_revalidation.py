"""#407: re-validate already-registered projects to catch drift and legacy rows.

Registration-time validation (#392) only runs when a row is inserted, so a
repo renamed or deleted afterwards, a board whose Status options were
renamed, and rows inserted before validation existed all stay invisible.
``revalidate_projects`` re-runs the same checks over existing rows and
flags each unhealthy one with a persistent warning event;
``revalidate_projects_if_due`` is the throttled pass the intake sweep
calls at sweep start. The registration-time path is untouched — this only
adds the re-check on top of #392's structure.
"""
from __future__ import annotations

from types import SimpleNamespace

from clams.db import repo_events, repo_projects
from clams.github.client import GitHubError
from clams.github.intake import run_intake
from clams.project_registration import (REVALIDATE_INTERVAL_ENV,
                                        REVALIDATION_TS_KEY,
                                        revalidate_projects,
                                        revalidate_projects_if_due)

GOOD_OPTIONS = {"Backlog": "1", "Ready": "2", "In progress": "3",
                "In review": "4", "Done": "5"}
GOOD_INFO = {"node_id": "PVT_1", "status_field_id": "SF",
             "options": GOOD_OPTIONS}


class ValidatingGH:
    """Full-validation API double: get_repo / get_project_v2 / get_issue."""

    def __init__(self, repos=("o/r",), board_info=None):
        self.repos = set(repos)
        self.board_info = board_info if board_info is not None else GOOD_INFO

    def get_repo(self, repo):
        if repo not in self.repos:
            raise GitHubError("Not Found", status=404)
        return {"full_name": repo}

    def get_project_v2(self, node_id):
        return dict(self.board_info)

    def list_board_items(self, project_node_id):
        return {}


class MinimalGH:
    """Board-resolution-only client: cannot perform the checks."""

    def list_board_items(self, project_node_id):
        return {}


def _register(db, repo="o/r", node="PVT_1", *, legacy=False):
    if legacy:
        repo_projects.upsert_project(db, repo, gh_project_node_id=node)
    else:
        repo_projects.upsert_project(db, repo, gh_project_node_id=node,
                                     status_field_id="SF",
                                     ready_option_id="2")


def _warnings(db):
    return [r for r in repo_events.tail_events(db, 0)
            if r["scope"] == "project" and r["level"] == "warning"]


def test_healthy_registered_project_has_no_findings(db):
    _register(db)
    assert revalidate_projects(db, ValidatingGH()) == []
    assert _warnings(db) == []


def test_revalidate_registered_projects_flags_drift(db):
    """Repo deleted/renamed after registration: the same check that rejects
    a typo at registration now flags the existing row."""
    _register(db)
    findings = revalidate_projects(db, ValidatingGH(repos=()))
    assert [f["kind"] for f in findings] == ["drift"]
    assert "o/r" in findings[0]["error"]
    events = _warnings(db)
    assert len(events) == 1
    assert "drift" in events[0]["message"]
    assert "o/r" in events[0]["message"]


def test_board_status_option_drift_is_flagged(db):
    _register(db)
    gh = ValidatingGH(board_info={"node_id": "PVT_1", "status_field_id": "SF",
                                  "options": {"Backlog": "1"}})
    findings = revalidate_projects(db, gh)
    assert [f["kind"] for f in findings] == ["drift"]
    assert "Ready" in findings[0]["error"]


def test_legacy_row_without_resolved_ids_is_flagged(db):
    """Row inserted before validation existed: board-linked but the ids the
    projection needs were never resolved."""
    _register(db, legacy=True)
    findings = revalidate_projects(db, ValidatingGH())
    assert [f["kind"] for f in findings] == ["legacy"]
    assert "status_field_id" in findings[0]["error"]
    assert "ready_option_id" in findings[0]["error"]
    assert len(_warnings(db)) == 1


def test_label_driven_project_is_not_flagged(db):
    repo_projects.upsert_project(db, "o/r")   # no board: nothing to resolve
    assert revalidate_projects(db, ValidatingGH()) == []


def test_minimal_client_skips_github_checks(db):
    """Same policy as registration: a client without the validation API
    cannot answer the checks, so nothing is flagged and nothing runs."""
    _register(db)
    assert revalidate_projects_if_due(db, MinimalGH()) is None
    assert _warnings(db) == []


def test_if_due_runs_once_per_interval(db):
    _register(db, legacy=True)
    findings = revalidate_projects_if_due(db, ValidatingGH(), now=1000.0)
    assert findings and findings[0]["kind"] == "legacy"
    # inside the interval: not due, no second probe, no second event
    assert revalidate_projects_if_due(db, ValidatingGH(), now=1500.0) is None
    assert len(_warnings(db)) == 1
    # past the interval: runs again
    assert revalidate_projects_if_due(db, ValidatingGH(),
                                      now=1000.0 + 3601) is not None
    assert len(_warnings(db)) == 2


def test_interval_configurable_via_settings_and_env(db, monkeypatch):
    _register(db, legacy=True)
    settings = SimpleNamespace(project_revalidate_interval_s=100)
    assert revalidate_projects_if_due(db, ValidatingGH(), settings,
                                      now=0.0) is not None
    assert revalidate_projects_if_due(db, ValidatingGH(), settings,
                                      now=99.0) is None
    assert revalidate_projects_if_due(db, ValidatingGH(), settings,
                                      now=100.0) is not None
    db.execute("DELETE FROM runtime_state WHERE key=?", (REVALIDATION_TS_KEY,))
    monkeypatch.setenv(REVALIDATE_INTERVAL_ENV, "0")
    # 0 = every sweep
    assert revalidate_projects_if_due(db, ValidatingGH(), None,
                                      now=500.0) is not None
    assert revalidate_projects_if_due(db, ValidatingGH(), None,
                                      now=500.0) is not None


def test_run_intake_triggers_one_throttled_pass(db):
    """The sweep-start wiring: the first intake pass re-validates, the next
    one inside the interval does not probe again."""
    _register(db, legacy=True)
    gh = ValidatingGH()
    run_intake(db, gh, None)
    assert len(_warnings(db)) == 1
    run_intake(db, gh, None)
    assert len(_warnings(db)) == 1
