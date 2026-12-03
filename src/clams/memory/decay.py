"""Shared decay module: the single source of truth for project-memory decay.

Owns the decay constants and rule (same math the CLI has always applied:
``confidence *= 0.9`` per whole 30 days untouched, drop below ``0.2``), the
idempotent ``project_memories`` schema (including the tombstone/pin columns
the memory-management spec adds), a pure per-row ``evaluate`` and the
``apply_prune`` write path used by both ``clams workflow memory --prune`` and
the API's ``decay_prune`` compact op — so CLI preview and API preview can
never drift. Spec: ``todo/memory_management_specs.md``.

Stdlib-only: this must stay importable by the minimal (no-pydantic) CLI install.
"""
from __future__ import annotations

import calendar
import sqlite3
import time
from typing import Any, Iterable, NamedTuple, Optional

#: ``confidence *= MEMORY_DECAY_FACTOR`` every whole ``MEMORY_DECAY_DAYS``
#: days a memory goes untouched; decayed confidence below ``MEMORY_DROP_BELOW``
#: drops it (delete for the CLI, tombstone for the API's compact op).
MEMORY_DECAY_FACTOR = 0.9
MEMORY_DECAY_DAYS = 30
MEMORY_DROP_BELOW = 0.2

#: ``project_memories`` as created by migration 022 (kept byte-compatible so
#: ``ensure_schema`` is a no-op on a migrated DB).
_BASE_TABLE = (
    "CREATE TABLE IF NOT EXISTS project_memories ("
    "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  project_key TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,"
    "  value TEXT NOT NULL, tokens INTEGER NOT NULL DEFAULT 0,"
    "  workflow_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,"
    "  updated_at TEXT DEFAULT CURRENT_TIMESTAMP,"
    "  UNIQUE (project_key, kind, key))")

#: Idempotent ALTER-on-first-use columns: the decay bookkeeping (confidence,
#: last_decay) plus the memory-management additions (tombstone + pinned).
_COLUMNS: tuple[tuple[str, str], ...] = (
    ("confidence", "REAL NOT NULL DEFAULT 1.0"),
    ("last_decay", "TEXT"),
    ("released_at", "TEXT"),
    ("released_by", "TEXT"),
    ("release_reason", "TEXT"),
    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("pinned_at", "TEXT"),
    ("pinned_by", "TEXT"),
)

#: Columns the memory-management spec adds on top of migration 022.
TOMBSTONE_COLUMNS = ("released_at", "released_by", "release_reason")
PIN_COLUMNS = ("pinned", "pinned_at", "pinned_by")


def utc_epoch(ts: str) -> float:
    """Parse a SQLite ``CURRENT_TIMESTAMP`` (UTC) into UTC epoch seconds."""
    return float(calendar.timegm(time.strptime(str(ts), "%Y-%m-%d %H:%M:%S")))


def epoch_to_s(epoch: float) -> str:
    """Format a UTC epoch back into the ``CURRENT_TIMESTAMP`` shape."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))


def shift_clock(clock: str, periods: int,
                every_days: int = MEMORY_DECAY_DAYS) -> str:
    """Advance a ``CURRENT_TIMESTAMP``-shaped clock by ``periods`` windows."""
    return epoch_to_s(utc_epoch(clock) + periods * every_days * 86400)


def col(row: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a ``sqlite3.Row`` or dict, ``default`` if absent/NULL."""
    if hasattr(row, "keys"):
        return row[name] if name in row.keys() and row[name] is not None \
            else default
    value = row.get(name)
    return default if value is None else value


