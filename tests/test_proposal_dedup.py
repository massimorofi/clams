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


# --------------------------- exact and near-duplicate proposals at the edges
#
# Grouping bands (same target only): identical normalized title or body
# similarity at or above 0.90 is a duplicate set (one proposal, the canonical
# body); similarity at or above 0.55 is a related merge (one proposal with
# the absorbed bodies folded in); below that the items stay separate. The
# superseded key was sha256(target | normalized title), so a re-wording of
# the title grew a second stored row for the same work — the cases below
# pin the content-keyed upsert instead.

#: Same normalized body on both sides of a one-token title difference:
#: similarity 0.99 (at/above the duplicate threshold) but distinct titles,
#: so the collapse happens on the similarity edge, not the title key.
NEAR_DUP_A = {"target": "clams", "kind": "bugfix",
              "title": "Renew expiring leases",
              "detail": "The orchestrator must renew the lease while the "
                        "session keeps growing so heartbeats that show "
                        "progress extend the deadline."}
NEAR_DUP_B = {"target": "clams", "kind": "bugfix",
              "title": "Renew expiring lease",
              "detail": "The orchestrator must renew the lease while the "
                        "session keeps growing so heartbeats that show "
                        "progress extend the deadline."}

#: Same defect worded differently: similarity 0.81 — related band, merge.
RELATED_A = {"target": "clams", "kind": "bugfix",
             "title": "Renew expiring leases",
             "detail": "The orchestrator must renew the lease while the "
                       "session keeps growing so heartbeats that show "
                       "progress extend the deadline."}
RELATED_B = {"target": "clams", "kind": "bugfix",
             "title": "Keep leases alive",
             "detail": "The orchestrator must renew the lease while the "
                       "session keeps growing so heartbeats that show "
                       "progress extend the deadline window."}

#: Unrelated wordings (similarity 0.26): below the related threshold.
UNRELATED_A = {"target": "clams", "kind": "enhancement",
               "title": "Add a retry budget to the outbox relay",
               "detail": "Unbounded relay retries drown the log during an "
                         "outage."}
UNRELATED_B = {"target": "clams", "kind": "enhancement",
               "title": "Surface lease timeouts in the CLI",
               "detail": "The runner screen should name the lease, not just "
                         "the task."}


def test_exact_duplicate_sources_collapse_into_one_proposal(conn):
    # two posted records with byte-identical content but different row ids:
    # one consolidation, lineage naming both sources, counted as a duplicate
    # collapse (not a related merge), and the canonical body kept verbatim.
    rec = {"target": "clams", "kind": "bugfix",
           "title": "Renew the lease on heartbeat progress",
           "detail": "The lease expired although the session kept growing."}
    records = [dict(rec, id="10"), dict(rec, id="11")]

    first = analysis.analyze_backlog(conn, records, now=STAMP_A)
    rows = analysis.list_results(conn)

    assert len(rows) == 1
    assert rows[0]["source_ids"] == ["10", "11"]
    assert rows[0]["detail"] == rec["detail"]  # duplicate set, not merged
    assert "Merged from" not in rows[0]["detail"]
    assert first.duplicates == 1 and first.merges == 0
    _assert_no_duplicates(rows)

    # re-passing the same content derives the same key: skipped, store intact
    second = analysis.analyze_backlog(conn, records, now=STAMP_B)
    assert second.proposals == []
    assert len(second.deduped) == 1
    assert analysis.list_results(conn) == rows


def test_near_duplicate_collapse_at_the_duplicate_threshold(conn):
    # distinct normalized titles, body similarity 0.99 (>= 0.90): one
    # proposal via the duplicate edge — canonical body, no merge markers.
    ids = _seed(conn, [NEAR_DUP_A, NEAR_DUP_B])

    result = analysis.analyze_backlog(conn, now=STAMP_A)
    rows = analysis.list_results(conn)

    assert len(rows) == 1
    assert rows[0]["source_ids"] == [str(ids[0]), str(ids[1])]
    assert rows[0]["detail"] == NEAR_DUP_A["detail"]
    assert "Merged from" not in rows[0]["detail"]
    assert result.duplicates == 1 and result.merges == 0


