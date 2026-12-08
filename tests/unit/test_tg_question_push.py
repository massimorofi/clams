"""Question push: opening an executor question publishes exactly one
``clams:telegram:outbound`` message whose text carries the question id, the
task/workflow ref, the question and every option numbered 1..n.

The runner drives the real needs-input flow (fake Claudio returns a
NEEDS_INPUT/OPTIONS block), so the assertion covers the whole path:
``task.question`` emission -> one OutboundMessage on the existing outbound
stream, the same path the core consumer uses for command replies.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from clams import contracts
from clams.bus import InMemoryBus
from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager
from clams.telegram.config import (TelegramSettings,
                                   reset_telegram_settings_cache)
from clams.telegram.questions import render_question_text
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


def _open_question(tmp_path, remote, bus_settings=None):
    """Run one dispatch whose agent asks a question; return (s, bus, events)."""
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
    m = contracts.TaskDispatch(task_id="t1", workflow_id="w1", attempt=1,
                               lease_token="L1", brief=brief)
    bus.publish(s.stream_tasks, contracts.dump_message(m))
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    ExecutorRunner(s, bus, AskClaudio(), wt)._handle(got[0])

    bus.ensure_group(s.stream_events, "testgrp")
    events = [contracts.parse_message(d.payload)
              for d in bus.read(s.stream_events, "testgrp", "t", count=50)]
    return s, bus, events


def _outbound_entries(bus, stream):
    bus.ensure_group(stream, "probe")
    return [OutboundMessage.from_dict(json.loads(d.payload))
            for d in bus.read(stream, "probe", "p", count=50)]


def test_tg_question_push_publishes_exactly_one_outbound_message(tmp_path,
                                                                remote,
                                                                tg_enabled):
    s, bus, events = _open_question(tmp_path, remote)
    # the planner path is untouched: task.question still flows on the events stream
    assert [e.type for e in events].count("task.question") == 1

    stream = tg_enabled.outbound_stream
    assert stream == "clams:telegram:outbound"
    assert bus.xlen(stream) == 1, "opening a question must yield exactly one " \
                                  "telegram outbound message"
    msgs = _outbound_entries(bus, stream)
    assert len(msgs) == 1
    ob = msgs[0]
    assert ob.chat_id == 424242
    # question id (the q:<task_id>:<attempt> idempotency key) in text and key
    assert ob.idempotency_key == "q:t1:1"
    assert "q:t1:1" in ob.text
    # question text and task/workflow ref
    assert "which DB?" in ob.text
    assert "t1" in ob.text and "w1" in ob.text
    # every option rendered with its 1-based number
    for i, opt in enumerate(OPTIONS, 1):
        assert f"{i}. {opt}" in ob.text


def test_tg_question_push_absent_when_telegram_not_configured(tmp_path, remote,
                                                             monkeypatch):
    monkeypatch.delenv("CLAMS_TELEGRAM_ENABLED", raising=False)
    monkeypatch.delenv("CLAMS_TELEGRAM_QUESTION_CHAT_ID", raising=False)
    reset_telegram_settings_cache()
    try:
        s, bus, _events = _open_question(tmp_path, remote)
        assert bus.xlen(TelegramSettings(_env_file=None).outbound_stream) == 0
    finally:
        reset_telegram_settings_cache()


def test_tg_question_push_text_numbers_options_one_to_n():
    text = render_question_text("q:t9:2", "task t9 (workflow w3)",
                                "pick a queue?", ["redis", "sqlite", "kafka"])
    assert "q:t9:2" in text
    assert "t9" in text and "w3" in text
    assert "pick a queue?" in text
    for i, opt in enumerate(["redis", "sqlite", "kafka"], 1):
        assert f"{i}. {opt}" in text
