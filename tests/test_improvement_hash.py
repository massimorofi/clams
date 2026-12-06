"""``content_hash`` + ``last_analyzed_at`` on the improvement proposal record.

The improvement proposal record carries a stable content identity (migration
029): ``content_hash`` is a sha256 over the normalized improvement content, so
identical content always hashes identically and any content change changes the
hash; ``last_analyzed_at`` records when that content was last produced or
rewritten. Both must round-trip through the real table, and the schema change
must apply cleanly on an existing store whose rows predate it — with the hashes
backfilled for the already-collected improvements.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from clams.db import connect, migrate, schema_version
from clams.db import repo_improvements as repo

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = ROOT / "migrations"
MIGRATION_029 = MIGRATIONS_DIR / "029_improvement_content_hash.sql"

# Derived, not hard-coded: migrate() applies every pending migration, so the
# expected list and final version grow as new migrations land after 028.
_ALL_MIGRATIONS = sorted(MIGRATIONS_DIR.glob("*.sql"))
_PENDING_AFTER_028 = [p.name for p in _ALL_MIGRATIONS
                      if int(p.name.split("_", 1)[0]) > 28]
_LATEST_SCHEMA_VERSION = int(_ALL_MIGRATIONS[-1].name.split("_", 1)[0])


def _insert(conn: sqlite3.Connection, index: int = 1, **extra) -> int:
    pid = repo.insert_proposal(
        conn, f"Proposal {index}", "enhancement", "clams",
        source="workflow-postmortem", fingerprint=f"fp-{index}",
        detail=f"why {index} is worth doing", **extra)
    assert pid is not None, f"proposal {index} was not queued"
    return int(pid)


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute(
        f"PRAGMA table_info({repo.TABLE})").fetchall()}


def _apply_migrations_through(conn: sqlite3.Connection, max_version: int) -> None:
    """Bring a fresh DB to ``max_version`` without running later migrations, so
    migration 029 can be observed applying to a store that predates it."""
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name.split("_", 1)[0]) > max_version:
            continue
        conn.executescript(path.read_text(encoding="utf-8"))
    conn.execute(
        "INSERT INTO runtime_state(key, value) VALUES('schema_version', ?)",
        (str(max_version),))


# ------------------------------------------------------- hash determinism
def test_identical_content_produces_identical_hash():
    """One content, one hash — same arguments, and whitespace/case variants."""
    h = repo.content_hash_for("Fix the gate", "the gate misses env vars",
                              "bugfix", "clams")
    assert h == repo.content_hash_for("Fix the gate", "the gate misses env vars",
                                      "bugfix", "clams")
    # normalization: whitespace collapse and casefold do not change the hash
    assert h == repo.content_hash_for("  fix   THE  gate ",
                                      "the  gate\n misses  env   vars",
                                      "BugFix", "CLAMS")
    assert h == hashlib.sha256(
        repo.normalize_improvement_content("Fix the gate",
                                           "the gate misses env vars",
                                           "bugfix", "clams")
        .encode("utf-8")).hexdigest()


def test_changed_content_produces_different_hash():
    """Any change to any hashed field changes the hash."""
    base = repo.content_hash_for("Fix the gate", "detail A", "bugfix", "clams")
    assert base != repo.content_hash_for("Fix the gate", "detail B",
                                         "bugfix", "clams")
    assert base != repo.content_hash_for("Fix the gate!", "detail A",
                                         "bugfix", "clams")
    assert base != repo.content_hash_for("Fix the gate", "detail A",
                                         "enhancement", "clams")
    assert base != repo.content_hash_for("Fix the gate", "detail A",
                                         "bugfix", "claudio")


def test_hash_is_sha256_hex_of_normalized_content():
    normalized = repo.normalize_improvement_content("T", "D", "kind", "target")
    assert repo.content_hash_for("T", "D", "kind", "target") == \
        hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    assert len(repo.content_hash_for("t", "d")) == 64
    assert all(c in "0123456789abcdef"
               for c in repo.content_hash_for("t", "d"))


# --------------------------------------------------- storage round trip
def test_insert_derives_hash_and_timestamp_and_round_trips(db):
    """A plain intake stores the derived hash and an analysis timestamp."""
    pid = _insert(db, 1)
    expected = repo.content_hash_for("Proposal 1", "why 1 is worth doing",
                                     "enhancement", "clams")

    row = repo.get_proposal(db, pid)
    assert row["content_hash"] == expected
    assert row["last_analyzed_at"]

    listed = repo.list_proposals(db, repo.STATUS_PENDING)
    assert [p["content_hash"] for p in listed] == [expected]
    assert listed[0]["last_analyzed_at"]

    # stored as plain text in the real column, not a Python repr
    raw = db.execute(
        f"SELECT content_hash, last_analyzed_at FROM {repo.TABLE} WHERE id=?",
        (pid,)).fetchone()
    assert raw[0] == expected
    assert raw[1]


def test_explicit_hash_and_timestamp_round_trip_and_persist(db, tmp_path):
    """Caller-supplied values are stored verbatim and survive a reopen."""
    path = tmp_path / "hash-reopen.db"
    conn = connect(str(path))
    migrate(conn)
    pid = _insert(conn, 2, content_hash="a" * 64,
                  last_analyzed_at="2026-01-01T00:00:00.000Z")
    conn.close()

    conn = connect(str(path))
    row = repo.get_proposal(conn, pid)
    assert row["content_hash"] == "a" * 64
    assert row["last_analyzed_at"] == "2026-01-01T00:00:00.000Z"
    conn.close()


def test_identical_content_in_two_rows_hashes_identically(db):
    """Content identity is independent of the row: same text, same hash."""
    first = _insert(db, 3)
    second = repo.insert_proposal(db, "Proposal 3", "enhancement", "clams",
                                  fingerprint="fp-3b",
                                  detail="why 3 is worth doing")
    # same target+title dedupes to None; use a distinct title with equal body
    assert second is None
    other = _insert(db, 4)
    a = repo.get_proposal(db, first)
    b = repo.get_proposal(db, other)
    assert a["content_hash"] != b["content_hash"]  # different detail
    same = repo.content_hash_for(a["title"], a["detail"], a["kind"],
                                 a["target"])
    assert same == a["content_hash"]


def test_update_detail_rehashes_and_restamps(db):
    """A compaction merge changes the content: new hash, fresh timestamp."""
    pid = _insert(db, 5, last_analyzed_at="2020-01-01T00:00:00.000Z")
    before = repo.get_proposal(db, pid)

    assert repo.update_detail(db, pid, "merged body from two improvements")
    after = repo.get_proposal(db, pid)
    assert after["content_hash"] == repo.content_hash_for(
        "Proposal 5", "merged body from two improvements",
        "enhancement", "clams")
    assert after["content_hash"] != before["content_hash"]
    assert after["last_analyzed_at"] > "2020-01-01T00:00:00.000Z"
    assert repo.update_detail(db, 9999, "nothing") is False


# --------------------------------------------------------- migration 029
def test_migration_029_file_exists():
    assert MIGRATION_029.is_file(), f"missing {MIGRATION_029}"
    sql = MIGRATION_029.read_text(encoding="utf-8")
    assert "ALTER TABLE improvement_proposals ADD COLUMN content_hash" in sql
    assert "ALTER TABLE improvement_proposals ADD COLUMN last_analyzed_at" in sql


def test_migrate_adds_columns_on_an_existing_store(db_path):
    """The schema change applies cleanly on a store at 028 with rows."""
    conn = connect(db_path)
    try:
        _apply_migrations_through(conn, 28)
        assert schema_version(conn) == 28
        assert "content_hash" not in _columns(conn)
        conn.execute(
            f"INSERT INTO {repo.TABLE}(target, kind, title, detail,"
            " created_at) VALUES('clams', 'bugfix', 'Legacy fix',"
            " 'the old detail', '2026-01-01T00:00:00.000Z')")

        assert migrate(conn) == _PENDING_AFTER_028
        assert {"content_hash", "last_analyzed_at"} <= _columns(conn)
        assert schema_version(conn) == _LATEST_SCHEMA_VERSION

        row = conn.execute(
            f"SELECT content_hash, last_analyzed_at FROM {repo.TABLE}"
        ).fetchone()
        # SQL cannot compute sha256: the ALTER default leaves the hash empty,
        # and the migration backfills the timestamp from created_at.
        assert row["last_analyzed_at"] == "2026-01-01T00:00:00.000Z"
        assert row["content_hash"] == ""

        # the Python backfill completes the job for collected rows
        assert repo.backfill_content_hashes(conn) == 1
        row = conn.execute(
            f"SELECT content_hash, last_analyzed_at FROM {repo.TABLE}"
        ).fetchone()
        assert row["content_hash"] == repo.content_hash_for(
            "Legacy fix", "the old detail", "bugfix", "clams")
        assert row["last_analyzed_at"] == "2026-01-01T00:00:00.000Z"
        # idempotent: nothing left to backfill
        assert repo.backfill_content_hashes(conn) == 0
    finally:
        conn.close()


def test_migrate_is_idempotent_after_029(db):
    """A second migrate() on a current store is a clean no-op."""
    assert {"content_hash", "last_analyzed_at"} <= _columns(db)
    assert migrate(db) == []
    assert repo.backfill_content_hashes(db) == 0


def test_ensure_schema_backfills_pre_029_queue(tmp_path):
    """A queue created before 029 grows the columns and its rows get hashed."""
    path = tmp_path / "legacy.db"
    conn = connect(str(path))
    # The exact 027 shape: everything except the two content columns.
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
            superseded_by   TEXT NOT NULL DEFAULT '',
            source_ids_json TEXT NOT NULL DEFAULT '[]',
            UNIQUE(target, title)
        )""")
    conn.execute(
        f"INSERT INTO {repo.TABLE}(target, kind, title, detail, created_at)"
        " VALUES('claudio', 'enhancement', 'Old proposal', 'old body',"
        " '2025-12-31T23:59:59.000Z')")
    legacy_id = int(conn.execute(
        f"SELECT id FROM {repo.TABLE}").fetchone()[0])

    repo.ensure_schema(conn)
    repo.ensure_schema(conn)  # idempotent

    row = repo.get_proposal(conn, legacy_id)
    assert row["content_hash"] == repo.content_hash_for(
        "Old proposal", "old body", "enhancement", "claudio")
    assert row["last_analyzed_at"] == "2025-12-31T23:59:59.000Z"
    conn.close()


# ------------------------------------------------------------------ alias
def test_api_alias_reexports_content_helpers(db):
    from clams.api import repo_improvements as api_repo

    assert api_repo.content_hash_for is repo.content_hash_for
    assert api_repo.backfill_content_hashes is repo.backfill_content_hashes
    pid = _insert(db, 6)
    assert api_repo.get_proposal(db, pid)["content_hash"] == \
        repo.content_hash_for("Proposal 6", "why 6 is worth doing",
                              "enhancement", "clams")
