"""Read-only projections of the ``outbox`` table for the UI v2 panel.

Stdlib only (json/re/sqlite3/typing) so the API and tests can import it without
fastapi/pydantic/httpx/redis. It never writes: every query here is a SELECT.

Two entry points:

``list_recent(conn, limit=20)``
    Newest-first page of outbox rows for the panel header. Bounded by
    ``MAX_LIST_ROWS`` and each row carries a short ``preview`` of the payload
    instead of the payload itself.

``detail(conn, outbox_id)``
    One row with the full payload, secret-looking values redacted and the text
    capped at ``MAX_PAYLOAD_CHARS``, plus explicit status/error fields for the
    four states the schema allows (pending / inflight / sent / dead).

Routing (``sender``/``recipient``) is read straight from the columns written by
``repo_outbox.enqueue`` from ``KIND_ROUTING``; nothing in this module looks at
the payload to decide who a message came from or where it went.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Optional

#: Hard cap on ``list_recent`` rows (the panel is a summary, not a dump).
#: Larger ``limit`` arguments are clamped down to this.
MAX_LIST_ROWS = 20
#: Characters of payload text shown in a list row.
PREVIEW_CHARS = 120
#: Documented maximum size of the payload text ``detail`` will return. Beyond
#: this the (already redacted) text is truncated and ``payload_truncated`` is
#: True; the parsed object is then omitted rather than half-parsed.
MAX_PAYLOAD_CHARS = 4000
#: Replacement for values whose key looks like a credential.
REDACTED = "***redacted***"
#: Key substrings treated as secrets (case-insensitive): token, secret,
#: password, api_key (``api-key``/``api key`` accepted too).
SECRET_KEY_RE = re.compile(r"token|secret|password|passwd|pwd|api[_\s-]?key",
                           re.IGNORECASE)
#: The four statuses the schema CHECK allows.
OUTBOX_STATUSES = ("pending", "inflight", "sent", "dead")


def _redact(value: Any) -> Any:
    """Recursively replace secret-looking values; keys are kept for context."""
    if isinstance(value, dict):
        return {k: (REDACTED if SECRET_KEY_RE.search(str(k))
                    else _redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


def _count_redacted(value: Any) -> int:
    if isinstance(value, dict):
        return sum((1 if SECRET_KEY_RE.search(str(k)) else 0)
                   + _count_redacted(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sum(_count_redacted(v) for v in value)
    return 0


def _preview(text: str, width: int = PREVIEW_CHARS) -> str:
    """One-line, whitespace-collapsed, length-bounded payload preview."""
    flat = " ".join(text.split())
    if len(flat) <= width:
        return flat
    return flat[:width].rstrip() + "…"


def _row_fields(row: sqlite3.Row) -> dict[str, Any]:
    """Common columns + explicit per-status/error fields."""
    status = row["status"]
    error = row["last_error"] if "last_error" in row.keys() else None
    out: dict[str, Any] = {
        "outbox_id": row["outbox_id"],
        "kind": row["kind"],
        "status": status,
        "sender": row["sender"] if "sender" in row.keys() else None,
        "recipient": row["recipient"] if "recipient" in row.keys() else None,
        "attempts": row["attempts"],
        "created_at": row["created_at"],
        "next_attempt_at": (row["next_attempt_at"]
                            if "next_attempt_at" in row.keys() else None),
        "sent_at": row["sent_at"] if "sent_at" in row.keys() else None,
        # explicit status flags: exactly one is True for any schema-valid row
        "is_pending": status == "pending",
        "is_inflight": status == "inflight",
        "is_sent": status == "sent",
        "is_dead": status == "dead",
        # explicit error fields: last_error mirrors the column, error is the
        # UI-facing name; both are non-NULL only after a failed attempt.
        "last_error": error,
        "error": error,
        "has_error": bool(error),
    }
    return out


def list_recent(conn: sqlite3.Connection,
                limit: int = MAX_LIST_ROWS) -> list[dict[str, Any]]:
    """Newest-first outbox rows (at most ``MAX_LIST_ROWS``) with a preview.

    Ordered by ``outbox_id DESC``: ``created_at`` has one-second granularity,
    so the rowid is the only reliable "newest" within a burst.
    """
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = MAX_LIST_ROWS
    wanted = max(1, min(wanted, MAX_LIST_ROWS))
    rows = conn.execute(
        "SELECT * FROM outbox ORDER BY outbox_id DESC LIMIT ?",
        (wanted,)).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = _row_fields(row)
        text = row["payload"] or ""
        item["preview"] = _preview(text)
        item["payload_chars"] = len(text)
        item["payload_truncated"] = len(" ".join(text.split())) > PREVIEW_CHARS
        out.append(item)
    return out


def detail(conn: sqlite3.Connection,
           outbox_id: int) -> Optional[dict[str, Any]]:
    """One row with the full (redacted, size-capped) payload. None if missing."""
    row = conn.execute("SELECT * FROM outbox WHERE outbox_id=?",
                       (outbox_id,)).fetchone()
    if row is None:
        return None
    out = _row_fields(row)
    raw = row["payload"] or ""
    try:
        parsed = json.loads(raw)
        out["payload_valid"] = True
    except (TypeError, ValueError):
        parsed = None
        out["payload_valid"] = False
    redacted = _redact(parsed) if parsed is not None else None
    out["redacted_values"] = _count_redacted(redacted) if redacted is not None else 0
    text = raw if parsed is None else json.dumps(redacted, default=str)
    out["payload_chars"] = len(text)
    out["payload_truncated"] = len(text) > MAX_PAYLOAD_CHARS
    out["payload_text"] = text[:MAX_PAYLOAD_CHARS]
    # The parsed object is only returned when it fits; a truncated payload is
    # surfaced as text so the UI never renders a silently partial object.
    out["payload"] = redacted if not out["payload_truncated"] else None
    return out
