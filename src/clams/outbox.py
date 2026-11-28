"""Outbox relay — the ONLY path to Redis and GitHub (invariant 3).

Business transactions only INSERT outbox rows. This relay (running inside the
planner process) delivers them: ``bus_publish`` -> XADD, ``gh_*`` -> GitHub
client. Delivery is at-least-once; the idempotency key dedups at enqueue time
and consumers dedup by ``processed_events`` / marker.

Failure policy: exponential backoff, ``dead`` + alert after max attempts.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from .db import repo_alerts, repo_events, repo_outbox

log = logging.getLogger("clams.outbox")


def _dispatch_task_id(body: str) -> str:
    """task_id if this bus_publish body is a task.dispatch message, else ''."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return ""
    if isinstance(data, dict) and data.get("type") == "task.dispatch":
        return str(data.get("task_id") or "")
    return ""


def _make_gh_client():
    """Build a GitHub client on demand (never at import time).

    The import lives inside the function so that ``import clams.outbox`` stays
    httpx-free: the gate container has no third-party deps, and the relay must
    be importable to enqueue/dispatch bookkeeping even when GitHub is not
    configured. Returns None when no token is set.
    """
    from .config import get_settings
    from .github.client import GitHubClient
    settings = get_settings()
    if not settings.github_token:
        return None
    return GitHubClient(settings.github_token,
                        api_base=settings.github_api_base,
                        graphql_base=settings.github_graphql_base)


class OutboxRelay:
    def __init__(self, bus, gh_client: Optional[Any] = None, *,
                 backoff_base_s: int = 2, max_attempts: int = 5,
                 on_subissue_created=None):
        self.bus = bus
        self.gh = gh_client
        self.backoff_base_s = backoff_base_s
        self.max_attempts = max_attempts
        self.on_subissue_created = on_subissue_created

    def relay_once(self, conn, batch: int = 20) -> dict[str, int]:
        """Deliver due rows. Returns counts {sent, failed, dead}."""
        repo_outbox.reclaim_stale(conn, older_than_s=300)
        rows = repo_outbox.claim_due(conn, batch=batch)
        sent = failed = dead = 0
        for row in rows:
            try:
                self._dispatch(row, conn)
                repo_outbox.mark_sent(conn, row["outbox_id"])
                sent += 1
            except Exception as exc:  # noqa: BLE001 - relay must not die
                status = repo_outbox.mark_failed(
                    conn, row["outbox_id"], str(exc),
                    self.backoff_base_s, self.max_attempts)
                if status == "dead":
                    dead += 1
                    repo_alerts.raise_alert(
                        conn, "outbox", "error",
                        f"outbox {row['outbox_id']} ({row['kind']}) dead: {exc}")
                    repo_events.append_event(
                        conn, "outbox", str(row["outbox_id"]), "error",
                        f"outbox row dead after {self.max_attempts} attempts: {exc}")
                else:
                    failed += 1
                    log.warning("outbox %s attempt failed: %s",
                                row["outbox_id"], exc)
        return {"sent": sent, "failed": failed, "dead": dead}

    # ------------------------------------------------------------------
    def _dispatch(self, row, conn=None) -> None:
        kind = row["kind"]
        payload = json.loads(row["payload"])
        if kind == "bus_publish":
            stream = payload.get("stream")
            msg = payload.get("msg")
            if not stream or msg is None:
                raise ValueError("bus_publish payload needs stream+msg")
            body = msg if isinstance(msg, str) else json.dumps(msg)
            task_id = _dispatch_task_id(body)
            # Guard: a task.dispatch enqueued before a cancel must never reach
            # a runner — the cancel's purge only knows ids of messages that
            # were actually published, so skipping here is what closes the
            # enqueue-vs-cancel race (live finding 2026-11-28).
            if task_id and conn is not None:
                row = conn.execute(
                    "SELECT status FROM tasks WHERE task_id=?",
                    (task_id,)).fetchone()
                if row is not None and row["status"] != "dispatched":
                    log.info("skip dispatch publish: task %s is %s",
                             task_id, row["status"])
                    return
            msg_id = self.bus.publish(stream, body)
            # remember the stream id so a later cancel can XACK+XDEL this exact
            # message out of the queue (migration 017)
            if task_id and conn is not None and msg_id:
                conn.execute(
                    "UPDATE tasks SET dispatch_msg_id=? WHERE task_id=?",
                    (msg_id, task_id))
            return
        if kind == "bus_purge":
            self.bus.purge(payload["stream"], payload["group"],
                           payload["msg_id"])
            return
        if kind.startswith("gh_"):
            if self.gh is None:
                raise RuntimeError("no GitHub client configured")
            self._dispatch_gh(kind, payload, conn=conn,
                              outbox_id=row["outbox_id"])
            return
        raise ValueError(f"unknown outbox kind {kind!r}")

    def _dispatch_gh(self, kind: str, payload: dict, *, conn=None,
                     outbox_id: Optional[int] = None) -> None:
        gh = self.gh
        if kind == "gh_comment":
            gh.add_comment(payload["repo"], payload["issue"],
                           payload["body"],
                           idempotency_key=payload.get("idempotency_key", ""))
        elif kind == "gh_label":
            gh.set_labels(payload["repo"], payload["issue"],
                          payload["labels"],
                          idempotency_key=payload.get("idempotency_key", ""))
        elif kind == "gh_board_move":
            gh.move_card(payload.get("project_node_id"), payload["issue"],
                         payload["option_name"],
                         idempotency_key=payload.get("idempotency_key", ""))
        elif kind == "gh_subissue":
            if payload.get("child"):
                gh.add_subissue(payload["repo"], payload["parent"],
                                payload["child"],
                                idempotency_key=payload.get("idempotency_key", ""))
            elif payload.get("task_id"):
                created = gh.create_issue(
                    payload["repo"], payload["title"], payload["body"],
                    payload.get("labels", []))
                number = created["number"]
                # persist before linking: if addSubIssue fails, the retry
                # takes the `child` path above instead of creating a dup
                if conn is not None and outbox_id is not None:
                    payload["child"] = number
                    repo_outbox.set_payload(conn, outbox_id, payload)
                gh.add_subissue(payload["repo"], payload["parent"], number)
                if self.on_subissue_created:
                    self.on_subissue_created(payload["task_id"], number)
            else:
                raise ValueError("gh_subissue needs child or task_id")
        elif kind == "gh_close":
            # Superseded sub-issue: optional "superseded" comment, then close.
            # The client is built lazily (never at import time) so importing
            # clams.outbox stays httpx-free.
            gh = self.gh if self.gh is not None else _make_gh_client()
            if gh is None:
                raise RuntimeError("gh_close: no github client configured "
                                   "(CLAMS_GITHUB_TOKEN)")
            gh.close_issue(payload["repo"], payload["issue"],
                           comment=payload.get("comment"))
        else:
            raise ValueError(f"unknown gh kind {kind!r}")
