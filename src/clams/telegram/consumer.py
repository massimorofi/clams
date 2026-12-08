"""Inbound consumer: turns Telegram messages into Clams actions (#346).

Sits on the core side of the bus: consumes the ``clams:telegram:inbound``
stream published by the gateway, interprets slash commands, and publishes
replies to ``clams:telegram:outbound`` for the gateway to deliver back to
Telegram.

Write discipline: the only database write is ``INSERT INTO commands`` via
:func:`clams.db.repo_commands.insert_command` — the same sanctioned path as
the HTTP API; the planner applies commands from the queue. Everything else
is read-only. Poison payloads go to the DLQ, same as the gateway's outbound
discipline.

Commands: ``/help`` ``/status`` ``/workflows`` ``/replan <id>``
``/cancel <id>`` ``/logs <id>`` ``/answer <question_id> <n|text>``
``/questions`` ``/pause`` ``/resume``.
"""
from __future__ import annotations

import json
import logging
import signal
import sqlite3
import time
from typing import Callable, Optional

from .config import TelegramSettings, get_telegram_settings
from .transport import InboundMessage, OutboundMessage

log = logging.getLogger("clams.telegram")

GROUP = "telegram-core"
CONSUMER = "telegram-consumer"

EXIT_OK = 0

#: statuses the planner's replan handler accepts (mirrors planner.commands)
_REPLANNABLE = ("failed", "blocked", "review", "running")

#: a workflow in one of these is finished; cancelling it is a no-op
#: (mirrors api.app.TERMINAL_WORKFLOW_STATUSES)
_TERMINAL = ("done", "failed", "blocked", "cancelled")

#: how many timeline events /logs shows (Telegram messages cap at 4096)
_LOG_LIMIT = 15

HELP = (
    "Clams Telegram commands:\n"
    "/status — planner, scheduling and workflow counts\n"
    "/workflows — active workflows\n"
    "/replan <workflow_id> — re-plan a failed/blocked/review/running workflow\n"
    "/cancel <workflow_id> — cancel a workflow and its unfinished tasks\n"
    "/logs <workflow_id> — last events of a workflow's timeline\n"
    "/questions — open executor questions awaiting an answer\n"
    "/answer <question_id> <n|text> — answer by option number or free text\n"
    "/pause | /resume — pause or resume scheduling\n"
    "Commands are queued like UI commands and applied by the planner."
)


def handle_text(conn: sqlite3.Connection, text: str) -> str:
    """Interpret one inbound message; returns the reply text."""
    from ..db import (repo_commands, repo_events, repo_questions,
                      repo_runtime, repo_workflows)

    text = (text or "").strip()
    if not text.startswith("/"):
        return "I only take slash commands. See /help."
    cmd, _, rest = text.partition(" ")
    cmd, args = cmd.lower(), rest.strip()

    if cmd == "/help":
        return HELP

    if cmd == "/status":
        hb = repo_runtime.heartbeat_age_s(conn)
        paused = repo_runtime.is_paused(conn)
        counts = repo_workflows.counts_by_status(conn)
        line = " ".join(f"{k}:{v}" for k, v in sorted(counts.items())) or "none"
        hb_txt = "no heartbeat yet" if hb is None else f"{hb:.0f}s ago"
        return (f"Planner heartbeat: {hb_txt}\n"
                f"Scheduling: {'PAUSED' if paused else 'active'}\n"
                f"Workflows: {line}")

    if cmd == "/workflows":
        rows = repo_workflows.list_by_status(
            conn, "intake", "planning", "running", "review", "blocked",
            "failed")
        if not rows:
            return "No active workflows."
        lines = [f"{r['workflow_id'][:8]} {r['status']:9} "
                 f"{(r['goal'] or '')[:40]}" for r in rows[:10]]
        more = f"\n… and {len(rows) - 10} more" if len(rows) > 10 else ""
        return "Active workflows:\n" + "\n".join(lines) + more

    if cmd == "/replan":
        if not args:
            return "Usage: /replan <workflow_id>"
        wf = repo_workflows.get_workflow(conn, args)
        if wf is None:
            return f"Unknown workflow {args!r}"
        if wf["status"] not in _REPLANNABLE:
            return (f"Workflow {args[:8]} is {wf['status']}; replan needs "
                    f"one of: {', '.join(_REPLANNABLE)}.")
        cid = repo_commands.insert_command(conn, "replan", {}, "telegram",
                                           target=args)
        conn.commit()
        return f"Replan queued (command #{cid}) for {args[:8]} — the planner will pick it up."

    if cmd == "/cancel":
        if not args:
            return "Usage: /cancel <workflow_id>"
        wf = repo_workflows.get_workflow(conn, args)
        if wf is None:
            return f"Unknown workflow {args!r}"
        if wf["status"] in _TERMINAL:
            return (f"Workflow {args[:8]} is already {wf['status']}; "
                    f"nothing to cancel.")
        cid = repo_commands.insert_command(conn, "cancel", {}, "telegram",
                                           target=args)
        conn.commit()
        return (f"Cancel queued (command #{cid}) for {args[:8]} "
                f"({wf['status']}) — the planner will stop its tasks.")

    if cmd == "/logs":
        if not args:
            return "Usage: /logs <workflow_id>"
        wf = repo_workflows.get_workflow(conn, args)
        if wf is None:
            return f"Unknown workflow {args!r}"
        rows = repo_events.list_events_for_workflow(conn, args,
                                                    limit=_LOG_LIMIT)
        head = f"{args[:8]} [{wf['status']}]"
        if not rows:
            return f"{head}: no events recorded."
        lines = []
        for r in rows:
            msg = (r["message"] or "").replace("\n", " ")[:90]
            lines.append(f"{(r['ts'] or '')[11:19]} {r['level']:5} {msg}")
        return f"{head} — last {len(rows)} event(s):\n" + "\n".join(lines)

    if cmd == "/questions":
        rows = repo_questions.list_open(conn)
        if not rows:
            return "No open questions."
        blocks = []
        for r in rows:
            try:
                options = json.loads(r["options"]) if r["options"] else []
            except (ValueError, TypeError):
                options = []
            lines = [f"#{r['question_id']} (task {r['task_id'][:8]})",
                     r["question"] or ""]
            for i, opt in enumerate(options, 1):
                lines.append(f"  {i}. {opt}")
            blocks.append("\n".join(lines))
        return ("Open questions:\n\n" + "\n\n".join(blocks) +
                "\n\nAnswer with /answer <id> <n|text>.")

    if cmd == "/answer":
        if not args:
            return "Usage: /answer <question_id> <n|text>"
        qid_str, _, answer_text = args.partition(" ")
        answer_text = answer_text.strip()
        if not answer_text:
            return "Usage: /answer <question_id> <n|text>"
        try:
            qid = int(qid_str)
        except ValueError:
            return f"question_id must be a number, got {qid_str!r}"
        q = conn.execute(
            "SELECT * FROM questions WHERE question_id=?", (qid,)).fetchone()
        if q is None:
            return f"Unknown question {qid}"
        if q["status"] != "open":
            # Race-safe: the question may have been answered/expired/cancelled
            # elsewhere (e.g. the UI) between listing and answering. Reply with
            # an error and change no state — no command is queued.
            return f"question {qid} already {q['status']}"
        try:
            options = json.loads(q["options"]) if q["options"] else []
        except (ValueError, TypeError):
            options = []
        answer = answer_text
        if answer_text.isdigit() and options:
            n = int(answer_text)
            if 1 <= n <= len(options):
                answer = options[n - 1]
            else:
                return (f"question {qid} has {len(options)} option(s); "
                        f"choose 1-{len(options)} or answer with free text.")
        cid = repo_commands.insert_command(
            conn, "answer", {"question_id": qid, "answer": answer},
            "telegram", target=str(qid))
        conn.commit()
        return (f"Answer queued (command #{cid}) for question {qid}: "
                f"{answer!r} — the planner will resume the task.")

    if cmd in ("/pause", "/resume"):
        cid = repo_commands.insert_command(conn, cmd[1:], {}, "telegram")
        conn.commit()
        return f"{cmd[1:].capitalize()} queued (command #{cid})."

    return f"Unknown command {cmd}. See /help."


