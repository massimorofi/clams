"""questions repository — executor questions awaiting a human answer."""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Optional

from .conn import plus_s, utcnow_s

log = logging.getLogger("clams.repo_questions")


def open_question(conn: sqlite3.Connection, task_id: str, attempt: int,
                  question: str, options: list[str],
                  idempotency_key: str,
                  expires_hours: int = 24,
                  *, bus=None) -> Optional[int]:
    """Insert unless the idempotency key already exists. Returns question_id.

    On a real insert the question is also surfaced on the Telegram outbound
    stream (:func:`_push_telegram`), so the push fires at the insertion point
    for *every* caller — exactly once per inserted row (a duplicate
    idempotency key inserts nothing and pushes nothing). ``bus`` may be
    injected by callers that already hold one; otherwise the push builds its
    own from the core settings.
    """
    try:
        with conn.execute(
            "INSERT INTO questions(task_id, attempt, question, options, status, "
            "idempotency_key, expires_at) VALUES(?,?,?,?,'open',?,?) "
            "RETURNING question_id",
            (task_id, attempt, question, json.dumps(options),
             idempotency_key, plus_s(expires_hours * 3600))) as cur:
            question_id = cur.fetchone()["question_id"]
    except sqlite3.IntegrityError:
        return None  # duplicate idempotency_key
    _push_telegram(conn, bus, task_id, attempt, question, options,
                   idempotency_key)
    return question_id


def _push_telegram(conn: sqlite3.Connection, bus, task_id: str, attempt: int,
                   question: str, options: list[str],
                   question_id: str) -> None:
    """Surface an inserted question on the Telegram outbound stream.

    Reuses the existing ``clams:telegram:outbound`` path the core consumer
    already publishes replies to — no new transport, no new poll loop.
    The question id is the idempotency key (``q:<task_id>:<attempt>``), the
    stable identifier for the inserted row.

    Best-effort: a notification failure must never change the question's
    outcome (the row is already inserted), so every error is logged and
    swallowed. When the caller holds no bus, one is built from the core
    settings so the push fires at the insertion point for every caller.
    """
    try:
        from ..telegram.config import get_telegram_settings
        ts = get_telegram_settings()
        if not ts.enabled or not ts.question_chat_id:
            return
        if bus is None:
            from ..bus import RedisBus
            from ..config import Settings
            bus = RedisBus(Settings().redis_url)
        workflow_id = ""
        row = conn.execute(
            "SELECT workflow_id FROM tasks WHERE task_id=?",
            (task_id,)).fetchone()
        if row is not None:
            workflow_id = row["workflow_id"]
        from ..telegram.questions import publish_question
        publish_question(
            bus, chat_id=ts.question_chat_id,
            question_id=question_id,
            task_ref=f"task {task_id} (workflow {workflow_id})",
            question=question, options=options,
            outbound_stream=ts.outbound_stream)
    except Exception:  # noqa: BLE001 — notification only, never fatal
        log.exception("telegram question push failed for %s a%s",
                      task_id, attempt)


def list_open(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM questions WHERE status='open' ORDER BY question_id"
    ).fetchall()


def get_for_task(conn: sqlite3.Connection, task_id: str,
                 attempt: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM questions WHERE task_id=? AND attempt=? "
        "ORDER BY question_id DESC LIMIT 1", (task_id, attempt)).fetchone()


def answer(conn: sqlite3.Connection, question_id: int, answer_text: str,
           answered_by: str) -> bool:
    with conn.execute(
        "UPDATE questions SET status='answered', answer=?, answered_by=?, "
        "answered_at=? WHERE question_id=? AND status='open' RETURNING question_id",
        (answer_text, answered_by, utcnow_s(), question_id)) as cur:
        return cur.fetchone() is not None


def cancel_open_for_task(conn: sqlite3.Connection, task_id: str) -> int:
    cur = conn.execute(
        "UPDATE questions SET status='cancelled' WHERE task_id=? AND status='open'",
        (task_id,))
    return cur.rowcount


def expire_due(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute(
        "SELECT question_id FROM questions WHERE status='open' AND expires_at<?",
        (utcnow_s(),)).fetchall()
    ids = [r["question_id"] for r in rows]
    if ids:
        marks = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE questions SET status='expired' WHERE question_id IN ({marks})",
            ids)
    return ids
