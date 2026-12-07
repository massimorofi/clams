"""#313: acceptance-criteria gate — declared stack + concrete required outputs.

Every task spec must declare its language/stack and concrete required outputs;
the gate verifies those declared criteria instead of generic pass conditions,
rejects specs missing them before dispatch, and flags stack drift when the
declared stack conflicts with codebase evidence.
"""
from __future__ import annotations

import json

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import criteria
from clams.planner.dispatch import dispatch_ready


def _workspace(tmp_path):
    """A tiny Python codebase (the stack the specs below declare)."""
    ws = tmp_path / "ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "pyproject.toml").write_text("[project]\nname = 'pkg'\n")
    (ws / "src" / "pkg" / "core.py").write_text(
        "def dispatch_ready(conn):\n    return conn\n")
    return ws


def _task(db, ws, brief):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    db.execute("UPDATE workflows SET workspace_path=? WHERE workflow_id=?",
               (str(ws), wf))
    tid = repo_tasks.create_task(db, wf, 1, "t1", brief["objective"],
                                 brief["acceptance"], brief)
    return wf, tid


def _base_brief(**over):
    brief = {
        "objective": "Add input validation to the login form",
        "acceptance": "invalid input is rejected with a clear message",
        "run": ["pytest -q"], "writable": ["src/**"], "repo": "o/r",
        "base_ref": "main",
        "language": "python",
        "acceptance_criteria": [
            "`validate_login()` returns False for an empty password"],
    }
    brief.update(over)
    return brief


def _bus_publishes(db):
    return db.execute("SELECT COUNT(*) AS n FROM outbox "
                      "WHERE kind='bus_publish'").fetchone()["n"]


def _events(db, tid):
    return [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='task' AND ref=?",
        (tid,)).fetchall()]


# --- specs missing language/stack or required outputs are rejected ----------

