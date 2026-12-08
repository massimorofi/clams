"""Registration-time validation of GitHub projects (config_patch path).

Every GitHub call is stubbed through an injectable httpx transport — no test
touches the network. The checks: the repo must answer GET /repos/{repo} with
200 (404 = not found, 401/403 = inaccessible), the gh_project_node_id must
resolve to a ProjectV2, and that project's Status field must carry all five
expected options. A rejected registration names the repo and the failure and
leaves the projects table untouched.
"""
from __future__ import annotations

import json

import httpx
import pytest

from clams.db import repo_commands, repo_projects
from clams.github.client import GitHubClient
from clams.planner.commands import drain_commands
from clams.project_registration import (EXPECTED_STATUS_OPTIONS,
                                        ProjectRegistrationError,
                                        register_project,
                                        validate_project_registration)

REPO = "o/r"
NODE_ID = "PVT_1"


def _status_node(option_names, *, field_id="PVTSSF_1", typename="ProjectV2",
                 node_id=NODE_ID):
    """A GraphQL `node` payload for a ProjectV2 with a Status single-select."""
    fields = []
    if option_names is not None:
        fields.append({
            "id": field_id, "name": "Status",
            "options": [{"id": f"opt-{n.lower().replace(' ', '-')}",
                         "name": n} for n in option_names]})
    return {"__typename": typename, "id": node_id,
            "fields": {"nodes": fields}}


def make_gh(*, repo_status=200, project_node=None, seen=None):
    """GitHubClient on a MockTransport: stubs GET /repos/{repo} and the
    Projects GraphQL API without network access."""
    def handler(req):
        if seen is not None:
            seen.append(req)
        if req.url.path.startswith("/repos/"):
            if repo_status == 200:
                return httpx.Response(200, json={"full_name": REPO, "id": 1})
            return httpx.Response(repo_status,
                                  json={"message": "gone",
                                        "documentation_url": "docs"})
        body = json.loads(req.content)
        assert "node(id: $id)" in body["query"]
        return httpx.Response(200, json={"data": {"node": project_node}})
    return GitHubClient("clams-token", transport=httpx.MockTransport(handler))


VALID_NODE = _status_node(list(EXPECTED_STATUS_OPTIONS))


def _register_command(db, gh, *, repo=REPO, node_id=NODE_ID):
    cid = repo_commands.insert_command(
        db, "config_patch",
        {"projects": [{"repo": repo, "gh_project_node_id": node_id}]}, "op")
    drain_commands(db, gh_client=gh)
    return repo_commands.get(db, cid)


def _error_of(row):
    return json.loads(row["result"])["error"]


# ------------------------------------------------------- command-level (config_patch)

def test_nonexistent_repo_404_rejected_naming_repo(db):
    row = _register_command(db, make_gh(repo_status=404))
    assert row["status"] == "rejected"
    err = _error_of(row)
    assert REPO in err and "not found" in err and "404" in err
    # rejected before any DB write
    assert repo_projects.get_project(db, REPO) is None


def test_inaccessible_repo_403_rejected(db):
    row = _register_command(db, make_gh(repo_status=403))
    assert row["status"] == "rejected"
    err = _error_of(row)
    assert REPO in err and "not accessible" in err and "403" in err
    assert repo_projects.get_project(db, REPO) is None


def test_inaccessible_repo_401_rejected(db):
    row = _register_command(db, make_gh(repo_status=401))
    assert row["status"] == "rejected"
    err = _error_of(row)
    assert REPO in err and "not accessible" in err and "401" in err


def test_node_id_not_projectv2_rejected(db):
    # the node resolves, but it is not a ProjectV2
    row = _register_command(
        db, make_gh(project_node=_status_node(
            EXPECTED_STATUS_OPTIONS, typename="Issue")))
    assert row["status"] == "rejected"
    err = _error_of(row)
    assert REPO in err and NODE_ID in err and "ProjectV2" in err
    assert repo_projects.get_project(db, REPO) is None


def test_node_id_unresolvable_rejected(db):
    row = _register_command(db, make_gh(project_node=None))
    assert row["status"] == "rejected"
    err = _error_of(row)
    assert REPO in err and NODE_ID in err and "ProjectV2" in err


