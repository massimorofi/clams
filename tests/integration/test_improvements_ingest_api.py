"""The ingest sync feeding the improvements API, end to end.

The listing precondition is created *only* by :func:`clams.improvements.ingest.sync_learnings`:
the ingest ``client_factory`` is stubbed to return 6 executor + 4 planner
learnings, the sync runs against the test DB, and ``GET /api/improvements``
must then list all 10 with the right ``source`` and ``status=pending``. No
hand-seeded repo call fills the queue — if the sync does not create the rows,
the listing is empty and these tests fail.

On top of the listing, the two sync guarantees are asserted through the API:
a re-sync never changes the listed count (dedupe on
``(source, external_id)``), and the action flow (``POST /api/improvements/actions``)
flips a learning to ``done`` and survives any later re-sync without being
resurrected as ``pending`` (Claudio's learning API is read-only, so ``done``
lives only in Clams' table).
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate, repo_learnings
from clams.improvements import actions, ingest

TOKEN = "test-token"


class StubClient:
    """Stands in for a ClaudioClient: returns a fixed learning feed."""

    def __init__(self, items=None):
        self.items = list(items or [])
        self.calls = 0

    def learning(self, limit=200):
        self.calls += 1
        return list(self.items)


class FakeGitHub:
    """Stands in for the GitHub client the action flow needs."""

    def __init__(self):
        self.issues: list[dict] = []
        self.files: list[dict] = []

    def create_issue(self, repo, title, body, labels):
        self.issues.append({"repo": repo, "title": title, "body": body,
                            "labels": list(labels)})
        number = len(self.issues) + 40
        return {"number": number,
                "html_url": f"https://github.com/{repo}/issues/{number}"}

    def create_file(self, repo, path, content, message, branch=None):
        self.files.append({"repo": repo, "path": path, "content": content,
                           "message": message})
        return {"content": {"sha": "blob-sha"},
                "commit": {"sha": "commit-sha",
                           "html_url": f"https://github.com/{repo}/commit/commit-sha"}}


def _items(prefix: str, n: int) -> list[dict]:
    """n upstream learnings shaped like GET /api/v1/learning items."""
    return [
        {"id": f"{prefix}-{i}", "title": f"{prefix} learning {i}",
         "created_at": f"2026-11-{i:02d}T10:00:00.000Z",
         "root_cause": "", "fix_applied": ""}
        for i in range(1, n + 1)
    ]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Migrated DB + stubbed ingest feed + stubbed GitHub + authenticated API."""
    path = str(tmp_path / "ingest-api.db")
    conn = connect(path)
    migrate(conn)
    repo_learnings.ensure_schema(conn)

    executor = StubClient(_items("exec", 6))
    planner = StubClient(_items("plan", 4))
    monkeypatch.setattr(ingest, "client_factory",
                        lambda settings: {"executor": executor,
                                          "planner": planner})
    fake_gh = FakeGitHub()
    monkeypatch.setattr(actions, "client_factory", lambda settings: fake_gh)

    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(settings)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield {"client": client, "conn": conn, "settings": settings,
               "executor": executor, "planner": planner, "gh": fake_gh}
    conn.close()


def _sync(env) -> dict:
    """One ingest pass through the stubbed factory, against the test DB."""
    clients = ingest.build_clients(env["settings"])
    return ingest.sync_learnings(env["conn"], clients)


def _listing(env, status: str | None = None) -> list[dict]:
    url = "/api/improvements" if status is None else f"/api/improvements?status={status}"
    return env["client"].get(url).json()


# ------------------------------------------------- listing comes from the sync
def test_sync_creates_the_listed_learnings(env):
    """6 executor + 4 planner learnings arrive via sync alone: the listing
    shows all 10, correctly sourced and pending. Nothing was seeded by hand."""
    assert _listing(env) == []  # the queue is empty until the sync runs

    result = _sync(env)
    assert result["created"] == 10
    assert result["duplicates"] == 0
    assert result["errors"] == {}
    assert env["executor"].calls == 1 and env["planner"].calls == 1

    body = _listing(env)
    assert len(body) == 10
    assert sum(1 for row in body if row["source"] == "executor") == 6
    assert sum(1 for row in body if row["source"] == "planner") == 4
    for row in body:
        assert {"id", "source", "text", "status"} <= set(row)
        assert row["status"] == "pending"
        assert row["text"]

    texts = {row["text"] for row in body}
    assert "exec learning 1" in texts and "plan learning 4" in texts
    # the Claudio id is stored as the dedupe key
    external = {(row["source"], row["external_id"]) for row in body}
    assert ("executor", "exec-1") in external
    assert ("planner", "plan-4") in external


# ------------------------------------------------------- idempotent re-sync
def test_resync_does_not_change_the_listed_count(env):
    _sync(env)
    assert len(_listing(env)) == 10

    second = _sync(env)
    assert second["created"] == 0
    assert second["duplicates"] == 10
    assert second["errors"] == {}

    assert len(_listing(env)) == 10
    assert len(_listing(env, "all")) == 10


# ------------------------------------- action -> done, never resurrected
def test_action_flips_done_and_resync_does_not_resurrect(env):
    _sync(env)
    pending = {row["id"]: row for row in _listing(env)}
    assert len(pending) == 10
    target = next(row for row in pending.values()
                  if row["source"] == "executor")

    r = env["client"].post("/api/improvements/actions",
                           json={"id": target["id"], "action": "create_issue",
                                 "project": "Claudio"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"
    assert repo_learnings.get_learning(env["conn"], target["id"])["status"] == "done"
    assert len(env["gh"].issues) == 1

    # done leaves the pending listing
    after = _listing(env)
    assert len(after) == 9
    assert target["id"] not in {row["id"] for row in after}

    # a re-sync must not resurrect the actioned learning as pending
    third = _sync(env)
    assert third["created"] == 0
    assert third["duplicates"] == 10

    assert len(_listing(env)) == 9
    assert target["id"] not in {row["id"] for row in _listing(env)}
    everything = {row["id"]: row["status"] for row in _listing(env, "all")}
    assert len(everything) == 10
    assert everything[target["id"]] == "done"
