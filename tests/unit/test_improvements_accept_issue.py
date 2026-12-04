"""Accepting an improvement suggestion opens a GitHub issue in the right repo.

The accept handler (``POST /api/improvements/decisions`` with
``decision=accept``) must, for each accepted suggestion, open exactly one issue
in the repository that matches the suggestion's type: a Clams-type proposal
(``target="clams"``) files in the Clams repository, a Claudio-type proposal
(``target="claudio"``) in the Claudio repository, with the issue title and body
populated from the accepted suggestion. The GitHub client is the existing one,
injected through ``actions.client_factory`` so no network is touched.

Acceptance is atomic: the issue is created first and the suggestion only
becomes accepted (and leaves the pending listing) once the issue exists; a
simulated GitHub failure answers 502 and leaves the suggestion pending.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app, repo_improvements
from clams.config import Settings
from clams.db import connect, migrate
from clams.improvements import actions

TOKEN = "test-token"

#: target -> the repository an accepted suggestion of that type must open in.
REPO_FOR_TARGET = {"clams": "massimorofi/clams", "claudio": "massimorofi/claudio"}


class RecordingGitHub:
    """Stands in for the GitHub client; records every create_issue call."""

    def __init__(self):
        self.issues: list[dict] = []

    def create_issue(self, repo, title, body, labels):
        number = len(self.issues) + 100
        url = f"https://github.com/{repo}/issues/{number}"
        self.issues.append({"repo": repo, "title": title, "body": body,
                            "labels": list(labels), "html_url": url})
        return {"number": number, "html_url": url}


class FailingGitHub(RecordingGitHub):
    """Simulates a GitHub failure. ``fail_titles=None`` fails every call,
    otherwise only the calls whose issue title is listed."""

    def __init__(self, fail_titles=None):
        super().__init__()
        self.fail_titles = fail_titles
        self.attempts: list[str] = []

    def create_issue(self, repo, title, body, labels):
        self.attempts.append(title)
        if self.fail_titles is None or title in self.fail_titles:
            raise RuntimeError("GitHub is unavailable (simulated 502)")
        return super().create_issue(repo, title, body, labels)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    path = str(tmp_path / "accept-issue.db")
    conn = connect(path)
    migrate(conn)
    fake = RecordingGitHub()
    monkeypatch.setattr(actions, "client_factory", lambda settings: fake)
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(settings)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield {"client": client, "conn": conn, "gh": fake, "settings": settings}
    conn.close()


def _seed(conn, target, title, detail):
    repo_improvements.ensure_schema(conn)
    return repo_improvements.insert_proposal(
        conn, title, "enhancement", target, source="test",
        fingerprint=f"fp-{target}-{title}", detail=detail,
        created_at="2026-04-01T00:00:00.000Z")


def _accept(client, ids):
    r = client.post("/api/improvements/decisions",
                    json={"ids": ids, "decision": "accept"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("target", ["clams", "claudio"])
def test_improvement_accept_opens_exactly_one_issue_in_the_matching_repo(env,
                                                                        target):
    """Accepting one suggestion of each type triggers exactly one issue-creation
    call, in the repository that type routes to, carrying the suggestion."""
    client, conn, gh = env["client"], env["conn"], env["gh"]
    title = f"Improve the {target} evidence gate"
    detail = f"The {target} gate should retry on a transient lock."
    pid = _seed(conn, target, title, detail)

    body = _accept(client, [pid])
    assert body["accepted"] == 1

    # exactly one issue-creation call for the accepted suggestion
    assert len(gh.issues) == 1
    issue = gh.issues[0]
    # routed to the repository this suggestion type maps to
    assert issue["repo"] == REPO_FOR_TARGET[target]
    # title and body populated from the accepted suggestion
    assert issue["title"] == title
    assert detail in issue["body"]
    assert "self-improvement" in issue["labels"]


def test_improvement_accept_clams_and_claudio_route_to_different_repos(env):
    """Accepting one Clams-type and one Claudio-type suggestion opens one issue
    in each repository, each populated from its own suggestion."""
    client, conn, gh = env["client"], env["conn"], env["gh"]
    clams_id = _seed(conn, "clams", "Clams: retry the gate",
                     "The Clams gate died on a database lock.")
    claudio_id = _seed(conn, "claudio", "Claudio: stop truncating output",
                       "The Claudio agent summarised truncated output as success.")

    body = _accept(client, [clams_id, claudio_id])
    assert body["accepted"] == 2

    # exactly one issue per accepted suggestion, two in total
    assert len(gh.issues) == 2
    by_repo = {issue["repo"]: issue for issue in gh.issues}
    assert set(by_repo) == {REPO_FOR_TARGET["clams"], REPO_FOR_TARGET["claudio"]}
    # each landed in the correct repository with its own content
    assert by_repo[REPO_FOR_TARGET["clams"]]["title"] == "Clams: retry the gate"
    assert "database lock" in by_repo[REPO_FOR_TARGET["clams"]]["body"]
    assert (by_repo[REPO_FOR_TARGET["claudio"]]["title"]
            == "Claudio: stop truncating output")
    assert "truncated output" in by_repo[REPO_FOR_TARGET["claudio"]]["body"]


def test_improvement_accept_files_the_proposal_after_creating_the_issue(env):
    """Once the issue exists the accepted proposal is marked filed with its URL."""
    client, conn, gh = env["client"], env["conn"], env["gh"]
    pid = _seed(conn, "clams", "File me", "Because the evidence supports it.")

    _accept(client, [pid])

    proposal = repo_improvements.get_proposal(conn, pid)
    assert proposal["status"] == "filed"
    assert proposal["issue_url"] == gh.issues[0]["html_url"]


def test_improvement_accept_without_a_client_creates_no_issue(tmp_path,
                                                             monkeypatch):
    """No GitHub client configured: the accept still succeeds and files nothing
    (the planner's file_improvements command remains the fallback)."""
    monkeypatch.setattr(actions, "client_factory", lambda settings: None)
    path = str(tmp_path / "accept-noclient.db")
    conn = connect(path)
    migrate(conn)
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    pid = _seed(conn, "clams", "No client here", "Still accepted.")
    with TestClient(create_app(settings)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        body = _accept(client, [pid])
    assert body["accepted"] == 1
    assert body["filed"] == []
    assert repo_improvements.get_proposal(conn, pid)["status"] == "accepted"
    conn.close()


# ------------------------------------------------------- atomic acceptance

def test_improvement_accept_github_failure_returns_error_and_leaves_pending(
        tmp_path, monkeypatch):
    """A simulated GitHub failure answers 502 and leaves the suggestion
    unaccepted: acceptance is recorded only once the issue actually exists."""
    gh = FailingGitHub()
    path = str(tmp_path / "accept-fail.db")
    conn = connect(path)
    migrate(conn)
    monkeypatch.setattr(actions, "client_factory", lambda settings: gh)
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    pid = _seed(conn, "clams", "Cannot file me", "GitHub is down right now.")

    with TestClient(create_app(settings)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        r = client.post("/api/improvements/decisions",
                        json={"ids": [pid], "decision": "accept"})
        assert r.status_code == 502
        body = r.json()
        assert body["accepted"] == 0
        assert body["changed_ids"] == []
        assert [f["id"] for f in body["failed"]] == [pid]
        assert "GitHub is unavailable" in body["error"]
        # unaccepted: still pending and still listed in the actionable queue
        assert repo_improvements.get_proposal(conn, pid)["status"] == "pending"
        assert [row["id"] for row in client.get("/api/improvements").json()] \
            == [pid]

    assert gh.attempts == ["Cannot file me"]
    conn.close()


def test_improvement_accept_success_marks_accepted_and_hides_it(env):
    """The mirror of the failure: once the issue exists the suggestion is
    accepted and leaves the pending listing (the UI hides it)."""
    client, conn = env["client"], env["conn"]
    pid = _seed(conn, "clams", "File me now", "The issue must exist first.")

    r = client.post("/api/improvements/decisions",
                    json={"ids": [pid], "decision": "accept"})
    assert r.status_code == 200
    assert r.json()["accepted"] == 1

    pending = {row["id"] for row in client.get("/api/improvements").json()}
    assert pid not in pending
    all_rows = {row["id"]: row for row in
                client.get("/api/improvements?status=all").json()}
    assert all_rows[pid]["status"] in ("accepted", "filed")


def test_improvement_accept_partial_failure_only_keeps_the_bad_one_pending(
        tmp_path, monkeypatch):
    """One failing creation does not sink the batch: the suggestion whose
    issue was created is accepted and hidden; the failed one answers 502 and
    stays pending for a retry."""
    gh = FailingGitHub(fail_titles={"Broken one"})
    path = str(tmp_path / "accept-partial.db")
    conn = connect(path)
    migrate(conn)
    monkeypatch.setattr(actions, "client_factory", lambda settings: gh)
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    good = _seed(conn, "clams", "Good one", "files fine.")
    bad = _seed(conn, "claudio", "Broken one", "GitHub refuses this one.")

    with TestClient(create_app(settings)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        r = client.post("/api/improvements/decisions",
                        json={"ids": [good, bad], "decision": "accept"})
        assert r.status_code == 502
        body = r.json()
        assert body["accepted"] == 1
        assert body["changed_ids"] == [good]
        assert [f["id"] for f in body["failed"]] == [bad]
        assert repo_improvements.get_proposal(conn, good)["status"] == "filed"
        assert repo_improvements.get_proposal(conn, bad)["status"] == "pending"
        pending = {row["id"] for row in client.get("/api/improvements").json()}
        assert pending == {bad}
    conn.close()


def test_improvement_accept_unknown_target_returns_error_and_leaves_pending(env):
    """With a client configured, a suggestion whose target routes to no
    repository cannot get an issue: the accept answers 502 and the row stays
    pending instead of silently disappearing as accepted."""
    client, conn, gh = env["client"], env["conn"], env["gh"]
    pid = _seed(conn, "o/r", "Nowhere to file", "No repository for this target.")

    r = client.post("/api/improvements/decisions",
                    json={"ids": [pid], "decision": "accept"})
    assert r.status_code == 502
    body = r.json()
    assert body["accepted"] == 0
    assert [f["id"] for f in body["failed"]] == [pid]
    assert gh.issues == []
    assert repo_improvements.get_proposal(conn, pid)["status"] == "pending"
