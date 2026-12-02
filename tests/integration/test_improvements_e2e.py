"""End-to-end self-improvement loop, driven in-process.

Chain under test (no network, no GitHub):

    terminated workflow
        -> analyzer turns postmortem + feedback into proposals   (pending)
        -> operator decides through the HTTP API                 (accept/refuse)
        -> ``file_improvements`` enqueues a ``gh_issue`` outbox row
        -> the outbox relay "creates" the issue and the proposal becomes 'filed'
        -> the refused proposal is gone

The Claudio agent and the GitHub client are the only stubs: everything else is
the real analyzer, the real FastAPI routes, the real planner command dispatch and
the real outbox relay.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate
from clams.db import repo_improvements, repo_projects, repo_workflows
from clams.improvements import analyzer
from clams.outbox import OutboxRelay
from clams.planner import improvements_command
from clams.planner.commands import drain_commands

TOKEN = "test-token"

PROPOSALS = [
    {"target": "clams", "kind": "enhancement",
     "title": "Retry the evidence gate on a transient DB lock",
     "detail": "The gate died on 'database is locked'; a short retry would have "
               "passed. Seen twice in this workflow."},
    {"target": "claudio", "kind": "bugfix",
     "title": "Stop summarising truncated tool output as success",
     "detail": "The agent reported a passing check from output that had been "
               "cut off mid-response."},
]


class FakeClaudio:
    """Stands in for the planner agent: returns the proposal JSON."""

    def __init__(self, payload):
        self.payload = payload
        self.prompts: list[str] = []

    def chat(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return self.payload


class FakeGh:
    """Stands in for the GitHub client; records what was created."""

    def __init__(self):
        self.created: list[dict] = []

    def create_issue(self, repo, title, body="", labels=None):
        self.created.append({"repo": repo, "title": title, "body": body,
                             "labels": list(labels or [])})
        return {"number": 4321,
                "html_url": f"https://github.com/{repo}/issues/4321"}


class FakeBus:
    """The relay only needs a bus for ``bus_publish`` rows."""

    def publish(self, *args, **kwargs):  # pragma: no cover - never called
        raise AssertionError("no bus_publish row expected in this test")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A migrated DB, a terminal workflow, and the analysis flag switched on."""
    path = str(tmp_path / "e2e.db")
    conn = connect(path)
    migrate(conn)

    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN,
                        improvements_analysis_enabled=True)

    fake = FakeClaudio(json.dumps(PROPOSALS))
    monkeypatch.setattr(analyzer, "client_factory", lambda s: fake)

    workflow_id = repo_workflows.create_workflow(
        conn, repo_projects.upsert_project(conn, "o/r"), "adhoc",
        "Ship the evidence gate")
    conn.execute("UPDATE workflows SET status='done' WHERE workflow_id=?",
                 (workflow_id,))
    conn.commit()

    client = TestClient(create_app(settings))
    client.headers["Authorization"] = f"Bearer {TOKEN}"

    yield conn, settings, client, workflow_id, fake
    conn.close()


def _queue(client, status="pending"):
    return client.get(f"/api/improvements?status={status}").json()


def _outbox_rows(conn, kind="gh_issue"):
    return conn.execute("SELECT * FROM outbox WHERE kind=?", (kind,)).fetchall()


# ------------------------------------------------------- workflow -> proposals
def test_terminal_workflow_creates_proposals(env):
    conn, settings, client, workflow_id, _ = env

    result = analyzer.analyze_on_terminal(conn, workflow_id, settings)

    assert not getattr(result, "error", "")
    rows = _queue(client)
    assert len(rows) == 2
    assert {r["target"] for r in rows} == {"clams", "claudio"}
    assert {r["kind"] for r in rows} == {"enhancement", "bugfix"}
    for row in rows:
        assert row["status"] == "pending"
        assert row["title"] and row["detail"]
        assert row["source"] == analyzer.SOURCE
        assert row["workflow_id"] == workflow_id


def test_analysis_is_dark_unless_the_flag_is_on(env):
    conn, settings, client, workflow_id, _ = env
    settings.improvements_analysis_enabled = False

    assert analyzer.analyze_on_terminal(conn, workflow_id, settings) is None
    assert _queue(client) == []


# ------------------------------------------------------------- the whole chain
def test_accept_files_an_issue_and_refuse_deletes(env):
    conn, settings, client, workflow_id, _ = env
    analyzer.analyze_on_terminal(conn, workflow_id, settings)

    pending = {row["title"]: row for row in _queue(client)}
    accepted_id = pending[PROPOSALS[0]["title"]]["id"]
    refused_id = pending[PROPOSALS[1]["title"]]["id"]

    # --- the operator decides in the UI, i.e. through the API
    ok = client.post("/api/improvements/decisions",
                     json={"ids": [accepted_id], "decision": "accept"})
    assert ok.status_code == 200 and ok.json()["accepted"] == 1

    no = client.post("/api/improvements/decisions",
                     json={"ids": [refused_id], "decision": "refuse"})
    assert no.status_code == 200 and no.json()["refused"] == 1

    assert repo_improvements.get_proposal(conn, refused_id) is None
    assert repo_improvements.get_proposal(conn, accepted_id)["status"] == "accepted"
    # the actionable queue is now empty; the accepted row is still listed
    assert _queue(client) == []
    assert [r["id"] for r in _queue(client, "all")] == [accepted_id]

    # --- the planner turns the decision into GitHub work
    improvements_command.schedule(conn)
    assert drain_commands(conn) == 1

    rows = _outbox_rows(conn)
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["proposal_id"] == accepted_id
    assert payload["repo"] == improvements_command.REPO_FOR_TARGET["clams"]
    assert payload["labels"] == [improvements_command.LABEL]
    assert PROPOSALS[0]["detail"] in payload["body"]
    # the refused proposal never became GitHub work
    assert all(p["proposal_id"] != refused_id for p in [payload])

    # --- the relay creates the issue and only then marks the proposal filed
    gh = FakeGh()
    relay = OutboxRelay(FakeBus(), gh_client=gh,
                        on_issue_created=improvements_command.on_issue_created)
    assert relay.relay_once(conn)["sent"] == 1
    conn.commit()

    assert len(gh.created) == 1
    assert gh.created[0]["title"] == PROPOSALS[0]["title"]

    filed = repo_improvements.get_proposal(conn, accepted_id)
    assert filed["status"] == "filed"
    assert filed["issue_url"] == "https://github.com/massimorofi/clams/issues/4321"
    assert _outbox_rows(conn)[0]["status"] == "sent"
    assert repo_improvements.get_proposal(conn, refused_id) is None

    # --- idempotent: a second cycle must not re-file an already filed proposal
    improvements_command.schedule(conn)
    drain_commands(conn)
    relay.relay_once(conn)
    conn.commit()
    assert len(gh.created) == 1
    assert len(_outbox_rows(conn)) == 1
    assert repo_improvements.get_proposal(conn, accepted_id)["status"] == "filed"
