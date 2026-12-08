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


# ------------------------------------------------- scope boundary cases
#
# The compared identity is the row's stored ``content_hash`` column, never a
# hash recomputed from the raw text: a stored hash that differs from the
# recorded one reselects the row even when the text is untouched, and text
# that changed without the stored hash being re-derived stays out of scope.
# (The superseded pass recomputed sha256 over the record's normalized text
# on every run, so both of these edges behaved the other way round.)

def test_stored_hash_change_reselects_even_when_text_is_unchanged(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn)
    assert analysis.analyze_backlog(conn).selected == []  # steady state

    # a re-derived stored hash (what the canonical content-change paths
    # write) puts the row back in scope even though its text never changed:
    # the pass compares the stored column, it does not recompute from text.
    row = repo.get_proposal(conn, 2)
    conn.execute(
        "UPDATE improvement_proposals SET content_hash=? WHERE id=2",
        (repo.content_hash_for(row["title"], row["detail"],
                               row["kind"], row["target"] + "/mirror"),))

    result = analysis.analyze_backlog(conn)
    assert result.selected == ["2"]
    # the recorded hash follows the stored column, not the text
    assert analysis.load_state(conn)["2"] == \
        repo.get_proposal(conn, 2)["content_hash"]


def test_text_change_without_hash_change_is_not_reselected(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn)

    # the title was rewritten without re-deriving the stored hash: the stored
    # column is the content identity, so the row is still out of scope. The
    # superseded pass recomputed the hash from the text and would have
    # reselected this row.
    conn.execute("UPDATE improvement_proposals SET title=? WHERE id=2",
                 ("Retitled without a hash re-derivation",))

    result = analysis.analyze_backlog(conn)
    assert result.selected == []


def test_missing_state_record_reselects_the_row(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn)
    assert analysis.analyze_backlog(conn).selected == []

    # no recorded hash for this row: the stored hash differs from nothing
    # recorded, so the row counts as changed and is analyzed again.
    conn.execute("DELETE FROM improvement_analysis_state"
                 " WHERE improvement_key='2'")

    result = analysis.analyze_backlog(conn)
    assert result.selected == ["2"]
    # and the state record is written back by the pass
    assert "2" in analysis.load_state(conn)


def test_out_of_scope_rows_are_skipped_never_selected_or_stamped(conn):
    ids = _seed(conn, BACKLOG[:1])
    blank_title = repo.insert_proposal(
        conn, title="", kind="bugfix", target="clams",
        source="test-seed", detail="A row with no title.")
    blank_target = repo.insert_proposal(
        conn, title="Needs a target", kind="bugfix", target="",
        source="test-seed", detail="A row with no target.")
    filed = repo.insert_proposal(
        conn, title="Filed already", kind="bugfix", target="clams",
        source="test-seed", detail="Already has its issue.", status="filed")
    refused = repo.insert_proposal(
        conn, title="Refused on purpose", kind="bugfix", target="clams",
        source="test-seed", detail="Rejected on purpose.", status="refused")
    out_of_scope = [blank_title, blank_target, filed, refused]
    for pid in out_of_scope:
        conn.execute("UPDATE improvement_proposals"
                     " SET last_analyzed_at=NULL WHERE id=?", (pid,))

    result = analysis.analyze_backlog(conn)

    # counted in the scan, excluded from the compaction scope
    assert result.scanned == 1 + len(out_of_scope)
    assert result.skipped == len(out_of_scope)
    assert result.selected == [str(ids[0])]
    assert len(result.proposals) == 1
    # never processed: no stamp on the row, no recorded hash
    state = analysis.load_state(conn)
    for pid in out_of_scope:
        assert repo.get_proposal(conn, pid)["last_analyzed_at"] is None
        assert str(pid) not in state


def test_legacy_row_without_hash_is_hashed_then_converges(conn):
    # a pre-029 row carries no stored hash and no analysis stamp: the pass
    # analyzes it (null stamp), fills the missing hash with the analyzed one
    # and stamps the row — so the next run finds it unchanged and skips it.
    pid = repo.insert_proposal(
        conn, title="Backfilled legacy row", kind="bugfix", target="clams",
        source="test-seed", detail="A pre-029 row carries no hash.",
        content_hash="")
    conn.execute("UPDATE improvement_proposals SET last_analyzed_at=NULL"
                 " WHERE id=?", (pid,))

    first = analysis.analyze_backlog(conn)
    assert first.selected == [str(pid)]
    row = repo.get_proposal(conn, pid)
    assert row["content_hash"]  # mark_analyzed filled the missing hash
    assert row["last_analyzed_at"]
    assert analysis.load_state(conn)[str(pid)] == row["content_hash"]

    # converged: the filled hash equals the recorded one, nothing reselected
    assert analysis.analyze_backlog(conn).selected == []
