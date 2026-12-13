"""Telegram question/answer round-trip.

When clams raises a pending question for the user it is also published to
the Telegram channel with the question text and every answer option
rendered as numbered choices (plus matching inline keyboard buttons). An
operator reply in the question chat that matches an option — by number or
by option text — is delivered back to the pending question through the
sanctioned command-intake path, confirmed in the chat, and the planner's
``answer`` command resumes the workflow (task ``waiting_input -> ready``).
A reply that matches no option is rejected with guidance and leaves the
question pending.

The pre-existing web/UI question path (``POST /commands`` kind=answer ->
planner drain) is exercised here unchanged to pin that the Telegram
addition did not alter it; the broader existing question suites
(``tests/unit -k "question or clarif"``) must keep passing too.

Offline by construction: the HTTP client, the delivery callback and the
planner forwarder are injectable seams; nothing opens a network connection.
"""
from __future__ import annotations

import json

from clams.channels.claudio_telegram import (
    CHANNEL_NAME,
    ClaudioTelegramChannel,
    ClaudioTelegramSettings,
    format_question_text,
    match_question_option,
    question_reply_markup,
)
from clams.db import repo_commands, repo_projects, repo_questions, repo_tasks, repo_workflows
from clams.planner.commands import drain_commands

ENV = "CLAMS_CLAUDIO_TELEGRAM_"
QUESTION_CHAT = 12


def _settings(monkeypatch, **overrides) -> ClaudioTelegramSettings:
    for key, value in overrides.items():
        monkeypatch.setenv(ENV + key.upper(), str(value))
    return ClaudioTelegramSettings(_env_file=None)


def _brief():
    return {"objective": "o", "acceptance": "a", "run": ["pytest"],
            "writable": ["src/**"], "repo": "o/r"}


