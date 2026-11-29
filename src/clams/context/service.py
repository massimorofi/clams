"""ContextService — the single writer of a workflow's tier-2 context rows.

Clams keeps workflow context in two tiers:

* **tier 1** the append-only ``context_events`` log (durable, never rewritten),
  written through a :class:`~clams.context.providers.base.ContextProvider`.
* **tier 2** the *derived cache* on the ``workflows`` row: ``session_ref``,
  ``session_gen``, ``checkpoint_sha``, ``context_summary``, ``context_tokens``
  and ``workspace_path``. Everything there is recomputable from tier 1.

Scattering writes to tier 2 across the planner is how a cache drifts from its
log, so **every** tier-2 write goes through this class and nowhere else. Each
method reads the row it is about to touch, mutates only the columns it owns, and
commits in one ``BEGIN IMMEDIATE`` — the same single-writer discipline the rest
of ``clams.db`` uses.

The five verbs:

``session_for(wf)``        the live session ref for a scope (allocates once).
``invalidate_session(wf)`` roll the session: new ref, ``session_gen`` +1, and a
                           ``kind=checkpoint`` event carrying ``payload.reason``.
``capsule(wf)``            render the budgeted capsule from tier 1 **and cache it**
                           into ``context_summary`` / ``context_tokens``.
``record_result(wf, res)`` turn a ``TaskResult`` into context events, refresh the
                           cache, and advance the checkpoint only on success.
``advance_checkpoint(wf, res)`` move ``checkpoint_sha`` forward. **Never** on a
                           failed result: a failed attempt's commit is not a
                           state the next task should be told is "where we are".

The engine client (the Claudio session API) is injected, so tests drive this
with a fake and touch no network.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Union

from ..db.conn import immediate, utcnow_s
from .capsule import Capsule, build_capsule, count_tokens
from .events import ContextEvent
from .providers.builtin import BuiltinContextProvider
from .sessions import PLANNER_SCOPE, SessionRecord, SessionRegistry
from .workspace import WorkflowLock, workspace_path

__all__ = [
    "ContextService",
    "CheckpointResult",
    "DEFAULT_CAPSULE_BUDGET",
]

#: Used when neither an explicit budget nor a settings object is available.
DEFAULT_CAPSULE_BUDGET = 24000

#: The tier-2 columns this service owns on the ``workflows`` row.
TIER2_COLUMNS = (
    "session_ref",
    "session_gen",
    "workspace_path",
    "checkpoint_sha",
    "context_summary",
    "context_tokens",
)


@dataclass
class CheckpointResult:
    """What :meth:`ContextService.advance_checkpoint` decided."""

    advanced: bool
    checkpoint_sha: str
    reason: str = ""

    def __bool__(self) -> bool:
        return self.advanced


class ContextService:
    """Owner of the tier-2 context cache for one SQLite database."""

    def __init__(self, conn: sqlite3.Connection, *,
                 settings: Any = None,
                 provider: Any = None,
                 engine: Any = None,
                 work_root: Optional[Union[str, Path]] = None):
        self.conn = conn
        self.settings = settings
        self.provider = provider if provider is not None else \
            BuiltinContextProvider(conn, settings)
        self.engine = engine
        self.sessions = SessionRegistry(conn, provider=self.provider,
                                        engine=engine, settings=settings)
        self._work_root = work_root

    # ---------------------------------------------------------------- config
    def _setting(self, name: str, default: Any) -> Any:
        if self.settings is None:
            return default
        return getattr(self.settings, name, default)

    @property
    def budget_tokens(self) -> int:
        return int(self._setting("context_budget_tokens",
                                 DEFAULT_CAPSULE_BUDGET))

    @property
    def work_root(self) -> Path:
        if self._work_root is not None:
            return Path(str(self._work_root))
        return Path(str(self._setting("work_root", "./work")))

    def workspace_for(self, workflow_id: str, repo: str = "") -> Path:
        """``<work_root>/<repo>/wf-<workflow_id>`` (also cached on the row)."""
        path = workspace_path(self.work_root, repo or "repo", workflow_id)
        self._write_tier2(workflow_id, workspace_path=str(path))
        return path

    def lock_for(self, workflow_id: str, repo: str = "", *,
                 timeout_s: Optional[float] = None) -> WorkflowLock:
        """A bounded exclusive lock on the workflow's workspace."""
        return WorkflowLock(self.workspace_for(workflow_id, repo),
                            timeout_s=timeout_s, settings=self.settings)

    # -------------------------------------------------------------- sessions
    def session_for(self, workflow_id: str, scope: Optional[str] = None, *,
                    task_id: Optional[str] = None) -> str:
        """The session ref to use now (allocated on first call, then reused)."""
        rec = self._session_record(workflow_id, scope, task_id=task_id)
        return rec.session_ref

    def session_record(self, workflow_id: str, scope: Optional[str] = None, *,
                       task_id: Optional[str] = None) -> SessionRecord:
        return self._session_record(workflow_id, scope, task_id=task_id)

    def invalidate_session(self, workflow_id: str,
                           scope: Optional[str] = None, *,
                           task_id: Optional[str] = None,
                           reason: str = "invalidated") -> str:
        """Roll the session and return the **new** ref."""
        rec = self.sessions.invalidate_session(
            workflow_id, scope or self.sessions.scope_for(None, task_id=task_id),
            reason=reason)
        self._mirror_session(workflow_id, rec)
        return rec.session_ref

    # --------------------------------------------------------------- capsule
    def events(self, workflow_id: str, *, limit: int = 200,
               kinds: Optional[tuple[str, ...]] = None) -> list[ContextEvent]:
        """Tier-1 events, oldest first (the order the capsule expects)."""
        recent = self.provider.recent(workflow_id, kinds=kinds, limit=limit)
        return list(reversed(recent)) if _is_newest_first(recent) else list(recent)

    def capsule(self, workflow_id: str, *,
                budget_tokens: Optional[int] = None,
                limit: int = 200,
                memories: Optional[list[Any]] = None,
                cache: bool = True) -> Capsule:
        """Render the workflow capsule and cache it on the ``workflows`` row."""
        budget = self.budget_tokens if budget_tokens is None else int(budget_tokens)
        events = self.events(workflow_id, limit=limit)
        if memories is None and self.provider is not None:
            recall = getattr(self.provider, "recall", None)
            if callable(recall):
                try:
                    memories = list(recall(workflow_id, limit=5))
                except Exception:  # noqa: BLE001 - advisory enrichment only
                    memories = []
        cap = build_capsule(events, budget, settings=self.settings,
                            memories=memories or [], workflow_id=workflow_id)
        if cache:
            self.cache_capsule(workflow_id, cap)
        return cap

    def cache_capsule(self, workflow_id: str, cap: Capsule) -> None:
        """Store the rendered capsule as ``context_summary`` / ``context_tokens``."""
        text = getattr(cap, "text", "") or ""
        tokens = int(getattr(cap, "tokens", 0) or 0) or count_tokens(text)
        self._write_tier2(workflow_id, context_summary=text,
                          context_tokens=tokens)

    def cached_capsule(self, workflow_id: str) -> tuple[str, int]:
        """The cached ``(summary, tokens)`` without re-rendering."""
        row = self._workflow(workflow_id)
        if row is None:
            return "", 0
        keys = row.keys()
        return (row["context_summary"] or "") if "context_summary" in keys else "", \
               int(row["context_tokens"] or 0) if "context_tokens" in keys else 0

    # --------------------------------------------------------------- results
    def record_result(self, workflow_id: str, result: Any, *,
                      task_id: Optional[str] = None,
                      cache_capsule: bool = True) -> list[ContextEvent]:
        """Turn one ``TaskResult`` into tier-1 events + a tier-2 refresh.

        Success appends a ``change`` event and advances the checkpoint; failure
        appends a ``failure`` event and leaves ``checkpoint_sha`` exactly where it
        was. Returns the appended events.
        """
        wf = workflow_id or getattr(result, "workflow_id", "") or ""
        tid = task_id or getattr(result, "task_id", None)
        outcome = _outcome(result)
        sha = str(getattr(result, "commit_sha", "") or "")
        events: list[ContextEvent] = []

        if outcome == "success":
            events.append(self._append(ContextEvent.build(
                "change",
                _summary_of(result, fallback="Task completed"),
                _detail_of(result),
                workflow_id=wf, task_id=tid,
                payload={"outcome": outcome, "commit_sha": sha,
                         "branch": str(getattr(result, "branch", "") or ""),
                         "attempt": int(getattr(result, "attempt", 1) or 1),
                         "changed_files": list(
                             getattr(result, "changed_files", []) or [])})))
        else:
            events.append(self._append(ContextEvent.build(
                "failure",
                _summary_of(result, fallback="Task failed", prefix="FAILED: "),
                _detail_of(result),
                workflow_id=wf, task_id=tid,
                payload={"outcome": outcome,
                         "error_code": str(getattr(result, "error_code", "") or ""),
                         "attempt": int(getattr(result, "attempt", 1) or 1),
                         "commit_sha": sha})))

        checkpoint = self.advance_checkpoint(wf, result, task_id=tid)
        if cache_capsule and wf:
            self.capsule(wf)
        # Stash the decision so callers (and tests) can assert without a re-read.
        setattr(result, "_clams_checkpoint", checkpoint)
        return events

    def advance_checkpoint(self, workflow_id: str, result: Any, *,
                           task_id: Optional[str] = None) -> CheckpointResult:
        """Move ``checkpoint_sha`` to ``result.commit_sha`` — never on a failure.

        A failed attempt may well have produced a commit (a partial fix on a
        branch). Recording it as the checkpoint would tell the next task that the
        workflow sits on code that just failed, and the capsule would be rendered
        from a state that does not exist. So a non-success outcome is a no-op.
        """
        outcome = _outcome(result)
        sha = str(getattr(result, "commit_sha", "") or "")
        if outcome != "success":
            current = self.checkpoint_sha(workflow_id)
            return CheckpointResult(False, current,
                                    f"not advanced: outcome is {outcome}")
        if not sha:
            current = self.checkpoint_sha(workflow_id)
            return CheckpointResult(False, current, "not advanced: no commit sha")
        if sha == self.checkpoint_sha(workflow_id):
            return CheckpointResult(False, sha, "already at this checkpoint")
        self._write_tier2(workflow_id, checkpoint_sha=sha)
        if workflow_id:
            self._append(ContextEvent.build(
                "checkpoint",
                f"Checkpoint {sha[:12]}",
                f"The workflow is consistent with commit {sha}.",
                workflow_id=workflow_id, task_id=task_id,
                payload={"reason": "task success", "checkpoint_sha": sha,
                         "outcome": outcome}))
        return CheckpointResult(True, sha, "advanced on success")

    def checkpoint_sha(self, workflow_id: str) -> str:
        row = self._workflow(workflow_id)
        if row is None:
            return ""
        return (row["checkpoint_sha"] or "") if "checkpoint_sha" in row.keys() else ""

    def set_checkpoint(self, workflow_id: str, sha: str, *,
                       reason: str = "manual") -> CheckpointResult:
        """Direct checkpoint move (used by the planner after a rebase/reset)."""
        if not sha:
            return CheckpointResult(False, self.checkpoint_sha(workflow_id),
                                    "not advanced: no commit sha")
        self._write_tier2(workflow_id, checkpoint_sha=sha)
        self._append(ContextEvent.build(
            "checkpoint", f"Checkpoint {sha[:12]}",
            f"The workflow is consistent with commit {sha}.",
            workflow_id=workflow_id,
            payload={"reason": reason, "checkpoint_sha": sha}))
        return CheckpointResult(True, sha, reason)

    # -------------------------------------------------------------- internals
    def _session_record(self, workflow_id: str, scope: Optional[str], *,
                        task_id: Optional[str] = None) -> SessionRecord:
        rec = self.sessions.session_for(workflow_id, scope, task_id=task_id)
        if rec.scope == (scope or PLANNER_SCOPE):
            self._mirror_session(workflow_id, rec)
        return rec

    def _mirror_session(self, workflow_id: str, rec: SessionRecord) -> None:
        """Cache the planner-scope session onto the ``workflows`` row."""
        if not workflow_id or rec.scope != PLANNER_SCOPE:
            return
        self._write_tier2(workflow_id, session_ref=rec.session_ref,
                          session_gen=int(rec.session_gen))

    def _append(self, event: ContextEvent) -> ContextEvent:
        if self.provider is None or not event.workflow_id:
            return event
        return self.provider.append(event)

    def _workflow(self, workflow_id: str) -> Optional[sqlite3.Row]:
        if not workflow_id:
            return None
        return self.conn.execute(
            "SELECT * FROM workflows WHERE workflow_id=?",
            (workflow_id,)).fetchone()

    def _write_tier2(self, workflow_id: str, **columns: Any) -> None:
        """The only ``UPDATE`` of tier-2 columns in the codebase."""
        if not workflow_id:
            return
        unknown = [k for k in columns if k not in TIER2_COLUMNS]
        if unknown:
            raise ValueError(f"not a tier-2 column: {', '.join(unknown)}")
        if not columns:
            return
        sets = ", ".join(f"{k}=?" for k in columns)
        values = list(columns.values())
        with immediate(self.conn):
            self.conn.execute(
                f"UPDATE workflows SET {sets}, updated_at=? WHERE workflow_id=?",
                (*values, utcnow_s(), workflow_id))


