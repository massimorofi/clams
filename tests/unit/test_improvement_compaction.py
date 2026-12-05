"""Compaction of the improvements queue writes the merge lineage atomically.

``compact_queue`` consolidates duplicate/related queued improvements into one
successor and must write the linkage in the *same operation*: the successor's
``source_ids`` name every compacted improvement, each absorbed improvement's
``superseded_by`` points at the successor, and a failure mid-pass rolls the
whole compaction back so no partial linkage is ever visible. Nothing is ever
deleted, so the merge stays auditable before an issue is opened.
"""
from __future__ import annotations

import sqlite3

from clams.db import repo_improvements as repo
from clams.improvements import compaction
from clams.improvements.compaction import Compaction, CompactionResult, compact_queue


def _queue(conn: sqlite3.Connection, index: int, title: str, detail: str,
           **extra) -> int:
    pid = repo.insert_proposal(
        conn, title, "enhancement", "clams",
        source="workflow-postmortem", fingerprint=f"comp-{index}",
        detail=detail, **extra)
    assert pid is not None, f"proposal {index} was not queued"
    return int(pid)


# A duplicate pair: same normalized title, different raw wording, so both fit
# under the UNIQUE(target, title) guard yet ask for the same change.
DUP_A = ("Add retry to the GitHub client",
         "The GitHub client fails on transient 5xx responses; wrap its calls "
         "in a bounded retry so a single blip does not fail the workflow.")
DUP_B = ("add retry to the github client",
         "Add a bounded retry around GitHub client calls so transient 5xx "
         "responses do not fail the workflow.")
# A related pair: different titles, bodies scoring in the related band.
REL_C = ("Prune stale worktrees after merges",
         "Worktree cleanup after a merged workflow leaves stale branches "
         "behind; prune the worktree when the workflow finishes.")
REL_D = ("Harden worktree pruning for retried workflows",
         "Worktree cleanup after a retried workflow leaves stale branches "
         "behind; prune the worktree when the workflow is retried.")
# Unrelated: no other row comes close to it.
ALONE = ("Document the memory compact API",
         "The memory compact endpoint is undocumented; add its operations "
         "and dry-run semantics to the docs.")


def _fixture(conn: sqlite3.Connection) -> dict:
    return {
        "dup_a": _queue(conn, 1, *DUP_A),
        "dup_b": _queue(conn, 2, *DUP_B),
        "rel_c": _queue(conn, 3, *REL_C),
        "rel_d": _queue(conn, 4, *REL_D),
        "alone": _queue(conn, 5, *ALONE),
    }


# ------------------------------------------------------------------ linkage
def test_compaction_links_successor_and_every_compacted_source(db):
    """The acceptance criteria: the successor's source_ids contain every
    compacted source id, each compacted improvement's superseded_by equals
    the successor id, and no compacted source is left without a link."""
    ids = _fixture(db)
    result = compact_queue(db)

    assert result, result.error
    assert result.scanned == 5 and result.skipped == 0
    assert result.duplicates == 1 and result.merges == 1
    assert result.absorbed == 2

    # The duplicate pair collapses into its oldest member, the successor.
    successor = repo.get_proposal(db, ids["dup_a"])
    assert successor["source_ids"] == [str(ids["dup_a"]), str(ids["dup_b"])]
    assert successor["superseded_by"] == ""
    absorbed = repo.get_proposal(db, ids["dup_b"])
    assert absorbed["superseded_by"] == str(ids["dup_a"])

    # The related pair collapses the same way, recorded as a merge.
    merge = repo.get_proposal(db, ids["rel_c"])
    assert merge["source_ids"] == [str(ids["rel_c"]), str(ids["rel_d"])]
    assert repo.get_proposal(db, ids["rel_d"])["superseded_by"] == str(ids["rel_c"])

    # Every compacted source carries the successor link; the unrelated
    # improvement is untouched, and nothing was deleted or re-statused.
    for pid in (ids["dup_b"], ids["rel_d"]):
        row = repo.get_proposal(db, pid)
        assert row is not None
        assert row["superseded_by"] != ""
        assert row["status"] == repo.STATUS_PENDING
    untouched = repo.get_proposal(db, ids["alone"])
    assert untouched["superseded_by"] == ""
    assert untouched["source_ids"] == []

    # The returned record names each successor and what it absorbed.
    assert result.compacted == [
        Compaction(successor_id=ids["dup_a"],
                   source_ids=[str(ids["dup_a"]), str(ids["dup_b"])],
                   absorbed_ids=[ids["dup_b"]], related=False),
        Compaction(successor_id=ids["rel_c"],
                   source_ids=[str(ids["rel_c"]), str(ids["rel_d"])],
                   absorbed_ids=[ids["rel_d"]], related=True),
    ]


def test_package_exports_the_compaction_surface():
    """compact_queue and its result types are part of the public surface."""
    from clams import improvements

    assert improvements.compact_queue is compaction.compact_queue
    assert improvements.CompactionResult is CompactionResult
    assert improvements.Compaction is Compaction


# ------------------------------------------------------------ merge detail
def test_related_merge_folds_bodies_into_the_successor_detail(db):
    """A related successor keeps its own detail and folds each absorbed body
    in under its Merged-from lineage marker, so the merge is auditable."""
    ids = _fixture(db)
    result = compact_queue(db)
    assert result, result.error

    detail = repo.get_proposal(db, ids["rel_c"])["detail"]
    assert detail == (
        f"{REL_C[1]}\n\n"
        f"Merged from {ids['rel_d']} ({REL_D[0]}):\n{REL_D[1]}")


