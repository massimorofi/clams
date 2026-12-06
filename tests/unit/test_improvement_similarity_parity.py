"""Parity with the removed Go reference engine (improvementanalysis).

The similarity metric, the threshold handling and the posted-records mode
were ported from ``internal/improvementanalysis`` before that dead parallel
port was deleted. These fixtures are the Go engine's own test vectors: the
band each pair falls in is the behaviour the thresholds were tuned against,
so they are pinned here — including the chain pair that only reaches the
related band under the Levenshtein ratio (difflib scored it 0.528, below
0.55, and silently split a group the reference engine merged).
"""
from __future__ import annotations

import pytest

from clams.db import repo_improvements as repo
from clams.improvements import analysis
from clams.improvements.compaction import (
    DUPLICATE_THRESHOLD,
    RELATED_THRESHOLD,
    apply_thresholds,
    compact_queue,
    levenshtein,
    levenshtein_ratio,
    similarity,
    validate_thresholds,
)

# --- the Go engine's fixtures (analysis_test.go), verbatim -----------------
DUP_A = ("Fix flaky parser test",
         "The parser test depends on map iteration order and fails at random.")
DUP_A2 = ("Fix flaky parser tests", DUP_A[1])
HEALTH_A = ("Add a health endpoint to the planner API",
            "The planner API has no health endpoint, so nothing can probe it.")
HEALTH_B = ("Expose a health endpoint on the planner API",
            "Add a health endpoint to the planner API so the orchestrator "
            "can probe the planner.")
RETRY_A = ("Add retry to the GitHub client",
           "The GitHub client gives up on the first transient error.")
RETRY_B = ("Retry transient GitHub client failures",
           "The GitHub client should retry transient errors with backoff.")
CHAIN_A = ("Log the reason a task was refused",
           "The improvements queue should record why a proposal was refused.")
CHAIN_B = ("Log the reason a task was refused in the planner log",
           "The planner should log the reason a task was refused.")
CHAIN_C = ("Add a planner log for refused tasks",
           "The planner log should say why a task was refused.")
UNRELATED = ("Improve the contrast of the admin UI dark theme",
             "Secondary text in the dark theme fails WCAG AA contrast.")


def _body(pair):
    return f"{pair[0]} {pair[1]}"


def _rec(index, pair, target="clams", **extra):
    rec = {"id": str(index), "target": target, "kind": "enhancement",
           "title": pair[0], "detail": pair[1], "source": "test"}
    rec.update(extra)
    return rec


# ------------------------------------------------------------- edit distance
def test_levenshtein_known_distances():
    assert levenshtein("kitten", "sitting") == 3
    assert levenshtein("", "abc") == 3
    assert levenshtein("abc", "") == 3
    assert levenshtein("abc", "abc") == 0


def test_levenshtein_ratio_bounds():
    assert levenshtein_ratio("", "") == 1.0
    assert levenshtein_ratio("abc", "abc") == 1.0
    assert levenshtein_ratio("abc", "xyz") == pytest.approx(0.0)
    assert levenshtein_ratio("abc", "abcd") == pytest.approx(0.75)


# ------------------------------------------------------------- score bands
def test_duplicate_pair_scores_in_the_duplicate_band():
    assert similarity(_body(DUP_A), _body(DUP_A2)) >= DUPLICATE_THRESHOLD


def test_health_pair_scores_in_the_related_band():
    score = similarity(_body(HEALTH_A), _body(HEALTH_B))
    assert RELATED_THRESHOLD <= score < DUPLICATE_THRESHOLD


def test_retry_pair_scores_below_the_related_band():
    assert similarity(_body(RETRY_A), _body(RETRY_B)) < RELATED_THRESHOLD


def test_chain_links_transitively_but_not_directly():
    ab = similarity(_body(CHAIN_A), _body(CHAIN_B))
    bc = similarity(_body(CHAIN_B), _body(CHAIN_C))
    ac = similarity(_body(CHAIN_A), _body(CHAIN_C))
    assert ab >= RELATED_THRESHOLD and bc >= RELATED_THRESHOLD
    assert ac < RELATED_THRESHOLD


def test_unrelated_pair_scores_far_below_every_band():
    assert similarity(_body(UNRELATED), _body(HEALTH_A)) < RELATED_THRESHOLD


# --------------------------------------------------------- threshold handling
def test_apply_thresholds_clamps_non_positive_to_defaults():
    assert apply_thresholds(0, 0) == (DUPLICATE_THRESHOLD, RELATED_THRESHOLD)
    assert apply_thresholds(None, None) == (DUPLICATE_THRESHOLD,
                                            RELATED_THRESHOLD)
    assert apply_thresholds(-1, -0.5) == (DUPLICATE_THRESHOLD,
                                          RELATED_THRESHOLD)
    assert apply_thresholds(0.7, 0.3) == (0.7, 0.3)


def test_validate_thresholds_rejects_inverted_band():
    assert validate_thresholds(DUPLICATE_THRESHOLD, RELATED_THRESHOLD) == ""
    assert validate_thresholds(0.5, 0.8) == (
        "related threshold 0.80 must not exceed duplicate threshold 0.50")