def test_projectv2_without_status_field_rejected(db):
    row = _register_command(db, make_gh(project_node=_status_node(None)))
    assert row["status"] == "rejected"
    err = _error_of(row)
    assert REPO in err and "Status" in err
    assert repo_projects.get_project(db, REPO) is None


def test_status_field_missing_option_rejected_naming_option(db):
    incomplete = [o for o in EXPECTED_STATUS_OPTIONS if o != "In review"]
    row = _register_command(
        db, make_gh(project_node=_status_node(incomplete)))
    assert row["status"] == "rejected"
    err = _error_of(row)
    assert REPO in err and "In review" in err
    assert repo_projects.get_project(db, REPO) is None


def test_fully_valid_registration_accepted(db):
    seen = []
    gh = make_gh(project_node=VALID_NODE, seen=seen)
    row = _register_command(db, gh)
    assert row["status"] == "applied", row["result"]
    # the validator really called GET /repos/{repo} with the Clams token
    repo_gets = [r for r in seen if r.url.path == f"/repos/{REPO}"]
    assert repo_gets and repo_gets[0].headers["Authorization"] == \
        "Bearer clams-token"
    p = repo_projects.get_project(db, REPO)
    assert p is not None
    assert p["gh_project_node_id"] == NODE_ID
    assert p["status_field_id"] == "PVTSSF_1"
    assert p["ready_option_id"] == "opt-ready"


def test_second_invalid_project_blocks_whole_patch(db):
    # no partial writes: the invalid second entry rejects the patch before
    # the valid first one is stored
    gh_ok_node = VALID_NODE
    calls = {"n": 0}

    def handler(req):
        if req.url.path.startswith("/repos/"):
            return httpx.Response(200, json={"full_name": req.url.path})
        calls["n"] += 1
        node = gh_ok_node if calls["n"] == 1 else _status_node(["Ready"])
        return httpx.Response(200, json={"data": {"node": node}})
    gh = GitHubClient("tok", transport=httpx.MockTransport(handler))
    cid = repo_commands.insert_command(
        db, "config_patch",
        {"projects": [{"repo": "o/first", "gh_project_node_id": NODE_ID},
                      {"repo": "o/second", "gh_project_node_id": NODE_ID}]},
        "op")
    drain_commands(db, gh_client=gh)
    assert repo_commands.get(db, cid)["status"] == "rejected"
    assert repo_projects.get_project(db, "o/first") is None
    assert repo_projects.get_project(db, "o/second") is None


# ------------------------------------------------------------- unit-level checks

def test_check_repo_access_rejects_404():
    with pytest.raises(ProjectRegistrationError) as ei:
        validate_project_registration(make_gh(repo_status=404), REPO, NODE_ID)
    assert REPO in str(ei.value) and "not found" in str(ei.value)


def test_resolve_project_v2_requires_projectv2():
    gh = make_gh(project_node=_status_node(EXPECTED_STATUS_OPTIONS,
                                           typename="DraftIssue"))
    with pytest.raises(ProjectRegistrationError) as ei:
        validate_project_registration(gh, REPO, NODE_ID)
    assert "ProjectV2" in str(ei.value)


def test_check_status_field_names_every_missing_option():
    info = {"status_field_id": "F", "options": {"Backlog": "b"}}
    with pytest.raises(ProjectRegistrationError) as ei:
        from clams.project_registration import check_status_field
        check_status_field(REPO, NODE_ID, info)
    err = str(ei.value)
    for name in EXPECTED_STATUS_OPTIONS:
        if name != "Backlog":
            assert name in err


def test_register_project_writes_nothing_on_failure(db):
    gh = make_gh(repo_status=404)
    with pytest.raises(ProjectRegistrationError):
        register_project(db, REPO, gh=gh, gh_project_node_id=NODE_ID)
    assert repo_projects.get_project(db, REPO) is None


def test_register_project_accepts_valid_board(db):
    gh = make_gh(project_node=VALID_NODE)
    pid = register_project(db, REPO, gh=gh, gh_project_node_id=NODE_ID)
    assert pid > 0
    p = repo_projects.get_project(db, REPO)
    assert p["gh_project_node_id"] == NODE_ID
    assert p["status_field_id"] == "PVTSSF_1"
