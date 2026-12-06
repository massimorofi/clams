"""Proposal-store dedupe: consolidations keyed by their sources' content hash.

The analysis pass (``clams.improvements.analysis.analyze_backlog``, behind
``POST /api/improvements/analyze``) proposes consolidations of the collected
improvements and stores them in ``improvement_analysis_results``. Each
proposal is keyed by the content hashes of its source improvements, so the
store skips a consolidation whose sources have not changed and upserts the
affected proposal when a source's content changed — repeated runs over the
same backlog converge to identical output. The acceptance criteria:

1. running the analysis twice over the same backlog yields an identical
   proposal set with no duplicate proposals;
2. re-running after an improvement's content changes updates the affected
   proposal instead of duplicating it.

Everything runs on a temp SQLite database; no network, no Claudio.
"""
from __future__ import annotations

import pytest

from clams.db import connect, migrate, repo_improvements as repo
from clams.improvements import analysis

#: Fixed pass timestamps: the stamp written onto everything a run stores.
STAMP_A = "2026-12-06T12:00:00.000Z"
STAMP_B = "2026-12-06T12:05:00.000Z"

#: The seeded backlog: two wordings of one lease defect (they collapse into
#: one consolidation), one related pair (they merge), and one claudio item
#: (a different target never groups with clams).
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
    {"target": "clams", "kind": "enhancement",
     "title": "Bound the outbox relay retries",
     "detail": "Unbounded relay retries drown the log during an outage; the "
               "relay should stop after a bounded retry budget."},
    {"target": "claudio", "kind": "enhancement",
     "title": "Surface lease timeouts in the CLI",
     "detail": "The runner screen should name the lease, not just the task."},
]


@pytest.fixture()
def conn(tmp_path):
    path = str(tmp_path / "proposal_dedup.db")
    connection = connect(path)
    migrate(connection)
    repo.ensure_schema(connection)
    analysis.ensure_schema(connection)
    yield connection
    connection.close()


def _make_conn(tmp_path, name):
    path = str(tmp_path / name)
    connection = connect(path)
    migrate(connection)
    repo.ensure_schema(connection)
    analysis.ensure_schema(connection)
    return connection


def _seed(connection, records):
    """Queue the backlog through the canonical repository; returns the ids."""
    ids = []
    for record in records:
        proposal_id = repo.insert_proposal(
            connection, title=record["title"], kind=record["kind"],
            target=record["target"], source="test-seed",
            detail=record["detail"])
        assert proposal_id is not None
        ids.append(proposal_id)
    return ids


def _assert_no_duplicates(rows):
    """Every stored proposal is unique by key, by id and by lineage, and no
    source improvement is consolidated twice."""
    keys = [r["proposal_key"] for r in rows]
    assert len(keys) == len(set(keys))
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids))
    lineages = [tuple(r["source_ids"]) for r in rows]
    assert len(lineages) == len(set(lineages))
    flat = [s for lineage in lineages for s in lineage]
    assert len(flat) == len(set(flat))


# ------------------------------------- acceptance 1: two runs, identical set
def test_two_runs_over_same_backlog_yield_identical_proposals(conn):
    _seed(conn, BACKLOG)

    first = analysis.analyze_backlog(conn, now=STAMP_A)
    rows_first = analysis.list_results(conn)
    assert first.proposals  # sanity: the first run proposed consolidations

    second = analysis.analyze_backlog(conn, now=STAMP_B)
    rows_second = analysis.list_results(conn)

    # identical output: the second run adds nothing and rewrites nothing
    assert second.proposals == []
    assert rows_second == rows_first
    assert second.improvements == rows_first
    _assert_no_duplicates(rows_second)

    # a third run converges the same way
    third = analysis.analyze_backlog(conn, now=STAMP_B)
    assert third.proposals == []
    assert analysis.list_results(conn) == rows_first


def test_repeated_runs_on_fresh_databases_produce_identical_stores(tmp_path):
    # the key is derived from source content alone: two identical backlogs
    # analyzed with the same clock converge to byte-identical stores.
    conn_a = _make_conn(tmp_path, "a.db")
    conn_b = _make_conn(tmp_path, "b.db")
    try:
        _seed(conn_a, BACKLOG)
        _seed(conn_b, list(reversed(BACKLOG)))

        analysis.analyze_backlog(conn_a, now=STAMP_A)
        analysis.analyze_backlog(conn_a, now=STAMP_B)
        analysis.analyze_backlog(conn_b, now=STAMP_A)
        analysis.analyze_backlog(conn_b, now=STAMP_B)

        rows_a = analysis.list_results(conn_a)
        rows_b = analysis.list_results(conn_b)
        assert {r["proposal_key"] for r in rows_a} == \
               {r["proposal_key"] for r in rows_b}
        _assert_no_duplicates(rows_a)
    finally:
        conn_a.close()
        conn_b.close()