def test_duplicate_group_keeps_the_canonical_detail(db):
    """A pure duplicate set keeps the canonical body; only the lineage moves."""
    ids = _fixture(db)
    result = compact_queue(db)
    assert result, result.error

    assert repo.get_proposal(db, ids["dup_a"])["detail"] == DUP_A[1]


# ---------------------------------------------------------------- atomicity
class _FailingStore:
    """The real repository, but its ``fail_on``-th write raises, to prove the
    compaction is one operation: whatever was written before the failure must
    roll back with it."""

    def __init__(self, fail_on: int) -> None:
        self.fail_on = fail_on
        self.writes = 0

    def ensure_schema(self, conn):
        repo.ensure_schema(conn)

    def list_proposals(self, conn, status=None, limit=None):
        return repo.list_proposals(conn, status, limit)

    def _maybe_fail(self):
        self.writes += 1
        if self.writes == self.fail_on:
            raise RuntimeError("linkage write failed")

    def set_lineage(self, conn, proposal_id, **kwargs):
        self._maybe_fail()
        return repo.set_lineage(conn, proposal_id, **kwargs)

    def update_detail(self, conn, proposal_id, detail):
        self._maybe_fail()
        return repo.update_detail(conn, proposal_id, detail)


def test_failure_mid_pass_rolls_the_whole_linkage_back(db):
    """The successor's source_ids, the folded detail and every superseded_by
    are written in one transaction: a failure on the last absorbed link must
    leave the queue exactly as it was."""
    ids = _fixture(db)
    # Write order per group: successor source_ids, merged detail, absorbed
    # link -- fail on the third write, mid-linkage.
    result = compact_queue(db, store=_FailingStore(fail_on=3))

    assert not result
    assert "linkage write failed" in result.error
    assert db.in_transaction is False
    for pid in ids.values():
        row = repo.get_proposal(db, pid)
        assert row["superseded_by"] == ""
        assert row["source_ids"] == []
    assert repo.get_proposal(db, ids["rel_c"])["detail"] == REL_C[1]


def test_compaction_joins_a_caller_transaction(db):
    """Inside an open transaction (drain_commands) the writes join it instead
    of committing early: a rollback by the caller discards the compaction."""
    ids = _fixture(db)
    db.execute("BEGIN IMMEDIATE")
    try:
        result = compact_queue(db)
        assert result, result.error
        assert repo.get_proposal(db, ids["dup_b"])["superseded_by"] == \
            str(ids["dup_a"])
        assert db.in_transaction is True
    finally:
        db.rollback()

    assert repo.get_proposal(db, ids["dup_a"])["source_ids"] == []
    assert repo.get_proposal(db, ids["dup_b"])["superseded_by"] == ""


# -------------------------------------------------------------- convergence
def test_absorbed_sources_are_skipped_on_a_second_pass(db):
    """Rows already carrying a superseded_by stand still: a re-scan collapses
    nothing again and the first pass's lineage is preserved verbatim."""
    ids = _fixture(db)
    first = compact_queue(db)
    assert first, first.error

    second = compact_queue(db)
    assert second, second.error
    assert second.compacted == []
    assert second.scanned == 5 and second.skipped == 2

    assert repo.get_proposal(db, ids["dup_a"])["source_ids"] == \
        first.compacted[0].source_ids
    assert repo.get_proposal(db, ids["dup_b"])["superseded_by"] == \
        str(ids["dup_a"])
    assert repo.get_proposal(db, ids["rel_c"])["source_ids"] == \
        first.compacted[1].source_ids


# -------------------------------------------------------------- scope guard
def test_terminal_improvements_are_never_compacted(db):
    """A filed improvement already has an issue: its pending twin is left
    standing alone rather than compacted into it."""
    filed = _queue(db, 6, "Fix the webhook retry",
                   "The webhook client does not retry on 5xx responses.",
                   status=repo.STATUS_FILED)
    pending = _queue(db, 7, "fix the webhook retry!",
                     "The webhook client does not retry on 5xx responses; "
                     "add a bounded retry.")
    result = compact_queue(db)

    assert result, result.error
    assert result.compacted == []
    assert result.scanned == 2 and result.skipped == 1
    assert repo.get_proposal(db, pending)["superseded_by"] == ""
    assert repo.get_proposal(db, filed)["source_ids"] == []


def test_compaction_never_crosses_targets(db):
    """Identical asks aimed at different targets are different codebases:
    they are never compacted into one successor."""
    clams_id = _queue(db, 8, "Tighten the release checklist",
                      "The release checklist misses the changelog step; add "
                      "it before tagging.")
    claudio_id = repo.insert_proposal(
        db, "Tighten the release checklist", "enhancement", "claudio",
        source="workflow-postmortem", fingerprint="comp-9",
        detail="The release checklist misses the changelog step; add it "
               "before tagging.")
    assert claudio_id is not None

    result = compact_queue(db)
    assert result, result.error
    assert result.compacted == []
    assert repo.get_proposal(db, clams_id)["superseded_by"] == ""
    assert repo.get_proposal(db, claudio_id)["source_ids"] == []