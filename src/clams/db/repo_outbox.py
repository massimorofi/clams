"""outbox repository — the ONLY path to Redis and GitHub (invariant 3)."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from .conn import plus_s, utcnow_s

OUTBOX_KINDS = ('bus_publish', 'bus_purge', 'gh_comment', 'gh_label',
                'gh_board_move', 'gh_subissue', 'gh_close')

#: Literal written for a kind this map does not cover. Routing is *declared*,
#: never guessed: nothing here reads the payload, so a payload can never steer
#: a message to a recipient of its own choosing.
UNKNOWN = "unknown"

#: kind -> {"sender", "recipient"}, the only source of routing metadata.
#:
#: Both sides name *logical* actors/channels, not concrete targets:
#:   * ``sender`` is the in-process component that produced the row. Everything
#:     the planner enqueues is ``clams:planner`` (the relay is a dumb transport
#:     that runs in the same process and does not author messages).
#:   * ``recipient`` is the consumer channel the relay hands the row to: the
#:     executor side of the Redis stream for ``bus_publish``, and the GitHub
#:     surface (issue thread / project board / repository) for ``gh_*``.
#: The concrete destination (stream name, ``owner/repo``, issue number, project
#: node id) lives in ``payload`` and is resolved by the relay at delivery time.
#: Keeping the column channel-level is what makes it safe: it is derived from
#: ``kind`` alone, so an unexpected or hostile payload cannot change who a row
#: appears to be addressed to, and an unmapped kind degrades to ``'unknown'``
#: instead of a plausible-looking guess.
#:
#: A new kind must be added here *and* to ``OUTBOX_KINDS`` (and to the schema
#: CHECK in 001_init.sql) to become routable.
KIND_ROUTING: dict[str, dict[str, str]] = {
    "bus_publish":   {"sender": "clams:planner", "recipient": "clams:executor"},
    "bus_purge":     {"sender": "clams:planner", "recipient": "clams:executor"},
    "gh_comment":    {"sender": "clams:planner", "recipient": "github:issue"},
    "gh_label":      {"sender": "clams:planner", "recipient": "github:issue"},
    "gh_board_move": {"sender": "clams:planner", "recipient": "github:project"},
    "gh_subissue":   {"sender": "clams:planner", "recipient": "github:repo"},
    "gh_close":      {"sender": "clams:planner", "recipient": "github:issue"},
}


def routing_for(kind: str) -> dict[str, str]:
    """Declared (sender, recipient) for ``kind``; ``'unknown'`` if unmapped.

    Pure lookup: no payload inspection, no defaults derived from the row.
    """
    route = KIND_ROUTING.get(kind)
    if route is None:
        return {"sender": UNKNOWN, "recipient": UNKNOWN}
    return {"sender": route.get("sender", UNKNOWN),
            "recipient": route.get("recipient", UNKNOWN)}


def enqueue(conn: sqlite3.Connection, kind: str, payload: dict[str, Any],
            idempotency_key: str) -> Optional[int]:
    """Insert unless the idempotency key exists (dedup). Returns outbox_id.

    ``sender``/``recipient`` are filled here (and only here) from
    ``KIND_ROUTING``, so every row carries the route its *kind* declares.
    """
    if kind not in OUTBOX_KINDS:
        raise ValueError(f"unknown outbox kind {kind!r}")
    route = routing_for(kind)
    try:
        with conn.execute(
            "INSERT INTO outbox(kind, payload, idempotency_key, "
            "sender, recipient) VALUES(?,?,?,?,?) RETURNING outbox_id",
            (kind, json.dumps(payload), idempotency_key,
             route["sender"], route["recipient"])) as cur:
            return cur.fetchone()["outbox_id"]
    except sqlite3.IntegrityError:
        return None


def claim_due(conn: sqlite3.Connection, batch: int = 20) -> list[sqlite3.Row]:
    """Atomically mark due rows inflight and return them.

    Rows left ``inflight`` by a crashed relay are re-claimed by ``reclaim_stale``
    before this runs, so at-least-once delivery holds without double-sends from
    a live relay (the relay is single-threaded inside the planner process).
    """
    with conn.execute(
        "UPDATE outbox SET status='inflight' "
        "WHERE outbox_id IN ("
        "  SELECT outbox_id FROM outbox "
        "  WHERE status='pending' AND next_attempt_at<=? "
        "  ORDER BY outbox_id LIMIT ?) "
        "RETURNING *",
        (utcnow_s(), batch)) as cur:
        return cur.fetchall()


def reclaim_stale(conn: sqlite3.Connection, older_than_s: int = 300) -> int:
    """Crash recovery: inflight rows stuck for >older_than_s go back to pending.

    ``sent_at`` is cleared on the way back: a row that is pending again has not
    been delivered, so it must not keep a send time from an abandoned attempt.
    """
    cutoff = plus_s(-older_than_s)
    cur = conn.execute(
        "UPDATE outbox SET status='pending', next_attempt_at=?, sent_at=NULL "
        "WHERE status='inflight' AND next_attempt_at<?", (utcnow_s(), cutoff))
    return cur.rowcount


def mark_sent(conn: sqlite3.Connection, outbox_id: int) -> None:
    """Delivery confirmed: stamp the send time with the transition instant."""
    conn.execute("UPDATE outbox SET status='sent', sent_at=? WHERE outbox_id=?",
                 (utcnow_s(), outbox_id))


def set_payload(conn: sqlite3.Connection, outbox_id: int,
                payload: dict[str, Any]) -> None:
    """Persist updated payload mid-delivery (e.g. the created sub-issue
    number) so a retry after partial success is not duplicated."""
    conn.execute("UPDATE outbox SET payload=? WHERE outbox_id=?",
                 (json.dumps(payload), outbox_id))


def mark_failed(conn: sqlite3.Connection, outbox_id: int, error: str,
                backoff_base_s: int, max_attempts: int) -> str:
    """Bump attempts + exponential backoff; dead after max_attempts. New status."""
    row = conn.execute("SELECT attempts FROM outbox WHERE outbox_id=?",
                       (outbox_id,)).fetchone()
    attempts = (row["attempts"] if row else 0) + 1
    if attempts >= max_attempts:
        conn.execute(
            "UPDATE outbox SET status='dead', attempts=?, last_error=?, "
            "sent_at=NULL WHERE outbox_id=?", (attempts, error[:500], outbox_id))
        return "dead"
    delay = backoff_base_s * (2 ** (attempts - 1))
    conn.execute(
        "UPDATE outbox SET status='pending', attempts=?, last_error=?, "
        "sent_at=NULL, next_attempt_at=? WHERE outbox_id=?",
        (attempts, error[:500], plus_s(delay), outbox_id))
    return "pending"


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, COUNT(*) n FROM outbox GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def dead_count(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) n FROM outbox WHERE status='dead'").fetchone()["n"]


def prune_sent(conn: sqlite3.Connection, days: int) -> int:
    cutoff = plus_s(-days * 86400)
    cur = conn.execute(
        "DELETE FROM outbox WHERE status='sent' AND created_at<?", (cutoff,))
    return cur.rowcount
