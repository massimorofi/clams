"""#311: pre-dispatch premise validator — drop/reframe before dispatch."""
from __future__ import annotations

import json

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import premise
from clams.planner.dispatch import dispatch_ready


def _workspace(tmp_path):
    """A tiny codebase: src/pkg/core.py defines dispatch_ready + TaskRunner."""
    ws = tmp_path / "ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "src" / "pkg" / "core.py").write_text(
        "def dispatch_ready(conn):\n    return conn\n\n\n"
        "class TaskRunner:\n    pass\n")
    (ws / "src" / "pkg" / "util.py").write_text("def helper():\n    pass\n")
    return ws


def _task(db, ws, objective, acceptance="a", writable=("src/pkg/core.py",)):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    db.execute("UPDATE workflows SET workspace_path=? WHERE workflow_id=?",
               (str(ws), wf))
    brief = {"objective": objective, "acceptance": acceptance,
             "run": ["pytest -q"], "writable": list(writable),
             "repo": "o/r", "base_ref": "main"}
    tid = repo_tasks.create_task(db, wf, 1, "t1", objective, acceptance, brief)
    return wf, tid


def _bus_publishes(db):
    return db.execute("SELECT COUNT(*) AS n FROM outbox "
                      "WHERE kind='bus_publish'").fetchone()["n"]


# --- drops ---------------------------------------------------------------

def test_premise_drops_task_with_nonexistent_file(db, tmp_path):
    """A task premised on a file that does not exist is blocked before
    dispatch, with the reason recorded on the task record."""
    s = Settings(_env_file=None)
    wf, tid = _task(db, _workspace(tmp_path),
                    "Fix the crash in `src/pkg/missing.py`")
    got = dispatch_ready(db, InMemoryBus(), s)
    assert got == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "false premise" in row["error_log"]
    assert "src/pkg/missing.py" in row["error_log"]
    # no dispatch message was ever queued for the executor
    assert _bus_publishes(db) == 0
    events = [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='task' AND ref=?",
        (tid,)).fetchall()]
    assert any("premise check dropped" in e for e in events)


