"""CLI surface: migrate / status / command / healthcheck."""
from __future__ import annotations

import json

import pytest

from clams.cli import main
from clams.db.conn import MIGRATIONS_DIR

# Derived, not hard-coded: stays correct as new migrations land.
LATEST_SCHEMA_VERSION = max(
    int(p.name.split("_", 1)[0]) for p in MIGRATIONS_DIR.glob("*.sql"))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAMS_DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("CLAMS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CLAMS_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("CLAMS_CONFIG_FILE", str(tmp_path / "none.yaml"))
    monkeypatch.delenv("CLAMS_ROLE", raising=False)
    return tmp_path


def test_migrate_then_status(env, capsys):
    assert main(["migrate"]) == 0
    capsys.readouterr()
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "== clams status ==" in out
    assert f"Schema      v{LATEST_SCHEMA_VERSION}" in out
    assert "Planner" in out and "no heartbeat" in out
    assert "Alerts      none open" in out


def test_status_json(env, capsys):
    assert main(["migrate"]) == 0
    capsys.readouterr()
    assert main(["status", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema_version"] == LATEST_SCHEMA_VERSION


def test_command_pause(env, capsys):
    """`clams command pause` queues a command; the planner drains it."""
    main(["migrate"])
    assert main(["command", "pause", "--by", "operator"]) == 0
    from clams.config import Settings
    from clams.db import connect, repo_commands, repo_runtime
    from clams.planner.commands import drain_commands
    conn = connect(Settings(_env_file=None).db_path)
    assert len(repo_commands.fetch_new(conn)) == 1
    drain_commands(conn)
    assert repo_runtime.is_paused(conn)
    conn.close()


def test_healthcheck_planner_fails_without_heartbeat(env):
    main(["migrate"])
    assert main(["healthcheck", "planner"]) == 1   # no heartbeat yet


def test_healthcheck_planner_ok_after_heartbeat(env):
    main(["migrate"])
    from clams.config import Settings
    from clams.db import connect, repo_runtime
    conn = connect(Settings(_env_file=None).db_path)
    repo_runtime.heartbeat(conn)
    conn.close()
    assert main(["healthcheck", "planner"]) == 0


def test_workflow_integrate_cli(env, capsys):
    """`clams workflow integrate <id>` queues an integrate command for a done
    workflow; unknown or non-done workflows are refused before any write."""
    main(["migrate"])
    from clams.config import Settings
    from clams.db import connect, repo_commands, repo_projects, repo_workflows
    conn = connect(Settings(_env_file=None).db_path)
    pid = repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, pid, "adhoc", "goal")

    assert main(["workflow", "integrate", "nope"]) == 1
    assert main(["workflow", "integrate", wf]) == 1      # not done yet
    assert len(repo_commands.fetch_new(conn)) == 0       # refused, no write

    repo_workflows.set_status(conn, wf, "done")
    assert main(["workflow", "integrate", wf, "--by", "ops"]) == 0
    rows = repo_commands.fetch_new(conn)
    assert len(rows) == 1
    assert rows[0]["kind"] == "integrate"
    assert rows[0]["target"] == wf
    assert rows[0]["issued_by"] == "ops"
    conn.close()
