"""Cumulative transcript budget per executor session.

The spill work bounds one command's transcript entry; this bounds the
session. The runner accumulates each executor session's transcript usage
(chat exchanges + gate command output, spilled output counted at its FULL
size via ``output_chars``, not the bounded excerpt) and, once the total
crosses the configured warning threshold — before the practical size budget
is reached — injects a warning into the executor's prompt telling it the
transcript is near budget and to keep command output compact or redirect
large output to files.

Covered: warning fires when cumulative usage crosses the configured
threshold; no warning below it; normal-sized output does not trigger it;
boundary cases at just-below / just-above the threshold; per-session
isolation; spill accounting reflected in the usage total; end-to-end
injection through the real runner + evidence gate.
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.claudio_client import ChatResponse
from clams.executor.budget import (DEFAULT_TRANSCRIPT_BUDGET_CHARS,
                                   WARNING_HEADER, TranscriptBudget,
                                   budget_warning_text, evidence_output_chars)
from clams.executor.evidence import OUTPUT_TAIL_LIMIT
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager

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


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


# ------------------------------------------------------------- unit: the budget
def test_warning_fires_when_cumulative_usage_crosses_threshold():
    """Cumulative usage crossing the configured threshold produces the block."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)  # threshold 800
    assert tb.warning_for("s") == ""
    tb.add("s", 500)
    assert tb.warning_for("s") == ""          # still below
    tb.add("s", 300)                          # cumulative crosses 800
    warning = tb.warning_for("s")
    assert warning, "warning must fire once cumulative usage crosses threshold"
    assert warning.startswith(WARNING_HEADER)
    assert "near its practical size budget" in warning
    assert "compact" in warning and "redirect large output to" in warning
    assert "800 chars" in warning and "1000 chars" in warning


def test_no_warning_below_threshold():
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("s", 1)
    tb.add("s", 700)
    assert tb.usage("s") == 701 < tb.threshold == 800
    assert tb.warning_for("s") == ""


def test_boundary_just_below_and_just_above_threshold():
    """Explicit boundary: threshold-1 silent, threshold warns, threshold+1 warns."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    assert tb.threshold == 800

    below = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    below.add("s", 799)                       # just below
    assert below.warning_for("s") == "", "just-below threshold must not warn"

    at = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    at.add("s", 800)                          # exactly at threshold: crossed
    assert at.warning_for("s") != "", "usage at the threshold must warn"

    above = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    above.add("s", 801)                       # just above
    assert above.warning_for("s") != "", "just-above threshold must warn"


def test_usage_is_tracked_per_executor_session():
    """One verbose session warns; a different session is untouched."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("sess-a", 900)
    assert tb.warning_for("sess-a") != ""
    assert tb.warning_for("sess-b") == ""
    assert tb.usage("sess-b") == 0


def test_nonpositive_budget_disables_the_warning():
    tb = TranscriptBudget(budget_chars=0)
    tb.add("s", 10 ** 9)
    assert tb.warning_for("s") == ""
    assert not tb.enabled


def test_from_settings_reads_optional_attributes_with_defaults():
    class WithOver:
        transcript_budget_chars = 500
        transcript_warn_fraction = 0.5

    tb = TranscriptBudget.from_settings(WithOver())
    assert tb.threshold == 250

    plain = TranscriptBudget.from_settings(object())
    assert plain.budget_chars == DEFAULT_TRANSCRIPT_BUDGET_CHARS
    assert plain.threshold == int(DEFAULT_TRANSCRIPT_BUDGET_CHARS * 0.8)


def test_warning_text_reports_usage_budget_and_threshold():
    text = budget_warning_text(used=900, budget=1000, threshold=800)
    assert "900 chars" in text and "800 chars" in text and "1000 chars" in text
    assert "90% used" in text


