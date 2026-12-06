"""Incremental improvement analysis: content hashes, delta selection, idempotence.

The analysis pass behind the Analysis button (``POST /api/improvements/analyze``,
:mod:`clams.improvements.analysis`) must be incremental: it persists a content
hash per collected improvement, selects only the improvements added or changed
since the previous successful analysis, records the analyzed hash for every
item it processes and applies consolidations idempotently. These tests cover
the acceptance criteria:

1. the first analysis of a seeded backlog records a per-improvement content
   hash and produces proposals;
2. an immediate second run over the identical unchanged backlog produces zero
   new proposals and leaves existing results unchanged;
3. after appending one new improvement, the next run analyzes only the new
   item and does not re-propose consolidations for already-analyzed items.

Plus the changed-item selection path and the HTTP handler the button drives.
Everything runs on a temp SQLite database; no network, no Claudio.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate, repo_improvements as repo
from clams.improvements import analysis

TOKEN = "test-token"

#: The seeded backlog: two wordings of the same lease defect (same target,
#: same normalized title -> one consolidation), one unrelated clams item and
#: one claudio item (a different target never groups with clams).
BACKLOG = [
    {"target": "clams", "kind": "bugfix",
     "title": "Renew the lease while heartbeats show progress",
     "detail": "t1 died on a lease timeout although its session kept growing."},
    {"target": "clams", "kind": "bugfix",
     "title": "renew the lease while heartbeats show progress!",
     "detail": "Same defect from the relay side: the lease expired mid-run."},
    {"target": "clams", "kind": "enhancement",
     "title": "Add a retry budget to the outbox relay",
     "detail": "Unbounded relay retries drown the log during an outage."},
    {"target": "claudio", "kind": "enhancement",
     "title": "Surface lease timeouts in the CLI",
     "detail": "The runner screen should name the lease, not just the task."},
]

#: The improvement appended between runs: unrelated to everything seeded.
NEW_ITEM = {"target": "clams", "kind": "enhancement",
            "title": "Emit a metric when the lease is renewed",
            "detail": "A renewal counter would make lease flapping visible."}


# ------------------------------------------------------------------ fixtures
@pytest.fixture()
def conn(tmp_path):
    path = str(tmp_path / "improvements.db")
    connection = connect(path)
    migrate(connection)
    repo.ensure_schema(connection)
    analysis.ensure_schema(connection)
    yield connection
    connection.close()


@pytest.fixture()
def client(tmp_path):
    """The real app behind the Analysis button, over the same temp database."""
    path = str(tmp_path / "api.db")
    connection = connect(path)
    migrate(connection)
    repo.ensure_schema(connection)
    analysis.ensure_schema(connection)
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(settings)
    with TestClient(app) as test_client:
        test_client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield test_client, connection
    connection.close()


def _seed(conn, records):
    """Queue the backlog through the canonical repository; returns the ids."""
    ids = []
    for record in records:
        proposal_id = repo.insert_proposal(
            conn, title=record["title"], kind=record["kind"],
            target=record["target"], source="test-seed",
            detail=record["detail"])
        assert proposal_id is not None
        ids.append(proposal_id)
    return ids


# ------------------------------------------- (1) first run: hashes + proposals
def test_first_analysis_records_hashes_and_proposes(conn):
    ids = _seed(conn, BACKLOG)

    result = analysis.analyze_backlog(conn)

    # every collected improvement was scanned and selected on the first pass
    assert result.scanned == len(BACKLOG)
    assert result.skipped == 0
    assert result.selected == [str(pid) for pid in ids]

    # a content hash is recorded per improvement, over its queued content
    state = analysis.load_state(conn)
    assert set(state) == {str(pid) for pid in ids}
    for pid in ids:
        row = repo.get_proposal(conn, pid)
        assert state[str(pid)] == analysis.content_hash(row)
        assert analysis.improvement_key(row) == str(pid)

    # proposals were produced: the two lease wordings collapsed into one
    # consolidation carrying their lineage, the unrelated ones passed through
    assert len(result.proposals) == 3
    merged = [p for p in result.proposals if len(p["source_ids"]) > 1]
    assert len(merged) == 1
    assert merged[0]["source_ids"] == [str(ids[0]), str(ids[1])]
    assert merged[0]["title"] == BACKLOG[0]["title"]
    assert merged[0]["target"] == "clams"
    singletons = sorted(p["source_ids"][0] for p in result.proposals
                        if len(p["source_ids"]) == 1)
    assert singletons == [str(ids[2]), str(ids[3])]
    assert result.duplicates == 1
    assert result.merges == 0

    # the consolidations are persisted as the compacted view
    rows = analysis.list_results(conn)
    assert len(rows) == 3
    assert {tuple(r["source_ids"]) for r in rows} == {
        (str(ids[0]), str(ids[1])), (str(ids[2]),), (str(ids[3]),)}


# ------------------------- (2) unchanged re-run: zero new proposals, no drift
def test_unchanged_rerun_proposes_nothing_and_leaves_results(conn):
    _seed(conn, BACKLOG)
    first = analysis.analyze_backlog(conn)
    assert first.proposals
    rows_before = analysis.list_results(conn)
    state_before = analysis.load_state(conn)

    second = analysis.analyze_backlog(conn)

    # nothing was added or changed: nothing is selected, nothing is proposed
    assert second.scanned == len(BACKLOG)
    assert second.selected == []
    assert second.proposals == []
    assert second.deduped == []
    assert second.duplicates == 0
    assert second.merges == 0

    # existing results are byte-identical and the recorded hashes are untouched
    assert analysis.list_results(conn) == rows_before
    assert second.improvements == rows_before
    assert analysis.load_state(conn) == state_before


# ------------------ (3) new improvement: only it is analyzed, no re-proposals
def test_new_improvement_analyzed_alone_without_reproposing(conn):
    _seed(conn, BACKLOG)
    first = analysis.analyze_backlog(conn)
    rows_after_first = analysis.list_results(conn)

    new_id = repo.insert_proposal(
        conn, title=NEW_ITEM["title"], kind=NEW_ITEM["kind"],
        target=NEW_ITEM["target"], source="test-seed", detail=NEW_ITEM["detail"])
    assert new_id is not None

    second = analysis.analyze_backlog(conn)

    # only the new improvement was analyzed
    assert second.selected == [str(new_id)]
    assert second.scanned == len(BACKLOG) + 1

    # its consolidation is proposed once, alone: no consolidation of an
    # already-analyzed item is re-proposed
    assert len(second.proposals) == 1
    only = second.proposals[0]
    assert only["source_ids"] == [str(new_id)]
    assert only["title"] == NEW_ITEM["title"]
    analyzed_ids = {rid for p in second.proposals for rid in p["source_ids"]}
    assert analyzed_ids == {str(new_id)}

    # the earlier results are untouched and the new one is appended
    rows = analysis.list_results(conn)
    assert len(rows) == len(rows_after_first) + 1
    assert rows[:len(rows_after_first)] == rows_after_first

    # the new item's analyzed hash is recorded too
    state = analysis.load_state(conn)
    assert state[str(new_id)] == analysis.content_hash(
        repo.get_proposal(conn, new_id))


# ------------------------- changed item: re-selected alone, hash re-recorded
def test_changed_improvement_is_reanalyzed_alone(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn)
    state_before = analysis.load_state(conn)
    rows_before = analysis.list_results(conn)

    # the canonical content-change path: update_detail re-derives the stored
    # content hash, which is what marks the row as changed for the next pass.
    assert repo.update_detail(
        conn, 1,
        "Rewritten: the lease died while the session was still growing.")

    result = analysis.analyze_backlog(conn)

    # only the changed improvement is selected; the unchanged siblings are not
    assert result.selected == ["1"]
    # the consolidation is keyed by its sources' content hashes: the changed
    # content derives a new key, so the affected proposal is updated in
    # place — same row, new content — instead of being duplicated or skipped
    # with stale text.
    assert len(result.proposals) == 1
    assert result.deduped == []
    updated = result.proposals[0]
    merged_before = next(r for r in rows_before
                         if set(r["source_ids"]) == {"1", "2"})
    assert updated["id"] == merged_before["id"]
    assert updated["detail"] == (
        "Rewritten: the lease died while the session was still growing.")
    # the new content hash replaced the old one for the changed item only
    state_after = analysis.load_state(conn)
    assert state_after["1"] != state_before["1"]
    assert state_after["1"] == analysis.content_hash(repo.get_proposal(conn, 1))
    assert state_after["2"] == state_before["2"]
    assert state_after["3"] == state_before["3"]
    assert state_after["4"] == state_before["4"]
    # updated, not duplicated: same rows, same count, unique keys
    rows_after = analysis.list_results(conn)
    assert len(rows_after) == len(rows_before)
    assert {r["id"] for r in rows_after} == {r["id"] for r in rows_before}
    keys = [r["proposal_key"] for r in rows_after]
    assert len(keys) == len(set(keys))


# ------------------------------- the Analysis button's handler is incremental
def test_analyze_endpoint_runs_incremental_passes(client):
    test_client, conn = client
    ids = _seed(conn, BACKLOG)

    first = test_client.post("/api/improvements/analyze", json={})
    assert first.status_code == 200
    body = first.json()
    assert len(body["improvements"]) == 3
    assert len(body["proposals"]) == 3
    assert sorted(body["selected"]) == sorted(str(pid) for pid in ids)
    assert body["scanned"] == len(BACKLOG)

    second = test_client.post("/api/improvements/analyze", json={})
    assert second.status_code == 200
    body = second.json()
    # zero new proposals over the unchanged backlog, results still served
    assert body["proposals"] == []
    assert body["selected"] == []
    assert len(body["improvements"]) == 3

    # the GET form runs the same incremental pass
    third = test_client.get("/api/improvements/analyze")
    assert third.status_code == 200
    assert third.json()["proposals"] == []


def test_analyze_endpoint_requires_auth(tmp_path):
    path = str(tmp_path / "noauth.db")
    connection = connect(path)
    migrate(connection)
    repo.ensure_schema(connection)
    analysis.ensure_schema(connection)
    connection.close()
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(settings)
    with TestClient(app) as anonymous:
        response = anonymous.post("/api/improvements/analyze", json={})
    assert response.status_code == 401