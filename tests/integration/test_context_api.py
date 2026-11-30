"""Workflow context API + CLI: GET context, POST reset, memory prune.

In-process only: a migrated temp SQLite database behind FastAPI's ``TestClient``,
and the CLI driven through ``clams.cli.main`` with ``--db`` pointing at the same
file. No live Claudio, no network, no docker.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.context.events import ContextEvent
from clams.context.providers.builtin import BuiltinContextProvider
from clams.db import (connect, migrate, repo_projects, repo_tasks,
                      repo_workflows)

TOKEN = "test-token"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def app_db(tmp_path):
    path = str(tmp_path / "ctx.db")
    conn = connect(path)
    migrate(conn)
    yield conn, path
    conn.close()


@pytest.fixture()
def client(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(s)
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        yield c, conn, path


def _legacy_event(conn, workflow_id, seq, kind, *, task_id=None, tokens=0,
                  wire_bytes=0, meta=None, created_at="2026-01-01 00:00:00"):
    """One row in migration-017 ``context_events`` (the runtime log)."""
    conn.execute(
        "INSERT INTO context_events (workflow_id, task_id, seq, kind, tokens, "
        "wire_bytes, meta_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (workflow_id, task_id, seq, kind, tokens, wire_bytes,
         json.dumps(meta or {}), created_at))


def _seed(conn):
    """A running workflow with two tasks and a populated context log."""
    pid = repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, pid, "github", "ship it", 3)
    repo_workflows.set_status(conn, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["x"],
             "writable": ["*"], "repo": "o/r"}
    t1 = repo_tasks.create_task(conn, wf, 1, "one", "o", "a", brief)
    t2 = repo_tasks.create_task(conn, wf, 2, "two", "o", "a", brief,
                                depends_on=[1])
    for status in ("ready", "dispatched", "running", "success"):
        repo_tasks.transition(conn, t1, status)

    # runtime log: task 1 starts cold, task 2 reuses the session
    _legacy_event(conn, wf, 1, "turn", task_id=t1, tokens=1000, wire_bytes=4000,
                  meta={"input_tokens": 1000, "output_tokens": 200,
                        "cached_tokens": 0, "cold_start": True},
                  created_at="2026-01-01 00:00:01")
    _legacy_event(conn, wf, 2, "tool", task_id=t1, tokens=50,
                  meta={"input_tokens": 50, "output_tokens": 10,
                        "cached_tokens": 40},
                  created_at="2026-01-01 00:00:02")
    _legacy_event(conn, wf, 3, "turn", task_id=t2, tokens=1200, wire_bytes=4800,
                  meta={"input_tokens": 1200, "output_tokens": 300,
                        "cached_tokens": 900, "cold_start": False},
                  created_at="2026-01-01 00:00:03")
    # workflow-scoped event with no task_id at all
    _legacy_event(conn, wf, 4, "summary", task_id=None, tokens=77,
                  meta={"input_tokens": 77},
                  created_at="2026-01-01 00:00:04")

    # durable log: what the capsule actually renders
    provider = BuiltinContextProvider(conn)
    provider.append(ContextEvent.build(
        "objective", "Ship the workflow", "The operator asked for it.",
        workflow_id=wf))
    provider.append(ContextEvent.build(
        "decision", "Use sqlite", "No external service in the loop.",
        workflow_id=wf, task_id=t1))
    provider.append(ContextEvent.build(
        "change", "Added the endpoint", "GET + POST under /api/v1.",
        workflow_id=wf, task_id=t2))
    return wf, t1, t2


def _counts(conn, wf):
    legacy = conn.execute(
        "SELECT COUNT(*) AS n FROM context_events WHERE workflow_id=?",
        (wf,)).fetchone()["n"]
    durable = conn.execute(
        "SELECT COUNT(*) AS n FROM context_events_v2 WHERE workflow_id=?",
        (wf,)).fetchone()["n"]
    return {"legacy": legacy, "durable": durable}


# ------------------------------------------------------------------- GET
def test_get_returns_events_and_usage_rollup(client):
    c, conn, _ = client
    wf, t1, t2 = _seed(conn)

    r = c.get(f"/api/v1/workflows/{wf}/context")
    assert r.status_code == 200, r.text
    body = r.json()

    # events from BOTH logs, oldest first, each tagged with its source
    events = body["context_events"]
    assert len(events) == 7                      # 4 runtime + 3 durable
    # merged oldest-first; each table keeps its own monotonic seq counter
    assert [e["created_at"] for e in events] == sorted(
        e["created_at"] for e in events)
    for source in ("context_events", "context_events_v2"):
        seqs = [e["seq"] for e in events if e["source"] == source]
        assert seqs == sorted(seqs) and len(seqs) > 0
    assert {e["source"] for e in events} == {"context_events",
                                             "context_events_v2"}
    assert {e["kind"] for e in events} >= {"turn", "tool", "summary",
                                           "objective", "decision", "change"}

    usage = body["context_usage"]
    per_wf = usage["per_workflow"]
    assert per_wf["events"] == 7
    assert per_wf["input_tokens"] == 1000 + 50 + 1200 + 77 + sum(
        e["tokens"] for e in events if e["source"] == "context_events_v2")
    assert per_wf["output_tokens"] == 200 + 10 + 300
    assert per_wf["cached_tokens"] == 0 + 40 + 900

    # per-task buckets cover only task-scoped events
    per_task = usage["per_task"]
    assert set(per_task) == {t1, t2}
    assert per_task[t1]["cold_starts"] == 1
    assert per_task[t2]["cold_starts"] == 0
    assert per_task[t2]["session_reuse_rate"] == 1.0
    assert per_task[t1]["session_reuse_rate"] == 0.0

    # one cold start out of two instrumented turns => half the sessions reused
    assert usage["cold_start_count"] == 1
    assert usage["session_reuse_rate"] == 0.5
    assert usage["event_counts"]["total"] == 7
    assert usage["session_mode"] in ("per_task", "per_workflow")

    # the rendered capsule comes from the durable log
    cap = body["capsule"]
    assert cap["tokens"] > 0 and cap["budget_tokens"] == 24000
    assert "Ship the workflow" in cap["text"]
    assert cap["event_count"] == 3 and cap["skipped_events"] == 0
    assert cap["sections"]


def test_get_capsule_can_be_skipped_and_unknown_workflow_is_404(client):
    c, conn, _ = client
    wf, _, _ = _seed(conn)
    assert c.get(f"/api/v1/workflows/{wf}/context?render=false").json()["capsule"] is None
    assert c.get("/api/v1/workflows/nope/context").status_code == 404


def test_get_requires_auth(app_db):
    conn, path = app_db
    wf, _, _ = _seed(conn)
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as anon:
        assert anon.get(f"/api/v1/workflows/{wf}/context").status_code in (401, 403)


# ------------------------------------------------------------------ RESET
def test_reset_increments_session_gen_without_touching_events(client):
    c, conn, _ = client
    wf, _, _ = _seed(conn)
    before = _counts(conn, wf)
    gen_before = c.get(f"/api/v1/workflows/{wf}/context").json()[
        "context_usage"]["session_gen"]

    r = c.post(f"/api/v1/workflows/{wf}/context/reset",
               json={"reason": "operator reset"})
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["session_gen_after"] == body["session_gen_before"] + 1
    assert body["session_gen_before"] == gen_before
    assert body["context_events_unchanged"] is True
    assert body["context_events_before"] == body["context_events_after"]
    assert body["scopes"][0]["reason"] == "operator reset"
    assert body["session_ref"].endswith(f"g{body['session_gen_after']}")

    # the DB agrees with the response, in both directions
    assert _counts(conn, wf) == before
    row = conn.execute("SELECT session_gen, session_ref FROM workflows "
                       "WHERE workflow_id=?", (wf,)).fetchone()
    assert row["session_gen"] == gen_before + 1
    assert row["session_ref"] == body["session_ref"]

    again = c.post(f"/api/v1/workflows/{wf}/context/reset").json()
    assert again["session_gen_after"] == body["session_gen_after"] + 1
    assert _counts(conn, wf) == before

    # and the GET reflects the new generation with the log still intact
    after = c.get(f"/api/v1/workflows/{wf}/context").json()
    assert after["session"]["session_gen"] == gen_before + 2
    assert after["context_usage"]["event_counts"]["total"] == 7
    assert len(after["context_events"]) == 7


def test_reset_is_404_for_unknown_workflow(client):
    c, _, _ = client
    assert c.post("/api/v1/workflows/nope/context/reset").status_code == 404


# -------------------------------------------------------------------- CLI
def test_cli_context_json_matches_endpoint_payload(client, capsys, monkeypatch):
    from clams.cli import main
    c, conn, path = client
    wf, _, _ = _seed(conn)

    endpoint = c.get(f"/api/v1/workflows/{wf}/context").json()

    monkeypatch.setenv("CLAMS_DB_PATH", path)
    monkeypatch.setenv("CLAMS_API_TOKEN", TOKEN)
    assert main(["workflow", "context", wf, "--json", "--db", path]) == 0
    raw = capsys.readouterr().out.strip()
    parsed = json.loads(raw)                     # must parse as JSON

    assert parsed == endpoint

    # human-readable form works too and can print the capsule
    assert main(["workflow", "context", wf, "--render", "--db", path]) == 0
    text = capsys.readouterr().out
    assert "Ship the workflow" in text
    assert "cold starts" in text

    assert main(["workflow", "context", "nope", "--json", "--db", path]) == 1


def test_cli_memory_prune_applies_confidence_decay(client, capsys, monkeypatch):
    from clams.cli import _ensure_memory_schema, main
    _, conn, path = client
    # the same idempotent column-adding path the CLI itself uses
    _ensure_memory_schema(conn)
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 65 * 86400))
    fresh = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    # 65 days untouched -> two 30d windows -> 1.0 * 0.9**2 = 0.81 (kept)
    conn.execute("INSERT INTO project_memories (project_key, kind, key, value,"
                 " updated_at) VALUES ('o/r','convention','keep','use ruff',?)",
                 (old,))
    # decayed below 0.2 -> dropped (0.25 * 0.81 = 0.2025 -> kept; 0.20 * 0.81 -> out)
    conn.execute("INSERT INTO project_memories (project_key, kind, key, value,"
                 " confidence, updated_at) VALUES ('o/r','convention','stale',"
                 "'old fact',0.20,?)", (old,))
    conn.execute("INSERT INTO project_memories (project_key, kind, key, value,"
                 " updated_at) VALUES ('o/r','convention','recent','new',?)",
                 (fresh,))
    conn.commit()

    monkeypatch.setenv("CLAMS_DB_PATH", path)
    assert main(["workflow", "memory", "o/r", "--list", "--json",
                 "--db", path]) == 0
    preview = json.loads(capsys.readouterr().out.strip())
    assert preview["decay_rule"] == {"factor": 0.9, "every_days": 30,
                                     "drop_below": 0.2}
    by_key = {m["key"]: m for m in preview["memories"]}
    assert by_key["keep"]["periods_applied"] == 2
    assert abs(by_key["keep"]["decayed_confidence"] - 0.81) < 1e-6
    assert by_key["keep"]["dropped"] is False
    assert by_key["stale"]["dropped"] is True
    assert by_key["recent"]["periods_applied"] == 0
    # --list wrote nothing
    assert conn.execute("SELECT COUNT(*) n FROM project_memories"
                        ).fetchone()["n"] == 3

    assert main(["workflow", "memory", "o/r", "--prune", "--json",
                 "--db", path]) == 0
    pruned = json.loads(capsys.readouterr().out.strip())
    assert pruned["dropped"] == ["stale"]
    assert sorted(pruned["kept"]) == ["keep", "recent"]
    rows = {r["key"]: r["confidence"] for r in conn.execute(
        "SELECT key, confidence FROM project_memories")}
    assert "stale" not in rows
    assert abs(rows["keep"] - 0.81) < 1e-6

    # idempotent: the decay clock advanced by exactly the windows consumed
    assert main(["workflow", "memory", "o/r", "--prune", "--json",
                 "--db", path]) == 0
    again = json.loads(capsys.readouterr().out.strip())
    assert again["dropped"] == []
    assert abs({m["key"]: m["confidence"] for m in again["memories"]}["keep"]
               - 0.81) < 1e-6


# ------------------------------------------------------------------- DOCS
def test_docs_document_the_feature():
    doc = ROOT / "docs" / "workflow-memory.md"
    assert doc.exists() and doc.stat().st_size > 0
    text = doc.read_text()
    assert "workflow_session_mode" in text
    for needle in ("CLAMS_WORKFLOW_SESSION_MODE", "per_task", "per_workflow",
                   "context/reset", "workflow memory", "0.9", "0.2"):
        assert needle in text, needle


# ------------------------------------------- reset must not touch event rows
def _row_snapshot(conn, table, wf):
    """Every column of every row of `table` for `wf`, order-stable.

    A count only proves nothing was deleted; this proves nothing was rewritten
    either, which is the second half of "without deleting or mutating any
    context_events row".
    """
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM {table} WHERE workflow_id=? ORDER BY seq", (wf,))]


def test_reset_leaves_event_rows_byte_identical(client):
    c, conn, _ = client
    wf, _, _ = _seed(conn)
    conn.commit()
    before = {t: _row_snapshot(conn, t, wf)
              for t in ("context_events", "context_events_v2")}

    for _ in range(3):
        r = c.post(f"/api/v1/workflows/{wf}/context/reset",
                   json={"reason": "operator reset"})
        assert r.status_code == 200, r.text
        conn.commit()
        assert r.json()["context_events_unchanged"] is True
        for t, rows in before.items():
            assert _row_snapshot(conn, t, wf) == rows, t

    # the rollup still reads the same log after three roll-overs
    after = c.get(f"/api/v1/workflows/{wf}/context").json()
    assert after["context_usage"]["event_counts"]["total"] == 7
    assert after["context_usage"]["session_gen"] >= 3


# ------------------------------------- the CLI must be the package, not the
# ------------------------------------- shadowed legacy single module
def test_cli_entry_point_resolves_to_the_package():
    """`clams = "clams.cli:main"` has to land on ``src/clams/cli/``.

    The legacy ``src/clams/cli.py`` module still sits next to the package and
    Python prefers the package, but that ordering is the only thing keeping the
    ``workflow`` subcommands reachable. If it ever flips (a packaging change, an
    install that ships the module only), argparse answers ``workflow context``
    with a bare "invalid choice" and the feature looks broken with no error to
    grep. This pins the invariant.
    """
    import clams.cli as cli_pkg
    from clams.cli._cli import main as pkg_main

    pkg_dir = Path(cli_pkg.__file__).parent
    assert pkg_dir.name == "cli"
    assert (pkg_dir / "_cli.py").exists()
    assert cli_pkg.main is pkg_main
    # the decay rule the docs promise is importable from the package root
    assert (cli_pkg.MEMORY_DECAY_FACTOR, cli_pkg.MEMORY_DECAY_DAYS,
            cli_pkg.MEMORY_DROP_BELOW) == (0.9, 30, 0.2)


def test_cli_help_exposes_the_workflow_subcommands(capsys):
    from clams.cli import main

    with pytest.raises(SystemExit) as excinfo:
        main(["workflow", "--help"])
    assert excinfo.value.code == 0
    text = capsys.readouterr().out
    assert "context" in text and "memory" in text

    with pytest.raises(SystemExit) as excinfo:
        main(["workflow", "context", "--help"])
    assert excinfo.value.code == 0
    ctx_help = capsys.readouterr().out
    assert "--json" in ctx_help and "--render" in ctx_help

    with pytest.raises(SystemExit) as excinfo:
        main(["workflow", "memory", "--help"])
    assert excinfo.value.code == 0
    mem_help = capsys.readouterr().out
    assert "--json" in mem_help
    assert "--list" in mem_help and "--prune" in mem_help
