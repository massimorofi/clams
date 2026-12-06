"""Analysis scope: which improvements a pass selects, and what it stamps.

The orchestrator's analysis entrypoint
(:func:`clams.improvements.analysis.analyze_backlog`, driven by
``POST /api/improvements/analyze``) must process each collected improvement
exactly once per content: it selects only rows whose ``last_analyzed_at`` is
null (never analyzed) or whose stored ``content_hash`` differs from the hash
recorded at the last analysis, and after processing stamps
``last_analyzed_at`` plus the analyzed hash onto every item it touched. The
acceptance criteria: a first run over a seeded backlog processes all items,
an immediate second run processes zero items, and appending one new
improvement makes the next run process exactly that item.

Everything runs on a temp SQLite database; no network, no Claudio.
"""
from __future__ import annotations

import pytest

from clams.db import connect, migrate, repo_improvements as repo
from clams.improvements import analysis

#: Fixed pass timestamp: the stamp written onto every processed row.
STAMP = "2026-12-06T12:00:00.000Z"

#: The seeded backlog: three unrelated improvements (distinct targets or
#: titles), so each one is its own consolidation and "processed" is
#: unambiguous per item.
BACKLOG = [
    {"target": "clams", "kind": "bugfix",
     "title": "Renew the lease while heartbeats show progress",
     "detail": "t1 died on a lease timeout although its session kept growing."},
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


@pytest.fixture()
def conn(tmp_path):
    path = str(tmp_path / "analysis_scope.db")
    connection = connect(path)
    migrate(connection)
    repo.ensure_schema(connection)
    analysis.ensure_schema(connection)
    yield connection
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


# ------------------------------------------------- acceptance criteria
def test_first_run_processes_every_seeded_item(conn):
    ids = _seed(conn, BACKLOG)

    result = analysis.analyze_backlog(conn)

    # nothing has been analyzed yet: every collected item is in scope
    assert sorted(result.selected) == sorted(str(pid) for pid in ids)
    assert result.scanned == len(BACKLOG)
    assert result.proposals  # each item produced its consolidation


def test_immediate_second_run_processes_zero_items(conn):
    _seed(conn, BACKLOG)
    first = analysis.analyze_backlog(conn)
    assert first.selected and first.proposals

    second = analysis.analyze_backlog(conn)

    # same content, already analyzed: nothing selected, nothing proposed
    assert second.selected == []
    assert second.proposals == []
    assert second.deduped == []


def test_new_improvement_is_processed_alone(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn)
    assert analysis.analyze_backlog(conn).selected == []  # steady state

    new_id = repo.insert_proposal(
        conn, title=NEW_ITEM["title"], kind=NEW_ITEM["kind"],
        target=NEW_ITEM["target"], source="test-seed",
        detail=NEW_ITEM["detail"])
    assert new_id is not None

    third = analysis.analyze_backlog(conn)

    # exactly the new item is in scope, and it is the only one proposed
    assert third.selected == [str(new_id)]
    assert [p["source_ids"] for p in third.proposals] == [[str(new_id)]]


# --------------------------------------------------------- stamping
def test_run_stamps_last_analyzed_at_and_analyzed_hash(conn):
    ids = _seed(conn, BACKLOG)

    analysis.analyze_backlog(conn, now=STAMP)

    state = analysis.load_state(conn)
    for pid in ids:
        row = repo.get_proposal(conn, pid)
        # the row carries the stamp of the pass that processed it...
        assert row["last_analyzed_at"] == STAMP
        # ...and the recorded analyzed hash is the row's stored content hash,
        # which is exactly what the next run compares against.
        assert row["content_hash"]
        assert state[str(pid)] == row["content_hash"]


def test_never_analyzed_row_is_selected_even_when_hash_matches(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn)
    assert analysis.analyze_backlog(conn).selected == []

    # a row whose stamp is missing was never analyzed: it is in scope again
    # even though its stored hash still equals the recorded one.
    conn.execute("UPDATE improvement_proposals SET last_analyzed_at=NULL"
                 " WHERE id=2")

    result = analysis.analyze_backlog(conn)
    assert result.selected == ["2"]
    # re-processing re-stamps the row
    assert repo.get_proposal(conn, 2)["last_analyzed_at"]


def test_changed_content_hash_reselects_only_that_item(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn)

    # the canonical content-change path re-derives the stored hash, so the
    # row's content_hash now differs from the hash recorded at last analysis.
    assert repo.update_detail(
        conn, 2, "The relay must back off exponentially, not retry unbounded.")

    result = analysis.analyze_backlog(conn)
    assert result.selected == ["2"]
    row = repo.get_proposal(conn, 2)
    assert analysis.load_state(conn)["2"] == row["content_hash"]
    assert row["last_analyzed_at"]
