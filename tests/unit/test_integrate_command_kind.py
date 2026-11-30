"""`integrate` command kind: schema + repo plumbing (behaviour is covered in
test_planner_commands.py). Mirrors test_recovery_command_kind.py.
"""
from __future__ import annotations

import sqlite3

from clams.db import connect, migrate, repo_commands, schema_version
from clams.db.conn import MIGRATIONS_DIR

NEW_KIND = "integrate"
MIGRATION = "023_commands_integrate_kind"


def _migration_ledger(conn: sqlite3.Connection) -> list[str]:
    version = schema_version(conn)
    return [f.stem for f in sorted(MIGRATIONS_DIR.glob("*.sql"))
            if int(f.name.split("_", 1)[0]) <= version]


def test_integrate_is_a_known_command_kind() -> None:
    assert NEW_KIND in repo_commands.COMMAND_KINDS


def test_insert_command_accepts_integrate(db: sqlite3.Connection) -> None:
    command_id = repo_commands.insert_command(
        db, NEW_KIND, {}, "operator", target="wf-1")
    row = repo_commands.get(db, command_id)
    assert row is not None
    assert row["kind"] == NEW_KIND
    assert row["target"] == "wf-1"


def test_kind_check_constraint_accepts_integrate(db: sqlite3.Connection) -> None:
    ddl = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='commands'"
    ).fetchone()["sql"]
    assert f"'{NEW_KIND}'" in ddl


def test_migration_023_recorded_as_applied(db: sqlite3.Connection,
                                           tmp_path) -> None:
    assert MIGRATION in _migration_ledger(db)

    fresh = connect(str(tmp_path / "fresh.db"))
    try:
        assert f"{MIGRATION}.sql" in migrate(fresh)
        assert MIGRATION in _migration_ledger(fresh)
    finally:
        fresh.close()
