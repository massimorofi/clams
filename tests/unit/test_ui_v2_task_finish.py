"""UI v2 task finish time (migration 018).

`tasks.finished_at` answers "when did this task stop" for the task list: it is
stamped with the *transition* timestamp on every terminal transition
(success / failed / cancelled / blocked, including a waiting_input expiry that
lands on blocked) and cleared back to NULL whenever a task leaves a terminal
state (requeue_infra, requeue_after_lease, operator retry / re-dispatch).

`started_at` keeps the mirror-image rule: a queued task never has one, a running
task always has one. Everything is asserted at the repo layer — the API and the
frontend read the same column and are out of scope here.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from clams.db import repo_commands, repo_projects, repo_tasks, repo_workflows
from clams.db.conn import MIGRATIONS_DIR, schema_version
from clams.planner import commands as planner_commands

MIGRATIONS = Path(MIGRATIONS_DIR)
#: frozen clock used to prove finished_at is the transition instant
STAMP = "2026-01-01 09:30:00"
LATER = "2026-01-01 10:00:00"

BRIEF = {"objective": "o", "acceptance": "a", "run": ["pytest"],
         "writable": ["src/**"], "repo": "o/r"}


@pytest.fixture()
def wf(db):
    pid = repo_projects.upsert_project(db, "o/r")
    return repo_workflows.create_workflow(db, pid, "adhoc", "goal")


def _task(db, wf, seq=1, **kw):
    return repo_tasks.create_task(db, wf, seq, f"task {seq}", "o", "a",
                                   dict(BRIEF), **kw)


def _running(db, wf, *, max_attempts=1, seq=1):
    """pending -> ready -> dispatched -> running -> (id, attempt, token)."""
    tid = _task(db, wf, seq, max_attempts=max_attempts)
    repo_tasks.transition(db, tid, "ready")
    claimed = repo_tasks.claim_for_dispatch(db, tid, lease_seconds=120)
    row = repo_tasks.on_started(db, tid, claimed["attempt"],
                                claimed["lease_token"], "e1", "s1", 180)
    assert row["status"] == "running"
    return tid, claimed["attempt"], claimed["lease_token"]


# ----------------------------------------------------------------- schema
def test_migration_018_exists_and_adds_the_column(db):
    sql = MIGRATIONS / "018_task_finished_at.sql"
    assert sql.is_file()
    assert "finished_at" in sql.read_text()
    cols = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
    assert "finished_at" in cols


def test_schema_version_is_the_highest_migration_number(db):
    numbers = sorted(int(p.name.split("_", 1)[0])
                     for p in MIGRATIONS.glob("*.sql"))
    assert 18 in numbers
    assert schema_version(db) == max(numbers)


# ------------------------------------------------------- (a) queued: no times
def test_queued_task_has_null_started_at_and_finished_at(db, wf):
    tid = _task(db, wf)
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "pending"
    assert row["started_at"] is None
    assert row["finished_at"] is None

    repo_tasks.transition(db, tid, "ready")
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "ready"
    assert row["started_at"] is None, "a queued task must not have started_at"
    assert row["finished_at"] is None

    claimed = repo_tasks.claim_for_dispatch(db, tid, lease_seconds=120)
    assert claimed["status"] == "dispatched"
    assert claimed["started_at"] is None
    assert claimed["finished_at"] is None


# ------------------------------------------------------ (b) running: only start
def test_running_task_has_started_at_and_null_finished_at(db, wf):
    tid, attempt, token = _running(db, wf)
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "running"
    assert row["started_at"] is not None
    assert row["finished_at"] is None, "a running task must not have finished_at"

    # liveness traffic moves updated_at, never the finish time
    hb = repo_tasks.on_heartbeat(db, tid, attempt, token, turns_used=3)
    assert hb["finished_at"] is None
    renewed = repo_tasks.renew_lease(db, tid, attempt, token, 120)
    assert renewed["finished_at"] is None
    assert renewed["started_at"] == row["started_at"]


# ------------------------------- (c) terminal: finished_at == the transition ts
def _to_terminal(db, wf, how, *, seq=1):
    """Drive a running task into a terminal state ``how``; returns task_id."""
    tid, attempt, token = _running(db, wf, max_attempts=1, seq=seq)
    if how == "success":
        repo_tasks.on_result(db, tid, attempt, token, "success", True,
                             {"session_ref": "s1"})
    elif how == "failed":
        repo_tasks.on_result(db, tid, attempt, token, "failure", False,
                             {"log_tail": "boom"})
    elif how == "cancelled":
        repo_tasks.transition(db, tid, "cancelled")
    elif how == "blocked":
        repo_tasks.transition(db, tid, "blocked")
    elif how == "expired":
        # a waiting_input question that timed out: the expiry pass lands it on
        # 'blocked' — there is no 'expired' task status in this schema
        repo_tasks.on_question(db, tid, attempt, token)
        assert tid in repo_tasks.expire_waiting_input(db, hours=0)
    else:  # pragma: no cover - guard against a typo in parametrize
        raise AssertionError(f"unknown terminal path {how}")
    return tid


@pytest.mark.parametrize("how, status", [
    ("success", "success"),
    ("failed", "failed"),
    ("cancelled", "cancelled"),
    ("blocked", "blocked"),
    ("expired", "blocked"),
])
def test_terminal_transition_stamps_finished_at(db, wf, monkeypatch, how, status):
    monkeypatch.setattr(repo_tasks, "utcnow_s", lambda: STAMP)
    tid = _to_terminal(db, wf, how)
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == status
    assert row["finished_at"] == STAMP, (
        "finished_at must be the transition timestamp, not a later clock read")
    assert row["started_at"] is not None


def test_blocked_by_dependency_stamps_finished_at(db, wf, monkeypatch):
    """``block_dependents`` uses a direct UPDATE, not ``transition``; the strand
    still has to look finished to the UI."""
    dep = _task(db, wf, 1)
    tid = repo_tasks.create_task(db, wf, 2, "d", "o", "a", dict(BRIEF),
                                 depends_on=[1])
    repo_tasks.transition(db, dep, "blocked")
    repo_tasks.transition(db, tid, "ready")
    monkeypatch.setattr(repo_tasks, "utcnow_s", lambda: STAMP)
    assert tid in repo_tasks.block_dependents(db, wf)
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert row["finished_at"] == STAMP


def test_finished_at_is_not_a_mirror_of_updated_at(db, wf, monkeypatch):
    """A later write moves updated_at and leaves the finish time alone."""
    monkeypatch.setattr(repo_tasks, "utcnow_s", lambda: STAMP)
    tid = _to_terminal(db, wf, "success")
    assert repo_tasks.get_task(db, tid)["finished_at"] == STAMP

    monkeypatch.setattr(repo_tasks, "utcnow_s", lambda: LATER)
    repo_tasks.set_brief_field(db, tid, {"note": "post-hoc patch"})
    after = repo_tasks.get_task(db, tid)
    assert after["updated_at"] == LATER
    assert after["finished_at"] == STAMP, (
        "finished_at survived a later update: it is a finish time, not updated_at")


# ------------------------------- (d) leaving a terminal state clears it
def test_requeue_after_lease_clears_finished_at(db, wf):
    """blocked -> ready (attempts left): the old finish time must go."""
    tid, _, _ = _running(db, wf, max_attempts=3, seq=1)
    repo_tasks.transition(db, tid, "blocked")
    assert repo_tasks.get_task(db, tid)["finished_at"] is not None

    row = repo_tasks.requeue_after_lease(db, tid)
    assert row["status"] == "ready"
    assert row["finished_at"] is None, "requeue must clear finished_at"
    assert row["started_at"] is None, "a queued task must not keep started_at"


def test_requeue_infra_clears_start_and_finish(db, wf):
    """running -> ready on an infra fault: no start time, no finish time."""
    tid, _, _ = _running(db, wf, max_attempts=3, seq=1)
    # a row that somehow carries a finish time must not keep it after requeue
    db.execute("UPDATE tasks SET finished_at=? WHERE task_id=?", (STAMP, tid))
    row = repo_tasks.requeue_infra(db, tid)
    assert row["status"] == "ready"
    assert row["finished_at"] is None
    assert row["started_at"] is None


def test_failed_then_redispatch_clears_finished_at(db, wf):
    """A gate failure with attempts left re-queues: ready, clocks reset."""
    tid, attempt, token = _running(db, wf, max_attempts=3, seq=1)
    row = repo_tasks.on_result(db, tid, attempt, token, "failure", False,
                               {"log_tail": "gate fail"})
    assert row["status"] == "ready"
    assert row["finished_at"] is None
    assert row["started_at"] is None


def test_operator_retry_clears_finished_at(db, wf):
    """The retry command re-opens a failed task with a raw UPDATE that bypasses
    repo_tasks.transition, so the schema invariant has to hold there too."""
    tid, attempt, token = _running(db, wf, max_attempts=1, seq=1)
    repo_tasks.on_result(db, tid, attempt, token, "failure", False,
                         {"log_tail": "boom"})
    assert repo_tasks.get_task(db, tid)["finished_at"] is not None

    repo_commands.insert_command(db, "retry", {}, "operator", target=tid)
    assert planner_commands.drain_commands(db) == 1

    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "ready"
    assert row["finished_at"] is None, "retry must clear finished_at"
    assert row["started_at"] is None


def test_unblock_stranded_clears_finished_at(db, wf):
    """blocked -> pending once the dependency succeeds: queued again."""
    dep = _task(db, wf, 1)
    tid = repo_tasks.create_task(db, wf, 2, "d", "o", "a", dict(BRIEF),
                                 depends_on=[1])
    repo_tasks.transition(db, dep, "blocked")
    repo_tasks.transition(db, tid, "ready")
    assert tid in repo_tasks.block_dependents(db, wf)
    assert repo_tasks.get_task(db, tid)["finished_at"] is not None

    for status in ("ready", "dispatched", "running", "success"):
        repo_tasks.transition(db, dep, status)
    assert tid in repo_tasks.unblock_stranded(db, wf)

    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "pending"
    assert row["finished_at"] is None
    assert row["started_at"] is None
