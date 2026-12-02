"""The canonical ``improvement_proposals`` repository over a migrated database.

Everything here runs against the real table as created by
``migrations/024_improvement_proposals.sql`` (the ``db`` fixture applies every
migration to a temporary file), so the DDL and the queries cannot drift apart
silently: a missing column or index fails here rather than in production.

Covers the queue's whole life cycle: intake -> triage -> filing -> deletion, plus
the ``target`` + ``title`` dedupe guard that stops the analyzer re-proposing the
same improvement on every terminal workflow.
"""
from __future__ import annotations

import sqlite3

import pytest

from clams.db import repo_improvements as repo


def _spec(index: int) -> dict:
    """One proposal, distinct in both dedupe keys."""
    return {"title": f"Proposal {index}",
            "kind": "bugfix" if index % 2 else "enhancement",
            "target": "clams" if index % 3 else "claudio",
            "detail": f"why {index} is worth doing",
            "source": "workflow-postmortem",
            "workflow_id": f"wf-{index}",
            "evidence": [{"source": "workflow-postmortem",
                          "workflow_id": f"wf-{index}"}]}


def _insert(conn: sqlite3.Connection, index: int, **extra) -> int:
    prop = _spec(index)
    prop.update(extra)
    proposal_id = repo.insert_proposal(conn, **prop)
    assert proposal_id is not None, f"proposal {index} was not queued"
    return int(proposal_id)


# ------------------------------------------------------------------ schema
def test_migrations_created_the_queue_table(db):
    """024 owns the DDL: the table and its status index exist after migrate()."""
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert repo.TABLE in tables

    cols = {r[1] for r in db.execute(
        f"PRAGMA table_info({repo.TABLE})").fetchall()}
    assert {"id", "workflow_id", "source", "target", "kind", "title", "detail",
            "evidence_json", "status", "issue_url", "created_at",
            "decided_at"} <= cols

    indexes = {r[1] for r in db.execute(
        f"PRAGMA index_list({repo.TABLE})").fetchall()}
    assert f"{repo.TABLE}_status" in indexes


def test_ensure_schema_is_idempotent_and_matches_the_migration(db):
    """The fallback re-runs cleanly and changes nothing about the shape."""
    before = {r[1] for r in db.execute(f"PRAGMA table_info({repo.TABLE})")}
    repo.ensure_schema(db)
    repo.ensure_schema(db)
    assert {r[1] for r in db.execute(f"PRAGMA table_info({repo.TABLE})")} == before


# ---------------------------------------------------------------- life cycle
def test_proposal_life_cycle(db):
    """insert -> pending list -> status filter -> decide -> file -> delete."""
    first = _insert(db, 1)
    second = _insert(db, 2)
    third = _insert(db, 3)

    # --- insert -> list: everything starts out pending
    pending = repo.list_proposals(db, repo.STATUS_PENDING)
    assert {p["id"] for p in pending} == {first, second, third}
    assert all(p["status"] == "pending" for p in pending)
    assert all(p["decided_at"] is None for p in pending)
    assert all(p["issue_url"] == "" for p in pending)

    stored = repo.get_proposal(db, first)
    assert stored["title"] == "Proposal 1"
    assert stored["target"] == _spec(1)["target"]
    assert stored["kind"] == _spec(1)["kind"]
    assert stored["workflow_id"] == "wf-1"
    assert stored["evidence"] == _spec(1)["evidence"]
    assert repo.get_proposal(db, 9999) is None

    # --- status filtering: accepted matches nothing yet, and no filter is all
    assert repo.list_proposals(db, repo.STATUS_ACCEPTED) == []
    # no status filter at all -> every row, whatever its status
    assert {p["id"] for p in repo.list_proposals(db)} == {first, second, third}
    assert repo.counts_by_status(db) == {repo.STATUS_PENDING: 3}
    assert [p["id"] for p in repo.list_by_status(db, repo.STATUS_PENDING)] == \
        [first, second, third]

    # --- set_decision: accepted, decided_at stamped, only the ids given
    outcome = repo.set_decision(db, [first, third], repo.STATUS_ACCEPTED)
    assert outcome["changed"] == 2
    assert outcome["changed_ids"] == [first, third]
    assert outcome["not_found"] == []

    assert repo.get_proposal(db, first)["status"] == repo.STATUS_ACCEPTED
    assert repo.get_proposal(db, third)["status"] == repo.STATUS_ACCEPTED
    assert repo.get_proposal(db, first)["decided_at"]
    assert repo.get_proposal(db, third)["decided_at"]
    # the untouched row is still pending with no decision stamped
    assert repo.get_proposal(db, second)["status"] == repo.STATUS_PENDING
    assert repo.get_proposal(db, second)["decided_at"] is None

    assert {p["id"] for p in repo.list_proposals(db, repo.STATUS_ACCEPTED)} == \
        {first, third}
    assert [p["id"] for p in repo.list_proposals(db, repo.STATUS_PENDING)] == \
        [second]
    assert repo.counts_by_status(db) == {repo.STATUS_ACCEPTED: 2,
                                         repo.STATUS_PENDING: 1}

    # an id that is not in the queue is reported, not applied
    missing = repo.set_decision(db, [first, 4242], repo.STATUS_ACCEPTED)
    assert missing["changed_ids"] == [first]
    assert missing["not_found"] == [4242]

    # --- mark_filed: stores the issue url, and only on an accepted row
    url = "https://github.com/clams/clams/issues/77"
    assert repo.mark_filed(db, first, url) is True
    filed = repo.get_proposal(db, first)
    assert filed["status"] == repo.STATUS_FILED
    assert filed["issue_url"] == url
    # a second delivery of the same outbox row must not re-file it
    assert repo.mark_filed(db, first, "https://example.invalid/other") is False
    assert repo.get_proposal(db, first)["issue_url"] == url
    # a pending row cannot be filed out from under the operator
    assert repo.mark_filed(db, second, url) is False

    # --- delete_proposals: exactly the listed ids go, the rest stay
    deleted = repo.delete_proposals(db, [first, third, 8888])
    assert deleted["changed_ids"] == [first, third]
    assert deleted["not_found"] == [8888]
    assert repo.get_proposal(db, first) is None
    assert repo.get_proposal(db, third) is None
    assert repo.get_proposal(db, second) is not None
    assert [p["id"] for p in repo.list_proposals(db)] == [second]


