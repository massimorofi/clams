"""Claudio Telegram channel — registration, config parsing, question flows.

The acceptance surface this pins:
* importing the integration module registers the channel in Clams' channel
  registry under its stable name;
* the configuration the spec requires — credentials, targets, monitoring
  and question-answering behavior — parses from the environment, with safe
  defaults, secret redaction and boot guards;
* the CLI startup wiring exposes the ``claudio-telegram`` subcommand and
  runs the registered channel;
* the question flows route through the Claudio channel: open executor
  questions are pushed to the configured target chat, and operator answers
  reach Clams only through the sanctioned command-intake path (the planner
  applies them), with idempotent retries and stale-answer rejection.

Offline by construction: the HTTP client, the clock and the sleeper are
injectable, and no test opens a network connection.
"""
from __future__ import annotations

import json
import pathlib

import pytest
from pydantic import ValidationError

from clams.channels import get_channel, load_builtin_channels, registered_channels
from clams.channels import claudio_telegram as mod
from clams.channels.claudio_telegram import (
    CHANNEL_NAME,
    ClaudioTelegramChannel,
    ClaudioTelegramConfigError,
    ClaudioTelegramSettings,
)
from clams.db import repo_projects, repo_questions, repo_tasks, repo_workflows

ROOT = pathlib.Path(__file__).resolve().parents[2]
ENV = "CLAMS_CLAUDIO_TELEGRAM_"


def _settings(monkeypatch, **overrides) -> ClaudioTelegramSettings:
    """Settings parsed from an explicit environment (no .env file)."""
    for key, value in overrides.items():
        monkeypatch.setenv(ENV + key.upper(), str(value))
    return ClaudioTelegramSettings(_env_file=None)


def _brief():
    return {"objective": "o", "acceptance": "a", "run": ["pytest"],
            "writable": ["src/**"], "repo": "o/r"}