def _cycle(bus, settings: TelegramSettings,
           conn_factory: Callable[[], sqlite3.Connection]) -> int:
    """One consume/interpret/reply pass. Returns entries handled."""
    delivered = list(bus.replay_pending(settings.inbound_stream, GROUP,
                                        CONSUMER))
    delivered += bus.read(settings.inbound_stream, GROUP, CONSUMER,
                          count=settings.poll_limit)
    if not delivered:
        return 0
    conn = conn_factory()
    try:
        for d in delivered:
            try:
                env = json.loads(d.payload)
                if env.get("type") != "telegram.inbound":
                    raise ValueError(
                        f"unexpected envelope type {env.get('type')!r}")
                msg = InboundMessage.from_dict(env["message"])
            except (ValueError, TypeError, KeyError) as exc:
                log.error("telegram inbound poison payload %s: %s", d.id, exc)
                bus.push_dlq(settings.dlq_stream, d.payload,
                             "telegram_inbound_poison")
                bus.ack(settings.inbound_stream, GROUP, d.id)
                continue
            try:
                reply = handle_text(conn, msg.text)
            except Exception as exc:  # noqa: BLE001 — one bad cmd must not stall
                log.exception("telegram command failed: %s", exc)
                reply = f"Command failed: {exc}"
            bus.publish(settings.outbound_stream,
                        json.dumps(OutboundMessage(chat_id=msg.chat_id,
                                                   text=reply).to_dict()))
            bus.ack(settings.inbound_stream, GROUP, d.id)
    finally:
        conn.close()
    return len(delivered)


def run(settings: Optional[TelegramSettings] = None,
        bus: object = None,
        conn_factory: Optional[Callable[[], sqlite3.Connection]] = None,
        sleep: Callable[[float], None] = time.sleep,
        max_iterations: Optional[int] = None) -> int:
    """Main loop; mirrors the gateway supervisor's shape and exit codes."""
    settings = settings or get_telegram_settings()
    if not settings.enabled:
        log.info("telegram consumer disabled (CLAMS_TELEGRAM_ENABLED=false); "
                 "nothing to do")
        return EXIT_OK

    if bus is None:
        from ..bus import RedisBus
        from ..config import Settings
        bus = RedisBus(Settings().redis_url)
    if conn_factory is None:
        from ..config import Settings
        from ..db import connect
        db_path = Settings().db_path
        conn_factory = lambda: connect(db_path)  # noqa: E731

    bus.ensure_group(settings.inbound_stream, GROUP)

    stop = {"requested": False}

    def _handle(signum, frame):  # noqa: ARG001
        stop["requested"] = True

    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle)
            except ValueError:  # not the main thread (tests)
                pass

    iterations = 0
    while not stop["requested"]:
        try:
            handled = _cycle(bus, settings, conn_factory)
            if handled:
                log.info("telegram consumer handled %d message(s)", handled)
        except Exception as exc:  # noqa: BLE001 — bus/db down: retry
            log.warning("telegram consumer cycle error (retrying): %s", exc)
            sleep(max(settings.backoff_base_s, 1))
            continue
        sleep(settings.poll_interval_s)
        iterations += 1
        if max_iterations is not None and iterations >= max_iterations:
            break
    return EXIT_OK


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return run()
