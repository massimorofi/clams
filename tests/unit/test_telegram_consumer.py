"""Inbound consumer: slash commands -> replies + queued Clams commands.

Offline: InMemoryBus + a temp migrated SQLite DB. Verifies the write
discipline (only INSERT INTO commands) and the bus contract the gateway
publishes (telegram.inbound envelope in, OutboundMessage JSON out).
"""
from __future__ import annotations

import json

import pytest

from clams.bus import InMemoryBus
from clams.db import connect, migrate, repo_projects, repo_workflows
from clams.telegram import InboundMessage, OutboundMessage, TelegramSettings
from clams.telegram.consumer import (
    EXIT_OK,
    GROUP,
    _cycle,
    handle_text,
    run,
)


def make_settings(**overrides) -> TelegramSettings:
    params = dict(enabled=True, api_id=1, api_hash="h", session="s",
                  allowed_chat_ids="100", backoff_base_s=0, poll_interval_s=1)
    params.update(overrides)
    return TelegramSettings(_env_file=None, **params)


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    yield conn
    conn.close()


def _wf(conn, status="blocked"):
    pid = repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, pid, "github", "fix the thing", 1)
    repo_workflows.set_status(conn, wf, status)
    conn.commit()
    return wf


class TestHandleText:
    def test_help_lists_commands(self, db):
        reply = handle_text(db, "/help")
        for cmd in ("/status", "/workflows", "/replan", "/cancel", "/logs",
                    "/pause", "/resume"):
            assert cmd in reply

    def test_plain_text_gets_hint(self, db):
        assert "/help" in handle_text(db, "hello?")

    def test_status_reports_counts(self, db):
        _wf(db, "blocked")
        reply = handle_text(db, "/status")
        assert "blocked:1" in reply
        assert "Scheduling: active" in reply

    def test_workflows_lists_active(self, db):
        wf = _wf(db, "running")
        reply = handle_text(db, "/workflows")
        assert wf[:8] in reply
        assert "running" in reply

    def test_replan_queues_command(self, db):
        wf = _wf(db, "blocked")
        reply = handle_text(db, f"/replan {wf}")
        assert "Replan queued" in reply
        row = db.execute(
            "SELECT * FROM commands WHERE status='new'").fetchone()
        assert row["kind"] == "replan"
        assert row["target"] == wf
        assert row["issued_by"] == "telegram"

    def test_replan_unknown_workflow(self, db):
        assert "Unknown workflow" in handle_text(db, "/replan nope")

    def test_replan_rejects_non_replannable_status(self, db):
        wf = _wf(db, "intake")
        reply = handle_text(db, f"/replan {wf}")
        assert "replan needs" in reply

    def test_cancel_queues_command(self, db):
        wf = _wf(db, "running")
        reply = handle_text(db, f"/cancel {wf}")
        assert "Cancel queued" in reply
        row = db.execute(
            "SELECT * FROM commands WHERE status='new'").fetchone()
        assert row["kind"] == "cancel"
        assert row["target"] == wf
        assert row["issued_by"] == "telegram"

    def test_cancel_unknown_workflow(self, db):
        assert "Unknown workflow" in handle_text(db, "/cancel nope")

    def test_cancel_rejects_terminal_workflow(self, db):
        wf = _wf(db, "done")
        reply = handle_text(db, f"/cancel {wf}")
        assert "already done" in reply
        assert db.execute("SELECT COUNT(*) n FROM commands").fetchone()["n"] == 0

    def test_logs_shows_workflow_and_task_events(self, db):
        from clams.db import repo_events, repo_tasks
        wf = _wf(db, "running")
        repo_events.append_event(db, "workflow", wf, "info", "planned 2 tasks")
        task = repo_tasks.create_task(
            db, wf, 1, "do it", "objective", "acceptance", {})
        repo_events.append_event(db, "task", task, "warn", "attempt 1 failed")
        db.commit()
        reply = handle_text(db, f"/logs {wf}")
        assert "planned 2 tasks" in reply
        assert "attempt 1 failed" in reply
        assert wf[:8] in reply

    def test_logs_unknown_workflow(self, db):
        assert "Unknown workflow" in handle_text(db, "/logs nope")

    def test_pause_queues_command(self, db):
        reply = handle_text(db, "/pause")
        assert "Pause queued" in reply
        row = db.execute("SELECT kind FROM commands").fetchone()
        assert row["kind"] == "pause"

    def test_unknown_command(self, db):
        assert "Unknown command" in handle_text(db, "/frobnicate")


class TestCycle:
    def _publish_inbound(self, bus, text, chat_id=100):
        envelope = {"type": "telegram.inbound",
                    "message": InboundMessage(chat_id=chat_id,
                                              text=text).to_dict()}
        bus.publish("clams:telegram:inbound", json.dumps(envelope))

    def _replies(self, bus):
        bus.ensure_group("clams:telegram:outbound", "g")
        return [OutboundMessage.from_dict(json.loads(d.payload))
                for d in bus.read("clams:telegram:outbound", "g", "c",
                                  count=10)]

    def test_command_roundtrip_and_ack(self, tmp_path):
        bus = InMemoryBus()
        settings = make_settings()
        bus.ensure_group(settings.inbound_stream, GROUP)
        self._publish_inbound(bus, "/help")
        handled = _cycle(bus, settings, lambda: connect(tmp_path / "c.db"))
        assert handled == 1
        replies = self._replies(bus)
        assert len(replies) == 1
        assert replies[0].chat_id == 100
        assert "Clams Telegram commands" in replies[0].text
        # inbound fully acked
        assert bus.pending_count(settings.inbound_stream, GROUP) == 0

    def test_poison_payload_dead_lettered(self, tmp_path):
        bus = InMemoryBus()
        settings = make_settings()
        bus.ensure_group(settings.inbound_stream, GROUP)
        bus.publish(settings.inbound_stream, "not json")
        assert _cycle(bus, settings, lambda: connect(tmp_path / "c.db")) == 1
        assert bus.xlen(settings.dlq_stream) == 1
        assert bus.pending_count(settings.inbound_stream, GROUP) == 0

    def test_wrong_envelope_type_dead_lettered(self, tmp_path):
        bus = InMemoryBus()
        settings = make_settings()
        bus.ensure_group(settings.inbound_stream, GROUP)
        bus.publish(settings.inbound_stream,
                    json.dumps({"type": "something.else"}))
        _cycle(bus, settings, lambda: connect(tmp_path / "c.db"))
        assert bus.xlen(settings.dlq_stream) == 1


class TestRun:
    def test_disabled_exits_ok(self):
        assert run(settings=make_settings(enabled=False),
                   bus=InMemoryBus(), sleep=lambda s: None,
                   max_iterations=1) == EXIT_OK

    def test_loop_processes_and_stops(self, tmp_path):
        seed = connect(tmp_path / "c.db")
        migrate(seed)
        seed.close()
        bus = InMemoryBus()
        settings = make_settings()
        self_ = TestCycle()
        self_._publish_inbound(bus, "/status")
        rc = run(settings=settings, bus=bus,
                 conn_factory=lambda: connect(tmp_path / "c.db"),
                 sleep=lambda s: None, max_iterations=1)
        assert rc == EXIT_OK
        assert self_._replies(bus)  # a reply was produced