def test_delete_by_status_clears_one_status_only(db):
    """The planner drops refused rows in bulk and leaves the queue alone."""
    kept = _insert(db, 1)
    refused = _insert(db, 2)
    repo.set_decision(db, [refused], repo.STATUS_REFUSED)

    assert repo.delete_by_status(db, repo.STATUS_REFUSED) == [refused]
    assert repo.get_proposal(db, refused) is None
    assert [p["id"] for p in repo.list_proposals(db)] == [kept]
    assert repo.delete_by_status(db, repo.STATUS_REFUSED) == []


# -------------------------------------------------------------------- dedupe
def test_duplicate_target_and_title_is_deduped(db):
    """A repeat proposal returns no id and does not add a second row."""
    first = _insert(db, 1)
    prop = _spec(1)

    duplicate = repo.insert_proposal(db, title=prop["title"],
                                     kind=prop["kind"], target=prop["target"],
                                     source="again", detail="again",
                                     fingerprint="a-different-fingerprint")
    assert duplicate is None
    assert repo.counts_by_status(db) == {repo.STATUS_PENDING: 1}
    assert [p["id"] for p in repo.list_proposals(db)] == [first]

    # the same target+title through the analyzer's fingerprint too
    assert repo.insert_proposal(db, prop["title"], prop["kind"],
                                prop["target"], "postmortem",
                                "sha1-of-the-same-thing",
                                workflow_id="wf-9") is None
    assert len(repo.list_proposals(db)) == 1

    # same title, different target -> a genuinely different proposal
    other = repo.insert_proposal(db, prop["title"], prop["kind"], "claudio"
                                 if prop["target"] == "clams" else "clams",
                                 "postmortem", "sha1-other-target")
    assert other is not None
    assert len(repo.list_proposals(db)) == 2


def test_schema_rejects_a_duplicate_row_even_without_the_guard(db):
    """The UNIQUE(target, title) guard is in the schema, not just in Python."""
    _insert(db, 1)
    prop = _spec(1)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            f"INSERT INTO {repo.TABLE}(target, kind, title, created_at)"
            " VALUES(?,?,?,?)",
            (prop["target"], prop["kind"], prop["title"], repo.now_s()))


def test_api_alias_is_the_same_module_with_no_schema_of_its_own(db):
    """``clams.api.repo_improvements`` re-exports; it does not own the table."""
    from clams.api import repo_improvements as api_repo

    assert api_repo.insert_proposal is repo.insert_proposal
    assert api_repo.list_proposals is repo.list_proposals
    assert api_repo.mark_accepted is repo.mark_accepted
    assert api_repo.delete_proposals is repo.delete_proposals
    assert api_repo.ensure_schema is repo.ensure_schema
    assert not hasattr(api_repo, "SCHEMA")

    pid = api_repo.insert_proposal(db, "Alias insert", "enhancement", "clams",
                                   source="test", fingerprint="fp-alias")
    assert pid is not None
    assert api_repo.counts_by_status(db) == {repo.STATUS_PENDING: 1}