def _seed_question(db):
    """One open executor question with two options; returns its id."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    task = repo_tasks.create_task(db, wf, 1, "a", "o", "a", _brief())
    qid = repo_questions.open_question(db, task, 1, "which db?",
                                       ["sqlite", "pg"], "k1")
    db.commit()
    return qid


class _Resp:
    status_code = 200

    def raise_for_status(self):
        pass


class _FakeClient:
    """Stands in for the claudio-gateway HTTP surface."""

    def __init__(self):
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[str] = []

    def get(self, path):
        self.gets.append(path)
        return _Resp()

    def post(self, path, json=None):
        self.posts.append((path, json))
        return _Resp()


# ---------------------------------------------------------------- registry
def test_channel_module_imports_and_registers():
    assert CHANNEL_NAME == "claudio-telegram"
    assert get_channel(CHANNEL_NAME) is mod.CHANNEL
    assert CHANNEL_NAME in registered_channels()
    assert CHANNEL_NAME in load_builtin_channels()


def test_cli_startup_wiring_exposes_the_subcommand():
    text = (ROOT / "src" / "clams" / "cli" / "_cli.py").read_text(
        encoding="utf-8")
    assert '"claudio-telegram"' in text
    assert "from ..channels.claudio_telegram import" in text


def test_cli_runs_registered_channel_disabled_exits_clean(monkeypatch):
    mod.reset_claudio_telegram_settings_cache()
    try:
        from clams.cli import main as cli_main
        assert cli_main(["claudio-telegram"]) == 0  # disabled -> nothing to do
    finally:
        mod.reset_claudio_telegram_settings_cache()


def test_cli_boot_guard_failure_exits_two(monkeypatch):
    monkeypatch.setenv(ENV + "ENABLED", "true")
    mod.reset_claudio_telegram_settings_cache()
    try:
        from clams.cli import main as cli_main
        assert cli_main(["claudio-telegram"]) == 2
    finally:
        mod.reset_claudio_telegram_settings_cache()


# ------------------------------------------------------------------ config
def test_config_parses_all_spec_groups(monkeypatch):
    s = _settings(
        monkeypatch,
        # credentials
        enabled="true", adapter_url="https://gw.example",
        adapter_token="secret-token", clams_api_url="http://127.0.0.1:8200",
        clams_api_token="readonly",
        # targets
        allowed_chat_ids=" 12, 34 ,", allowed_user_ids="7",
        question_chat_id="12",
        # monitoring
        monitor_enabled="true", poll_interval_s="3", health_interval_s="45",
        max_consecutive_errors="4",
        # question-answering
        question_push_enabled="true", answer_expiry_s="600",
        confirm_required="false", max_answer_length="500",
    )
    assert s.enabled is True
    assert s.adapter_url == "https://gw.example"
    assert s.allowed_chats() == {12, 34}
    assert s.allowed_users() == {7}
    assert s.question_chat_id == 12
    assert (s.poll_interval_s, s.health_interval_s,
            s.max_consecutive_errors) == (3, 45, 4)
    assert s.answer_expiry_s == 600 and s.confirm_required is False
    s.boot_guard()  # fully configured: passes


def test_defaults_are_safe(monkeypatch):
    s = ClaudioTelegramSettings(_env_file=None)
    assert s.enabled is False
    assert s.deny_unlisted is True
    assert s.is_allowed(1) is False        # deny by default
    assert s.is_allowed(1, 2) is False


def test_access_policy_lists_chats_and_senders(monkeypatch):
    s = _settings(monkeypatch, allowed_chat_ids="12", allowed_user_ids="7")
    assert s.is_allowed(12) is True
    assert s.is_allowed(13) is False
    assert s.is_allowed(12, 7) is True
    assert s.is_allowed(12, 8) is False    # sender listed even in a listed chat


def test_boot_guard_requires_credentials(monkeypatch):
    s = _settings(monkeypatch, enabled="true")
    with pytest.raises(ClaudioTelegramConfigError, match="ADAPTER_URL"):
        s.boot_guard()

    s = _settings(monkeypatch, enabled="true", adapter_url="https://gw")
    with pytest.raises(ClaudioTelegramConfigError, match="ADAPTER_TOKEN"):
        s.boot_guard()

    s = _settings(monkeypatch, enabled="true", adapter_url="https://gw",
                  adapter_token="topsecret")   # question_chat_id unset -> 0
    with pytest.raises(ClaudioTelegramConfigError, match="QUESTION_CHAT_ID") as exc:
        s.boot_guard()
    assert "topsecret" not in str(exc.value)   # errors never echo secrets


def test_invalid_config_values_are_rejected(monkeypatch):
    with pytest.raises(ValidationError):
        _settings(monkeypatch, poll_interval_s="0")
    with pytest.raises(ValidationError):
        _settings(monkeypatch, max_answer_length="99999")
    with pytest.raises(ValidationError):
        _settings(monkeypatch, question_chat_id="-1")


def test_secrets_never_appear_in_printable_views(monkeypatch):
    s = _settings(monkeypatch, adapter_token="s3cret",
                  clams_api_token="r3adonly")
    ch = ClaudioTelegramChannel(s)
    assert "s3cret" not in json.dumps(ch.describe())
    assert "r3adonly" not in json.dumps(ch.describe())
    assert s.redacted()["adapter_token"] == "***"
    assert s.redacted()["clams_api_token"] == "***"


# -------------------------------------------------------------- monitoring
def test_health_probe_degrades_after_the_bound(monkeypatch):
    class _Boom:
        def get(self, path):
            raise ConnectionError("down")

    s = _settings(monkeypatch, max_consecutive_errors="2")
    ch = ClaudioTelegramChannel(s, client=_Boom())
    first = ch.health()
    assert first["ok"] is False and first["degraded"] is False
    assert ch.health()["degraded"] is True


# -------------------------------------------------------- question flows
def test_open_questions_are_pushed_to_the_target_chat(db, monkeypatch):
    qid = _seed_question(db)
    s = _settings(monkeypatch, adapter_url="https://gw", adapter_token="t",
                  question_chat_id="12")
    fake = _FakeClient()
    receipts = ClaudioTelegramChannel(s, client=fake).push_open_questions(db)
    assert receipts == [{"question_id": qid, "delivered": True}]
    path, payload = fake.posts[0]
    assert path == "/notify/question"
    assert payload["chat_id"] == 12 and payload["question_id"] == qid
    assert payload["options"] == ["sqlite", "pg"]


def test_push_disabled_touches_nothing(db, monkeypatch):
    _seed_question(db)
    s = _settings(monkeypatch, question_push_enabled="false",
                  question_chat_id="12")
    fake = _FakeClient()
    assert ClaudioTelegramChannel(s, client=fake).push_open_questions(db) == []
    assert fake.posts == []


def test_operator_answer_routes_through_command_intake(db, monkeypatch):
    qid = _seed_question(db)
    ch = ClaudioTelegramChannel(_settings(monkeypatch))
    res = ch.queue_answer(db, qid, "1",
                          issued_by=f"{CHANNEL_NAME}:chat:12",
                          idempotency_key="confirm-1")
    assert res["status"] == "queued"
    row = db.execute("SELECT * FROM commands WHERE command_id=?",
                     (res["command_id"],)).fetchone()
    assert row["kind"] == "answer" and row["status"] == "new"
    payload = json.loads(row["payload"])
    assert payload["answer"] == "sqlite"          # option 1 resolved
    assert payload["question_id"] == qid
    assert row["issued_by"] == f"{CHANNEL_NAME}:chat:12"
    # a retried confirmation with the same key never duplicates
    again = ch.queue_answer(db, qid, "1", idempotency_key="confirm-1")
    assert again["status"] == "duplicate"
    assert again["command_id"] == res["command_id"]
    assert db.execute("SELECT COUNT(*) n FROM commands").fetchone()["n"] == 1


def test_stale_or_invalid_answers_create_no_command(db, monkeypatch):
    qid = _seed_question(db)
    ch = ClaudioTelegramChannel(ClaudioTelegramSettings(_env_file=None))
    assert ch.queue_answer(db, qid + 999, "x")["status"] == "rejected"
    assert ch.queue_answer(db, qid, "")["status"] == "rejected"
    assert ch.queue_answer(db, qid, "9")["status"] == "rejected"  # bad option
    repo_questions.answer(db, qid, "sqlite", "ui")  # answered elsewhere
    db.commit()
    assert ch.queue_answer(db, qid, "1")["status"] == "rejected"
    assert db.execute("SELECT COUNT(*) n FROM commands").fetchone()["n"] == 0


def test_answers_past_the_window_create_no_command(db, monkeypatch):
    qid = _seed_question(db)
    s = _settings(monkeypatch, answer_expiry_s="60")
    ch = ClaudioTelegramChannel(
        s, clock=lambda: 2_000_000_000_000.0)   # far future: question is stale
    assert ch.queue_answer(db, qid, "1")["status"] == "rejected"
    assert db.execute("SELECT COUNT(*) n FROM commands").fetchone()["n"] == 0
