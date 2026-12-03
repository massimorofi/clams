"""external_id dedupe on claudio_learnings.

Proves the contract added by migrations/026_learnings_external_id.sql and the
ensure_schema DDL in clams.db.repo_learnings:

* ``UNIQUE(source, external_id)`` rejects/ignores a second insert with the
  same ``(source, external_id)`` pair (no duplicate row);
* rows with a NULL ``external_id`` are never deduped against each other
  (SQLite UNIQUE treats NULLs as distinct);
* the migration and the in-code DDL stay in sync: migrating an old-shape
  table preserves rows and yields the same constraint as ``ensure_schema``.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from clams.db import repo_learnings as rl
from clams.db import conn as db_conn
from clams.db.conn import connect, migrate

#: Always the migrations/ dir of this checkout: never CLAMS_MIGRATIONS_DIR or
#: a CWD-relative one, so the test is deterministic wherever pytest runs.
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
MIGRATION = MIGRATIONS_DIR / "026_learnings_external_id.sql"

#: claudio_learnings as ensure_schema created it before external_id existed.
OLD_SCHEMA = """
CREATE TABLE claudio_learnings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL CHECK (source IN ('executor', 'planner')),
    text       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'done')),
    created_at TEXT NOT NULL
)
"""


@pytest.fixture(autouse=True)
def _pinned_migrations_dir(monkeypatch):
    monkeypatch.setattr(db_conn, "MIGRATIONS_DIR", MIGRATIONS_DIR, raising=False)


@pytest.fixture()
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    rl.ensure_schema(conn)
    yield conn
    conn.close()


def _count(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        f"SELECT COUNT(*) FROM {rl.TABLE}").fetchone()[0])


def _unique_columns(conn: sqlite3.Connection) -> list[tuple[str, ...]]:
    """Column tuples of every UNIQUE index on the table."""
    out: list[tuple[str, ...]] = []
    for idx in conn.execute(f"PRAGMA index_list({rl.TABLE})"):
        if not idx["unique"]:
            continue
        cols = tuple(
            row["name"] for row in
            conn.execute(f"PRAGMA index_info({idx['name']})")
        )
        out.append(cols)
    return out


def _apply_026(conn: sqlite3.Connection) -> None:
    """Run migration 026 statement-by-statement, like conn.migrate() does."""
    sql = MIGRATION.read_text(encoding="utf-8")
    buf = ""
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf += line + "\n"
        if sqlite3.complete_statement(buf):
            conn.execute(buf)
            buf = ""
    assert not buf.strip()


# ------------------------------------------------------- ensure_schema DDL

def test_ensure_schema_declares_unique_source_external_id(db):
    assert ("source", "external_id") in _unique_columns(db)
    ddl = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (rl.TABLE,)).fetchone()[0]
    assert "external_id TEXT" in ddl
    assert "UNIQUE(source, external_id)" in ddl


# ------------------------------------------------- dedupe via the helper

def test_second_insert_same_source_external_id_is_ignored(db):
    first = rl.insert_learning_once(db, "executor", "learning A",
                                    external_id="ext-1")
    assert first is not None and first > 0

    second = rl.insert_learning_once(db, "executor", "learning A again",
                                     external_id="ext-1")
    assert second is None
    assert _count(db) == 1

    row = rl.get_learning(db, first)
    assert row["external_id"] == "ext-1"
    assert row["text"] == "learning A"          # the first row wins


def test_same_external_id_different_source_is_allowed(db):
    a = rl.insert_learning_once(db, "executor", "from executor",
                                external_id="ext-1")
    b = rl.insert_learning_once(db, "planner", "from planner",
                                external_id="ext-1")
    assert a is not None and b is not None and a != b
    assert _count(db) == 2


def test_null_external_ids_are_not_deduped(db):
    ids = [rl.insert_learning(db, "executor", "internal learning")
           for _ in range(3)]
    assert len(set(ids)) == 3
    assert _count(db) == 3
    for learning_id in ids:
        assert rl.get_learning(db, learning_id)["external_id"] is None


def test_null_external_ids_not_deduped_even_with_same_text(db):
    a = rl.insert_learning(db, "planner", "same text", external_id=None)
    b = rl.insert_learning(db, "planner", "same text", external_id="")
    assert a != b
    assert _count(db) == 2


def test_plain_insert_with_duplicate_external_id_raises(db):
    rl.insert_learning(db, "executor", "first", external_id="ext-9")
    with pytest.raises(sqlite3.IntegrityError):
        rl.insert_learning(db, "executor", "duplicate", external_id="ext-9")
    assert _count(db) == 1


def test_insert_learning_once_requires_external_id(db):
    with pytest.raises(ValueError):
        rl.insert_learning_once(db, "executor", "no key", external_id=None)
    assert _count(db) == 0


def test_list_and_aggregate_expose_external_id(db):
    rl.insert_learning_once(db, "planner", "deduped", external_id="ext-7")
    rl.insert_learning(db, "planner", "internal")
    items = rl.list_learnings(conn=db, source="planner")
    assert {i["external_id"] for i in items} == {None, "ext-7"}
    assert all("external_id" in i for i in rl.aggregate_improvements(db))


# --------------------------------------------------------- migration 026

def test_migration_file_exists_and_matches_ensure_schema(tmp_path):
    assert MIGRATION.is_file()
    conn = connect(str(tmp_path / "t.db"))
    try:
        assert "026_learnings_external_id.sql" in migrate(conn)
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (rl.TABLE,)).fetchone()[0]
        assert "UNIQUE(source, external_id)" in ddl
        assert ("source", "external_id") in _unique_columns(conn)
    finally:
        conn.close()


def test_migration_preserves_rows_and_adds_dedupe(tmp_path):
    path = str(tmp_path / "old.db")
    conn = connect(path)
    try:
        conn.execute(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO claudio_learnings(source, text, status, created_at)"
            " VALUES('executor', 'old one', 'pending', '2026-01-01T00:00:00.000Z')")
        conn.execute(
            "INSERT INTO claudio_learnings(source, text, status, created_at)"
            " VALUES('planner', 'old two', 'done', '2026-01-02T00:00:00.000Z')")
        _apply_026(conn)

        rows = rl.list_learnings(conn)
        assert [r["id"] for r in rows] == [2, 1]        # ids preserved
        assert all(r["external_id"] is None for r in rows)

        # constraint is live after the rebuild...
        assert rl.insert_learning_once(conn, "executor", "ext",
                                       external_id="ext-1") is not None
        with pytest.raises(sqlite3.IntegrityError):
            rl.insert_learning(conn, "executor", "dup", external_id="ext-1")
        # ...and the helper dedupes on the migrated table.
        assert rl.insert_learning_once(conn, "executor", "ext again",
                                       external_id="ext-1") is None
        # NULL external_ids still never dedupe against each other.
        rl.insert_learning(conn, "executor", "internal a")
        rl.insert_learning(conn, "executor", "internal b")
        assert _count(conn) == 5
    finally:
        conn.close()
