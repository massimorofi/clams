"""The improvement proposal queue exposed over the API.

Seeds proposals through ``repo_improvements`` and drives the two routes the
control plane needs: listing the queue and recording accept/refuse decisions.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app, repo_improvements
from clams.config import Settings
from clams.db import connect, migrate, repo_learnings

TOKEN = "test-token"


@pytest.fixture()
def app_db(tmp_path):
    path = str(tmp_path / "improvements.db")
    conn = connect(path)
    migrate(conn)
    yield conn, path
    conn.close()


@pytest.fixture()
def client(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(s)
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        yield c, conn


def _seed(conn, *specs):
    """Queue proposals through repo_improvements: (target, kind, title)."""
    repo_improvements.ensure_schema(conn)
    ids = []
    for index, (target, kind, title) in enumerate(specs, start=1):
        ids.append(repo_improvements.insert_proposal(
            conn, title, kind, target, source="test",
            fingerprint=f"fp-{target}-{kind}-{title}",
            detail=f"why {title!r} is worth doing",
            created_at=f"2026-01-0{index}T00:00:00.000Z"))
    return ids


# ------------------------------------------------------------------- listing
def test_list_returns_queue_fields_newest_first(client):
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Tighten briefs"),
                ("o/r", "config", "Raise max wall"))

    body = c.get("/api/improvements").json()

    assert {row["id"] for row in body} == set(ids)
    for row in body:
        assert {"id", "target", "kind", "title", "status"} <= set(row)
        assert row["status"] == "pending"
    by_id = {row["id"]: row for row in body}
    assert by_id[ids[0]]["title"] == "Tighten briefs"
    assert by_id[ids[0]]["kind"] == "prompt"
    assert by_id[ids[1]]["target"] == "o/r"
    # newest first: the later created_at sorts ahead
    assert [row["id"] for row in body] == [ids[1], ids[0]]


def test_status_filter_defaults_to_pending(client):
    c, conn = client
    pending = _seed(conn, ("o/r", "prompt", "Keep me"))
    accepted = _seed(conn, ("o/r", "config", "Already decided"))
    repo_improvements.mark_accepted(conn, [accepted[0]])

    default = c.get("/api/improvements").json()
    assert [row["id"] for row in default] == pending

    assert [row["id"] for row in c.get("/api/improvements?status=pending")
            .json()] == pending

    accepted_only = c.get("/api/improvements?status=accepted").json()
    assert [row["id"] for row in accepted_only] == [accepted[0]]

    everything = c.get("/api/improvements?status=all").json()
    assert {row["id"] for row in everything} == set(pending) | {accepted[0]}


def test_list_requires_auth(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as anon:
        assert anon.get("/api/improvements").status_code == 401


# ----------------------------------------------------------------- decisions
def test_accept_marks_status_accepted(client):
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Keep"), ("o/r", "config", "Also keep"))

    r = c.post("/api/improvements/decisions",
               json={"ids": [ids[0]], "decision": "accept"})
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] == 1
    assert body["refused"] == 0
    assert body["changed_ids"] == [ids[0]]

    listed = {row["id"]: row for row in c.get("/api/improvements?status=all")
              .json()}
    assert listed[ids[0]]["status"] == "accepted"
    assert listed[ids[1]]["status"] == "pending"
    # the accepted row is out of the default (pending) queue
    assert [row["id"] for row in c.get("/api/improvements").json()] == [ids[1]]


def test_refuse_removes_the_proposals(client):
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Drop"), ("o/r", "config", "Keep"))

    r = c.post("/api/improvements/decisions",
               json={"ids": [ids[0]], "decision": "refuse"})
    assert r.status_code == 200
    assert r.json()["refused"] == 1

    assert [row["id"] for row in c.get("/api/improvements").json()] == [ids[1]]
    assert repo_improvements.get_proposal(conn, ids[0]) is None


def test_decision_reports_missing_ids(client):
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Only one"))

    body = c.post("/api/improvements/decisions",
                  json={"ids": [ids[0], 4242], "decision": "accept"}).json()
    assert body["accepted"] == 1
    assert body["not_found"] == [4242]


def test_unknown_decision_is_rejected_without_mutating(client):
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Untouched"),
                ("o/r", "config", "Also untouched"))
    before = c.get("/api/improvements?status=all").json()

    r = c.post("/api/improvements/decisions",
               json={"ids": ids, "decision": "maybe"})
    assert 400 <= r.status_code < 500

    assert c.get("/api/improvements?status=all").json() == before
    assert all(row["status"] == "pending" for row in
               c.get("/api/improvements?status=all").json())


def test_decision_requires_auth(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as anon:
        r = anon.post("/api/improvements/decisions",
                      json={"ids": [1], "decision": "accept"})
        assert r.status_code == 401


# ------------------------------------------------- Claudio learnings aggregation
def test_improvements_api_aggregates_executor_and_planner_learnings(client):
    """Regression: the improvements data source must aggregate *all* Claudio
    learnings from both agents, not return none (reported case: 6 executor +
    4 planner learnings, listing empty). Every item exposes id, source
    (executor|planner), text and status (pending|done)."""
    c, conn = client
    repo_learnings.ensure_schema(conn)
    for i in range(6):
        repo_learnings.insert_learning(
            conn, "executor", f"executor learning {i}",
            status="pending" if i < 5 else "done",
            created_at=f"2026-02-0{i + 1}T00:00:00.000Z")
    for i in range(4):
        repo_learnings.insert_learning(
            conn, "planner", f"planner learning {i}",
            status="pending" if i < 3 else "done",
            created_at=f"2026-02-1{i}T00:00:00.000Z")

    body = c.get("/api/improvements?status=all").json()
    assert len(body) == 10
    assert sum(1 for row in body if row["source"] == "executor") == 6
    assert sum(1 for row in body if row["source"] == "planner") == 4
    for row in body:
        assert {"id", "source", "text", "status"} <= set(row)
        assert row["source"] in ("executor", "planner")
        assert row["status"] in ("pending", "done")
        assert row["text"]

    # the default (pending) view keeps the status filter meaningful
    pending_only = c.get("/api/improvements").json()
    assert len(pending_only) == 8
    assert all(row["status"] == "pending" for row in pending_only)


# -------------------------------------------------------------- UI refresh
def test_decision_appends_a_domain_event(client):
    """The SSE stream tails ``events``: a decision must publish one."""
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Emit me"))

    before = conn.execute("SELECT COUNT(*) n FROM events").fetchone()["n"]
    r = c.post("/api/improvements/decisions",
               json={"ids": ids, "decision": "accept"}).json()

    rows = conn.execute("SELECT * FROM events ORDER BY event_id").fetchall()
    assert len(rows) == before + 1
    event = rows[-1]
    assert event["scope"] == "improvement"
    assert str(ids[0]) in event["ref"]
    assert "accept" in event["message"]
    assert r["event_id"] == event["event_id"]


# ------------------------------------------------------- posted-records mode
def test_analyze_posted_records_compacts_without_touching_store(client):
    """``{"improvements": [...]}`` wins over the stored queue: the posted
    records are grouped and returned, the store is neither read nor written."""
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Tighten briefs"))

    r = c.post("/api/improvements/analyze", json={"improvements": [
        {"id": "9001", "target": "clams", "kind": "enhancement",
         "title": "Add a health endpoint to the planner API",
         "detail": "The planner API has no health endpoint, so nothing can "
                   "probe it."},
        {"id": "9002", "target": "clams", "kind": "enhancement",
         "title": "Expose a health endpoint on the planner API",
         "detail": "Add a health endpoint to the planner API so the "
                   "orchestrator can probe the planner."},
    ]}).json()

    assert r["scanned"] == 2 and r["merges"] == 1
    assert len(r["improvements"]) == 1
    assert r["improvements"][0]["source_ids"] == ["9001", "9002"]
    # the stored queue is untouched: same rows, nothing absorbed
    body = c.get("/api/improvements").json()
    assert {row["id"] for row in body} == set(ids)
    assert all(not row.get("superseded_by") for row in body)


def test_analyze_malformed_json_body_is_400(client):
    c, _ = client
    r = c.post("/api/improvements/analyze", content="{not json",
               headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert "invalid JSON body" in r.json()["error"]


def test_analyze_empty_improvements_list_is_not_a_store_scan(client):
    """``{"improvements": []}`` is an explicit empty posted set, not 'no
    body': the answer is an empty compaction, not the stored queue."""
    c, conn = client
    _seed(conn, ("o/r", "prompt", "Tighten briefs"))
    r = c.post("/api/improvements/analyze", json={"improvements": []}).json()
    assert r["improvements"] == [] and r["scanned"] == 0
