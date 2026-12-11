"""The improvement proposal queue exposed over the API.

Seeds proposals through ``repo_improvements`` and drives the two routes the
control plane needs: listing the queue and recording accept/refuse decisions.
"""
from __future__ import annotations

import json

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


# ------------------------------------------------------------- analysis lock
def _set_lock(conn, started_at):
    """Stamp the analysis lock the way a running pass would (empty releases)."""
    from clams.db.conn import set_runtime_state
    from clams.api.improvements_api import ANALYSIS_LOCK_KEY
    set_runtime_state(conn, ANALYSIS_LOCK_KEY,
                      json.dumps({"started_at": started_at}) if started_at else "")


def test_analysis_status_reports_idle(client):
    c, _ = client
    body = c.get("/api/improvements/analysis-status").json()
    assert body == {"running": False, "started_at": ""}


def test_analysis_lock_blocks_decisions_actions_and_analyze(client):
    """While a pass runs the queue is frozen for everything that edits it:
    every mutating route answers 409 and names itself as the reason."""
    from clams.api.improvements_api import _utc_now_iso

    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Tighten briefs"))
    _set_lock(conn, _utc_now_iso())

    r = c.post("/api/improvements/decisions",
               json={"ids": ids, "decision": "refuse"})
    assert r.status_code == 409 and r.json()["analysis_running"] is True
    # the SPA's send() surfaces `detail`: the lock reason must reach it
    assert r.json()["detail"] == r.json()["error"]
    r = c.post("/api/improvements/actions",
               json={"id": ids[0], "action": "dismiss"})
    assert r.status_code == 409 and r.json()["analysis_running"] is True
    r = c.post("/api/improvements/analyze", json={})
    assert r.status_code == 409 and r.json()["analysis_running"] is True
    assert c.get("/api/improvements/analysis-status").json()["running"] is True

    # the queue itself is untouched while locked
    assert [row["id"] for row in c.get("/api/improvements").json()] == ids

    _set_lock(conn, "")
    r = c.post("/api/improvements/decisions",
               json={"ids": ids, "decision": "refuse"})
    assert r.status_code == 200 and r.json()["refused"] == 1


def test_stale_analysis_lock_is_ignored(client):
    """A stamp left by a pass whose process died must not lock the queue
    forever: past the staleness horizon the queue reads as free."""
    c, conn = client
    ids = _seed(conn, ("o/r", "prompt", "Tighten briefs"))
    _set_lock(conn, "2020-01-01T00:00:00.000Z")

    assert c.get("/api/improvements/analysis-status").json()["running"] is False
    r = c.post("/api/improvements/decisions",
               json={"ids": ids, "decision": "refuse"})
    assert r.status_code == 200


def test_analyze_store_passes_take_and_release_the_lock(client):
    """A full analyze run holds the lock for its duration and leaves the
    queue free afterwards, even though no planner is configured here."""
    from clams.db.conn import get_runtime_state
    from clams.api.improvements_api import ANALYSIS_LOCK_KEY

    c, conn = client
    _seed(conn, ("o/r", "prompt", "Tighten briefs"),
          ("o/r", "config", "Raise max wall"))
    r = c.post("/api/improvements/analyze", json={})
    assert r.status_code == 200
    assert "consolidation" in r.json()
    assert (get_runtime_state(conn, ANALYSIS_LOCK_KEY) or "") == ""
    assert c.get("/api/improvements/analysis-status").json()["running"] is False


def test_boot_clears_a_leftover_analysis_lock(app_db):
    """A fresh stamp can only belong to a dead process: a new boot clears
    it instead of waiting out the horizon."""
    conn, path = app_db
    _set_lock(conn, "2030-01-01T00:00:00.000Z")

    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        assert c.get("/api/improvements/analysis-status").json() == \
            {"running": False, "started_at": ""}


def test_analysis_lock_horizon_is_frozen_at_acquisition(client):
    """The staleness horizon belongs to the pass that took the lock: a
    mid-pass timeout decrease must not declare the running pass stale, and
    a foreign stamp must not release someone else's lock."""
    from types import SimpleNamespace

    from clams.api.improvements_api import (_acquire_lock, _lock_running,
                                            _release_lock)
    from clams.db.conn import set_runtime_state

    c, conn = client
    settings = SimpleNamespace(improvements_analysis_timeout_s=600)
    stamp = _acquire_lock(conn, settings)

    # the operator lowers the editable timeout to the minimum mid-pass
    set_runtime_state(conn, "settings_overrides",
                      json.dumps({"improvements_analysis_timeout_s": 30}))
    assert _lock_running(conn, settings) == (True, stamp)

    # compare-and-clear: a stale pass finishing late cannot wipe the lock
    _release_lock(conn, "2020-01-01T00:00:00.000Z")
    assert _lock_running(conn, settings)[0] is True
    _release_lock(conn, stamp)
    assert _lock_running(conn, settings) == (False, "")


def test_release_lock_retries_past_transient_contention(app_db):
    """One contended release must not strand the queue for the whole
    staleness horizon.

    Live finding (Dec 2026): the analysis passes finished, but the release
    hit "database is locked" (a planner review held the write lock), gave
    up on the first failure, and the UI showed "Analysis in progress" for
    the full 22-minute horizon. The release now retries with a short
    backoff: once the other writer is done, the lock clears.
    """
    import threading
    import time
    from types import SimpleNamespace

    from clams.api.improvements_api import (_acquire_lock, _lock_running,
                                            _release_lock)

    conn, path = app_db
    conn.execute("PRAGMA busy_timeout=10")  # fail fast, like a contended pass
    settings = SimpleNamespace(improvements_analysis_timeout_s=600)
    stamp = _acquire_lock(conn, settings)

    def hold_and_release():
        other = connect(path)
        other.execute("BEGIN IMMEDIATE")
        time.sleep(0.15)
        other.execute("ROLLBACK")
        other.close()

    contender = threading.Thread(target=hold_and_release)
    contender.start()
    try:
        _release_lock(conn, stamp, attempts=5, backoff_s=0.1)
    finally:
        contender.join()

    assert _lock_running(conn, settings) == (False, "")


def test_legacy_lock_stamp_falls_back_to_live_horizon(client):
    """A stamp written without the frozen horizon (pre-upgrade) still works:
    the staleness check falls back to the live computation."""
    c, conn = client
    _set_lock(conn, "2020-01-01T00:00:00.000Z")  # old, no stale_after field
    assert c.get("/api/improvements/analysis-status").json()["running"] is False
    _set_lock(conn, "2999-01-01T00:00:00.000Z")  # future, no stale_after
    assert c.get("/api/improvements/analysis-status").json()["running"] is True


def test_decisions_skip_rows_absorbed_mid_flight(client):
    """The lock check is seconds stale by the time the write lands: the
    decision write itself must skip rows an analysis pass absorbed in the
    meantime, instead of resurrecting them beside their successor."""
    c, conn = client
    a, b = _seed(conn, ("o/r", "prompt", "Tighten briefs"),
                 ("o/r", "config", "Raise max wall"))
    repo_improvements.set_lineage(conn, b, superseded_by=str(a))

    r = c.post("/api/improvements/decisions",
               json={"ids": [a, b], "decision": "accept"}).json()
    assert r["accepted"] == 1 and r["not_found"] == [b]
    assert repo_improvements.get_proposal(conn, b)["status"] == "pending"

    r = c.post("/api/improvements/decisions",
               json={"ids": [b], "decision": "refuse"}).json()
    assert r["refused"] == 0 and r["not_found"] == [b]
    assert repo_improvements.get_proposal(conn, b) is not None
