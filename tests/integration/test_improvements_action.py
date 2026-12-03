"""The improvement *action* flow over HTTP.

Drives ``POST /api/improvements/actions`` end to end: a pending Claudio
learning (the aggregated improvements model) is actioned with ``create_skill``
or ``create_issue`` against either GitHub project, the external call is made
through a stubbed GitHub client, and only then does the learning become
``done`` — which takes it out of the pending listing.
"""
from __future__ import annotations

import base64
import json

import pytest
import httpx
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate, repo_learnings
from clams.improvements import actions

TOKEN = "test-token"

#: project (as the caller spells it) -> the repository it must hit.
REPO_FOR_PROJECT = {"Claudio": "massimorofi/claudio",
                    "Clams": "massimorofi/clams"}

COMBINATIONS = [(action, project) for action in ("create_skill", "create_issue")
                for project in ("Claudio", "Clams")]


class FakeGitHub:
    """Stands in for :class:`clams.github.client.GitHubClient`.

    Records every "network" call so a test can assert what was created, and
    raises ``fail_with`` instead when the test wants a delivery failure.
    """

    def __init__(self, fail_with: Exception | None = None):
        self.issues: list[dict] = []
        self.files: list[dict] = []
        self.fail_with = fail_with

    def create_issue(self, repo, title, body, labels):
        if self.fail_with is not None:
            raise self.fail_with
        self.issues.append({"repo": repo, "title": title, "body": body,
                            "labels": list(labels)})
        number = len(self.issues) + 40
        return {"number": number,
                "html_url": f"https://github.com/{repo}/issues/{number}"}

    def create_file(self, repo, path, content, message, branch=None):
        if self.fail_with is not None:
            raise self.fail_with
        self.files.append({"repo": repo, "path": path, "content": content,
                           "message": message})
        return {"content": {"sha": "blob-sha"},
                "commit": {"sha": "commit-sha",
                           "html_url": f"https://github.com/{repo}/commit/commit-sha"}}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Migrated DB, one stubbed GitHub client, and an authenticated client."""
    path = str(tmp_path / "actions.db")
    conn = connect(path)
    migrate(conn)
    repo_learnings.ensure_schema(conn)

    fake = FakeGitHub()
    monkeypatch.setattr(actions, "client_factory", lambda settings: fake)

    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(settings)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield client, conn, fake
    conn.close()


def _seed(conn, text="Always re-run the failing test before reporting success",
          status="pending", source="executor", created_at="2026-03-01T00:00:00.000Z"):
    return repo_learnings.insert_learning(conn, source, text, status=status,
                                          created_at=created_at)


def _pending_ids(client):
    return [row["id"] for row in client.get("/api/improvements").json()]


# ------------------------------------------------- (a) action -> done, all combos
@pytest.mark.parametrize("action, project", COMBINATIONS)
def test_improvements_action_transitions_pending_to_done(env, action, project):
    """Every (action, project) combination closes the improvement in Claudio."""
    client, conn, fake = env
    learning_id = _seed(conn)

    r = client.post("/api/improvements/actions",
                    json={"id": learning_id, "action": action,
                          "project": project})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "done"
    assert body["action"] == action
    assert body["project"] == project
    assert body["repo"] == REPO_FOR_PROJECT[project]

    # the artifact really was created, in the requested project
    if action == "create_skill":
        assert len(fake.files) == 1
        assert fake.files[0]["repo"] == REPO_FOR_PROJECT[project]
        assert fake.files[0]["path"].startswith("skills/")
        assert fake.files[0]["path"].endswith("/SKILL.md")
        assert "re-run the failing test" in fake.files[0]["content"]
    else:
        assert len(fake.issues) == 1
        assert fake.issues[0]["repo"] == REPO_FOR_PROJECT[project]
        assert "self-improvement" in fake.issues[0]["labels"]
        assert "re-run the failing test" in fake.issues[0]["title"]

    # ...and only then was the improvement marked done in Claudio
    assert repo_learnings.get_learning(conn, learning_id)["status"] == "done"


def test_improvements_action_covers_both_actions_and_both_projects(env):
    """The literal criterion: create_skill and create_issue, against Claudio
    and against Clams, each transition a pending improvement to done."""
    client, conn, fake = env
    closed = []
    for index, (action, project) in enumerate(COMBINATIONS, start=1):
        learning_id = _seed(conn, text=f"Learning number {index}",
                            created_at=f"2026-03-0{index}T00:00:00.000Z")
        r = client.post("/api/improvements/actions",
                        json={"id": learning_id, "action": action,
                              "project": project})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "done"
        assert repo_learnings.get_learning(conn, learning_id)["status"] == "done"
        closed.append(learning_id)

    assert len(fake.files) == 2 and len(fake.issues) == 2
    assert {row["repo"] for row in fake.files} == set(REPO_FOR_PROJECT.values())
    assert {row["repo"] for row in fake.issues} == set(REPO_FOR_PROJECT.values())
    # none of them is pending any more
    assert not (set(closed) & set(_pending_ids(client)))


# ------------------------------------------- (b) done leaves the pending listing
def test_improvements_action_done_excluded_from_pending_listing(env):
    client, conn, _ = env
    kept = _seed(conn, text="Keep me pending", created_at="2026-03-01T00:00:00.000Z")
    actioned = _seed(conn, text="Action me", created_at="2026-03-02T00:00:00.000Z")
    already = _seed(conn, text="Already done", status="done",
                    created_at="2026-03-03T00:00:00.000Z")

    assert set(_pending_ids(client)) == {kept, actioned}

    r = client.post("/api/improvements/actions",
                    json={"id": actioned, "action": "create_issue",
                          "project": "Clams"})
    assert r.status_code == 200

    assert _pending_ids(client) == [kept]
    everything = {row["id"]: row["status"]
                  for row in client.get("/api/improvements?status=all").json()}
    assert everything[actioned] == "done"
    assert everything[already] == "done"
    assert everything[kept] == "pending"


# --------------------------------------------------------- failure keeps pending
def test_improvements_action_failure_leaves_improvement_pending(tmp_path,
                                                                monkeypatch):
    """A failed creation must not close the improvement: the operator retries."""
    path = str(tmp_path / "actions-fail.db")
    conn = connect(path)
    migrate(conn)
    repo_learnings.ensure_schema(conn)
    fake = FakeGitHub(fail_with=RuntimeError("github is unhappy"))
    monkeypatch.setattr(actions, "client_factory", lambda settings: fake)
    app = create_app(Settings(_env_file=None, db_path=path, api_token=TOKEN))

    learning_id = _seed(conn)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        r = client.post("/api/improvements/actions",
                        json={"id": learning_id, "action": "create_skill",
                              "project": "Claudio"})
        assert r.status_code == 502
        assert "github is unhappy" in r.json()["error"]
        assert learning_id in _pending_ids(client)
    assert repo_learnings.get_learning(conn, learning_id)["status"] == "pending"
    conn.close()


def test_improvements_action_without_a_client_is_not_silently_done(tmp_path,
                                                                   monkeypatch):
    path = str(tmp_path / "actions-noclient.db")
    conn = connect(path)
    migrate(conn)
    repo_learnings.ensure_schema(conn)
    monkeypatch.setattr(actions, "client_factory", lambda settings: None)
    app = create_app(Settings(_env_file=None, db_path=path, api_token=TOKEN))

    learning_id = _seed(conn)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        r = client.post("/api/improvements/actions",
                        json={"id": learning_id, "action": "create_issue",
                              "project": "Claudio"})
        assert r.status_code == 503
        assert repo_learnings.get_learning(conn, learning_id)["status"] == "pending"
    conn.close()


def test_improvements_action_over_the_real_github_client(tmp_path, monkeypatch):
    """Not just the stub: the real :class:`GitHubClient` drives both actions,
    with its httpx transport replaced so nothing leaves the process."""
    from clams.github.client import GitHubClient

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append({"method": request.method, "path": path,
                     "body": request.content.decode("utf-8")})
        if path.endswith("/contents/skills/act-on-it/SKILL.md"):
            return httpx.Response(201, json={"content": {"sha": "blob"},
                                             "commit": {"sha": "commit"}})
        if path.endswith("/issues"):
            return httpx.Response(201, json={"number": 7,
                                             "html_url": "https://gh/i/7"})
        return httpx.Response(404, json={"message": "Not Found"})

    gh = GitHubClient("tok", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(actions, "client_factory", lambda settings: gh)

    path = str(tmp_path / "actions-real.db")
    conn = connect(path)
    migrate(conn)
    repo_learnings.ensure_schema(conn)
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)

    skill_id = _seed(conn, text="Act on it", created_at="2026-03-01T00:00:00.000Z")
    issue_id = _seed(conn, text="File it", created_at="2026-03-02T00:00:00.000Z")

    skill = actions.apply_action(conn, settings, skill_id, "create_skill",
                                 "Clams")
    issue = actions.apply_action(conn, settings, issue_id, "create_issue",
                                 "Claudio")

    assert skill["result"]["path"] == "skills/act-on-it/SKILL.md"
    assert issue["result"]["url"] == "https://gh/i/7"
    assert skill["status"] == issue["status"] == "done"
    assert repo_learnings.get_learning(conn, skill_id)["status"] == "done"
    assert repo_learnings.get_learning(conn, issue_id)["status"] == "done"

    skill_call = next(c for c in seen if c["method"] == "PUT")
    assert skill_call["path"] == ("/repos/massimorofi/clams/contents/"
                                  "skills/act-on-it/SKILL.md")
    uploaded = json.loads(skill_call["body"])["content"]
    assert "Act on it" in base64.b64decode(uploaded).decode("utf-8")
    issue_call = next(c for c in seen if c["method"] == "POST")
    assert issue_call["path"] == "/repos/massimorofi/claudio/issues"
    conn.close()


# ------------------------------------------------------------------- validation
def test_improvements_action_rejects_unknown_ids_and_values(env):
    client, conn, fake = env
    learning_id = _seed(conn)

    assert client.post("/api/improvements/actions",
                       json={"id": learning_id, "action": "create_pr",
                             "project": "Claudio"}).status_code == 422
    assert client.post("/api/improvements/actions",
                       json={"id": learning_id, "action": "create_issue",
                             "project": "Nebula"}).status_code == 422
    assert client.post("/api/improvements/actions",
                       json={"id": 9999, "action": "create_issue",
                             "project": "Claudio"}).status_code == 404
    # nothing was created, nothing changed
    assert fake.files == [] and fake.issues == []
    assert repo_learnings.get_learning(conn, learning_id)["status"] == "pending"


def test_improvements_action_is_idempotent_on_a_done_improvement(env):
    client, conn, fake = env
    learning_id = _seed(conn)

    assert client.post("/api/improvements/actions",
                       json={"id": learning_id, "action": "create_issue",
                             "project": "Claudio"}).status_code == 200
    repeat = client.post("/api/improvements/actions",
                         json={"id": learning_id, "action": "create_issue",
                               "project": "Claudio"})
    assert repeat.status_code == 409
    assert len(fake.issues) == 1


def test_improvements_action_accepts_project_names_case_insensitively(env):
    client, conn, fake = env
    learning_id = _seed(conn)
    r = client.post("/api/improvements/actions",
                    json={"id": learning_id, "action": "create_skill",
                          "project": " CLAUDIO "})
    assert r.status_code == 200
    assert fake.files[0]["repo"] == REPO_FOR_PROJECT["Claudio"]


# ------------------------------------------------------------------- events/auth
def test_improvements_action_appends_a_domain_event(env):
    """The SSE stream tails ``events``: an action must publish one."""
    client, conn, _ = env
    learning_id = _seed(conn)

    before = conn.execute("SELECT COUNT(*) n FROM events").fetchone()["n"]
    r = client.post("/api/improvements/actions",
                    json={"id": learning_id, "action": "create_issue",
                          "project": "Clams"})
    rows = conn.execute("SELECT * FROM events ORDER BY event_id").fetchall()
    assert len(rows) == before + 1
    assert rows[-1]["scope"] == "improvement"
    assert str(learning_id) in rows[-1]["ref"]
    assert r.json()["event_id"] == rows[-1]["event_id"]


def test_improvements_action_requires_auth(tmp_path):
    path = str(tmp_path / "actions-auth.db")
    conn = connect(path)
    migrate(conn)
    conn.close()
    app = create_app(Settings(_env_file=None, db_path=path, api_token=TOKEN))
    with TestClient(app) as anon:
        r = anon.post("/api/improvements/actions",
                      json={"id": 1, "action": "create_issue",
                            "project": "Claudio"})
        assert r.status_code == 401


# ------------------------------------------------------- dismiss (bulk refuse)
def test_improvements_dismiss_marks_done_without_github(env):
    """dismiss closes a learning out with no GitHub call and no project."""
    client, conn, fake = env
    learning_id = _seed(conn)

    r = client.post("/api/improvements/actions",
                    json={"id": learning_id, "action": "dismiss"})
    assert r.status_code == 200
    body = r.json()
    assert body["action"] == "dismiss"
    assert body["status"] == "done"
    assert body["result"] == {"dismissed": True}
    assert fake.issues == [] and fake.files == []

    row = repo_learnings.get_learning(conn, learning_id)
    assert row["status"] == "done"
    assert learning_id not in _pending_ids(client)


def test_improvements_dismiss_already_done_is_409(env):
    client, conn, _fake = env
    learning_id = _seed(conn, status="done")
    r = client.post("/api/improvements/actions",
                    json={"id": learning_id, "action": "dismiss"})
    assert r.status_code == 409


def test_improvements_dismiss_unknown_is_404(env):
    client, _conn, _fake = env
    r = client.post("/api/improvements/actions",
                    json={"id": 9999, "action": "dismiss"})
    assert r.status_code == 404