def _seed_pending_question(db, question="which db?",
                           options=("sqlite", "pg")) -> tuple[str, int]:
    """A task waiting for input with one open question; returns (task, qid)."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "goal")
    task = repo_tasks.create_task(db, wf, 1, "a", "o", "a", _brief())
    db.execute("UPDATE tasks SET status='waiting_input' WHERE task_id=?",
               (task,))
    qid = repo_questions.open_question(db, task, 1, question,
                                       list(options), f"k:{task}")
    db.commit()
    return task, qid


def _channel(db, monkeypatch, **over):
    """Channel wired to the question chat with captured replies/planner."""
    s = _settings(monkeypatch, allowed_chat_ids=str(QUESTION_CHAT),
                  question_chat_id=str(QUESTION_CHAT),
                  adapter_url="https://gw", adapter_token="t", **over)
    replies: list[tuple[int | None, str]] = []
    planner_calls: list[str] = []
    ch = ClaudioTelegramChannel(
        s, deliver=lambda chat, text: replies.append((chat, text)),
        planner=planner_calls.append,
        command_runner=lambda argv: {"output": "stub", "exit_code": 0})
    return ch, replies, planner_calls


class _Resp:
    status_code = 200

    def raise_for_status(self):
        pass


class _FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, dict]] = []

    def post(self, path, json=None):
        self.posts.append((path, json))
        return _Resp()


def _question_row(db, qid):
    return db.execute("SELECT * FROM questions WHERE question_id=?",
                      (qid,)).fetchone()


# ------------------------------------------------- (a) push renders the question
def test_push_publishes_question_with_numbered_options(db, monkeypatch):
    task, qid = _seed_pending_question(db)
    fake = _FakeClient()
    ch = ClaudioTelegramChannel(
        _settings(monkeypatch, question_chat_id=str(QUESTION_CHAT)),
        client=fake)

    receipts = ch.push_open_questions(db)

    assert receipts == [{"question_id": qid, "delivered": True}]
    path, payload = fake.posts[0]
    assert path == "/notify/question"
    text = payload["text"]
    # the question text and every answer option appear in the rendered message
    assert "which db?" in text
    assert "1. sqlite" in text
    assert "2. pg" in text
    assert payload["question"] == "which db?"
    assert payload["options"] == ["sqlite", "pg"]


def test_push_includes_inline_keyboard_buttons(db, monkeypatch):
    _seed_pending_question(db)
    fake = _FakeClient()
    ch = ClaudioTelegramChannel(
        _settings(monkeypatch, question_chat_id=str(QUESTION_CHAT)),
        client=fake)

    ch.push_open_questions(db)

    _, payload = fake.posts[0]
    buttons = payload["reply_markup"]["inline_keyboard"]
    assert [b[0]["text"] for b in buttons] == ["1. sqlite", "2. pg"]


def test_format_question_text_lists_every_option():
    text = format_question_text("pick a scheme", ["alpha", "beta", "gamma"],
                                question_id=7, task_id="T1", attempt=2)
    assert "pick a scheme" in text
    for i, opt in enumerate(["alpha", "beta", "gamma"], 1):
        assert f"{i}. {opt}" in text
    assert "#7" in text and "T1" in text
    assert question_reply_markup([]) is None


def test_match_question_option_number_text_and_misses():
    opts = ["sqlite", "PostgreSQL"]
    assert match_question_option("1", opts) == "sqlite"
    assert match_question_option("2", opts) == "PostgreSQL"
    assert match_question_option(" postgresql ", opts) == "PostgreSQL"
    assert match_question_option("3", opts) is None      # out of range
    assert match_question_option("mysql", opts) is None  # matches nothing


# ------------------------- (b) a matching reply resolves the question & resumes
def test_reply_with_number_resolves_question_and_resumes_workflow(db,
                                                                  monkeypatch):
    task, qid = _seed_pending_question(db)
    ch, replies, planner_calls = _channel(db, monkeypatch)

    res = ch.handle_inbound("1", chat_id=QUESTION_CHAT, conn=db)

    assert res["routed"] == "question_answered"
    assert res["answer"] == "sqlite"
    # queued through the sanctioned command-intake path, not a direct write
    row = db.execute("SELECT * FROM commands WHERE command_id=?",
                     (res["command_id"],)).fetchone()
    assert row["kind"] == "answer" and row["status"] == "new"
    assert json.loads(row["payload"])["answer"] == "sqlite"
    assert row["issued_by"] == f"{CHANNEL_NAME}:chat:{QUESTION_CHAT}"
    # the chosen answer is confirmed in the chat
    assert replies == [(QUESTION_CHAT, res["reply"])]
    assert "sqlite" in res["reply"]
    assert planner_calls == []  # the answer never goes to the planner LLM

    # the planner applies the command: question answered, workflow resumes
    assert drain_commands(db) == 1
    assert _question_row(db, qid)["status"] == "answered"
    assert _question_row(db, qid)["answer"] == "sqlite"
    assert repo_tasks.get_task(db, task)["status"] == "ready"


def test_reply_with_option_text_resolves_question(db, monkeypatch):
    task, qid = _seed_pending_question(db)
    ch, replies, _ = _channel(db, monkeypatch)

    res = ch.handle_inbound("pg", chat_id=QUESTION_CHAT, conn=db)

    assert res["routed"] == "question_answered"
    assert res["answer"] == "pg"
    assert "pg" in replies[-1][1]
    assert drain_commands(db) == 1
    assert _question_row(db, qid)["answer"] == "pg"
    assert repo_tasks.get_task(db, task)["status"] == "ready"


# ------------------- (c) an unmatched reply is rejected, question stays pending
def test_unmatched_reply_rejected_with_guidance_question_stays_pending(
        db, monkeypatch):
    task, qid = _seed_pending_question(db)
    ch, replies, planner_calls = _channel(db, monkeypatch)

    res = ch.handle_inbound("banana", chat_id=QUESTION_CHAT, conn=db)

    assert res["routed"] == "question_unmatched"
    # guidance: the valid options and how to answer
    assert "1. sqlite" in res["reply"] and "2. pg" in res["reply"]
    assert "number" in res["reply"] and "option text" in res["reply"]
    assert replies == [(QUESTION_CHAT, res["reply"])]
    # the question is untouched and no answer command was created
    assert _question_row(db, qid)["status"] == "open"
    assert db.execute("SELECT COUNT(*) n FROM commands").fetchone()["n"] == 0
    assert repo_tasks.get_task(db, task)["status"] == "waiting_input"
    assert planner_calls == []


def test_out_of_range_number_rejected_question_stays_pending(db, monkeypatch):
    _, qid = _seed_pending_question(db)
    ch, _replies, _ = _channel(db, monkeypatch)

    res = ch.handle_inbound("9", chat_id=QUESTION_CHAT, conn=db)

    assert res["routed"] == "question_unmatched"
    assert _question_row(db, qid)["status"] == "open"
    assert db.execute("SELECT COUNT(*) n FROM commands").fetchone()["n"] == 0


# ------------- (d) the pre-existing web/UI question path is unchanged in behaviour
def test_web_ui_answer_path_still_resolves_and_resumes(db, monkeypatch):
    """The UI's write path — an ``answer`` command drained by the planner —
    behaves exactly as before: question answered, task requeued."""
    task, qid = _seed_pending_question(db)
    cid = repo_commands.insert_command(
        db, "answer", {"question_id": qid, "answer": "pg"}, "ui",
        target=str(qid))
    db.commit()

    assert drain_commands(db) == 1
    q = _question_row(db, qid)
    assert q["status"] == "answered" and q["answer"] == "pg"
    assert q["answered_by"] == "ui"
    assert repo_tasks.get_task(db, task)["status"] == "ready"
    assert db.execute("SELECT status FROM commands WHERE command_id=?",
                      (cid,)).fetchone()["status"] == "applied"


def test_free_text_without_conn_still_flows_to_planner(db, monkeypatch):
    """The connector's existing pass-through contract is untouched when the
    caller does not wire a DB connection."""
    _seed_pending_question(db)
    ch, _replies, planner_calls = _channel(db, monkeypatch)

    res = ch.handle_inbound("please replan the deploy",
                            chat_id=QUESTION_CHAT)

    assert res["routed"] == "planner"
    assert planner_calls == ["please replan the deploy"]


def test_free_text_flows_to_planner_when_no_question_is_open(db, monkeypatch):
    ch, _replies, planner_calls = _channel(db, monkeypatch)

    res = ch.handle_inbound("hello", chat_id=QUESTION_CHAT, conn=db)

    assert res["routed"] == "planner"
    assert planner_calls == ["hello"]


def test_slash_commands_still_intercepted_while_question_pending(
        db, monkeypatch):
    """Question matching runs after the slash-command interception, so the
    operator keeps their commands even with a question open."""
    _seed_pending_question(db)
    ch, _replies, planner_calls = _channel(db, monkeypatch)

    res = ch.handle_inbound("/status", chat_id=QUESTION_CHAT, conn=db,
                            )

    assert res["routed"] == "command"
    assert planner_calls == []