# ------------------------------------------------------- posted-records mode
def test_compact_records_groups_without_a_store():
    out = analysis.compact_records([_rec(1, HEALTH_A), _rec(2, HEALTH_B),
                                    _rec(3, UNRELATED)])
    assert out["scanned"] == 3 and out["skipped"] == 0
    assert out["merges"] == 1 and out["duplicates"] == 0
    assert len(out["improvements"]) == 2
    merged = out["improvements"][0]
    assert merged["source_ids"] == ["1", "2"]
    # a related merge folds the absorbed body in, under its lineage marker
    assert HEALTH_B[1] in merged["detail"]
    assert HEALTH_A[1] in merged["detail"]


def test_compact_records_collapses_duplicates_and_cross_targets():
    out = analysis.compact_records([_rec(1, DUP_A), _rec(2, DUP_A2)])
    assert out["duplicates"] == 1 and out["merges"] == 0
    assert out["improvements"][0]["detail"] == DUP_A[1]  # canonical kept
    # same text, different targets: never one proposal
    out = analysis.compact_records([_rec(1, HEALTH_A, target="clams"),
                                    _rec(2, HEALTH_B, target="claudio")])
    assert len(out["improvements"]) == 2


def test_compact_records_links_the_whole_chain():
    out = analysis.compact_records([_rec(1, CHAIN_A), _rec(2, CHAIN_B),
                                    _rec(3, CHAIN_C)])
    assert len(out["improvements"]) == 1
    assert out["improvements"][0]["source_ids"] == ["1", "2", "3"]
    assert out["merges"] == 2


def test_compact_records_folds_an_empty_detail_member_by_title():
    """Go mergeDetail: an absorbed member with no detail contributes its
    title under the lineage marker instead of vanishing from the body."""
    out = analysis.compact_records([_rec(1, (HEALTH_A[0], "")),
                                    _rec(2, (HEALTH_B[0], ""))])
    assert out["merges"] == 1
    detail = out["improvements"][0]["detail"]
    assert f"Merged from 2 ({HEALTH_B[0]})" in detail
    assert HEALTH_B[0] in detail


def test_compact_records_dedupes_identical_absorbed_bodies():
    """Go mergeDetail keeps a cross-member seen set (exact normalized
    match): two absorbed members with the same body are folded once."""
    same_detail = CHAIN_B[1]
    out = analysis.compact_records([_rec(1, CHAIN_A), _rec(2, CHAIN_B),
                                    _rec(3, (CHAIN_C[0], same_detail))])
    assert out["merges"] == 2
    detail = out["improvements"][0]["detail"]
    assert CHAIN_A[1] in detail                      # canonical body first
    assert detail.count("Merged from") == 1          # the twin folded once
    assert f"Merged from 2 ({CHAIN_B[0]})" in detail


def test_compact_records_skips_out_of_scope_and_validates_thresholds():
    out = analysis.compact_records([_rec(1, HEALTH_A, status="filed"),
                                    _rec(2, HEALTH_B)])
    # the filed row is skipped; the lone survivor passes through unchanged
    assert out["skipped"] == 1 and out["merges"] == 0
    assert [p["source_ids"] for p in out["improvements"]] == [["2"]]
    with pytest.raises(ValueError):
        analysis.compact_records([], duplicate_threshold=0.5,
                                 related_threshold=0.8)


# ------------------------------------------------------------- queue passes
def test_compact_queue_rejects_inverted_thresholds_without_writing(db):
    a = repo.insert_proposal(db, HEALTH_A[0], "enhancement", "clams",
                             source="test", fingerprint="par-1",
                             detail=HEALTH_A[1])
    repo.insert_proposal(db, HEALTH_B[0], "enhancement", "clams",
                         source="test", fingerprint="par-2",
                         detail=HEALTH_B[1])
    result = compact_queue(db, duplicate_threshold=0.5, related_threshold=0.8)
    assert result.error == ("related threshold 0.80 must not exceed "
                            "duplicate threshold 0.50")
    assert not result.compacted
    row = db.execute("SELECT superseded_by FROM improvement_proposals "
                     "WHERE id=?", (a,)).fetchone()
    assert not row["superseded_by"]


def test_compact_queue_zero_thresholds_fall_back_to_defaults(db):
    repo.insert_proposal(db, HEALTH_A[0], "enhancement", "clams",
                         source="test", fingerprint="par-3",
                         detail=HEALTH_A[1])
    repo.insert_proposal(db, HEALTH_B[0], "enhancement", "clams",
                         source="test", fingerprint="par-4",
                         detail=HEALTH_B[1])
    result = compact_queue(db, duplicate_threshold=0, related_threshold=0)
    assert not result.error
    assert len(result.compacted) == 1
    assert result.merges == 1


def test_analyze_backlog_rejects_inverted_thresholds(db):
    with pytest.raises(ValueError, match="must not exceed"):
        analysis.analyze_backlog(db, [], duplicate_threshold=0.5,
                                 related_threshold=0.8)


# ---------------------------------------------------------------- as_dict
def test_as_dict_decodes_garbage_json_to_empty_lists():
    d = repo.as_dict({"id": 1, "title": "t", "evidence_json": "not json",
                      "source_ids_json": '{"nope": 1}'})
    assert d["evidence"] == [] and d["source_ids"] == []
    d = repo.as_dict({"id": 1, "title": "t",
                      "evidence_json": '[{"check": "run"}]',
                      "source_ids_json": '["7", "8"]'})
    assert d["evidence"] == [{"check": "run"}]
    assert d["source_ids"] == ["7", "8"]
