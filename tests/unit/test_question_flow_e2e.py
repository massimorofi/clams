"""question_flow_e2e — the full question round trip in one test.

open_question -> Telegram push -> /answer -> answer persisted:

1. a question is opened via :func:`clams.db.repo_questions.open_question`
   (the insertion point that also fires the push),
2. the Telegram question push lands on the outbound stream,
3. a simulated ``/answer`` command arrives through the Telegram inbound
   handler (the gateway-shaped envelope consumed by
   :func:`clams.telegram.consumer._cycle` -> ``handle_text``),
4. the planner applies the queued command and the stored question row shows
   the answer.

Fully offline: :class:`clams.bus.InMemoryBus` stands in for Redis and the
real Telegram transport is never constructed — no network, no credentials.
"""
from __future__ import annotations

import json

import pytest

from clams.bus import InMemoryBus
from clams.db import (connect, migrate, repo_projects, repo_questions,
                      repo_tasks, repo_workflows)
from clams.planner.commands import drain_commands
from clams.telegram import consumer
from clams.telegram.config import (TelegramSettings,
                                   reset_telegram_settings_cache)
from clams.telegram.transport import InboundMessage, OutboundMessage

QUESTION = "how should I land it?"
OPTIONS = ["push to main", "open a PR"]
QUESTION_CHAT_ID = 424242
OPERATOR_CHAT_ID = 5150


@pytest.fixture()
def tg_enabled(monkeypatch):
    """Telegram wired for question pushes; the lru-cached settings are reset
    before and after so no other test sees this env."""
    monkeypatch.setenv("CLAMS_TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("CLAMS_TELEGRAM_QUESTION_CHAT_ID", str(QUESTION_CHAT_ID))
    reset_telegram_settings_cache()
    yield TelegramSettings(_env_file=None)
    reset_telegram_settings_cache()


def _migrated(db_file: str):
    conn = connect(db_file)
    migrate(conn)
    return conn


def _seed_parked_task(conn):
    """A task parked in waiting_input — the state an executor question leaves."""
    pid = repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, pid, "github", "goal", 1)
    task = repo_tasks.create_task(conn, wf, 1, "land the change", "o", "a", {})
    for status in ("ready", "dispatched", "running", "waiting_input"):
        repo_tasks.transition(conn, task, status)
    conn.commit()
    return task


def _outbound(bus, stream, group):
    """Every message published to the outbound stream so far, decoded.

    A fresh probe group per call: each group reads the stream from its start,
    so successive calls see the cumulative history.
    """
    bus.ensure_group(stream, group)
    return [OutboundMessage.from_dict(json.loads(d.payload))
            for d in bus.read(stream, group, "probe", count=50)]


def test_question_flow_e2e_open_push_answer_round_trip(tmp_path, tg_enabled):
    """One round trip through the real code paths: open_question emits the
    push, the inbound /answer handler resolves the question, and the stored
    question row shows the answer."""
    db_file = str(tmp_path / "question_flow_e2e.db")
    conn = _migrated(db_file)
    bus = InMemoryBus()
    try:
        task = _seed_parked_task(conn)

        # 1. open the question at the insertion point
        qid = repo_questions.open_question(conn, task, 1, QUESTION,
                                           list(OPTIONS), f"q:{task}:1",
                                           bus=bus)
        conn.commit()
        assert qid is not None
        q = repo_questions.get_for_task(conn, task, 1)
        assert q["status"] == "open"
        assert q["answer"] is None

        # 2. the Telegram question push was emitted on the outbound stream
        pushed = _outbound(bus, tg_enabled.outbound_stream, "e2e-probe-push")
        assert len(pushed) == 1, "open_question must emit exactly one push"
        ob = pushed[0]
        assert ob.chat_id == QUESTION_CHAT_ID
        assert ob.idempotency_key == f"q:{task}:1"
        assert QUESTION in ob.text
        for i, opt in enumerate(OPTIONS, 1):
            assert f"{i}. {opt}" in ob.text

        # 3. a simulated /answer command arrives through the Telegram handler:
        #    the gateway publishes the envelope onto the inbound stream and
        #    the consumer cycle interprets it (same path as production).
        inbound = InboundMessage(chat_id=OPERATOR_CHAT_ID,
                                 text=f"/answer {qid} 1")
        bus.publish(tg_enabled.inbound_stream,
                    json.dumps({"type": "telegram.inbound",
                                "message": inbound.to_dict()}))
        assert consumer._cycle(bus, tg_enabled,
                               conn_factory=lambda: connect(db_file)) == 1

        # the handler's confirmation rode back out on the same outbound stream
        outbound = _outbound(bus, tg_enabled.outbound_stream,
                             "e2e-probe-reply")
        assert len(outbound) == 2
        reply = outbound[1]
        assert reply.chat_id == OPERATOR_CHAT_ID
        assert "queued" in reply.text and f"question {qid}" in reply.text

        # 4. the planner applies the queued answer command; the stored
        #    question row shows the answer (option 1 resolved to its text).
        assert drain_commands(conn) == 1
        q = repo_questions.get_for_task(conn, task, 1)
        assert q["status"] == "answered"
        assert q["answer"] == OPTIONS[0]
        assert q["answered_by"] == "telegram"
        assert q["answered_at"] is not None
        # the parked task resumes as a side effect of the answer
        assert repo_tasks.get_task(conn, task)["status"] == "ready"
    finally:
        conn.close()