def test_related_pair_merges_bodies_below_the_duplicate_threshold(conn):
    # similarity 0.81 (0.55 <= s < 0.90): one proposal via the related edge —
    # the absorbed body is folded in under its lineage marker.
    ids = _seed(conn, [RELATED_A, RELATED_B])

    result = analysis.analyze_backlog(conn, now=STAMP_A)
    rows = analysis.list_results(conn)

    assert len(rows) == 1
    assert rows[0]["source_ids"] == [str(ids[0]), str(ids[1])]
    assert "Merged from {} ({}):".format(
        ids[1], RELATED_B["title"]) in rows[0]["detail"]
    assert RELATED_B["detail"] in rows[0]["detail"]
    assert result.merges == 1 and result.duplicates == 0


def test_below_related_threshold_stays_separate_proposals(conn):
    # similarity 0.26 (< 0.55): no link, two independent proposals.
    ids = _seed(conn, [UNRELATED_A, UNRELATED_B])

    analysis.analyze_backlog(conn, now=STAMP_A)
    rows = analysis.list_results(conn)

    assert len(rows) == 2
    assert {tuple(r["source_ids"]) for r in rows} == \
        {(str(ids[0]),), (str(ids[1]),)}
    _assert_no_duplicates(rows)


def test_identical_text_on_different_targets_never_groups(conn):
    # grouping never crosses targets: byte-identical wording on two targets
    # is two proposals, each keyed by its own source content hash.
    rec = {"kind": "enhancement",
           "title": "Surface lease timeouts in the CLI",
           "detail": "The runner screen should name the lease."}
    ids = _seed(conn, [dict(rec, target="clams"), dict(rec, target="claudio")])

    analysis.analyze_backlog(conn, now=STAMP_A)
    rows = analysis.list_results(conn)

    assert len(rows) == 2
    assert {tuple(r["source_ids"]) for r in rows} == \
        {(str(ids[0]),), (str(ids[1]),)}
    assert rows[0]["proposal_key"] != rows[1]["proposal_key"]


# --------------------------- update-vs-insert decisions on a changed key
#
# A new key whose lineage overlaps a stored row updates that row in place
# (same id, original created_at, lineage unioned); only a consolidation no
# stored row covers is inserted. Equal overlap on two stored rows resolves to
# the oldest. Under the superseded title-keyed store a re-worded title was a
# fresh key with no lineage match logic: it inserted a second row for work
# that was already stored.

def test_reworded_title_updates_in_place_instead_of_growing_a_second_row(conn):
    ids = _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn, now=STAMP_A)
    rows_before = analysis.list_results(conn)
    singleton = next(r for r in rows_before
                     if r["source_ids"] == [str(ids[4])])

    # the row is re-worded and its stored hash re-derived with the canonical
    # derivation (what every content-change path applies): the key changes,
    # the lineage still names the same source.
    row = repo.get_proposal(conn, ids[4])
    new_title = "Name the lease in the CLI runner screen"
    conn.execute(
        "UPDATE improvement_proposals SET title=?, content_hash=? WHERE id=?",
        (new_title, repo.content_hash_for(new_title, row["detail"],
                                          row["kind"], row["target"]),
         ids[4]))

    result = analysis.analyze_backlog(conn, now=STAMP_B)
    rows_after = analysis.list_results(conn)

    assert result.selected == [str(ids[4])]
    assert len(result.proposals) == 1
    updated = result.proposals[0]
    # updated in place: same row, new wording, new key — no second row
    assert updated["id"] == singleton["id"]
    assert updated["title"] == new_title
    assert updated["proposal_key"] != singleton["proposal_key"]
    assert updated["created_at"] == singleton["created_at"]
    assert len(rows_after) == len(rows_before)
    _assert_no_duplicates(rows_after)


