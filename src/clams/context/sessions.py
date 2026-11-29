"""SessionRegistry — who owns a workflow's Claudio session, and when it rolls.

A *session* is a Claudio conversation the agent keeps state in. Clams needs one
per workflow (so the executor does not start from zero on every task) and one
per planner scope (the planner's own working session is a different conversation
from the executor's), so the identity of a session is the pair
``(workflow_id, scope)`` — never the workflow alone.

The registry is the only place that decides a session's life cycle:

``session_for(workflow_id, scope)``   reuse the live ref, or allocate one.
``invalidate_session(...)``           drop it and hand back a **new** ref.

Invalidation is a *rollover*: ``session_gen`` goes up by exactly 1 and a
``kind=checkpoint`` context event is appended carrying ``payload.reason`` (why
the old session was thrown away: compaction, corruption, a stale checkpoint, a
human reset). That event is the replay anchor — a rebuilt session is
re-seeded from the checkpoint capsule, so if the reason is not recorded the next
reader cannot tell a deliberate rollover from a bug.

Storage: ``context_sessions``, created idempotently on first use (the migrations
directory is out of scope for this module). ``workflows.session_ref`` /
``session_gen`` are the *tier-2 cache* of the planner-scope row and are written
by :class:`clams.context.service.ContextService`, not here — this module owns the
authoritative per-scope bookkeeping only.

Session refs come from an injected *engine client* (the Claudio session API)
when one is supplied, so tests run with a fake and no network. Without an engine
the ref is a deterministic local string.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Optional

from .events import ContextEvent

__all__ = [
    "SESSION_TABLE",
    "PLANNER_SCOPE",
    "EXECUTOR_SCOPE",
    "SessionRecord",
    "SessionRegistry",
    "ensure_schema",
    "task_scope",
]

#: Owns this table (see module docstring).
SESSION_TABLE = "context_sessions"

#: The scope the planner itself uses; the default for every call.
PLANNER_SCOPE = "planner"

#: The scope the executor's agent session uses for a workflow.
EXECUTOR_SCOPE = "executor"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {SESSION_TABLE} (
  workflow_id    TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
  scope          TEXT NOT NULL,
  session_ref    TEXT NOT NULL,
  session_gen    INTEGER NOT NULL DEFAULT 1,
  reason         TEXT NOT NULL DEFAULT '',
  rolled_overs   INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at     TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (workflow_id, scope)
);
CREATE INDEX IF NOT EXISTS idx_sessions_wf ON {SESSION_TABLE} (workflow_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the session table if absent. Idempotent, safe on every open."""
    for stmt in _SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def task_scope(task_id: Any) -> str:
    """Scope for a per-task session (``workflow_session_mode = per_task``)."""
    return f"task:{task_id}"


@dataclass
class SessionRecord:
    """One live ``(workflow_id, scope) -> session_ref`` binding."""

    workflow_id: str
    scope: str
    session_ref: str
    session_gen: int = 1
    reason: str = ""
    rolled_overs: int = 0
    #: True when this call is what allocated the ref, False on a reuse.
    allocated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "scope": self.scope,
            "session_ref": self.session_ref,
            "session_gen": self.session_gen,
            "reason": self.reason,
            "rolled_overs": self.rolled_overs,
        }


