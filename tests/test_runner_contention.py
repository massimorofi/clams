"""Runner wiring for the file-contention store (clams.db.repo_contention).

The runner feeds the store the planner schedules against (task 1's store,
task 2's consumer): the paths a task actually edited — the gate's
``changed_files``, derived from the git diff of the task's worktree — are
recorded as the workflow's claim on those files while it is in flight, and
the claim ends when the workflow reaches a terminal state:

* **completed** — the planner's ``workflow.integrate`` request is the done
  signal the runner receives; handling it clears the workflow's entries;
* **failed** — a failed workflow sends the runner no message, so the runner
  clears rows whose workflow status has gone terminal (the store's
  ``NOT_IN_FLIGHT_STATUSES``) the next time it touches the store.

Drives the real runner over an InMemoryBus + WorktreeManager against a
fixture repo (the harness of tests/integration/test_runner_e2e.py) with a
migrated database as the contention sink, plus one duck-typed-sink test
pinning the injected-object protocol.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.claudio_client import ChatResponse
from clams.db import repo_contention, repo_projects, repo_workflows
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager


@pytest.fixture()
def remote(tmp_path):
    r = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(r)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=seed, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=seed, check=True)
    (seed / "hello.txt").write_text("hi\n")
    subprocess.run(["git", "add", "."], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True,
                   capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(r)], cwd=seed,
                   check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed,
                   check=True, capture_output=True)
    return r


class FakeClaudio:
    """Scripted agent: performs an action in the workspace, returns text."""

    def __init__(self, action):
        self.action = action

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None):
        self.action(Path(workspace_dir))
        return ChatResponse(run_id="r1", session_id=session_id or "s1",
                            final_output="done the work", usage={})


def _commit(ws: Path, msg: str):
    subprocess.run(["git", "add", "."], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=ws, check=True,
                   capture_output=True)


def _settings(tmp_path):
    return Settings(_env_file=None, heartbeat_interval_s=1,
                    executor_alive_interval_s=0,
                    work_root=str(tmp_path / "work"),
                    db_path=str(tmp_path / "c.db"))


def _workflow(conn, workflow_id: str, status: str = "running") -> str:
    """A real workflows row (project included) in *status*."""
    project_id = repo_projects.upsert_project(conn, f"clams/{workflow_id}")
    repo_workflows.create_workflow(conn, project_id, "adhoc",
                                   f"goal for {workflow_id}",
                                   workflow_id=workflow_id)
    repo_workflows.set_status(conn, workflow_id, status)
    return workflow_id


def _rows_for(conn, workflow_id: str) -> int:
    return conn.execute(
        f"SELECT COUNT(*) n FROM {repo_contention.TABLE} WHERE workflow_id=?",
        (workflow_id,)).fetchone()["n"]


def _dispatch(bus, s, workflow_id, task_id="t1", *, writable=("*.py", "*.txt"),
              run=("test -f new.py && test -f notes.txt",)):
    b = contracts.Brief(objective="add files", acceptance="they exist",
                        run=list(run), writable=list(writable), repo="o/r",
                        base_ref="main")
    m = contracts.TaskDispatch(task_id=task_id, workflow_id=workflow_id,
                               attempt=1, lease_token="L1", brief=b)
    bus.publish(s.stream_tasks, contracts.dump_message(m))
    return m


def _drain_events(bus, s):
    bus.ensure_group(s.stream_events, "testgrp")
    return [contracts.parse_message(d.payload)
            for d in bus.read(s.stream_events, "testgrp", "t", count=50)]


def _run_one(runner, bus, s):
    """Run the next queued task-stream message; return its task.result."""
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    runner._handle(got[0])
    return [e for e in _drain_events(bus, s) if e.type == "task.result"][0]


def _send_integrate(runner, bus, s, workflow_id):
    """Drive the planner's done signal through the runner's message loop."""
    bus.publish(s.stream_tasks, contracts.dump_message(
        contracts.WorkflowIntegrate(
            workflow_id=workflow_id, repo="o/r",
            integration_branch=contracts.integration_branch(workflow_id),
            base_ref="main")))
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    runner._handle(got[0])


def _agent_writes(*names):
    def agent(ws: Path):
        for n in names:
            (ws / n).write_text(f"{n}\n")
        _commit(ws, "work")
    return agent


def test_touched_paths_recorded_while_workflow_in_flight(tmp_path, remote, db):
    """A task's actually-edited paths (the gate's git-diff changed_files)
    become the workflow's entry in the contention store while the workflow
    is running."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    wf = _workflow(db, "wf-live")

    runner = ExecutorRunner(s, bus, FakeClaudio(_agent_writes("new.py",
                                                              "notes.txt")),
                            wt, contention_sink=db)
    _dispatch(bus, s, wf)
    res = _run_one(runner, bus, s)
    assert res.outcome == "success", res.evidence

    assert repo_contention.in_flight_file_sets(db) == {
        wf: {"new.py", "notes.txt"}}