# ------------------------------------------------- unit: spill-aware accounting
def test_spilled_output_counted_at_full_size_not_excerpt():
    """The dependency on the spill work: output_chars (full size) drives the
    total, so a session that printed 9000 chars is charged 9000 even though
    the transcript excerpt kept only OUTPUT_TAIL_LIMIT."""
    tail = "z" * OUTPUT_TAIL_LIMIT
    ev = {"checks": [{"check": "run", "output_tail": tail,
                      "output_chars": 9000,
                      "output_artifact": "/tmp/spill.txt"}]}
    assert evidence_output_chars(ev) == 9000

    tb = TranscriptBudget(budget_chars=10000, warn_fraction=0.5)  # threshold 5000
    tb.add("s", evidence_output_chars(ev))
    assert tb.warning_for("s") != "", (
        "full spilled size crosses the threshold and must warn")

    # the excerpt alone (2000 < 5000) would NOT have warned: the spill
    # accounting is what makes the usage total reflect reality
    excerpt_only = TranscriptBudget(budget_chars=10000, warn_fraction=0.5)
    excerpt_only.add("s", len(tail))
    assert excerpt_only.warning_for("s") == ""


def test_normal_sized_output_does_not_trigger_the_warning():
    """Output within OUTPUT_TAIL_LIMIT has no output_chars; its (full) excerpt
    length is all it contributes, and normal volume stays under threshold."""
    ev = {"checks": [{"check": "run", "output_tail": "CHECK_OK\n"},
                     {"check": "commits", "count": 1}]}
    n = evidence_output_chars(ev)
    assert n == len("CHECK_OK\n") <= OUTPUT_TAIL_LIMIT

    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("s", n)
    assert tb.warning_for("s") == ""


def test_evidence_output_chars_tolerates_missing_or_empty_evidence():
    assert evidence_output_chars(None) == 0
    assert evidence_output_chars({}) == 0
    assert evidence_output_chars({"checks": []}) == 0


# ------------------------------------------------------ runner end-to-end wiring
def _settings(tmp_path, mode="per_workflow"):
    return Settings(_env_file=None, heartbeat_interval_s=1,
                    executor_alive_interval_s=0,
                    work_root=str(tmp_path / "work"),
                    claudio_workspace_root=str(tmp_path / "work"),
                    executor_capacity=1,
                    db_path=str(tmp_path / "c.db"),
                    workflow_session_mode=mode)


def _brief(**over) -> contracts.Brief:
    b = dict(objective="do the thing", acceptance="a file exists",
             run=["echo CHECK_OK"], writable=["*.py"], repo="o/r",
             base_ref="main")
    b.update(over)
    return contracts.Brief(**b)


@pytest.fixture()
def remote(tmp_path):
    r = tmp_path / "remote.git"
    seed = tmp_path / "seed"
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


@dataclass
class Rec:
    session_ref: str
    session_gen: int


class FakeContext:
    def __init__(self) -> None:
        self.sessions: dict[tuple[str, str], tuple[str, int]] = {}

    def session_record(self, wf, scope=None, *, task_id=None) -> Rec:
        key = (wf, scope or "planner")
        if key in self.sessions:
            return Rec(*self.sessions[key])
        self.sessions[key] = ("sess-1", 1)
        return Rec("sess-1", 1)

    def checkpoint_sha(self, wf) -> str:
        return ""

    def set_checkpoint(self, wf, sha, *, reason="manual"):
        return True

    def cached_capsule(self, wf):
        return ("", 0)

    def events(self, wf, *, limit=200, kinds=None):
        return []


class Step:
    def __init__(self, action: Optional[Callable[[Path], None]] = None) -> None:
        self.action = action

    final = "done the work"
    usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}


class FakeClaudio:
    def __init__(self, steps: list[Step]) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    def session_exists(self, session_id: str) -> bool:
        return bool(session_id)

    def session_messages(self, session_id: str, limit: int = 200) -> list[dict]:
        return [{"role": "user"}]

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None) -> ChatResponse:
        self.calls.append({"message": message, "session_id": session_id})
        step = self.steps.pop(0) if self.steps else Step()
        if step.action is not None:
            step.action(Path(workspace_dir))
        return ChatResponse(run_id=f"r{len(self.calls)}",
                            session_id=session_id or "s",
                            final_output=step.final, usage=step.usage)