class SessionRegistry:
    """Allocate, reuse and roll over session refs per workflow and per scope."""

    def __init__(self, conn: sqlite3.Connection, *,
                 provider: Any = None,
                 engine: Any = None,
                 settings: Any = None,
                 ensure: bool = True):
        self.conn = conn
        self.provider = provider
        self.engine = engine
        self.settings = settings
        if ensure:
            ensure_schema(conn)

    # ------------------------------------------------------------- settings
    def _setting(self, name: str, default: Any) -> Any:
        if self.settings is None:
            return default
        return getattr(self.settings, name, default)

    @property
    def session_mode(self) -> str:
        """``per_workflow`` (default here) or ``per_task``."""
        return str(self._setting("workflow_session_mode", "per_workflow"))

    def scope_for(self, scope: Optional[str] = None, *,
                  task_id: Optional[str] = None) -> str:
        """Resolve the caller's scope.

        ``None`` means "whatever the configured mode implies": ``per_task``
        needs a ``task_id`` and falls back to the planner scope without one;
        ``per_workflow`` is always the planner scope.
        """
        if scope:
            return str(scope)
        if self.session_mode == "per_task" and task_id:
            return task_scope(task_id)
        return PLANNER_SCOPE

    # ------------------------------------------------------------- read path
    def active(self, workflow_id: str,
               scope: Optional[str] = None) -> Optional[SessionRecord]:
        """The live record for ``(workflow_id, scope)``, or None."""
        row = self.conn.execute(
            f"SELECT * FROM {SESSION_TABLE} WHERE workflow_id=? AND scope=?",
            (workflow_id, self._scope(scope))).fetchone()
        return _record(row) if row else None

    def generation(self, workflow_id: str,
                   scope: Optional[str] = None) -> int:
        """Current generation (0 when the scope has never been allocated)."""
        rec = self.active(workflow_id, scope)
        return int(rec.session_gen) if rec else 0

    def list_for_workflow(self, workflow_id: str) -> list[SessionRecord]:
        rows = self.conn.execute(
            f"SELECT * FROM {SESSION_TABLE} WHERE workflow_id=? "
            "ORDER BY scope", (workflow_id,)).fetchall()
        return [_record(r) for r in rows]

    # ---------------------------------------------------------- allocate path
    def session_for(self, workflow_id: str, scope: Optional[str] = None, *,
                    task_id: Optional[str] = None,
                    reason: str = "allocate") -> SessionRecord:
        """The session ref to use now: the live one, or a freshly allocated one."""
        scope = self._scope(scope, task_id=task_id)
        existing = self.active(workflow_id, scope)
        if existing is not None:
            existing.allocated = False
            return existing
        gen = 1
        ref = self._new_ref(workflow_id, scope, gen)
        self._store(workflow_id, scope, ref, gen, reason, 0)
        return SessionRecord(workflow_id=workflow_id, scope=scope,
                             session_ref=ref, session_gen=gen, reason=reason,
                             rolled_overs=0, allocated=True)

    def invalidate_session(self, workflow_id: str, scope: Optional[str] = None,
                           *, task_id: Optional[str] = None,
                           reason: str = "invalidated") -> SessionRecord:
        """Throw the live session away and return a **new** ref.

        ``session_gen`` increases by exactly 1 (never more, never less) and a
        ``kind=checkpoint`` event with ``payload.reason`` is appended so the
        rollover is part of the durable, replayable context.
        """
        scope = self._scope(scope, task_id=task_id)
        current = self.active(workflow_id, scope)
        old_ref = current.session_ref if current else None
        old_gen = int(current.session_gen) if current else 0
        rollovers = int(current.rolled_overs) if current else 0
        gen = old_gen + 1
        ref = self._new_ref(workflow_id, scope, gen)
        self._store(workflow_id, scope, ref, gen, reason, rollovers + 1)
        if old_ref:
            self._drop_from_engine(old_ref)
        self._record_checkpoint(workflow_id, scope=scope, old_ref=old_ref,
                                new_ref=ref, generation=gen, reason=reason)
        return SessionRecord(workflow_id=workflow_id, scope=scope,
                             session_ref=ref, session_gen=gen, reason=reason,
                             rolled_overs=rollovers + 1, allocated=True)

    # Backwards-friendly aliases for the two verbs callers reach for.
    rollover = invalidate_session
    reset_session = invalidate_session

    # -------------------------------------------------------------- internals
    def _scope(self, scope: Optional[str], *,
               task_id: Optional[str] = None) -> str:
        return self.scope_for(scope, task_id=task_id)

    def _new_ref(self, workflow_id: str, scope: str, gen: int) -> str:
        """Ask the engine client for a ref; fall back to a deterministic one."""
        factory = getattr(self.engine, "create_session", None)
        if callable(factory):
            ref = factory(workflow_id=workflow_id, scope=scope, generation=gen)
            if ref:
                return str(ref)
        return f"clams:{workflow_id}:{scope}:g{gen}"

    def _drop_from_engine(self, old_ref: str) -> None:
        """Best-effort engine-side teardown; never fatal to the rollover."""
        dropper = getattr(self.engine, "delete_session", None)
        if not callable(dropper):
            return
        try:
            dropper(old_ref)
        except Exception:  # noqa: BLE001 - the DB already moved on
            pass

    def _store(self, workflow_id: str, scope: str, ref: str, gen: int,
               reason: str, rolled_overs: int) -> None:
        from ..db.conn import utcnow_s
        now = utcnow_s()
        self.conn.execute(
            f"INSERT INTO {SESSION_TABLE}"
            "(workflow_id, scope, session_ref, session_gen, reason, "
            " rolled_overs, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(workflow_id, scope) DO UPDATE SET "
            "  session_ref=excluded.session_ref,"
            "  session_gen=excluded.session_gen,"
            "  reason=excluded.reason,"
            "  rolled_overs=excluded.rolled_overs,"
            "  updated_at=excluded.updated_at",
            (workflow_id, scope, ref, gen, reason or "", rolled_overs,
             now, now))

    def _record_checkpoint(self, workflow_id: str, *, scope: str,
                           old_ref: Optional[str], new_ref: str,
                           generation: int, reason: str) -> None:
        """Append the rollover checkpoint event (when a provider is wired)."""
        if self.provider is None or not workflow_id:
            return
        event = ContextEvent.build(
            "checkpoint",
            f"Session rolled over ({scope} gen {generation})",
            f"The {scope} session for workflow {workflow_id} was discarded and "
            f"rebuilt as generation {generation}. Reason: {reason or 'unspecified'}.",
            workflow_id=workflow_id,
            payload={
                "reason": reason or "",
                "scope": scope,
                "session_gen": generation,
                "previous_ref": old_ref or "",
                "new_ref": new_ref,
            })
        self.provider.append(event)


def _record(row: Any) -> SessionRecord:
    return SessionRecord(
        workflow_id=row["workflow_id"],
        scope=row["scope"],
        session_ref=row["session_ref"],
        session_gen=int(row["session_gen"] or 0),
        reason=row["reason"] or "",
        rolled_overs=int(row["rolled_overs"] or 0),
    )
