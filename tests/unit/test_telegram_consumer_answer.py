"""/answer and /questions on the inbound Telegram consumer.

Offline: a temp migrated SQLite DB driven through handle_text directly.
Verifies the write discipline (the only write is INSERT INTO commands), the
option-number resolution, free-text passthrough, and that a question which is
no longer open (answered/expired/cancelled elsewhere — e.g. from the UI first)
produces a clear error with no state change.
"""
from __future__ import annotations

import json

import pytest

from clams.db import (connect, migrate, repo_projects, repo_questions,
                      repo_tasks, repo_workflows)
from clams.telegram.consumer import handle_text

OPTIONS = ["push to main", "open a PR"]


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "q.db")
    migrate(conn)
    yield conn
    conn.close()


def _open_question(conn, options=OPTIONS, wf=None, seq=1):
    """A task parked in waiting_input with one open question.

    Returns (question_id, task_id, workflow_id).
    """
    if wf is None:
        pid = repo_projects.upsert_project(conn, "o/r")
        wf = repo_workflows.create_workflow(conn, pid, "github", "goal", 1)
    task = repo_tasks.create_task(conn, wf, seq, f"t{seq}", "o", "a", {})
    repo_tasks.transition(conn, task, "ready")
    repo_tasks.transition(conn, task, "dispatched")
    repo_tasks.transition(conn, task, "running")
    repo_tasks.transition(conn, task, "waiting_input")
    qid = repo_questions.open_question(conn, task, 1,
                                       "how should I land it?",
                                       list(options), f"q:{task}:1")
    conn.commit()
    return qid, task, wf


def _queued_commands(conn):
    return conn.execute("SELECT * FROM commands").fetchall()


# ------------------------------------------------------------------ /answer
def test_tg_answer_resolves_option_number(db):
    qid, _, _ = _open_question(db)
    reply = handle_text(db, f"/answer {qid} 1")
    assert "queued" in reply
    rows = _queued_commands(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "answer"
    assert row["issued_by"] == "telegram"
    assert row["target"] == str(qid)
    assert json.loads(row["payload"]) == {"question_id": qid,
                                          "answer": "push to main"}


def test_tg_answer_resolves_second_option(db):
    qid, _, _ = _open_question(db)
    handle_text(db, f"/answer {qid} 2")
    row = _queued_commands(db)[0]
    assert json.loads(row["payload"])["answer"] == "open a PR"


def test_tg_answer_free_text_passthrough(db):
    qid, _, _ = _open_question(db)
    reply = handle_text(db, f"/answer {qid} use scheme b")
    assert "queued" in reply
    row = _queued_commands(db)[0]
    assert json.loads(row["payload"]) == {"question_id": qid,
                                          "answer": "use scheme b"}


def test_tg_answer_free_text_when_no_options(db):
    qid, _, _ = _open_question(db, options=[])
    handle_text(db, f"/answer {qid} just do it")
    row = _queued_commands(db)[0]
    assert json.loads(row["payload"])["answer"] == "just do it"


def test_tg_answer_option_number_out_of_range_is_rejected(db):
    qid, _, _ = _open_question(db)
    reply = handle_text(db, f"/answer {qid} 5")
    assert "has 2 option(s)" in reply
    assert _queued_commands(db) == []


def test_tg_answer_already_answered_errors_without_state_change(db):
    # The UI answered first: the question left 'open' before /answer ran.
    qid, task, _ = _open_question(db)
    assert repo_questions.answer(db, qid, "from the UI", "ui")
    db.commit()
    reply = handle_text(db, f"/answer {qid} 1")
    assert f"question {qid} already answered" in reply
    # no state change: nothing queued, question and task untouched
    assert _queued_commands(db) == []
    q = repo_questions.get_for_task(db, task, 1)
    assert q["status"] == "answered" and q["answer"] == "from the UI"
    assert repo_tasks.get_task(db, task)["status"] == "waiting_input"


def test_tg_answer_cancelled_question_errors_without_state_change(db):
    qid, task, _ = _open_question(db)
    repo_questions.cancel_open_for_task(db, task)
    db.commit()
    reply = handle_text(db, f"/answer {qid} 1")
    assert f"question {qid} already cancelled" in reply
    assert _queued_commands(db) == []
    assert repo_tasks.get_task(db, task)["status"] == "waiting_input"


def test_tg_answer_unknown_question(db):
    assert "Unknown question 999" in handle_text(db, "/answer 999 1")
    assert _queued_commands(db) == []


def test_tg_answer_requires_arguments(db):
    assert "Usage" in handle_text(db, "/answer")
    assert "Usage" in handle_text(db, "/answer 9")
    assert "must be a number" in handle_text(db, "/answer abc 1")
    assert _queued_commands(db) == []


def test_tg_answer_queues_command_the_planner_applies(db):
    # End-to-end through the sanctioned path: the queued answer command marks
    # the question answered and transitions the parked task back to ready.
    from clams.planner.commands import drain_commands
    qid, task, _ = _open_question(db)
    handle_text(db, f"/answer {qid} 1")
    assert drain_commands(db) == 1
    assert repo_questions.get_for_task(db, task, 1)["status"] == "answered"
    assert repo_tasks.get_task(db, task)["status"] == "ready"


# --------------------------------------------------------------- /questions
def test_tg_questions_lists_open_questions_with_numbered_options(db):
    qid, task, _ = _open_question(db)
    reply = handle_text(db, "/questions")
    assert f"#{qid}" in reply
    assert task[:8] in reply
    assert "how should I land it?" in reply
    assert "1. push to main" in reply
    assert "2. open a PR" in reply
    assert "/answer" in reply  # tells the human how to respond


def test_tg_questions_skips_non_open_questions(db):
    qid, task, _ = _open_question(db)
    repo_questions.answer(db, qid, "done", "ui")
    db.commit()
    assert "No open questions." in handle_text(db, "/questions")
    assert f"#{qid}" not in handle_text(db, "/questions")


def test_tg_questions_empty(db):
    assert "No open questions." in handle_text(db, "/questions")


def test_tg_questions_lists_multiple_open_questions(db):
    qid1, _, wf = _open_question(db)
    qid2, _, _ = _open_question(db, options=["yes"], wf=wf, seq=2)
    reply = handle_text(db, "/questions")
    assert f"#{qid1}" in reply and f"#{qid2}" in reply
    assert "1. yes" in reply