def decay(confidence: float, untouched_since: str, now: float, *,
          factor: float = MEMORY_DECAY_FACTOR,
          every_days: int = MEMORY_DECAY_DAYS) -> tuple[float, int, float]:
    """``(decayed_confidence, periods_applied, days_untouched)``.

    ``confidence *= factor`` for every *whole* ``every_days`` the memory has
    gone untouched; the clock is unparsable it decays nothing (periods 0).
    """
    try:
        epoch = utc_epoch(untouched_since)
    except (TypeError, ValueError):
        epoch = now
    days = max(0.0, (now - epoch) / 86400.0)
    periods = int(days // every_days)
    return float(confidence) * (factor ** periods), periods, days


class DecayEvaluation(NamedTuple):
    """Per-row decay verdict from :func:`evaluate` (pure, no writes)."""

    decayed_confidence: float
    periods: int
    days: float
    would_drop: bool
    is_pinned: bool
    is_tombstoned: bool


def evaluate(rows: Iterable[Any], now: float, *,
             factor: float = MEMORY_DECAY_FACTOR,
             every_days: int = MEMORY_DECAY_DAYS,
             drop_below: float = MEMORY_DROP_BELOW) -> list[DecayEvaluation]:
    """Evaluate the decay rule for ``rows`` at ``now`` (epoch seconds).

    Pinned and tombstoned rows are exempt: they never decay, never drop and
    their decay clock is not advanced while pinned/tombstoned.
    """
    out: list[DecayEvaluation] = []
    for row in rows:
        pinned = bool(col(row, "pinned", 0))
        released = col(row, "released_at")
        tombstoned = released is not None
        confidence = float(col(row, "confidence", 1.0))
        if pinned or tombstoned:
            out.append(DecayEvaluation(confidence, 0, 0.0, False,
                                       pinned, tombstoned))
            continue
        clock = (col(row, "last_decay") or col(row, "updated_at")
                 or epoch_to_s(now))
        decayed, periods, days = decay(confidence, clock, now,
                                       factor=factor, every_days=every_days)
        out.append(DecayEvaluation(decayed, periods, days,
                                   decayed < drop_below, False, False))
    return out


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create ``project_memories`` if absent and add the bookkeeping columns.

    Idempotent (the same ALTER-on-first-use pattern the CLI used before this
    module existed): safe to call on every open, on migrated and unmigrated
    databases alike.
    """
    conn.execute(_BASE_TABLE)
    cols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(project_memories)").fetchall()}
    for name, decl in _COLUMNS:
        if name not in cols:
            conn.execute(
                f"ALTER TABLE project_memories ADD COLUMN {name} {decl}")


def apply_prune(conn: sqlite3.Connection, project: Optional[str] = None, *,
                now: Optional[float] = None, dry_run: bool = False,
                tombstone: bool = False, actor: str = "cli",
                reason: str = "decay_prune",
                factor: float = MEMORY_DECAY_FACTOR,
                every_days: int = MEMORY_DECAY_DAYS,
                drop_below: float = MEMORY_DROP_BELOW) -> dict[str, Any]:
    """Apply the decay rule across ``project`` (or all projects).

    Survivors get their decayed confidence written back and their decay clock
    (``last_decay``) advanced by exactly the whole periods consumed — so a
    second prune right after is a no-op. Rows that fall below ``drop_below``
    are deleted (CLI) or tombstoned (``tombstone=True``, the API's
    ``decay_prune`` compact op). Pinned and tombstoned rows are skipped
    entirely. ``dry_run=True`` computes the identical report without writing.
    """
    ensure_schema(conn)
    now = time.time() if now is None else float(now)
    now_s = epoch_to_s(now)
    params: list[Any] = []
    where = ""
    if project and project != "*":
        where = " WHERE project_key=?"
        params.append(project)
    rows = conn.execute(
        f"SELECT * FROM project_memories{where} ORDER BY key",
        params).fetchall()
    evals = evaluate(rows, now, factor=factor, every_days=every_days,
                     drop_below=drop_below)

    entries: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row, ev in zip(rows, evals):
        entry = {"id": row["id"], "kind": row["kind"], "key": row["key"],
                 "value": row["value"], "tokens": int(row["tokens"] or 0),
                 "workflow_id": row["workflow_id"],
                 "confidence": round(float(col(row, "confidence", 1.0)), 6),
                 "decayed_confidence": round(ev.decayed_confidence, 6),
                 "days_untouched": round(ev.days, 2),
                 "periods_applied": ev.periods,
                 "dropped": ev.would_drop}
        entries.append(entry)
        if ev.is_pinned or ev.is_tombstoned:
            skipped.append(entry)
            continue
        if dry_run:
            continue
        if ev.would_drop:
            if tombstone:
                conn.execute(
                    "UPDATE project_memories SET released_at=?, "
                    " released_by=?, release_reason=? WHERE id=?",
                    (now_s, actor, reason, row["id"]))
            else:
                conn.execute("DELETE FROM project_memories WHERE id=?",
                             (row["id"],))
            dropped.append(entry)
        else:
            clock = (col(row, "last_decay") or col(row, "updated_at")
                     or now_s)
            advanced = (now_s if ev.periods == 0
                        else shift_clock(clock, ev.periods, every_days))
            conn.execute(
                "UPDATE project_memories SET confidence=?, last_decay=?"
                " WHERE id=?", (ev.decayed_confidence, advanced, row["id"]))
            entry["confidence"] = entry["decayed_confidence"]
            kept.append(entry)
    return {
        "rule": {"factor": factor, "every_days": every_days,
                 "drop_below": drop_below},
        "count": len(entries),
        "entries": entries,
        "kept": kept,
        "dropped": dropped,
        "skipped": skipped,
        "dry_run": dry_run,
        "tombstone": tombstone,
    }