def _outcome(result: Any) -> str:
    """``success`` | ``failed`` | ``needs_input`` from a TaskResult-like."""
    outcome = getattr(result, "outcome", None)
    if outcome is None and isinstance(result, dict):
        outcome = result.get("outcome")
    return str(outcome or "failed")


def _summary_of(result: Any, *, fallback: str, prefix: str = "") -> str:
    evidence = getattr(result, "evidence", None) or {}
    for key in ("summary", "title", "objective", "message"):
        value = evidence.get(key) if isinstance(evidence, dict) else None
        if value:
            return f"{prefix}{value}".strip()[:200]
    tail = str(getattr(result, "log_tail", "") or "").strip()
    if tail:
        first = " ".join(tail.splitlines()[-1].split())
        if first:
            return f"{prefix}{first}".strip()[:200]
    tid = getattr(result, "task_id", "") or "task"
    return f"{prefix}{tid}".strip()[:200] or fallback


def _detail_of(result: Any) -> str:
    parts: list[str] = []
    branch = str(getattr(result, "branch", "") or "")
    if branch:
        parts.append(f"branch {branch}")
    files = list(getattr(result, "changed_files", []) or [])
    if files:
        parts.append("files: " + ", ".join(str(f) for f in files[:10]))
    tail = str(getattr(result, "log_tail", "") or "").strip()
    if tail:
        parts.append("log tail: " + " ".join(tail.split())[:400])
    code = str(getattr(result, "error_code", "") or "")
    if code:
        parts.append(f"error_code {code}")
    return "\n".join(parts)


def _is_newest_first(events: list[Any]) -> bool:
    """True when the provider returned descending ``seq`` (newest first)."""
    seqs = [getattr(e, "seq", None) for e in events]
    nums = [int(s) for s in seqs if isinstance(s, int)]
    return len(nums) >= 2 and nums[0] > nums[1]
