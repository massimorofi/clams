"""per_workflow execution: one session, one workspace, a moving checkpoint.

Drives the real ExecutorRunner against a fixture git repo and a **fake Claudio
client** (no network), with a fake context registry standing in for the planner's
ContextService. Proves:

* a 3-task per_workflow run issues exactly one distinct session_id and one
  workspace path while checkpoint_sha advances exactly twice,
* a retry attempt reuses the prior session_ref,
* a simulated SessionNotFound rolls the session and still completes the task,
  with cold_start=1 recorded in context_usage,
* changed_files is measured from checkpoint_sha,
* a row is written to context_usage for every chat call.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.claudio_client import ChatResponse, SessionNotFound
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on git's
# auto-detected committer identity (there is none in a bare container, where
# `git commit` would fail while passing on a developer machine).
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


@pytest.fixture(autouse=True)
def _no_ambient_clams(monkeypatch):
    """`Settings` reads CLAMS_* from the process env; a runner host may set them."""
    for key in [k for k in os.environ if k.startswith("CLAMS_")]:
        monkeypatch.delenv(key, raising=False)


# --------------------------------------------------------------------- fixtures
def _git(*args, cwd: Path) -> str:
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def remote(tmp_path):
    r = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    # -b main on the bare repo too: its HEAD must point at the branch the seed
    # pushes, or a clone that does not pass --branch checks out nothing.
    _git("init", "--bare", "-b", "main", str(r), cwd=tmp_path)
    _git("init", "-b", "main", str(seed), cwd=tmp_path)
    _git("config", "user.email", "t@t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "hello.txt").write_text("hi\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(r), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    return r


@pytest.fixture()
def usage_db():
    """A real ``context_usage`` table (migration 022) for the rollup rows.

    ``cold_start`` is added here by ALTER rather than by a new migration file:
    migrations are out of this change's scope, and the runner writes the column
    only when it is present.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE workflows (workflow_id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO workflows (workflow_id) VALUES ('w1')")
    conn.execute("""
        CREATE TABLE context_usage (
          workflow_id     TEXT PRIMARY KEY REFERENCES workflows(workflow_id),
          session_ref     TEXT,
          session_gen     INTEGER NOT NULL DEFAULT 0,
          events          INTEGER NOT NULL DEFAULT 0,
          input_tokens    INTEGER NOT NULL DEFAULT 0,
          output_tokens   INTEGER NOT NULL DEFAULT 0,
          context_tokens  INTEGER NOT NULL DEFAULT 0,
          peak_wire_bytes INTEGER NOT NULL DEFAULT 0,
          compactions     INTEGER NOT NULL DEFAULT 0,
          updated_at      TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
    conn.execute("ALTER TABLE context_usage ADD COLUMN cold_start "
                 "INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    return conn


# ------------------------------------------------------------------- test doubles
@dataclass
class Rec:
    session_ref: str
    session_gen: int
    allocated: bool = False


class FakeContext:
    """Stands in for the planner's ContextService (sessions + checkpoint)."""

    def __init__(self) -> None:
        self.sessions: dict[tuple[str, str], tuple[str, int]] = {}
        self.checkpoints: dict[str, str] = {}
        self.checkpoint_calls: list[str] = []
        self._n = 0
        self.roll_reasons: list[str] = []

    def session_record(self, wf, scope=None, *, task_id=None) -> Rec:
        key = (wf, scope or "planner")
        if key in self.sessions:
            return Rec(*self.sessions[key], allocated=False)
        self._n += 1
        self.sessions[key] = (f"sess-{self._n}", 1)
        return Rec(*self.sessions[key], allocated=True)

    def invalidate_session(self, wf, scope=None, *, task_id=None,
                           reason="invalidated") -> Rec:
        key = (wf, scope or "planner")
        _, gen = self.sessions.get(key, (None, 0))
        self._n += 1
        self.sessions[key] = (f"sess-{self._n}", gen + 1)
        self.roll_reasons.append(reason)
        return Rec(*self.sessions[key], allocated=True)

    def checkpoint_sha(self, wf) -> str:
        return self.checkpoints.get(wf, "")

    def set_checkpoint(self, wf, sha, *, reason="manual"):
        self.checkpoints[wf] = sha
        self.checkpoint_calls.append(sha)
        return True

    def cached_capsule(self, wf):
        return ("", 0)

    def events(self, wf, *, limit=200, kinds=None):
        return []


class Step:
    """One scripted chat call: mutate the workspace, answer, or raise."""

    def __init__(self, action: Optional[Callable[[Path], None]] = None,
                 final: str = "done the work",
                 raises: Optional[Exception] = None,
                 usage: Optional[dict] = None) -> None:
        self.action = action
        self.final = final
        self.raises = raises
        self.usage = usage or {"input_tokens": 100, "output_tokens": 20,
                               "total_tokens": 120}


class FakeClaudio:
    def __init__(self, steps: list[Step]) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []
        #: refs the agent reports as gone
        self.dead: set[str] = set()

    def session_exists(self, session_id: str) -> bool:
        return bool(session_id) and session_id not in self.dead

    def session_messages(self, session_id: str, limit: int = 200) -> list[dict]:
        if session_id in self.dead:
            raise SessionNotFound(f"no session {session_id}", status=404)
        return [{"role": "user"}]

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None) -> ChatResponse:
        self.calls.append({"message": message, "session_id": session_id,
                           "approval_mode": approval_mode,
                           "workspace_dir": workspace_dir})
        step = self.steps.pop(0) if self.steps else Step()
        if step.raises is not None:
            raise step.raises
        if step.action is not None:
            step.action(Path(workspace_dir))
        return ChatResponse(run_id=f"r{len(self.calls)}",
                            session_id=session_id or "s",
                            final_output=step.final, usage=step.usage)


# --------------------------------------------------------------------- helpers
def commit_file(name: str) -> Callable[[Path], None]:
    def _act(ws: Path) -> None:
        (ws / name).write_text(f"# {name}\n")
        # the executor workspace is a fresh clone with no committer identity of
        # its own; never rely on the host's global gitconfig being present
        _git("config", "user.email", "clams-test@invalid", cwd=ws)
        _git("config", "user.name", "clams-test", cwd=ws)
        _git("add", ".", cwd=ws)
        _git("commit", "-m", name, cwd=ws)
    return _act


def _settings(tmp_path, mode="per_workflow"):
    # work_root and claudio_workspace_root are pinned to the same directory and
    # capacity to 1 so the per_workflow shared-storage validator can never fire
    # from an inherited setting; the fake client means no Claudio URL is used.
    return Settings(_env_file=None, heartbeat_interval_s=1,
                    executor_alive_interval_s=0,
                    work_root=str(tmp_path / "work"),
                    claudio_workspace_root=str(tmp_path / "work"),
                    executor_capacity=1,
                    db_path=str(tmp_path / "c.db"),
                    workflow_session_mode=mode)


def _brief(**over) -> contracts.Brief:
    # the gate verifies the agent's own deliverable, not a constant: a gate
    # that already passes on the seed ref is pre-dispatch auto-completed
    # without an attempt (#332), which would hide the session behaviour
    # these tests exist to pin
    b = dict(objective="do the thing", acceptance="a file exists",
             run=["test -f a.py && echo CHECK_OK"], writable=["*.py"],
             repo="o/r", base_ref="main")
    b.update(over)
    return contracts.Brief(**b)


def _run_one(runner, bus, s, *, task_id, attempt=1, brief=None,
             workflow_id="w1") -> list[Any]:
    bus.publish(s.stream_tasks, contracts.dump_message(contracts.TaskDispatch(
        task_id=task_id, workflow_id=workflow_id, attempt=attempt,
        lease_token=f"L-{task_id}-{attempt}", brief=brief or _brief())))
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    assert got, "dispatch was not delivered"
    runner._handle(got[0])
    bus.ensure_group(s.stream_events, "testgrp")
    return [contracts.parse_message(d.payload)
            for d in bus.read(s.stream_events, "testgrp", "t", count=50)]


def _results(events):
    return [e for e in events if e.type == "task.result"]


# ------------------------------------------------------------------------ tests
def test_per_workflow_one_session_one_workspace_checkpoint_advances_twice(
        tmp_path, remote, usage_db):
    """3 tasks: one session_id, one workspace, checkpoint advances exactly
    twice — the third task's gate already passes on the shared workspace, so
    it is pre-dispatch auto-completed without an attempt (#332)."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    ctx = FakeContext()
    fake = FakeClaudio([Step(action=commit_file("a.py")),
                        Step(action=commit_file("b.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=ctx, usage_sink=usage_db)

    ev1 = _run_one(runner, bus, s, task_id="t1")
    b2 = _brief(run=["test -f b.py && echo CHECK_OK"])
    ev2 = _run_one(runner, bus, s, task_id="t2", brief=b2)
    # t3 is verification-only: its gate is already true of the workspace t2
    # left behind, so the pre-dispatch detector completes it for free
    ev3 = _run_one(runner, bus, s, task_id="t3", brief=b2)
    r1, r2, r3 = _results(ev1)[0], _results(ev2)[0], _results(ev3)[0]

    assert (r1.outcome, r2.outcome, r3.outcome) == ("success",) * 3

    # --- exactly one session and one workspace across the two chat calls;
    # t3 dispatched no attempt at all
    session_ids = {c["session_id"] for c in fake.calls}
    workspaces = {c["workspace_dir"] for c in fake.calls}
    assert len(fake.calls) == 2
    assert session_ids == {"sess-1"}
    assert len(workspaces) == 1
    assert Path(workspaces.pop()).name == "wf-w1"
    assert not [e for e in ev3 if e.type == "task.started"]
    assert r3.evidence["auto_complete"] == "pre_dispatch_auto_complete"
    assert "pre-dispatch auto-completion" in r3.evidence["reason"]
    assert r3.evidence["gate"]["source"] == "fresh"

    # --- checkpoint advances exactly twice (t3 changed nothing)
    assert len(ctx.checkpoint_calls) == 2
    assert r1.checkpoint_before == ""
    assert r1.checkpoint_after
    assert r2.checkpoint_before == r1.checkpoint_after
    assert r2.checkpoint_after
    assert r2.checkpoint_after != r1.checkpoint_after
    assert r3.checkpoint_before == r2.checkpoint_after
    assert r3.checkpoint_after == r2.checkpoint_after
    assert ctx.checkpoints["w1"] == r2.checkpoint_after

    # --- changed_files is measured from checkpoint_sha, not base_ref
    assert r1.changed_files == ["a.py"]
    assert r2.changed_files == ["b.py"]
    assert r3.changed_files == []
    commits2 = [c for c in r2.evidence["checks"] if c["check"] == "commits"][0]
    assert commits2["baseline"] == r1.checkpoint_after
    assert commits2["baseline_kind"] == "checkpoint_sha"

    # --- every event carries the context accounting
    for ev in (r1, r2):
        assert ev.session_ref == "sess-1"
        assert ev.session_gen == 1
        assert ev.usage.get("total_tokens") == 120
    assert r3.session_ref == "sess-1"
    assert r3.usage == {}
    started = [e for e in ev1 if e.type == "task.started"][0]
    assert started.session_ref == "sess-1"
    assert started.session_gen == 1
    assert started.checkpoint_before == ""

    # --- one context_usage write per chat call (t3 made none)
    assert len(runner.usage_rows) == 2
    row = usage_db.execute(
        "SELECT * FROM context_usage WHERE workflow_id='w1'").fetchone()
    assert row["events"] == 2
    assert row["input_tokens"] == 200
    assert row["output_tokens"] == 40
    assert row["cold_start"] == 0
    assert row["session_ref"] == "sess-1"


def test_retry_attempt_reuses_the_prior_session_ref(tmp_path, remote, usage_db):
    """attempt 2 continues the conversation attempt 1 started."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    ctx = FakeContext()
    # attempt 2 re-opens the same workflow workspace, so it lands a new file
    # rather than re-committing attempt 1's identical content
    fake = FakeClaudio([Step(action=commit_file("a.py")),
                        Step(action=commit_file("a2.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=ctx, usage_sink=usage_db)

    _run_one(runner, bus, s, task_id="t1", attempt=1,
             brief=_brief(session_ref="prior-ref", session_gen=3))
    ev2 = _run_one(runner, bus, s, task_id="t1", attempt=2,
                   brief=_brief(session_ref="prior-ref", session_gen=3))

    assert [c["session_id"] for c in fake.calls] == ["prior-ref", "prior-ref"]
    assert {c["session_id"] for c in fake.calls} == {"prior-ref"}
    # the registry was never asked to allocate: the live ref won
    assert ctx.sessions == {}
    assert _results(ev2)[0].session_ref == "prior-ref"
    assert _results(ev2)[0].session_gen == 3
    assert usage_db.execute(
        "SELECT events FROM context_usage").fetchone()[0] == 2


def test_session_not_found_rolls_session_and_records_cold_start(
        tmp_path, remote, usage_db):
    """A dead session rolls over and the task still completes, cold_start=1."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    ctx = FakeContext()
    fake = FakeClaudio([Step(raises=SessionNotFound("no session sess-1",
                                                    status=404)),
                        Step(action=commit_file("a.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=ctx, usage_sink=usage_db)

    events = _run_one(runner, bus, s, task_id="t1")
    res = _results(events)[0]

    assert res.outcome == "success"
    assert [c["session_id"] for c in fake.calls] == ["sess-1", "sess-2"]
    assert ctx.roll_reasons == ["session_not_found"]
    assert res.session_ref == "sess-2"
    assert res.session_gen == 2
    assert res.cold_start == 1
    assert res.commit_sha

    # the rolled call is recorded as a cold start in context_usage
    assert [r["cold_start"] for r in runner.usage_rows] == [0, 1]
    row = usage_db.execute(
        "SELECT * FROM context_usage WHERE workflow_id='w1'").fetchone()
    assert row["events"] == 2
    assert row["cold_start"] == 1
    assert row["session_ref"] == "sess-2"
    assert row["session_gen"] == 2


def test_rollover_accepts_str_ref_from_context_service(tmp_path, remote,
                                                      usage_db):
    """The real ContextService.invalidate_session returns the bare new ref
    (str), not a record — the runner must still take ref+gen from the
    registry instead of minting an unrecorded uuid (which would silently
    diverge from the planner's view of the session)."""
    class StrRefContext(FakeContext):
        def invalidate_session(self, wf, scope=None, *, task_id=None,
                               reason="invalidated"):
            super().invalidate_session(wf, scope, task_id=task_id,
                                       reason=reason)
            return self.sessions[(wf, scope or "planner")][0]

    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    ctx = StrRefContext()
    # status=409 mirrors the workspace_unavailable mapping in claudio_client
    fake = FakeClaudio([Step(raises=SessionNotFound("gone", status=409)),
                        Step(action=commit_file("a.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=ctx, usage_sink=usage_db)

    events = _run_one(runner, bus, s, task_id="t1")
    res = _results(events)[0]
    assert res.outcome == "success"
    assert ctx.roll_reasons == ["session_not_found"]
    assert res.session_ref == "sess-2"
    assert res.session_gen == 2
    assert res.cold_start == 1


def test_rollover_emits_session_rolled_and_repoints_heartbeat(
        tmp_path, remote, usage_db):
    """claudio#256: the rolled ref must be announced (so the planner persists
    it — otherwise every redelivery re-picks the dead ref) and the heartbeat
    must move onto the new session (otherwise the watchdog sees "no session
    progress" forever and orphan-requeues the task mid-work)."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    ctx = FakeContext()
    fake = FakeClaudio([Step(raises=SessionNotFound("gone", status=409)),
                        Step(action=commit_file("a.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=ctx, usage_sink=usage_db)
    beats: list[str] = []
    real_start = runner._start_heartbeat

    def spy(msg, session_ref):
        beats.append(session_ref)
        return real_start(msg, session_ref)

    runner._start_heartbeat = spy

    events = _run_one(runner, bus, s, task_id="t1")

    rolled = [e for e in events if e.type == "task.session_rolled"]
    assert len(rolled) == 1
    assert rolled[0].session_ref == "sess-2"
    assert rolled[0].session_gen == 2
    assert rolled[0].lease_token  # fenced on the live lease downstream
    # heartbeat started on the dead ref, then re-pointed onto the rolled one
    assert beats == ["sess-1", "sess-2"]
    assert _results(events)[0].outcome == "success"


def test_capsule_is_injected_into_the_prompt(tmp_path, remote, usage_db):
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    fake = FakeClaudio([Step(action=commit_file("a.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=FakeContext(),
                            usage_sink=usage_db)
    _run_one(runner, bus, s, task_id="t1",
             brief=_brief(context_capsule="T1 landed a.py and the gate passed."))
    assert "T1 landed a.py and the gate passed." in fake.calls[0]["message"]


def test_per_task_mode_keeps_task_named_worktree(tmp_path, remote, usage_db):
    """Regression guard: per_task keeps <task_id>-a<attempt> path and branch."""
    s = _settings(tmp_path, mode="per_task")
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    fake = FakeClaudio([Step(action=commit_file("a.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, usage_sink=usage_db)

    events = _run_one(runner, bus, s, task_id="t1")
    res = _results(events)[0]
    assert res.outcome == "success"
    assert res.branch == "clams/t1-a1"
    assert Path(fake.calls[0]["workspace_dir"]).name == "t1-a1"
