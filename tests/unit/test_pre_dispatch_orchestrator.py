"""Pre-dispatch auto-completion wired into the dispatch path (#332, #431).

Ported from test/pre-dispatch-orchestrator.test.ts (#528: the TS file is
never collected by pytest; this is the real suite for this behaviour).

When a task is about to receive its FIRST attempt, the executor runner
consults the pre-dispatch already-done detector
(clams.executor.pre_dispatch.detect_already_done) against the worktree the
attempt would have started from:

  - gate commands already passing on current HEAD => the task is completed
    without dispatching any attempt (zero agent sessions, zero chat calls);
  - declared deliverables already implemented     => same;
  - detector reports not-done                     => dispatch proceeds
    exactly as before (the attempt is dispatched unchanged).

Each test drives the real ExecutorRunner against a real git fixture (bare
remote + seed commit) and a fake Claudio client that records every chat
call, then asserts on the emitted task.result event: zero chat calls plus
the auto-complete marker proves no attempt was dispatched, and the
gate/deliverable blocks carried in the evidence are the recorded proof,
alongside a reason string naming this as a pre-dispatch auto-completion.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.claudio_client import ChatResponse
from clams.executor.pre_dispatch import AUTO_COMPLETE_MARKER
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity (there is none in a bare container,
# where `git commit` would fail while passing on a developer machine). The
# vars ride the process env, so every git subprocess the runner spawns —
# including the fake agent's commit — gets a deterministic identity.
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

BASE_BRIEF = {
    "objective": "verify the module", "acceptance": "gate passes",
    "writable": ["*.py"], "repo": "o/r", "base_ref": "main",
}


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
    """`Settings` reads CLAMS_* from the process env; a runner host may set
    them. And every git call must run under the pinned test identity."""
    for key in [k for k in os.environ if k.startswith("CLAMS_")]:
        monkeypatch.delenv(key, raising=False)
    for key, value in GIT_IDENTITY.items():
        monkeypatch.setenv(key, value)


@pytest.fixture()
def remote(tmp_path):
    """Bare remote + seed repo (hello.txt committed on main), pushed like the
    e2e fixture. Returns (remote_path, seed_head_sha)."""
    r = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(r)],
                   check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=seed,
                   check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=seed, check=True,
                   capture_output=True)
    (seed / "hello.txt").write_text("hi\n")
    subprocess.run(["git", "add", "."], cwd=seed, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True,
                   capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(r)], cwd=seed,
                   check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed,
                   check=True, capture_output=True)
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=seed,
                              check=True, capture_output=True,
                              text=True).stdout.strip()
    return r, head_sha


class FakeClaudio:
    """Records every chat call; optionally performs scripted work."""

    def __init__(self, agent_writes: str | None = None):
        self.agent_writes = agent_writes
        self.calls: list[dict] = []

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None):
        self.calls.append({"workspace_dir": str(workspace_dir)})
        if self.agent_writes:
            ws = Path(workspace_dir)
            (ws / self.agent_writes).write_text("VALUE = 1\n")
            subprocess.run(["git", "add", "."], cwd=ws, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-m", "agent work"], cwd=ws,
                           check=True, capture_output=True)
        return ChatResponse(run_id="r1", session_id=session_id or "s1",
                            final_output="done the work", usage={})


def _orchestrate(tmp_path, remote, brief_over: dict, *,
                 agent_writes: str | None = None):
    """Publish one task.dispatch, run the runner's handler once, and return
    a summary of what happened (chat call count, event types, task.result)."""
    s = Settings(_env_file=None, heartbeat_interval_s=1,
                 executor_alive_interval_s=0, work_root=str(tmp_path / "work"),
                 db_path=str(tmp_path / "c.db"))
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    fake = FakeClaudio(agent_writes)
    runner = ExecutorRunner(s, bus, fake, wt)

    brief = contracts.Brief(**{**BASE_BRIEF, **brief_over})
    msg = contracts.TaskDispatch(task_id="t1", workflow_id="w1", attempt=1,
                                 lease_token="L1", brief=brief)
    bus.publish(s.stream_tasks, contracts.dump_message(msg))
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    runner._handle(got[0])

    bus.ensure_group(s.stream_events, "testgrp")
    events = [contracts.parse_message(d.payload)
              for d in bus.read(s.stream_events, "testgrp", "t", count=50)]
    results = [e for e in events if e.type == "task.result"]
    return {"chat_calls": len(fake.calls),
            "event_types": [e.type for e in events],
            "pending": bus.pending_count(s.stream_tasks, s.group_executors),
            "result": results[0] if results else None}


def test_pre_dispatch_orchestrator_auto_completes_gate_already_passing(
        tmp_path, remote):
    r_dir, head_sha = remote
    # hello.txt is in the seed commit: the gate is already true of HEAD
    out = _orchestrate(tmp_path, r_dir, {"run": ["test -f hello.txt"]})
    # zero attempts dispatched: no chat call, no task.started event
    assert out["chat_calls"] == 0
    assert out["event_types"] == ["task.result"]
    res = out["result"]
    assert res.outcome == "success"
    # the recorded evidence names this as a pre-dispatch auto-completion
    assert res.evidence["auto_complete"] == AUTO_COMPLETE_MARKER
    assert "pre-dispatch auto-completion" in res.evidence["reason"]
    assert "gate_commands_already_passing" in res.evidence["reasons"]
    # gate evidence recorded: ran fresh on HEAD and passed
    assert res.evidence["gate"]["source"] == "fresh"
    assert res.evidence["gate"]["passed"] is True
    assert res.evidence["gate"]["commands_run"] == 1
    assert res.evidence["passed"] is True
    assert res.commit_sha == head_sha
    # dispatch acked: the task completed, nothing is pending
    assert out["pending"] == 0


def test_pre_dispatch_orchestrator_auto_completes_deliverables_present(
        tmp_path, remote):
    r_dir, _ = remote
    # the gate would FAIL if run (exit 1): the already-present expected
    # file alone must decide the verdict
    out = _orchestrate(tmp_path, r_dir, {"run": ["exit 1"],
                                         "expected_files": ["hello.txt"]})
    assert out["chat_calls"] == 0
    assert out["event_types"] == ["task.result"]
    res = out["result"]
    assert res.outcome == "success"
    assert res.evidence["auto_complete"] == AUTO_COMPLETE_MARKER
    assert "pre-dispatch auto-completion" in res.evidence["reason"]
    assert "expected_files_present" in res.evidence["reasons"]
    # deliverable evidence recorded; the gate itself did not pass
    assert res.evidence["deliverables"]["files"]["satisfied"] is True
    assert res.evidence["gate"]["passed"] is False
    assert out["pending"] == 0


def test_pre_dispatch_orchestrator_dispatches_normally_when_not_done(
        tmp_path, remote):
    r_dir, head_sha = remote
    # new.py is NOT on HEAD: the detector reports not-done, so the attempt is
    # dispatched exactly as before and the agent's work makes the
    # post-dispatch gate pass
    out = _orchestrate(tmp_path, r_dir, {"run": ["test -f new.py"]},
                       agent_writes="new.py")
    # one attempt dispatched: the agent was called, task.started emitted
    assert out["chat_calls"] == 1
    assert "task.started" in out["event_types"]
    assert "task.result" in out["event_types"]
    res = out["result"]
    assert res.outcome == "success"
    # normal gate evidence — not an auto-completion
    assert "auto_complete" not in res.evidence
    assert res.evidence["passed"] is True
    assert isinstance(res.evidence["checks"], list)
    assert res.commit_sha != head_sha  # the agent's commit landed
    assert out["pending"] == 0