def test_acceptance_criteria_missing_language_rejected_before_dispatch(db,
                                                                       tmp_path):
    s = Settings(_env_file=None)
    brief = _base_brief()
    del brief["language"]
    wf, tid = _task(db, _workspace(tmp_path), brief)
    assert dispatch_ready(db, InMemoryBus(), s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "language/stack" in row["error_log"]
    assert _bus_publishes(db) == 0
    assert any("acceptance criteria gate rejected" in e
               for e in _events(db, tid))


def test_acceptance_criteria_missing_required_outputs_rejected(db, tmp_path):
    s = Settings(_env_file=None)
    brief = _base_brief()
    del brief["acceptance_criteria"]
    wf, tid = _task(db, _workspace(tmp_path), brief)
    assert dispatch_ready(db, InMemoryBus(), s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "required outputs" in row["error_log"]
    assert _bus_publishes(db) == 0


def test_acceptance_criteria_empty_required_outputs_rejected(db, tmp_path):
    s = Settings(_env_file=None)
    brief = _base_brief(acceptance_criteria=[])
    wf, tid = _task(db, _workspace(tmp_path), brief)
    assert dispatch_ready(db, InMemoryBus(), s) == []
    assert repo_tasks.get_task(db, tid)["status"] == "blocked"


# --- a generic criterion fails the gate -------------------------------------

def test_acceptance_criteria_generic_criterion_fails_gate(db, tmp_path):
    s = Settings(_env_file=None)
    brief = _base_brief(acceptance_criteria=["works"])
    wf, tid = _task(db, _workspace(tmp_path), brief)
    assert dispatch_ready(db, InMemoryBus(), s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "generic" in row["error_log"]
    assert _bus_publishes(db) == 0


def test_acceptance_criteria_generic_phrase_fails_gate():
    v = criteria.check_spec(
        {"language": "python", "acceptance_criteria": ["the code is good"]},
        None)
    assert v.status == criteria.REJECTED
    assert v.generic == ["the code is good"]


def test_acceptance_criteria_gate_verifies_declared_criteria(db, tmp_path):
    """Two specs identical except for the declared criterion: the concrete one
    dispatches and the generic one is blocked. The verdict comes from the
    declared criteria, not from generic pass conditions."""
    s = Settings(_env_file=None)
    ws = _workspace(tmp_path)
    wf_good, tid_good = _task(db, ws, _base_brief())
    assert dispatch_ready(db, InMemoryBus(), s) == [tid_good]
    assert repo_tasks.get_task(db, tid_good)["status"] == "dispatched"
    wf_bad, tid_bad = _task(db, ws,
                            _base_brief(acceptance_criteria=["works"]))
    assert dispatch_ready(db, InMemoryBus(), s) == []
    bad = repo_tasks.get_task(db, tid_bad)
    assert bad["status"] == "blocked"
    assert "generic" in bad["error_log"]
    assert _bus_publishes(db) == 1


def test_acceptance_criteria_stack_alias_missing_outputs_rejected(db,
                                                                  tmp_path):
    """`stack` is an accepted spelling of the declared language."""
    s = Settings(_env_file=None)
    brief = _base_brief()
    brief["stack"] = brief.pop("language")
    del brief["acceptance_criteria"]
    wf, tid = _task(db, _workspace(tmp_path), brief)
    assert dispatch_ready(db, InMemoryBus(), s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "required outputs" in row["error_log"]
    assert "language/stack" not in row["error_log"]


# --- stack drift ------------------------------------------------------------

def test_stack_drift_declared_mismatch_flagged(db, tmp_path):
    """A 'go' task dropped onto a Python codebase is flagged as drift."""
    s = Settings(_env_file=None)
    brief = _base_brief(language="go")
    wf, tid = _task(db, _workspace(tmp_path), brief)
    assert dispatch_ready(db, InMemoryBus(), s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "stack drift" in row["error_log"]
    assert _bus_publishes(db) == 0
    assert any("stack drift flagged" in e for e in _events(db, tid))


def test_stack_drift_matching_stack_not_flagged(tmp_path):
    v = criteria.check_spec(
        {"language": "python",
         "acceptance_criteria": ["`validate_login()` returns False"]},
        str(_workspace(tmp_path)))
    assert v.status == criteria.VALID
    assert v.drift == ""


# --- a concrete spec passes the gate ----------------------------------------

def test_acceptance_criteria_concrete_spec_passes_gate(db, tmp_path):
    s = Settings(_env_file=None)
    wf, tid = _task(db, _workspace(tmp_path), _base_brief())
    assert dispatch_ready(db, InMemoryBus(), s) == [tid]
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "dispatched"
    assert row["error_log"] is None
    assert _bus_publishes(db) == 1


# --- legacy specs (pre-#313) are untouched ----------------------------------

def test_acceptance_criteria_legacy_spec_without_contract_passes(db, tmp_path):
    """A brief that predates the contract declares nothing to check."""
    s = Settings(_env_file=None)
    brief = {"objective": "Add input validation to the login form",
             "acceptance": "invalid input is rejected",
             "run": ["pytest -q"], "writable": ["src/**"], "repo": "o/r",
             "base_ref": "main"}
    wf, tid = _task(db, _workspace(tmp_path), brief)
    assert dispatch_ready(db, InMemoryBus(), s) == [tid]


# --- direct unit tests of the gate ------------------------------------------

def test_acceptance_criteria_check_spec_missing_both():
    v = criteria.check_spec({"acceptance_criteria": ["`x()` returns 1"]}, None)
    assert v.status == criteria.REJECTED
    assert "language/stack" in v.missing


def test_acceptance_criteria_check_spec_no_contract_is_valid():
    v = criteria.check_spec({"objective": "o", "acceptance": "a"}, None)
    assert v.status == criteria.VALID


def test_acceptance_criteria_check_spec_drift_detection(tmp_path):
    v = criteria.check_spec(
        {"stack": "rust",
         "acceptance_criteria": ["`cargo test` exits 0"]},
        str(_workspace(tmp_path)))
    assert v.status == criteria.DRIFT
    assert "rust" in v.drift and "python" in v.drift


def test_acceptance_criteria_is_concrete_variants():
    assert criteria.is_concrete("`validate_login()` returns False")
    assert criteria.is_concrete("pytest -q tests/test_login.py exits 0")
    assert not criteria.is_concrete("works")
    assert not criteria.is_concrete("it works")
    assert not criteria.is_concrete("done")
