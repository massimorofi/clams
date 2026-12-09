"""The executor's 'awaiting approval' marker parks the task — resumably.

An agent that stops because a human approval is pending has produced neither
a failure nor finished work. Feeding that marker through the runner must not
reach the evidence gate (which would reject the half-finished tree, burn a
retry and — at the end of the ladder — mark the task failed): the task is
recorded in the parked, resumable ``waiting_input`` state with its attempt
count untouched, the worktree kept, and a human approval moves it back to
``ready`` on the same attempt.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from clams import commands, contracts
from clams.bus import InMemoryBus
from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.db import repo_attempts, repo_tasks, repo_workflows
from clams.executor.runner import (ExecutorRunner,
                                   detect_awaiting_approval)
from clams.executor.worktree import WorktreeManager
from clams.planner import review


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
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed, check=True,
                   capture_output=True)
    return r


class ApprovalClaudio:
    """Scripted agent: stops mid-work because a human approval is pending."""

    def __init__(self, out: str) -> None:
        self.out = out
        self.calls: list[dict] = []

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None):
        self.calls.append({"message": message, "session_id": session_id,
                           "workspace_dir": workspace_dir})
        return ChatResponse(run_id="r", session_id=session_id or "s",
                            final_output=self.out, usage={})


def _settings(tmp_path):
    return Settings(_env_file=None, heartbeat_interval_s=1,
                    executor_alive_interval_s=0,
                    work_root=str(tmp_path / "work"),
                    db_path=str(tmp_path / "c.db"))


def _brief():
    return contracts.Brief(objective="bump the deploy gate",
                           acceptance="gate.py updated",
                           run=["test -f gate.py"], writable=["*.py"],
                           repo="o/r", base_ref="main")


def _dispatch(bus, s, *, task_id="t1", workflow_id="w1", attempt=1, token="L1"):
    m = contracts.TaskDispatch(task_id=task_id, workflow_id=workflow_id,
                               attempt=attempt, lease_token=token,
                               brief=_brief())
    bus.publish(s.stream_tasks, contracts.dump_message(m))
    return m


def _drain_events(bus, s):
    bus.ensure_group(s.stream_events, "testgrp")
    return [contracts.parse_message(d.payload)
            for d in bus.read(s.stream_events, "testgrp", "t", count=50)]


MARKER = ("stopped before the gated step\n"
          "AWAITING_APPROVAL: the deploy gate needs a human sign-off\n"
          "nothing else to add")


# ------------------------------------------------------------------ detection
def test_detect_awaiting_approval_marker():
    assert detect_awaiting_approval(MARKER) == \
        "the deploy gate needs a human sign-off"
    # the human-readable spellings of the same marker
    assert detect_awaiting_approval("Awaiting approval: sign-off needed") == \
        "sign-off needed"
    assert detect_awaiting_approval("AWAITING-APPROVAL: sign-off needed") == \
        "sign-off needed"
    # a bare marker still parks, with a default reason
    bare = detect_awaiting_approval("AWAITING_APPROVAL")
    assert bare and "approval" in bare.lower()
    # ordinary prose is not a marker: the line must *be* the marker
    assert detect_awaiting_approval("all good, committed and pushed") is None
    assert detect_awaiting_approval("the PR is awaiting approval") is None
    assert detect_awaiting_approval("NEEDS_INPUT: which DB?") is None
    assert detect_awaiting_approval("") is None


# ---------------------------------------------------------------- runner flow
def test_awaiting_approval_parks_instead_of_failing(tmp_path, remote):
    """The marker never reaches the evidence gate: the runner emits the parked
    signal (task.question), not a failed task.result, and keeps the tree."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    cl = ApprovalClaudio(MARKER)

    runner = ExecutorRunner(s, bus, cl, wt)
    _dispatch(bus, s)
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    runner._handle(got[0])

    events = _drain_events(bus, s)
    q = [e for e in events if e.type == "task.question"]
    assert len(q) == 1
    assert q[0].question == "AWAITING_APPROVAL: the deploy gate needs " \
                            "a human sign-off"
    assert q[0].options == ["approve", "reject"]
    assert q[0].idempotency_key == "approval:t1:1"
    assert q[0].workspace_removed is False
    # no task.result at all: nothing was judged failed, so nothing burned a retry
    assert not any(e.type == "task.result" for e in events)
    # dispatch acked, and the parked worktree is kept for the resume
    assert bus.pending_count(s.stream_tasks, s.group_executors) == 0
    assert wt.worktree_path("o/r", "t1", 1).exists()


# ----------------------------------------------------- parked state + resume
def test_parked_awaiting_approval_task_resumable_without_retry(db, tmp_path,
                                                              remote):
    """End to end: marker -> task parked in waiting_input (not failed, attempt
    count unchanged, no failed attempt recorded) -> approval resumes it to
    ready on the same attempt, with the full retry budget still ahead."""
    s = _settings(tmp_path)
    conn = db
    conn.execute("INSERT INTO projects(project_id, repo) VALUES(1,'o/r')")
    repo_workflows.create_workflow(conn, 1, "adhoc", "bump the deploy gate",
                                   workflow_id="wf-p")
    tid = repo_tasks.create_task(conn, "wf-p", 1, "T1", "bump the deploy gate",
                                 "gate.py updated", _brief().model_dump(),
                                 depends_on=[], max_attempts=3)
    repo_tasks.transition(conn, tid, "ready")
    claimed = repo_tasks.claim_for_dispatch(conn, tid, 600)
    conn.commit()
    token = claimed["lease_token"]
    assert claimed["attempt"] == 1

    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    runner = ExecutorRunner(s, bus, ApprovalClaudio(MARKER), wt)
    _dispatch(bus, s, task_id=tid, workflow_id="wf-p", attempt=1, token=token)
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    runner._handle(got[0])
    for i, ev in enumerate(_drain_events(bus, s)):
        assert review.apply_event(conn, ev, f"evt-{i}", s,
                                  gh_enabled=False) == "applied"
    conn.commit()

    task = repo_tasks.get_task(conn, tid)
    assert task["status"] == "waiting_input"   # parked, resumable
    assert task["status"] != "failed"
    assert task["attempt"] == 1               # retry count unchanged
    assert task["max_attempts"] == 3
    # the parked marker recorded no failed attempt in the history either
    assert repo_attempts.get_attempts(conn, tid) == []

    # the human approves: the parked task resumes on the same attempt
    out = commands.requeue_after_answer(conn, s, task_id=tid, answer="approved")
    conn.commit()
    assert out["requeued"] is True
    task = repo_tasks.get_task(conn, tid)
    assert task["status"] == "ready"
    assert task["attempt"] == 1               # an approval is not a retry
    assert contracts.Brief(**json.loads(task["brief_json"])).answer == "approved"
    # and it is dispatchable again with the budget the failed path would have
    # spent: the next claim is attempt 2 of 3, not the ladder's last attempt
    again = repo_tasks.claim_for_dispatch(conn, tid, 600)
    assert again is not None and again["attempt"] == 2