def test_new_unrelated_improvement_inserts_a_new_row(conn):
    _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn, now=STAMP_A)
    rows_before = analysis.list_results(conn)
    before_by_id = {r["id"]: r for r in rows_before}

    # a consolidation no stored row covers (no lineage overlap at all) is
    # inserted, and every stored row stays byte-identical.
    new_id = repo.insert_proposal(
        conn, title="Add a dark mode to the dashboard", kind="enhancement",
        target="grafana", source="test-seed",
        detail="The ops dashboard has no dark theme for night shifts.")
    assert new_id is not None

    result = analysis.analyze_backlog(conn, now=STAMP_B)
    rows_after = analysis.list_results(conn)

    assert result.selected == [str(new_id)]
    assert len(result.proposals) == 1
    inserted = result.proposals[0]
    assert inserted["id"] not in before_by_id  # a fresh row
    assert inserted["source_ids"] == [str(new_id)]
    assert inserted["created_at"] == STAMP_B  # first analysis is its creation
    assert len(rows_after) == len(rows_before) + 1
    for row in rows_after:
        if row["id"] in before_by_id:
            assert row == before_by_id[row["id"]]
    _assert_no_duplicates(rows_after)


def test_update_unions_lineage_and_keeps_created_at(conn):
    ids = _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn, now=STAMP_A)
    rows_before = analysis.list_results(conn)
    pair = next(r for r in rows_before
                if set(r["source_ids"]) == {str(ids[0]), str(ids[1])})

    # only source 0 changes: the re-proposed consolidation names just that
    # source, but the row it supersedes keeps its full lineage — the union of
    # the new sources and the absorbed ones, so the merge stays auditable.
    new_detail = "The gateway should rotate the webhook signing secret " \
                 "on every deploy."
    assert repo.update_detail(conn, ids[0], new_detail)

    result = analysis.analyze_backlog(conn, now=STAMP_B)
    rows_after = analysis.list_results(conn)

    assert result.selected == [str(ids[0])]
    assert len(result.proposals) == 1
    updated = result.proposals[0]
    assert updated["id"] == pair["id"]
    assert set(updated["source_ids"]) == {str(ids[0]), str(ids[1])}
    assert updated["created_at"] == pair["created_at"]
    assert updated["analyzed_at"] == STAMP_B
    assert updated["detail"] == new_detail
    assert len(rows_after) == len(rows_before)
    _assert_no_duplicates(rows_after)


def test_tied_lineage_overlap_updates_the_oldest_row(conn):
    ids = _seed(conn, BACKLOG)
    analysis.analyze_backlog(conn, now=STAMP_A)
    rows_before = analysis.list_results(conn)
    pair = next(r for r in rows_before
                if set(r["source_ids"]) == {str(ids[0]), str(ids[1])})
    merged = next(r for r in rows_before
                  if set(r["source_ids"]) == {str(ids[2]), str(ids[3])})
    assert pair["id"] < merged["id"]

    # sources 1 and 3 are rewritten into one related group (shared new body,
    # similarity 0.63 — related band); the new proposal overlaps the
    # duplicate pair and the related-merge row by exactly one source each,
    # so the tie resolves to the oldest stored row (the pair).
    shared = "The gateway should retry the webhook once with exponential " \
             "backoff."
    assert repo.update_detail(conn, ids[0], shared)
    assert repo.update_detail(conn, ids[2], shared)

    result = analysis.analyze_backlog(conn, now=STAMP_B)
    rows_after = analysis.list_results(conn)

    assert set(result.selected) == {str(ids[0]), str(ids[2])}
    assert len(result.proposals) == 1
    updated = result.proposals[0]
    assert updated["id"] == pair["id"]  # oldest overlap wins
    assert set(updated["source_ids"]) == \
        {str(ids[0]), str(ids[1]), str(ids[2])}  # lineage unioned
    # the tied-but-not-chosen merge row is left exactly as it was
    untouched = next(r for r in rows_after if r["id"] == merged["id"])
    assert untouched == merged
    assert len(rows_after) == len(rows_before)  # updated, never duplicated
    # keys and ids stay unique; source 3 now appears in two lineages (the
    # unioned update and the untouched merge row) — the auditable-union
    # behaviour, so only the row-level uniqueness is asserted here.
    assert len({r["proposal_key"] for r in rows_after}) == len(rows_after)
    assert len({r["id"] for r in rows_after}) == len(rows_after)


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
