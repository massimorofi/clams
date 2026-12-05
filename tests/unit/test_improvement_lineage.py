"""``superseded_by`` compaction lineage on the improvement queue (migration 027).

The two lineage fields -- ``superseded_by`` (the successor reference on an
absorbed improvement) and ``source_ids`` (the successor's consolidated source
ids) -- must round-trip through the real table as created by the migrations,
and every improvement written before 027 must keep loading with empty
defaults so the existing queue stays valid.
"""
from __future__ import annotations

import json
import sqlite3

from clams.db import connect, migrate
from clams.db import repo_improvements as repo


def _insert(conn: sqlite3.Connection, index: int = 1, **extra) -> int:
    pid = repo.insert_proposal(
        conn, f"Proposal {index}", "enhancement", "clams",
        source="workflow-postmortem", fingerprint=f"fp-{index}",
        detail=f"why {index} is worth doing", **extra)
    assert pid is not None, f"proposal {index} was not queued"
    return int(pid)


# ------------------------------------------------------------------ schema
def test_migration_027_added_the_lineage_columns(db):
    """The migrated table carries both lineage columns."""
    cols = {r[1] for r in db.execute(
        f"PRAGMA table_info({repo.TABLE})").fetchall()}
    assert {"superseded_by", "source_ids_json"} <= cols


def test_ensure_schema_backfills_lineage_on_a_pre_027_queue(tmp_path):
    """A queue created before 027 gets the columns, and its rows stay valid
    with the empty defaults."""
    path = tmp_path / "legacy.db"
    conn = connect(str(path))
    # The exact 024 shape: everything except the two lineage columns.
    conn.execute(f"""
        CREATE TABLE {repo.TABLE} (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            workflow_id   TEXT NOT NULL DEFAULT '',
            source        TEXT NOT NULL DEFAULT '',
            target        TEXT NOT NULL DEFAULT '',
            kind          TEXT NOT NULL DEFAULT '',
            title         TEXT NOT NULL DEFAULT '',
            detail        TEXT NOT NULL DEFAULT '',
            fingerprint   TEXT NOT NULL DEFAULT '',
            evidence_json TEXT,
            status        TEXT NOT NULL DEFAULT 'pending',
            issue_url     TEXT NOT NULL DEFAULT '',
            created_at    TEXT NOT NULL,
            decided_at    TEXT,
            UNIQUE(target, title)
        )""")
    conn.execute(
        f"INSERT INTO {repo.TABLE}(target, kind, title, created_at)"
        " VALUES('clams', 'bugfix', 'Legacy proposal', '2026-01-01T00:00:00.000Z')")
    legacy_id = int(conn.execute(
        f"SELECT id FROM {repo.TABLE}").fetchone()[0])

    repo.ensure_schema(conn)
    repo.ensure_schema(conn)  # idempotent

    row = repo.get_proposal(conn, legacy_id)
    assert row is not None
    assert row["title"] == "Legacy proposal"
    assert row["superseded_by"] == ""
    assert row["source_ids"] == []
    conn.close()


# ---------------------------------------------------------------- defaults
def test_improvement_without_lineage_loads_with_empty_defaults(db):
    """A plain intake proposal reads back superseded_by='' and source_ids=[]."""
    pid = _insert(db, 1)

    row = repo.get_proposal(db, pid)
    assert row["superseded_by"] == ""
    assert row["source_ids"] == []

    listed = repo.list_proposals(db, repo.STATUS_PENDING)
    assert [p["superseded_by"] for p in listed] == [""]
    assert [p["source_ids"] for p in listed] == [[]]


# ------------------------------------------------------------- round trips
def test_insert_carries_lineage_and_round_trips_through_storage(db):
    """Values set at creation come back from get/list through the table."""
    pid = _insert(db, 2, superseded_by="4242",
                  source_ids=["1", "2", "4242"])

    row = repo.get_proposal(db, pid)
    assert row["superseded_by"] == "4242"
    assert row["source_ids"] == ["1", "2", "4242"]

    listed = repo.get_proposal(db, pid)  # every reader shares as_dict
    assert listed["source_ids"] == ["1", "2", "4242"]
    # stored as JSON text, not a Python repr
    raw = db.execute(f"SELECT source_ids_json FROM {repo.TABLE} WHERE id=?",
                     (pid,)).fetchone()[0]
    assert json.loads(raw) == ["1", "2", "4242"]


def test_set_lineage_updates_successor_reference_and_source_ids(db):
    """set_lineage sets one side, then the other, and both persist."""
    absorbed = _insert(db, 3)
    successor = _insert(db, 4)

    # the absorbed improvement points at its successor
    assert repo.set_lineage(db, absorbed, superseded_by=str(successor)) is True
    assert repo.get_proposal(db, absorbed)["superseded_by"] == str(successor)
    # ...and is untouched otherwise
    row = repo.get_proposal(db, absorbed)
    assert row["source_ids"] == []
    assert row["status"] == repo.STATUS_PENDING

    # the successor records the consolidated source ids
    assert repo.set_lineage(
        db, successor,
        source_ids=[str(absorbed), str(successor)]) is True
    row = repo.get_proposal(db, successor)
    assert row["source_ids"] == [str(absorbed), str(successor)]
    assert row["superseded_by"] == ""

    # a combined call updates both fields at once
    other = _insert(db, 5)
    assert repo.set_lineage(db, other, superseded_by="1",
                            source_ids=["1"]) is True
    row = repo.get_proposal(db, other)
    assert row["superseded_by"] == "1"
    assert row["source_ids"] == ["1"]

    # clearing: '' removes the successor reference, [] the source list
    assert repo.set_lineage(db, absorbed, superseded_by="") is True
    assert repo.get_proposal(db, absorbed)["superseded_by"] == ""
    assert repo.set_lineage(db, successor, source_ids=[]) is True
    assert repo.get_proposal(db, successor)["source_ids"] == []

    # an id that is not in the queue is reported, not applied
    assert repo.set_lineage(db, 9999, superseded_by="x") is False
    assert repo.get_proposal(db, 9999) is None
    # a no-field call still reports row existence
    assert repo.set_lineage(db, other) is True
    assert repo.set_lineage(db, 9999) is False


def test_lineage_persists_across_reopen(db, tmp_path):
    """The lineage columns are real storage: a fresh connection sees them."""
    path = tmp_path / "lineage-reopen.db"
    conn = connect(str(path))
    migrate(conn)
    pid = _insert(conn, 6)
    repo.set_lineage(conn, pid, superseded_by="7", source_ids=["6", "7"])
    conn.close()

    conn = connect(str(path))
    row = repo.get_proposal(conn, pid)
    assert row["superseded_by"] == "7"
    assert row["source_ids"] == ["6", "7"]
    conn.close()


# ------------------------------------------------------------------ alias
def test_api_alias_reexports_set_lineage(db):
    """The backwards-compatible alias exposes the lineage writer too."""
    from clams.api import repo_improvements as api_repo

    assert api_repo.set_lineage is repo.set_lineage
    pid = _insert(db, 7)
    assert api_repo.set_lineage(db, pid, superseded_by="8") is True
    assert api_repo.get_proposal(db, pid)["superseded_by"] == "8"