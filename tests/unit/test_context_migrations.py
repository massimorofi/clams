"""Context migrations 020/021/022 apply to a temp DB and produce the schema
the workflow-context feature needs: new workflows columns, context_events,
context_usage (+ lazily-created project_memories) and their indexes.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from clams.db import connect, migrate, schema_version
from clams.db import repo_projects
from clams.db import conn as db_conn
from clams.db.conn import db_integrity_ok

#: Always the migrations/ dir of this checkout: never CLAMS_MIGRATIONS_DIR or a
#: CWD-relative one, so the test is deterministic wherever pytest is invoked.
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"

CONTEXT_MIGRATIONS = (
    "020_workflow_context.sql",
    "021_context_events.sql",
    "022_context_usage.sql",
)

WORKFLOW_CONTEXT_COLUMNS = (
    "session_ref",
    "session_gen",
    "workspace_path",
    "checkpoint_sha",
    "context_summary",
    "context_tokens",
    "session_mode",
)


def _columns(db, table) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _indexes(db, table) -> set[str]:
    return {row["name"] for row in db.execute(f"PRAGMA index_list({table})")}


def _tables(db) -> set[str]:
    return {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


@pytest.fixture(autouse=True)
def _pinned_migrations_dir(monkeypatch):
    """migrate() must read this checkout's migrations/, whatever the ambient
    CLAMS_MIGRATIONS_DIR / CWD happens to be where pytest runs."""
    monkeypatch.setattr(db_conn, "MIGRATIONS_DIR", MIGRATIONS_DIR, raising=False)


def _seed_workflow(db, wf="w1", repo="o/r"):
    pid = repo_projects.upsert_project(db, repo)
    db.execute(
        "INSERT INTO workflows(workflow_id, project_id, source, goal, status) "
        "VALUES(?, ?, 'adhoc', 'goal', 'running')", (wf, pid))
    return wf


# --------------------------------------------------------------- numbering
def test_context_migrations_present_and_ordered():
    names = sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))
    for name in CONTEXT_MIGRATIONS:
        assert name in names, f"{name} missing from {MIGRATIONS_DIR}"
    versions = [int(n.split("_", 1)[0]) for n in names]
    assert versions == sorted(set(versions)), "migration numbers must be unique"
    # 016-018 come after 015_skill_lifecycle.sql and are the newest of the set
    # (later migrations may exist in other branches, so do not pin the max).
    assert {16, 17, 18} <= set(versions)
    assert all(v >= 16 for v in versions[-3:]), "016-018 must sort last"


# ----------------------------------------------------------------- apply
def test_migrations_apply_to_temp_db(tmp_path):
    db = connect(str(tmp_path / "clams.db"))
    try:
        applied = migrate(db)
        for name in CONTEXT_MIGRATIONS:
            assert name in applied
        assert schema_version(db) >= 18
        assert migrate(db) == []          # idempotent
        assert db_integrity_ok(db)
    finally:
        db.close()


# ------------------------------------------------------ 016 workflows
def test_workflows_has_context_columns(db):
    cols = _columns(db, "workflows")
    missing = set(WORKFLOW_CONTEXT_COLUMNS) - cols
    assert not missing, f"workflows is missing {sorted(missing)}"


def test_workflow_context_defaults(db):
    wf = _seed_workflow(db)
    row = db.execute("SELECT * FROM workflows WHERE workflow_id=?",
                     (wf,)).fetchone()
    assert row["session_ref"] is None
    assert row["session_gen"] == 0
    assert row["workspace_path"] is None
    assert row["checkpoint_sha"] is None
    assert row["context_summary"] is None
    assert row["context_tokens"] == 0
    assert row["session_mode"] is None     # NULL = inherit CLAMS_WORKFLOW_SESSION_MODE
    # and the columns are writable
    db.execute(
        "UPDATE workflows SET session_ref=?, session_gen=1, workspace_path=?, "
        "checkpoint_sha=?, context_summary=?, context_tokens=120, "
        "session_mode='per_workflow' WHERE workflow_id=?",
        ("sess-1", "/work/w1", "abc123", "summary text", wf))
    row = db.execute("SELECT session_ref, session_gen, workspace_path, "
                     "checkpoint_sha, context_summary, context_tokens, "
                     "session_mode FROM workflows WHERE workflow_id=?",
                     (wf,)).fetchone()
    assert tuple(row) == ("sess-1", 1, "/work/w1", "abc123", "summary text",
                          120, "per_workflow")


# --------------------------------------------------- 017 context_events
def test_context_events_table_and_indexes(db):
    assert "context_events" in _tables(db)
    assert {"idx_ctx_wf_seq", "idx_ctx_wf_kind",
            "idx_ctx_task"} <= _indexes(db, "context_events")
    assert {"workflow_id", "task_id", "seq", "kind", "tokens", "wire_bytes",
            "meta_json", "created_at"} <= _columns(db, "context_events")


def test_context_events_append_only_roundtrip(db):
    wf = _seed_workflow(db)
    for seq, kind in ((1, "turn"), (2, "tool"), (3, "compact")):
        db.execute(
            "INSERT INTO context_events(workflow_id, task_id, seq, kind, "
            "tokens, wire_bytes, meta_json) VALUES(?,?,?,?,?,?,?)",
            (wf, "t1", seq, kind, seq * 10, seq * 100, '{"n": %d}' % seq))
    rows = db.execute("SELECT seq, kind, tokens FROM context_events "
                      "WHERE workflow_id=? ORDER BY seq", (wf,)).fetchall()
    assert [(r["seq"], r["kind"], r["tokens"]) for r in rows] == [
        (1, "turn", 10), (2, "tool", 20), (3, "compact", 30)]


def test_context_events_seq_unique_per_workflow(db):
    wf = _seed_workflow(db)
    db.execute("INSERT INTO context_events(workflow_id, seq, kind) "
               "VALUES(?,1,'turn')", (wf,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO context_events(workflow_id, seq, kind) "
                   "VALUES(?,1,'turn')", (wf,))
    # a different workflow may reuse seq 1
    wf2 = _seed_workflow(db, wf="w2", repo="o/r2")
    db.execute("INSERT INTO context_events(workflow_id, seq, kind) "
               "VALUES(?,1,'turn')", (wf2,))


def test_context_events_kind_check_and_fk(db):
    wf = _seed_workflow(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO context_events(workflow_id, seq, kind) "
                   "VALUES(?,1,'banana')", (wf,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO context_events(workflow_id, seq, kind) "
                   "VALUES('nope',1,'turn')")


# ---------------------------------------------------- 018 context_usage
def test_context_usage_table_and_index(db):
    assert "context_usage" in _tables(db)
    assert "idx_usage_wf" in _indexes(db, "context_usage")
    assert {"workflow_id", "session_ref", "session_gen", "events",
            "input_tokens", "output_tokens", "context_tokens",
            "peak_wire_bytes", "compactions",
            "updated_at"} <= _columns(db, "context_usage")


def test_context_usage_one_row_per_workflow(db):
    wf = _seed_workflow(db)
    db.execute("INSERT INTO context_usage(workflow_id, session_ref, events, "
               "context_tokens, peak_wire_bytes) VALUES(?, 'sess-1', 3, 900, "
               "4096)", (wf,))
    row = db.execute("SELECT * FROM context_usage WHERE workflow_id=?",
                     (wf,)).fetchone()
    assert row["events"] == 3 and row["context_tokens"] == 900
    assert row["compactions"] == 0
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO context_usage(workflow_id) VALUES(?)", (wf,))


def test_project_memories_is_created_and_unique_on_key(db):
    # lazily created: the table exists after migrate but holds no rows
    assert "project_memories" in _tables(db)
    assert db.execute("SELECT COUNT(*) FROM project_memories").fetchone()[0] == 0
    db.execute("INSERT INTO project_memories(project_key, kind, key, value) "
               "VALUES('o/r', 'fact', 'db', 'sqlite')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO project_memories(project_key, kind, key, value) "
                   "VALUES('o/r', 'fact', 'db', 'other')")
    # a different kind or key is a different memory
    db.execute("INSERT INTO project_memories(project_key, kind, key, value) "
               "VALUES('o/r', 'convention', 'db', 'sqlite')")
    db.execute("INSERT INTO project_memories(project_key, kind, key, value) "
               "VALUES('o/r', 'fact', 'cache', 'redis')")
    assert db.execute("SELECT COUNT(*) FROM project_memories").fetchone()[0] == 3
