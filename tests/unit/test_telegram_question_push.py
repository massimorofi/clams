"""Telegram question push lives at the question-insertion point.

(a) :func:`clams.db.repo_questions.open_question` publishes exactly one
``clams:telegram:outbound`` message per inserted row — the push fires for
every caller at the insertion point, and a duplicate idempotency key
inserts nothing and pushes nothing.

(b) The executor runner no longer pushes: its needs-input flow emits
``task.question`` and publishes nothing onto the outbound stream itself, so
the insertion-point push is never doubled.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.db import (repo_projects, repo_questions, repo_tasks,
                      repo_workflows)
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager
from clams.telegram.config import (TelegramSettings,
                                   reset_telegram_settings_cache)
from clams.telegram.transport import OutboundMessage

OPTIONS = ["sqlite", "postgres"]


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


@pytest.fixture()
def tg_enabled(monkeypatch):
    """Telegram wired for question pushes; the lru-cached settings are reset
    before and after so no other test sees this env."""
    monkeypatch.setenv("CLAMS_TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("CLAMS_TELEGRAM_QUESTION_CHAT_ID", "424242")
    reset_telegram_settings_cache()
    yield TelegramSettings(_env_file=None)
    reset_telegram_settings_cache()


def _outbound(bus, stream):
    bus.ensure_group(stream, "probe")
    return [OutboundMessage.from_dict(json.loads(d.payload))
            for d in bus.read(stream, "probe", "p", count=50)]


def _seed_task(db):
    """A task row so the questions FK holds and the push can name the workflow."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "goal", 1)
    return repo_tasks.create_task(db, wf, 1, "ask a question", "o", "a", {})


def _run_question_dispatch(tmp_path, remote, task_id):
    """Run one dispatch whose agent asks a question; return (bus, events)."""
    s = Settings(_env_file=None, heartbeat_interval_s=1,
                 executor_alive_interval_s=0,
                 work_root=str(tmp_path / "work"),
                 db_path=str(tmp_path / "c.db"))
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))

    class AskClaudio:
        def chat(self, message, session_id=None, approval_mode=None,
                 workspace_dir=None, timeout=None):
            return ChatResponse(run_id="r", session_id=session_id or "s",
                                final_output="NEEDS_INPUT: which DB?\n"
                                             "OPTIONS: sqlite | postgres",
                                usage={})

    brief = contracts.Brief(objective="add a module",
                            acceptance="new.py exists and imports",
                            run=["test -f new.py && echo verified"],
                            writable=["*.py"], repo="o/r", base_ref="main")
    m = contracts.TaskDispatch(task_id=task_id, workflow_id="w1", attempt=1,
                               lease_token="L1", brief=brief)
    bus.publish(s.stream_tasks, contracts.dump_message(m))
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    ExecutorRunner(s, bus, AskClaudio(), wt)._handle(got[0])

    bus.ensure_group(s.stream_events, "testgrp")
    events = [contracts.parse_message(d.payload)
              for d in bus.read(s.stream_events, "testgrp", "t", count=50)]
    return bus, events


# ------------------------------------------------------------------ (a)
def test_telegram_question_push_fires_once_from_open_question(db, tg_enabled):
    """open_question is the push point: one inserted row yields exactly one
    outbound message carrying the question id, ref, text and numbered
    options; a duplicate key inserts nothing and pushes nothing."""
    task = _seed_task(db)
    bus = InMemoryBus()
    qid = repo_questions.open_question(db, task, 1, "which DB?",
                                       list(OPTIONS), f"q:{task}:1", bus=bus)
    assert qid is not None
    stream = tg_enabled.outbound_stream
    msgs = _outbound(bus, stream)
    assert len(msgs) == 1, "open_question must trigger exactly one push"
    ob = msgs[0]
    assert ob.chat_id == 424242
    # question id (the q:<task_id>:<attempt> idempotency key) in text and key
    assert ob.idempotency_key == f"q:{task}:1"
    assert f"q:{task}:1" in ob.text
    # question text and task/workflow ref
    assert "which DB?" in ob.text
    assert task in ob.text
    # every option rendered with its 1-based number
    for i, opt in enumerate(OPTIONS, 1):
        assert f"{i}. {opt}" in ob.text
    # duplicate idempotency key: no row inserted, no second push
    assert repo_questions.open_question(db, task, 1, "which DB?",
                                        list(OPTIONS), f"q:{task}:1",
                                        bus=bus) is None
    assert bus.xlen(stream) == 1, "a duplicate insert must not push again"


# ------------------------------------------------------------------ (b)
def test_telegram_question_push_not_emitted_by_executor_runner(tmp_path, remote,
                                                              tg_enabled, db):
    """The runner path no longer pushes: it emits task.question and publishes
    nothing itself, so the insertion-point push is the only one — never a
    second, duplicated push."""
    task = _seed_task(db)
    bus, events = _run_question_dispatch(tmp_path, remote, task)
    questions = [e for e in events if e.type == "task.question"]
    assert len(questions) == 1
    stream = tg_enabled.outbound_stream
    assert bus.xlen(stream) == 0, \
        "the executor runner must not push to Telegram any more"
    # the insertion point (planner side) pushes exactly once for that event:
    # one push total across the whole runner -> open_question path
    ev = questions[0]
    repo_questions.open_question(db, ev.task_id, ev.attempt, ev.question,
                                 list(ev.options), ev.idempotency_key,
                                 bus=bus)
    assert bus.xlen(stream) == 1, \
        "exactly one push across the runner path and the insertion point"