def test_premise_drops_task_with_nonexistent_symbol(db, tmp_path):
    s = Settings(_env_file=None)
    wf, tid = _task(db, _workspace(tmp_path),
                    "Update `ghost_symbol_zqx` to return 42")
    assert dispatch_ready(db, InMemoryBus(), s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "ghost_symbol_zqx" in row["error_log"]
    assert _bus_publishes(db) == 0


def test_premise_drops_task_with_false_consumer_premise(db, tmp_path):
    """"update the consumers of X" presupposes X exists; X does not."""
    s = Settings(_env_file=None)
    wf, tid = _task(db, _workspace(tmp_path),
                    "Update all consumers of `ghost_consumer_qq` in the repo")
    assert dispatch_ready(db, InMemoryBus(), s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "ghost_consumer_qq" in row["error_log"]


# --- reframes ------------------------------------------------------------

def test_premise_reframes_fixable_file_path(db, tmp_path):
    """core.py exists under a different directory: the path is corrected
    into the brief and the task dispatches with the fixed reference."""
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    wf, tid = _task(db, _workspace(tmp_path),
                    "Fix the bug in `src/missing_dir/core.py`")
    assert dispatch_ready(db, bus, s) == [tid]
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "dispatched"
    brief = json.loads(row["brief_json"])
    assert "src/pkg/core.py" in brief["objective"]
    assert "src/missing_dir/core.py" not in brief["objective"]
    assert _bus_publishes(db) == 1


def test_premise_reframes_symbol_typo(db, tmp_path):
    s = Settings(_env_file=None)
    wf, tid = _task(db, _workspace(tmp_path),
                    "Fix `dispatch_reaady` in `src/pkg/core.py`")
    assert dispatch_ready(db, InMemoryBus(), s) == [tid]
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "dispatched"
    assert "dispatch_ready" in json.loads(row["brief_json"])["objective"]
    assert "dispatch_reaady" not in json.loads(row["brief_json"])["objective"]


# --- valid tasks pass through unchanged -----------------------------------

def test_premise_valid_task_dispatches_unchanged(db, tmp_path):
    s = Settings(_env_file=None)
    wf, tid = _task(db, _workspace(tmp_path),
                    "Fix `dispatch_ready` in `src/pkg/core.py`")
    before = repo_tasks.get_task(db, tid)["brief_json"]
    assert dispatch_ready(db, InMemoryBus(), s) == [tid]
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "dispatched"
    assert row["brief_json"] == before          # untouched
    assert row["error_log"] is None


def test_premise_no_workspace_dispatches_unchanged(db):
    """Nothing to resolve against: the gate is inert, dispatch proceeds."""
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    tid = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    assert dispatch_ready(db, InMemoryBus(), s) == [tid]


# --- ordering: validation happens before any executor dispatch ------------

def test_premise_validation_runs_before_dispatch(db, tmp_path, monkeypatch):
    order = []
    from clams.planner import dispatch as dispatch_mod
    real_check = dispatch_mod.premise.check_brief
    real_claim = dispatch_mod.repo_tasks.claim_for_dispatch

    def spy_check(*args, **kwargs):
        order.append("validate")
        return real_check(*args, **kwargs)

    def spy_claim(*args, **kwargs):
        order.append("claim")
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(dispatch_mod.premise, "check_brief", spy_check)
    monkeypatch.setattr(dispatch_mod.repo_tasks, "claim_for_dispatch",
                        spy_claim)
    s = Settings(_env_file=None)
    _task(db, _workspace(tmp_path), "Fix `dispatch_ready` in `src/pkg/core.py`")
    dispatch_ready(db, InMemoryBus(), s)
    assert order and order[0] == "validate"
    assert "claim" in order
    assert order.index("validate") < order.index("claim")


def test_premise_dropped_task_never_reaches_claim(db, tmp_path, monkeypatch):
    """A dropped premise must not even be claimed, let alone published."""
    from clams.planner import dispatch as dispatch_mod
    claims = []
    real_claim = dispatch_mod.repo_tasks.claim_for_dispatch
    monkeypatch.setattr(
        dispatch_mod.repo_tasks, "claim_for_dispatch",
        lambda *a, **k: (claims.append(a[1]), real_claim(*a, **k))[1])
    s = Settings(_env_file=None)
    wf, tid = _task(db, _workspace(tmp_path),
                    "Fix the crash in `src/pkg/missing.py`")
    assert dispatch_ready(db, InMemoryBus(), s) == []
    assert tid not in claims
    assert _bus_publishes(db) == 0


# --- direct unit tests of the validator ------------------------------------

def test_check_brief_no_workspace_is_valid():
    brief = {"objective": "Fix `src/nope.py`", "acceptance": "a"}
    v = premise.check_brief(brief, None)
    assert v.status == premise.VALID


def test_check_brief_creation_context_is_not_a_premise(tmp_path):
    ws = _workspace(tmp_path)
    brief = {"objective": "Create `src/pkg/newmod.py` with a `brand_thing()` "
                          "function", "acceptance": "a"}
    v = premise.check_brief(brief, str(ws))
    assert v.status == premise.VALID


def test_check_brief_dotted_external_symbol_is_skipped(tmp_path):
    ws = _workspace(tmp_path)
    brief = {"objective": "Call `json.loads()` and `sqlite3.connect()` in "
                          "`src/pkg/core.py`", "acceptance": "a"}
    v = premise.check_brief(brief, str(ws))
    assert v.status == premise.VALID


def test_check_brief_drops_missing_file(tmp_path):
    ws = _workspace(tmp_path)
    brief = {"objective": "Fix the crash in `src/pkg/missing.py`",
             "acceptance": "a"}
    v = premise.check_brief(brief, str(ws))
    assert v.status == premise.DROPPED
    assert "src/pkg/missing.py" in v.reason