def test_gate_failed_task_still_records_paths(tmp_path, remote, db):
    """A failed attempt keeps its claim: the worktree is kept for the retry,
    which will touch the same paths, so the store must already show them."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    wf = _workflow(db, "wf-retry")

    # bad.txt is outside the writable globs: the run command passes (so the
    # pre-dispatch already-done check does not short-circuit the dispatch)
    # but the scope check fails the gate
    runner = ExecutorRunner(s, bus, FakeClaudio(_agent_writes("bad.txt")),
                            wt, contention_sink=db)
    _dispatch(bus, s, wf, writable=("*.py",), run=("test -f bad.txt",))
    res = _run_one(runner, bus, s)
    assert res.outcome == "failed", res.evidence

    assert repo_contention.in_flight_file_sets(db) == {wf: {"bad.txt"}}


def test_completed_workflow_cleared_on_integrate(tmp_path, remote, db):
    """'done' reaches the runner as a workflow.integrate request; handling it
    ends the workflow's claim — the store keeps no entry for it."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    wf = _workflow(db, "wf-done")

    runner = ExecutorRunner(s, bus, FakeClaudio(_agent_writes("new.py",
                                                              "notes.txt")),
                            wt, contention_sink=db)
    _dispatch(bus, s, wf)
    assert _run_one(runner, bus, s).outcome == "success"
    assert _rows_for(db, wf) == 2  # in flight: both paths claimed

    _send_integrate(runner, bus, s, wf)

    assert _rows_for(db, wf) == 0
    assert wf not in repo_contention.in_flight_file_sets(db)


def test_failed_workflow_cleared_on_next_touch(tmp_path, remote, db):
    """A failed workflow sends the runner no message; its rows go the next
    time the runner touches the store (the terminal-status sweep), while a
    live workflow's claim survives the same sweep."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    wf1 = _workflow(db, "wf-failed")
    wf2 = _workflow(db, "wf-next")

    runner = ExecutorRunner(s, bus, FakeClaudio(_agent_writes("new.py",
                                                              "notes.txt")),
                            wt, contention_sink=db)
    _dispatch(bus, s, wf1)
    assert _run_one(runner, bus, s).outcome == "success"
    assert _rows_for(db, wf1) == 2

    # the planner marks wf1 failed (replan ladder exhausted); no bus message
    repo_workflows.set_status(db, wf1, "failed")

    # the next task any runner runs — here a different, live workflow —
    # sweeps the failed workflow's entries out and keeps its own claim
    runner2 = ExecutorRunner(s, bus, FakeClaudio(_agent_writes("other.py")),
                             wt, contention_sink=db)
    _dispatch(bus, s, wf2, task_id="t2", writable=("*.py",),
              run=("test -f other.py",))
    assert _run_one(runner2, bus, s).outcome == "success"

    assert _rows_for(db, wf1) == 0
    assert repo_contention.in_flight_file_sets(db) == {wf2: {"other.py"}}


def test_duck_typed_sink_receives_record_and_clear(tmp_path, remote):
    """The sink protocol mirrors usage_sink: any object exposing
    record_touches(workflow_id, paths) / clear(workflow_id) is driven the
    same way — record on task completion, clear on the done signal."""
    class FakeSink:
        def __init__(self):
            self.recorded: list[tuple[str, list[str]]] = []
            self.cleared: list[str] = []

        def record_touches(self, workflow_id, paths):
            self.recorded.append((workflow_id, list(paths)))

        def clear(self, workflow_id):
            self.cleared.append(workflow_id)

    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    sink = FakeSink()

    runner = ExecutorRunner(s, bus, FakeClaudio(_agent_writes("new.py",
                                                              "notes.txt")),
                            wt, contention_sink=sink)
    _dispatch(bus, s, "wf-duck")
    assert _run_one(runner, bus, s).outcome == "success"
    assert sink.recorded == [("wf-duck", ["new.py", "notes.txt"])]
    assert sink.cleared == []  # still in flight

    _send_integrate(runner, bus, s, "wf-duck")
    assert sink.cleared == ["wf-duck"]


def test_runner_without_sink_is_unaffected(tmp_path, remote):
    """No contention_sink (every existing deployment): the task flow is
    byte-identical to the store-free runner — success, ack, no crash."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))

    runner = ExecutorRunner(s, bus, FakeClaudio(_agent_writes("new.py",
                                                              "notes.txt")),
                            wt)
    _dispatch(bus, s, "wf-nosink")
    res = _run_one(runner, bus, s)
    assert res.outcome == "success", res.evidence
    assert bus.pending_count(s.stream_tasks, s.group_executors) == 0