def commit_file(name: str) -> Callable[[Path], None]:
    def _act(ws: Path) -> None:
        (ws / name).write_text(f"# {name}\n")
        _git("config", "user.email", "clams-test@invalid", cwd=ws)
        _git("config", "user.name", "clams-test", cwd=ws)
        _git("add", ".", cwd=ws)
        _git("commit", "-m", name, cwd=ws)
    return _act


def _run_one(runner, bus, s, *, task_id, brief) -> list[Any]:
    bus.publish(s.stream_tasks, contracts.dump_message(contracts.TaskDispatch(
        task_id=task_id, workflow_id="w1", attempt=1,
        lease_token=f"L-{task_id}", brief=brief)))
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    assert got, "dispatch was not delivered"
    runner._handle(got[0])
    bus.ensure_group(s.stream_events, "testgrp")
    return [contracts.parse_message(d.payload)
            for d in bus.read(s.stream_events, "testgrp", "t", count=50)]


def _results(events):
    return [e for e in events if e.type == "task.result"]


def _run_check(result) -> dict:
    return [c for c in result.evidence["checks"] if c.get("check") == "run"][0]


def test_warning_injected_into_next_prompt_when_near_budget(tmp_path, remote):
    """A task whose gate output spills past the threshold makes the NEXT
    prompt on the same session carry the budget warning."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    fake = FakeClaudio([Step(action=commit_file("a.py")),
                        Step(action=commit_file("b.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=FakeContext())
    # threshold 1000 chars; task 1's gate prints ~3000 (spilled)
    runner.transcript = TranscriptBudget(budget_chars=2000, warn_fraction=0.5)

    # gate commands must FAIL on the base HEAD (``test -f <file>`` before the
    # real check): the pre-dispatch already-done gate auto-completes a task
    # whose gate commands already pass on HEAD, which would skip the agent
    # call this test exists to observe.
    big = _brief(run=[
        f'test -f a.py && "{sys.executable}" -c "print(\'x\' * 3000)"'])
    ev1 = _run_one(runner, bus, s, task_id="t1", brief=big)
    res1 = _results(ev1)[0]
    assert res1.outcome == "success", res1.evidence
    # the first prompt was built at zero usage: no warning yet
    assert WARNING_HEADER not in fake.calls[0]["message"]
    # spill accounting: the entry carries the FULL size, and the session's
    # cumulative usage reflects it (well past the 1000-char threshold)
    assert _run_check(res1)["output_chars"] == 3001
    assert runner.transcript.usage("sess-1") >= runner.transcript.threshold

    ev2 = _run_one(runner, bus, s, task_id="t2",
                   brief=_brief(run=["test -f b.py"]))
    assert _results(ev2)[0].outcome == "success"
    prompt2 = fake.calls[1]["message"]
    assert WARNING_HEADER in prompt2, (
        "crossing the threshold must inject the warning into the context")
    assert "redirect large output to files" in prompt2


def test_normal_sized_output_never_triggers_the_warning(tmp_path, remote):
    """Two tasks with normal-sized output on a default budget: no warning in
    any prompt."""
    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))
    fake = FakeClaudio([Step(action=commit_file("a.py")),
                        Step(action=commit_file("b.py"))])
    runner = ExecutorRunner(s, bus, fake, wt, context=FakeContext())
    # generous budget: normal prompts + the tiny `test -f` checks stay far
    # under it (the checks gate on the agent's commit so the pre-dispatch
    # already-done gate does not auto-complete the task)
    runner.transcript = TranscriptBudget(budget_chars=100_000,
                                         warn_fraction=0.8)

    ev1 = _run_one(runner, bus, s, task_id="t1",
                   brief=_brief(run=["test -f a.py"]))
    assert _results(ev1)[0].outcome == "success"
    assert "output_chars" not in _run_check(_results(ev1)[0]), (
        "normal output must not spill")
    ev2 = _run_one(runner, bus, s, task_id="t2",
                   brief=_brief(run=["test -f b.py"]))
    assert _results(ev2)[0].outcome == "success"
    for call in fake.calls:
        assert WARNING_HEADER not in call["message"], (
            "normal-sized output must not trigger the budget warning")
    assert runner.transcript.usage("sess-1") < runner.transcript.threshold