def test_repassed_records_are_skipped_by_the_store(conn):
    # posted records carry no analysis stamp, so every pass re-selects them;
    # the store is what keeps duplicates out: identical keys are skipped.
    records = [dict(rec, id=str(i + 1))
               for i, rec in enumerate(BACKLOG)]

    first = analysis.analyze_backlog(conn, records, now=STAMP_A)
    rows_first = analysis.list_results(conn)
    assert first.proposals

    second = analysis.analyze_backlog(conn, records, now=STAMP_B)

    assert second.proposals == []
    assert len(second.deduped) == len(rows_first)
    assert analysis.list_results(conn) == rows_first
    _assert_no_duplicates(second.deduped)


# ------------------------- acceptance 2: content change updates in place
def test_content_change_updates_affected_proposal_not_duplicate(conn):
    ids = _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn, now=STAMP_A)
    rows_before = analysis.list_results(conn)
    before_by_id = {r["id"]: r for r in rows_before}

    # the canonical content-change path: update_detail re-derives the stored
    # content hash, so the consolidation keyed by it gets a new key.
    new_detail = "Rewritten: the lease died while the session kept growing."
    assert repo.update_detail(conn, ids[0], new_detail)

    result = analysis.analyze_backlog(conn, now=STAMP_B)
    rows_after = analysis.list_results(conn)

    assert result.selected == [str(ids[0])]
    # the affected proposal was updated, not duplicated
    assert len(result.proposals) == 1
    updated = result.proposals[0]
    affected_before = next(r for r in rows_before
                           if str(ids[0]) in r["source_ids"])
    assert updated["id"] == affected_before["id"]
    assert updated["detail"] == new_detail
    assert updated["analyzed_at"] == STAMP_B
    assert updated["created_at"] == affected_before["created_at"]
    # the store grew no row: same ids, unique keys, lineage intact
    assert len(rows_after) == len(rows_before)
    assert {r["id"] for r in rows_after} == set(before_by_id)
    _assert_no_duplicates(rows_after)
    # every untouched proposal is byte-identical
    for row in rows_after:
        if row["id"] != updated["id"]:
            assert row == before_by_id[row["id"]]

    # and the store has converged again: a further run changes nothing
    third = analysis.analyze_backlog(conn, now=STAMP_B)
    assert third.proposals == []
    assert analysis.list_results(conn) == rows_after


def test_singleton_proposal_updated_in_place_on_content_change(conn):
    ids = _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn, now=STAMP_A)
    rows_before = analysis.list_results(conn)
    singleton = next(r for r in rows_before
                     if r["source_ids"] == [str(ids[4])])

    assert repo.update_detail(conn, ids[4],
                              "The CLI should name the lease, not the task.")

    result = analysis.analyze_backlog(conn, now=STAMP_B)
    rows_after = analysis.list_results(conn)

    assert result.selected == [str(ids[4])]
    assert len(result.proposals) == 1
    assert result.proposals[0]["id"] == singleton["id"]
    assert result.proposals[0]["detail"] == \
        "The CLI should name the lease, not the task."
    assert len(rows_after) == len(rows_before)
    _assert_no_duplicates(rows_after)


# ------------------------------------------------ key derivation unit facts
def test_proposal_key_is_derived_from_source_content_hashes():
    rec_a = {"id": "1", "target": "clams", "kind": "bugfix",
             "title": "Fix the lease", "detail": "The lease expires early."}
    rec_b = {"id": "99", "target": "clams", "kind": "bugfix",
             "title": "Fix the lease", "detail": "The lease expires early."}
    rec_c = {"id": "1", "target": "clams", "kind": "bugfix",
             "title": "Fix the lease", "detail": "Changed: it never renews."}

    # same source content -> same key, whatever row it came from
    assert analysis.proposal_key_of([rec_a]) == analysis.proposal_key_of([rec_b])
    # changed source content -> new key
    assert analysis.proposal_key_of([rec_a]) != analysis.proposal_key_of([rec_c])
    # member order carries no meaning: the key is order-independent
    assert analysis.proposal_key_of([rec_a, rec_c]) == \
        analysis.proposal_key_of([rec_c, rec_a])
    # the key tracks the sources' own content hashes
    assert analysis.proposal_key_of([rec_a]) == analysis.proposal_key_of(
        [{"content_hash": analysis.content_hash(rec_a)}])
