"""Executor-question push onto the Telegram outbound stream.

When the executor runner emits ``task.question`` (question text, options and
the idempotency key ``q:<task_id>:<attempt>``), one :class:`OutboundMessage`
is published onto the existing ``clams:telegram:outbound`` stream — the same
path :mod:`clams.telegram.consumer` already uses to deliver command replies to
the gateway. No new transport, no new poll loop: the gateway keeps XREADing
its outbound stream and delivers the question to the configured chat.

The message body carries the question id (the ``q:<task_id>:<attempt>``
idempotency key — the stable identifier the runner holds before the planner
inserts the row), the task/workflow ref, the question text, and the options
numbered 1..n so a human can answer by number over Telegram.
"""
from __future__ import annotations

import json
from typing import Sequence

from .transport import OutboundMessage


def render_question_text(question_id: str, task_ref: str, question: str,
                         options: Sequence[str]) -> str:
    """One message body: question id, task/workflow ref, question, options
    numbered 1..n."""
    lines = [f"Question {question_id} — {task_ref}", "", question]
    for i, opt in enumerate(options, 1):
        lines += ["", f"{i}. {opt}"]
    return "\n".join(lines)


def publish_question(bus, *, chat_id: int, question_id: str, task_ref: str,
                     question: str, options: Sequence[str],
                     outbound_stream: str) -> str:
    """Publish exactly one OutboundMessage for an opened question.

    The payload shape matches what the gateway's ``_deliver_from_bus`` parses
    (raw ``OutboundMessage.to_dict()`` JSON), same as the consumer's replies.
    The question id rides along as the idempotency key so a redelivered
    question can be recognised downstream. Returns the bus entry id.
    """
    msg = OutboundMessage(
        chat_id=chat_id,
        text=render_question_text(question_id, task_ref, question, options),
        idempotency_key=question_id)
    return bus.publish(outbound_stream, json.dumps(msg.to_dict()))
