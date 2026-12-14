"""tasks repository + task state machine (§6).

    pending ─(deps all success)→ ready ─(outbox bus_publish)→ dispatched
    dispatched ─(task.started)→ running
    running ─(result success + gate pass)→ success
    running ─(result failed | gate fail | lease expired)→ attempt<max ? ready : failed
    running ─(identical check failed on CIRCUIT_BREAK_THRESHOLD consecutive
              attempts)→ failed (circuit break: remaining attempts not scheduled)
    running ─(task.question)→ waiting_input ─(answer cmd)→ ready
    any non-terminal ─(cancel cmd)→ cancelled

Claim logic uses ``UPDATE … WHERE … RETURNING`` (dialect-neutral: SQLite>=3.35,
Postgres) so a claim is atomic even if the single-writer rule is ever relaxed.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Optional

from .conn import plus_s, utcnow_s, epoch_to_iso
from . import repo_attempts

TASK_STATUSES = ('pending', 'ready', 'dispatched', 'running', 'waiting_input',
                 'success', 'failed', 'blocked', 'cancelled')

TERMINAL = {"success", "failed", "cancelled"}

#: `blocked` is terminal for the workflow (nothing can run) but NOT for the
#: task: a retry or a repaired dependency can move it back to 'ready'.
#:
#: `finished_at` (migration 018) is stamped on entry to ANY of these — the
#: task's clock stopped and a human or a retry has to restart it — and cleared
#: again the moment the task leaves one. 'expired' is not a task status here: a
#: waiting_input timeout lands on 'blocked' (see ``expire_waiting_input``).
FINISHED = TERMINAL | {"blocked"}

#: Statuses where the task is queued and has not started: `started_at` must be
#: NULL there (and `finished_at`, since none of them is in FINISHED).
QUEUED = {"pending", "ready", "dispatched"}

#: allowed transitions (source -> set of targets)
TRANSITIONS: dict[str, set[str]] = {
    "pending": {"ready", "blocked", "cancelled"},
    "ready": {"dispatched", "blocked", "cancelled"},
    # `success` from `dispatched`: the pre-dispatch already-done gate (#332/#431)
    # completes attempt 1 without an executor session, and on_result already
    # accepts dispatched rows — without this edge that auto-complete event is an
    # IllegalTransition, wedging the task and poisoning the events PEL (#635).
    "dispatched": {"running", "ready", "failed", "blocked", "cancelled",
                   "success"},
    "running": {"success", "ready", "failed", "waiting_input", "blocked",
                "cancelled"},
    "waiting_input": {"ready", "blocked", "cancelled"},
    "blocked": {"ready", "cancelled"},
    "success": set(),
    "failed": set(),
    "cancelled": set(),
}


class IllegalTransition(Exception):
    pass


#: Terminal statuses that record *undelivered* work. A replan supersedes the
#: attempt, so an absent row in one of these states must still go to
#: 'cancelled' (see ``reconcile_plan``): leaving it 'failed'/'blocked' keeps
#: ``workflow_outcome`` permanently 'failed'/'blocked' no matter how well the
#: new plan performs. 'success' is deliberately NOT here - it records delivered
#: work and must survive a replan untouched.
SUPERSEDE_TERMINAL = ("failed", "blocked")

#: The statuses :func:`workflow_outcome` may *skip* when the row is no longer
#: part of the workflow's current plan (see :func:`is_superseded_row`).
#: ``SUPERSEDE_TERMINAL`` plus ``cancelled``: the write side *rewrites*
#: out-of-plan failed/blocked rows to 'cancelled' on a replan, so from #316 on
#: (an in-plan cancelled row now yields 'failed') the read side must skip
#: out-of-plan cancelled rows too — otherwise every replan that supersedes a
#: failure would poison the new plan with a phantom cancellation. Rows that
#: went terminal before the write-side fix landed are skipped by the same
#: rule. 'success' is excluded for the same reason as above - it is delivered
#: work.
SUPERSEDEABLE_STATUSES = ("failed", "blocked", "cancelled")


def normalize_plan_key(title: str) -> str:
    """Canonical identity of a planned task, derived from its title.

    A replan must not re-mint ``task_id``s (a fresh id makes the
    ``gh:gh_subissue:<task_id>:created`` outbox key look new, which is how
    duplicate GitHub sub-issues get minted). The title is the one field the
    planner reproduces, so we key on it: strip, collapse internal whitespace
    runs, casefold. ``'  Fix   Replan Dedupe '`` -> ``'fix replan dedupe'``.

    Deliberately stdlib-only (this module is a repo layer: sqlite3/json/uuid).
    """
    return " ".join((title or "").split()).casefold()


def _field(row: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a sqlite3.Row or a plain dict, tolerating a missing
    column (``plan_key`` only exists from migration 009 onwards)."""
    try:
        keys = row.keys()
    except AttributeError:
        pass
    else:
        return row[name] if name in keys else default
    try:
        return row[name]
    except (KeyError, IndexError):
        return default


def row_key(row: Any) -> str:
    """Plan identity of an existing task row: its stored ``plan_key``, falling
    back to ``normalize_plan_key(title)`` for rows predating migration 009
    (NULL plan_key) or for schemas without the column at all."""
    plan_key = _field(row, "plan_key")
    if plan_key:
        return str(plan_key)
    return normalize_plan_key(str(_field(row, "title", "") or ""))


def _has_plan_key_column(conn: sqlite3.Connection) -> bool:
    """True when ``tasks.plan_key`` exists (migration 009+).

    The repo layer must stay runnable against a schema that predates the
    column, so every statement that mentions it is built conditionally.
    """
    try:
        rows = conn.execute("PRAGMA table_info(tasks)").fetchall()
    except sqlite3.Error:
        return False
    return any(r[1] == "plan_key" for r in rows)


def can_transition(src: str, dst: str) -> bool:
    return dst in TRANSITIONS.get(src, set())


def transition(conn: sqlite3.Connection, task_id: str, dst: str,
               **extra: Any) -> sqlite3.Row:
    """Move a task to ``dst`` enforcing the transition table."""
    row = conn.execute("SELECT status FROM tasks WHERE task_id=?",
                       (task_id,)).fetchone()
    if row is None:
        raise KeyError(f"no task {task_id}")
    src = row["status"]
    if src == dst:
        return conn.execute("SELECT * FROM tasks WHERE task_id=?",
                            (task_id,)).fetchone()
    if not can_transition(src, dst):
        raise IllegalTransition(f"task {task_id}: {src} -> {dst} not allowed")
    ts = utcnow_s()
    # One clock read for the whole transition: `finished_at` must be the instant
    # the task entered its terminal state, not a later read, and it must not be
    # a mirror of updated_at (a later heartbeat moves updated_at alone). A
    # caller may pass an explicit finished_at in `extra` to override.
    extra.setdefault("finished_at", ts if dst in FINISHED else None)
    if dst in QUEUED:
        # requeue / retry / re-dispatch: the dead attempt's start time is gone
        extra.setdefault("started_at", None)
    sets = ["status=?", "updated_at=?"]
    vals: list[Any] = [dst, ts]
    for k, v in extra.items():
        sets.append(f"{k}=?")
        vals.append(v)
    vals.append(task_id)
    conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_id=?", vals)
    return conn.execute("SELECT * FROM tasks WHERE task_id=?",
                        (task_id,)).fetchone()


def block_dependents(conn: sqlite3.Connection, workflow_id: str) -> list[str]:
    """pending/ready tasks whose deps reference a failed/blocked/cancelled
    task -> blocked. Iterative (blocking one strands its own dependents).
    Idempotent; safe to call every cycle. Returns blocked task_ids.

    A task stranded this way can never run: its deps can no longer all reach
    'success'. Without this the workflow never reaches an all-terminal state
    and is never reviewed (§6). Callers emit the audit events; this helper
    uses a direct UPDATE (not ``transition``) so it stays a pure repo op.
    """
    blocked: list[str] = []
    while True:
        rows = conn.execute(
            "SELECT task_id, depends_on FROM tasks "
            "WHERE workflow_id=? AND status IN ('pending','ready')",
            (workflow_id,)).fetchall()
        progressed = False
        for r in rows:
            deps = json.loads(r["depends_on"])
            if not deps:
                continue
            marks = ",".join("?" * len(deps))
            n = conn.execute(
                f"SELECT COUNT(*) n FROM tasks WHERE workflow_id=? "
                f"AND status IN ('failed','blocked','cancelled') "
                f"AND sequence_index IN ({marks})",
                (workflow_id, *deps)).fetchone()["n"]
            if n:
                now = utcnow_s()
                conn.execute(
                    "UPDATE tasks SET status='blocked', updated_at=?, "
                    "finished_at=? WHERE task_id=?", (now, now, r["task_id"]))
                blocked.append(r["task_id"])
                progressed = True
        if not progressed:
            return blocked


def unblock_stranded(conn: sqlite3.Connection, workflow_id: str) -> list[str]:
    """blocked -> pending once every dependency has reached 'success'.

    Mirror of ``block_dependents``. An operator retry (or a late success)
    repairs the dependency graph, but nothing undid the cascade block, so a
    retried task's dependents stayed 'blocked' forever: ``promote_ready`` only
    looks at 'pending', and ``review_workflow`` skips blocked workflows, so no
    later pass could rescue them. Back to 'pending' rather than straight to
    'ready' so the single existing promotion rule (``deps_satisfied``) stays
    authoritative about ordering. Direct UPDATE, as in block_dependents.

    Tasks blocked by a missing environment prerequisite are left alone: this
    pass revives graph damage, and an absent binary is not graph damage.
    """
    unblocked: list[str] = []
    while True:
        rows = conn.execute(
            "SELECT task_id, depends_on, result_json FROM tasks "
            "WHERE workflow_id=? AND status='blocked'",
            (workflow_id,)).fetchall()
        progressed = False
        for r in rows:
            if is_environment_blocked(r):
                continue
            deps = json.loads(r["depends_on"])
            if deps:
                marks = ",".join("?" * len(deps))
                n = conn.execute(
                    f"SELECT COUNT(*) n FROM tasks WHERE workflow_id=? "
                    f"AND status='success' AND sequence_index IN ({marks})",
                    (workflow_id, *deps)).fetchone()["n"]
                if n != len(deps):
                    continue
            conn.execute(
                "UPDATE tasks SET status='pending', updated_at=?, "
                "started_at=NULL, finished_at=NULL WHERE task_id=?",
                (utcnow_s(), r["task_id"]))
            unblocked.append(r["task_id"])
            progressed = True
        if not progressed:
            return unblocked


def delete_workflow_tasks(conn: sqlite3.Connection, workflow_id: str) -> int:
    """Delete every task of a workflow (replan swap). Questions first: their
    FK to tasks has no cascade. Caller must hold the transaction."""
    ids = [r["task_id"] for r in conn.execute(
        "SELECT task_id FROM tasks WHERE workflow_id=?",
        (workflow_id,)).fetchall()]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM questions WHERE task_id IN ({marks})", ids)
    conn.execute("DELETE FROM tasks WHERE workflow_id=?", (workflow_id,))
    return len(ids)


def create_task(conn: sqlite3.Connection, workflow_id: str, sequence_index: int,
                title: str, objective: str, acceptance: str, brief: dict[str, Any],
                depends_on: Optional[list[int]] = None,
                max_attempts: int = 3,
                gh_issue_number: Optional[int] = None) -> str:
    import uuid as _uuid
    task_id = str(_uuid.uuid4())
    cols = ["task_id", "workflow_id", "sequence_index", "depends_on", "title",
            "objective", "acceptance", "brief_json", "status", "max_attempts",
            "gh_issue_number"]
    vals: list[Any] = [task_id, workflow_id, sequence_index,
                       json.dumps(depends_on or []), title, objective,
                       acceptance, json.dumps(brief), "pending", max_attempts,
                       gh_issue_number]
    if _has_plan_key_column(conn):
        cols.append("plan_key")
        vals.append(normalize_plan_key(title))
    conn.execute(
        f"INSERT INTO tasks({', '.join(cols)}) "
        f"VALUES({', '.join('?' * len(cols))})", vals)
    return task_id


def reconcile_plan(conn: sqlite3.Connection, workflow_id: str,
                   planned: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply a (re)plan to ``workflow_id`` in place, preserving task identity.

    Why not delete-and-reinsert: ``delete_workflow_tasks`` mints brand-new
    ``task_id``s on every replan, so the outbox key
    ``gh:gh_subissue:<task_id>:created`` looks unseen and GitHub mints a
    duplicate sub-issue for work that already has one. Identity here is
    ``row_key()`` (``plan_key``, else ``normalize_plan_key(title)``): a plan
    entry that matches an existing row UPDATES that row and keeps its
    ``task_id`` (and therefore its ``gh_issue_number``) forever.

    Rules:
      * matched entry -> UPDATE in place of sequence_index, objective,
        acceptance, brief_json, depends_on, max_attempts, plan_key,
        updated_at. ``task_id``, ``gh_issue_number`` and ``status`` are never
        written by a match.
      * duplicate plan_keys inside ONE incoming plan collapse; first wins.
      * existing rows whose plan_key is absent from the new plan are reported
        as ``stale`` and set to 'cancelled' -- including rows that are already
        terminal ``failed`` or ``blocked``, because a superseded failure would
        otherwise hold ``workflow_outcome`` at 'failed'/'blocked' forever;
        those flips are also reported under ``superseded_terminal``. The one
        exception is ``success``: a delivered row keeps its status (it records
        shipped work and must never block 'done'). Already-'cancelled' rows are
        reported as stale but not rewritten. Nothing is ever DELETEd here (that
        is what keeps GitHub sub-issues mapped).
      * unmatched entries are inserted via ``create_task``.

    ``sequence_index`` is UNIQUE per workflow, so renumbering runs in two
    passes: matched rows are first parked on private scratch indices (a
    re-ordered plan can never transiently collide with itself), then written
    back in ascending order. A leftover cancelled row sitting on a needed slot
    is parked too - its row stays, only its ordering slot moves.

    Stdlib only (sqlite3/json), like the rest of this module. The caller owns
    the transaction (wrap in ``conn.immediate``), as elsewhere here.

    Note a re-added title matches its cancelled row and is therefore NOT
    resurrected: status is left alone, so reviving planned work stays an
    explicit decision for the caller (planner side, out of scope here).

    Returns {'created': [task_id...], 'reused': {plan_key: task_id},
             'stale': [task_id...], 'superseded_terminal': [task_id...]}.
    """
    rows = list_tasks(conn, workflow_id)
    has_plan_key = _has_plan_key_column(conn)

    # winner per plan_key: list_tasks is ORDER BY sequence_index, so the
    # lowest sequence_index wins, matching the dedupe rule in 009.
    existing: dict[str, sqlite3.Row] = {}
    for r in rows:
        existing.setdefault(row_key(r), r)

    entries: dict[str, dict[str, Any]] = {}
    for entry in (planned or []):
        key = normalize_plan_key(str(entry.get("title") or ""))
        if key not in entries:          # duplicate plan_key: first occurrence wins
            entries[key] = entry

    def as_int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    now = utcnow_s()
    scratch = min([0] + [r["sequence_index"] for r in rows]) - 1

    def park(task_id: str) -> None:
        """Move a row off the sequence_index ladder onto a private slot."""
        nonlocal scratch
        scratch -= 1
        conn.execute("UPDATE tasks SET sequence_index=?, updated_at=? "
                     "WHERE task_id=?", (scratch, now, task_id))

    def vacate(seq: int, keep: Optional[str]) -> None:
        """Free ``seq``: whoever else in this workflow holds it gets parked."""
        sql = ("SELECT task_id FROM tasks WHERE workflow_id=? AND sequence_index=?"
               + (" AND task_id<>?" if keep else ""))
        vals: list[Any] = [workflow_id, seq] + ([keep] if keep else [])
        holder = conn.execute(sql, vals).fetchone()
        if holder is not None:
            park(holder["task_id"])

    taken: set[int] = set()

    def target_seq(entry: dict[str, Any], fallback: int) -> int:
        seq = as_int(entry.get("sequence_index"), fallback)
        while seq in taken:            # malformed plan: two entries, one slot
            seq += 1
        taken.add(seq)
        return seq

    created: list[str] = []
    reused: dict[str, str] = {}
    stale: list[str] = []
    superseded_terminal: list[str] = []

    # 1. stale first (status only; the row stays)
    for r in rows:
        key = row_key(r)
        if key in entries and existing.get(key) is r:
            continue
        stale.append(r["task_id"])
        status = r["status"]
        if status == "success":
            continue                   # delivered work is never rewritten
        if status in SUPERSEDE_TERMINAL:
            # superseded failure/block: flip it, and tell the caller it was
            # a terminal row we had to override
            conn.execute("UPDATE tasks SET status='cancelled', updated_at=? "
                         "WHERE task_id=?", (now, r["task_id"]))
            superseded_terminal.append(r["task_id"])
        elif status not in TERMINAL:
            conn.execute("UPDATE tasks SET status='cancelled', updated_at=? "
                         "WHERE task_id=?", (now, r["task_id"]))

    matched = [(k, e) for k, e in entries.items() if k in existing]
    fresh = [(k, e) for k, e in entries.items() if k not in existing]

    # 2. park the matched rows so pass 3 can write any numbering it likes
    for k, _e in matched:
        park(existing[k]["task_id"])

    # 3. update matched rows in place
    for i, (key, entry) in enumerate(matched, start=1):
        row = existing[key]
        seq = target_seq(entry, i)
        vacate(seq, row["task_id"])
        sets = ["sequence_index=?", "objective=?", "acceptance=?",
                "brief_json=?", "depends_on=?", "max_attempts=?"]
        vals: list[Any] = [seq, str(entry.get("objective") or ""),
                           str(entry.get("acceptance") or ""),
                           json.dumps(entry.get("brief") or {}),
                           json.dumps([as_int(d, 0)
                                       for d in (entry.get("depends_on") or [])]),
                           as_int(entry.get("max_attempts"), 3)]
        if has_plan_key:
            sets.append("plan_key=?")
            vals.append(key)
        sets.append("updated_at=?")
        vals += [now, row["task_id"]]
        conn.execute(
            f"UPDATE tasks SET {', '.join(sets)} WHERE task_id=?", vals)
        reused[key] = row["task_id"]

    # 4. everything else is new
    for i, (key, entry) in enumerate(fresh, start=1):
        seq = target_seq(entry, i)
        vacate(seq, None)
        created.append(create_task(
            conn, workflow_id, seq, str(entry.get("title") or ""),
            str(entry.get("objective") or ""), str(entry.get("acceptance") or ""),
            entry.get("brief") or {},
            [as_int(d, 0) for d in (entry.get("depends_on") or [])],
            as_int(entry.get("max_attempts"), 3)))

    # 5. the applied plan is now the plan in force. ``workflow_outcome`` reads
    # ``workflows.plan_json`` to decide which terminal failed/blocked rows are
    # superseded, so an in-place (re)plan has to be recorded here too - the
    # planner's own paths do it via ``set_plan``.
    from . import repo_workflows          # local: keeps the repo layer acyclic
    repo_workflows.set_plan_json(conn, workflow_id,
                                 {"tasks": list(planned or [])})

    return {"created": created, "reused": reused, "stale": stale,
            "superseded_terminal": superseded_terminal}


def get_task(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM tasks WHERE task_id=?",
                        (task_id,)).fetchone()


def list_tasks(conn: sqlite3.Connection, workflow_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM tasks WHERE workflow_id=? ORDER BY sequence_index",
        (workflow_id,)).fetchall()


def workflows_with_inflight(conn: sqlite3.Connection) -> set[str]:
    """workflow_ids that already have a task in flight (dispatched, running,
    or waiting on a question). Dispatch uses this to keep a workflow
    sequential: at most one task per workflow may be live at a time
    (issue #175)."""
    return {r["workflow_id"] for r in conn.execute(
        "SELECT DISTINCT workflow_id FROM tasks "
        "WHERE status IN ('dispatched','running','waiting_input')")}


def by_status(conn: sqlite3.Connection, *statuses: str) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(statuses))
    return conn.execute(
        f"SELECT * FROM tasks WHERE status IN ({marks}) "
        "ORDER BY workflow_id, sequence_index", statuses).fetchall()


def counts_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, COUNT(*) n FROM tasks GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


# --------------------------------------------------------------- state machine
def deps_satisfied(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    deps = json.loads(row["depends_on"])
    if not deps:
        return True
    marks = ",".join("?" * len(deps))
    n = conn.execute(
        f"SELECT COUNT(*) n FROM tasks WHERE workflow_id=? AND status='success' "
        f"AND sequence_index IN ({marks})",
        (row["workflow_id"], *deps)).fetchone()["n"]
    return n == len(deps)


def promote_ready(conn: sqlite3.Connection) -> list[str]:
    """blocked -> pending (deps repaired by a retry), then pending -> ready
    where all deps are success. Returns the task_ids that became ready."""
    for wf in conn.execute(
            "SELECT DISTINCT workflow_id FROM tasks "
            "WHERE status='blocked'").fetchall():
        unblock_stranded(conn, wf["workflow_id"])
    promoted: list[str] = []
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status='pending' "
        "ORDER BY workflow_id, sequence_index").fetchall()
    for r in rows:
        if deps_satisfied(conn, r):
            transition(conn, r["task_id"], "ready")
            promoted.append(r["task_id"])
    return promoted


def claim_for_dispatch(conn: sqlite3.Connection, task_id: str,
                       lease_seconds: int) -> Optional[sqlite3.Row]:
    """ready -> dispatched atomically; new attempt + lease token."""
    token = str(uuid.uuid4())
    with conn.execute(
        "UPDATE tasks SET status='dispatched', attempt=attempt+1, "
        "started_at=NULL, finished_at=NULL, "
        "lease_token=?, lease_expires_at=?, updated_at=? "
        "WHERE task_id=? AND status='ready' "
        "RETURNING *",
        (token, plus_s(lease_seconds), utcnow_s(), task_id)) as cur:
        return cur.fetchone()


def _running_lease(row: sqlite3.Row, extend_s: int) -> str:
    """Lease = now + extend_s. NO wall cap: a task may run as long as its
    session evidence keeps advancing. The lease is set at on_started and
    renewed ONLY by the watchdog (renew_lease) from external evidence —
    executor heartbeats are metrics, never lease proof. Death is detected by
    the watchdog's evidence checks, not by elapsed duration."""
    import time
    return epoch_to_iso(time.time() + extend_s)


def on_started(conn: sqlite3.Connection, task_id: str, attempt: int,
               lease_token: str, executor_id: str,
               session_ref: str, extend_s: int = 180) -> Optional[sqlite3.Row]:
    """dispatched -> running, fenced on (task_id, attempt, lease_token).

    Also re-adopts an already-running task with the SAME attempt+token, but
    only when the previous owner cannot still be alive: either the SAME
    executor (a restarted runner replays its own PEL and its old session
    died with it — live case: runner recreated mid-task, DB kept pointing at
    the dead session) or an EXPIRED lease (a dead runner stops getting
    watchdog renewals, so a fresh lease proves a live one). A different
    executor may never take over a running task whose lease is still fresh:
    a dispatch message stays unacked for the whole task duration, so a
    second runner's startup XAUTOCLAIM would otherwise steal live work and
    run it twice (live finding, 2026-11-28: executor-2 boot stole a task
    executor-1 had been running for 37 minutes)."""
    row = get_task(conn, task_id)
    if row is None:
        return None
    if (row["status"] == "running" and row["executor_id"]
            and row["executor_id"] != executor_id
            and (row["lease_expires_at"] or "") > utcnow_s()):
        return None
    with conn.execute(
        "UPDATE tasks SET status='running', executor_id=?, session_ref=?, "
        "started_at=?, finished_at=NULL, lease_expires_at=?, updated_at=? "
        "WHERE task_id=? AND attempt=? AND lease_token=? "
        "AND status IN ('dispatched','running') "
        "RETURNING *",
        (executor_id, session_ref, utcnow_s(),
         _running_lease(row, extend_s),
         utcnow_s(), task_id, attempt, lease_token)) as cur:
        return cur.fetchone()


def on_heartbeat(conn: sqlite3.Connection, task_id: str, attempt: int,
                 lease_token: str, *, turns_used: int = -1,
                 elapsed_s: int = 0) -> Optional[sqlite3.Row]:
    """Metrics only — the lease is renewed by the watchdog from session
    evidence (renew_lease), never by executor beats.

    The heartbeat payload (turns_used = session message count, -1 unknown)
    is stored so the watchdog's liveness monitor and the turn-budget check
    can see an alive-but-stuck agent — alert only, never kill.
    """
    row = get_task(conn, task_id)
    if row is None or row["status"] != "running":
        return None
    if row["attempt"] != attempt or row["lease_token"] != lease_token:
        return None
    # progress_ts advances only when the turn count actually grows, so the
    # stall probe measures "no progress", not "no heartbeat"
    now = utcnow_s()
    prev = {}
    if "heartbeat_json" in row.keys():
        try:
            prev = json.loads(row["heartbeat_json"] or "{}")
        except ValueError:
            prev = {}
    progressed = turns_used >= 0 and turns_used != prev.get("turns_used", -2)
    progress_ts = now if progressed else prev.get("progress_ts", now)
    hb = json.dumps({"turns_used": turns_used, "elapsed_s": elapsed_s,
                     "ts": now, "progress_ts": progress_ts})
    return conn.execute(
        "UPDATE tasks SET updated_at=?, heartbeat_json=? "
        "WHERE task_id=? RETURNING *",
        (now, hb, task_id)).fetchone()


def renew_lease(conn: sqlite3.Connection, task_id: str, attempt: int,
                lease_token: str, extend_s: int) -> Optional[sqlite3.Row]:
    """Watchdog-side lease renewal, fenced on (attempt, lease_token).

    Called only when external evidence (Claudio session growth) proves the
    task is alive. running-only; a reaped/re-dispatched task's stale token
    can never renew."""
    row = get_task(conn, task_id)
    if (row is None or row["status"] != "running"
            or row["attempt"] != attempt or row["lease_token"] != lease_token):
        return None
    return conn.execute(
        "UPDATE tasks SET lease_expires_at=?, updated_at=? "
        "WHERE task_id=? AND status='running' AND attempt=? AND lease_token=? "
        "RETURNING *",
        (_running_lease(row, extend_s), utcnow_s(),
         task_id, attempt, lease_token)).fetchone()


def requeue_infra(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    """Infra fault (claudio unreachable): running -> ready WITHOUT burning the
    attempt. claim_for_dispatch increments attempt at claim time, so we give
    it back and the next claim reuses the same number. The lease token is
    cleared, so a zombie executor's late result stays fenced even when the
    same attempt number is re-dispatched."""
    row = get_task(conn, task_id)
    if row is None or row["status"] != "running":
        return None
    extra = {"lease_token": None, "lease_expires_at": None,
             "executor_id": None, "attempt": max(0, row["attempt"] - 1)}
    return transition(conn, task_id, "ready", **extra)


def on_question(conn: sqlite3.Connection, task_id: str, attempt: int,
                lease_token: str) -> Optional[sqlite3.Row]:
    return transition_fenced(conn, task_id, attempt, lease_token,
                             "waiting_input", from_status="running")


def on_session_rolled(conn: sqlite3.Connection, task_id: str, attempt: int,
                      lease_token: str, session_ref: str,
                      session_gen: int = 0) -> Optional[sqlite3.Row]:
    """Persist a mid-dispatch session rollover, fenced on the live lease.

    The runner is bus-only, so without this the rolled ref lives only in its
    memory: every redelivery re-picks the dead ref from the row/brief, re-rolls
    on the first 409, and the task livelocks (live finding, claudio#256).
    The brief is patched too, because the resume brief is built from it.
    """
    row = get_task(conn, task_id)
    if (row is None or row["status"] != "running"
            or row["attempt"] != attempt or row["lease_token"] != lease_token):
        return None
    with conn.execute(
        "UPDATE tasks SET session_ref=?, updated_at=? "
        "WHERE task_id=? AND attempt=? AND lease_token=? AND status='running' "
        "RETURNING *",
        (session_ref, utcnow_s(), task_id, attempt, lease_token)) as cur:
        out = cur.fetchone()
    if out is not None:
        set_brief_field(conn, task_id, {"session_ref": session_ref,
                                        "session_gen": session_gen})
    return out


def clear_session(conn: sqlite3.Connection, task_id: str) -> None:
    """Drop the stored session ref from row and brief.

    Used when the session's bound workspace is provably gone (the needs-input
    cleanup removed the worktree): the resume must start a fresh session rather
    than replay the dead ref through probe-alive/chat-409 forever.
    """
    conn.execute("UPDATE tasks SET session_ref='', updated_at=? WHERE task_id=?",
                 (utcnow_s(), task_id))
    set_brief_field(conn, task_id, {"session_ref": None, "session_gen": 0})


# The error-code vocabulary (CONFIG_CLASS_ERRORS: classes that fail
# identically on every retry and go straight to `failed`; ENV_CLASS_ERRORS:
# the environment-gap subset that parks the task on 'blocked' with a root
# cause) lives in exactly one module — :mod:`clams.taxonomy` (#519) — and is
# imported below with ENV_EXIT_CODE, not re-declared here.

#: the shell's "command not found" status. The value lives in exactly one
#: module — :mod:`clams.taxonomy`, the shared env/infra-vs-task classification
#: (#519) — and is imported, not re-declared: a bare ``127`` here would be a
#: second inline copy of the classification, silently free to drift. The old
#: "never import the executor" rationale does not apply: ``clams.taxonomy``
#: is a dependency-free leaf module (stdlib only), so the repo layer can
#: share the single source without touching the executor.
from ..taxonomy import (CONFIG_CLASS_ERRORS, ENV_CLASS_ERRORS,
                        ENV_EXIT_CODE, ERROR_CODE_GATE_INCONCLUSIVE,
                        INFRA_ERROR_CODES)


def environment_root_cause(result: Optional[dict[str, Any]],
                           error_code: str = "") -> str:
    """The root-cause sentence for an environment-blocked task.

    The evidence gate owns the precise wording ("environment prerequisite
    missing: npm not found (exit 127)") because it is the component that saw
    the exit code; this reads it back off the result and falls back to a
    generic sentence, so a task can never be blocked without a reason.
    """
    res = result if isinstance(result, dict) else {}
    ev = res.get("evidence")
    ev = ev if isinstance(ev, dict) else {}
    rc = str(res.get("root_cause") or ev.get("root_cause") or "").strip()
    if rc:
        return rc
    suffix = f" [{error_code}]" if error_code else ""
    return (f"{repo_attempts.ENV_ROOT_CAUSE_PREFIX}: verification command "
            f"not found (exit {ENV_EXIT_CODE}){suffix}")


def is_environment_blocked(row: Any) -> bool:
    """True when a blocked task was blocked by a missing environment
    prerequisite rather than by a stranded dependency.

    ``promote_ready`` runs every planner cycle and revives any dependency-less
    blocked task; an absent binary does not come back on its own, so reviving
    it would restart the very ladder the gate just aborted. Only an operator
    retry (``commands`` kind=retry, which writes the row directly to 'ready')
    clears it.
    """
    raw = _field(row, "result_json") or "{}"
    try:
        res = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(res, dict):
        return False
    ev = res.get("evidence")
    ev = ev if isinstance(ev, dict) else {}
    rc = str(res.get("root_cause") or ev.get("root_cause") or "")
    return rc.startswith(repo_attempts.ENV_ROOT_CAUSE_PREFIX)


# INFRA_ERROR_CODES (transient infrastructure faults — claudio container
# down/unreachable: not the agent's fault, requeue WITHOUT burning the
# attempt; infinite retry is safe because the watchdog pauses dispatch while
# claudio is critically failing its health probe) is imported from
# :mod:`clams.taxonomy` above — one vocabulary, one definition (#519).

#: inconclusive gate verdicts (truncated/partial output: the gate never saw
#: a complete verdict). Like an infra fault this is not the agent's fault, so
#: the rerun is free: the attempt is handed back and the next dispatch reuses
#: the number — the budget is spent only on complete failing evidence (code
#: failures). The code string comes from :mod:`clams.taxonomy` (#519) —
#: imported above — so the gate and the DB branch on one vocabulary with no
#: second inline copy.
INCONCLUSIVE_ERROR_CODES = (ERROR_CODE_GATE_INCONCLUSIVE,)


def on_result(conn: sqlite3.Connection, task_id: str, attempt: int,
              lease_token: str, outcome: str, gate_passed: bool,
              result: dict[str, Any],
              error_code: str = "") -> Optional[sqlite3.Row]:
    """Apply a task.result with fencing. Returns the updated row or None if fenced.

    Retry policy: a config-class error_code skips the retry ladder entirely
    (fail fast + alert); any other failure retries while attempts remain.

    An *environment*-class error_code (a verification command whose binary is
    absent: exit 127 / "command not found") also skips the ladder, but lands on
    'blocked' with a root cause naming the missing command and its exit code
    instead of 'failed' — the work was never wrong, the prerequisite is. The
    remaining attempts are never spent on it, so the budget is untouched.

    An *inconclusive* gate verdict (truncated/partial output: the gate never
    saw a complete verdict) requeues for free like an infra fault: the attempt
    counter is handed back unchanged, because a rerun — not the agent's work —
    is what the evidence asks for. Only complete failing evidence (a code
    failure) consumes the attempt budget.

    The retry ladder is also *circuit-broken* early: when the identical failed
    check (same name, command, exit code and reason — see
    ``repo_attempts.failure_signature``) repeats on ``CIRCUIT_BREAK_THRESHOLD``
    consecutive attempts, another run cannot say anything new, so the task
    lands on 'failed' with a circuit-break error_log and the remaining
    attempts are never scheduled.
    """
    row = get_task(conn, task_id)
    if row is None or row["attempt"] != attempt or row["lease_token"] != lease_token:
        return None
    if row["status"] not in ("running", "dispatched"):
        return None
    # Owner fence: a duplicate runner (a stolen in-flight dispatch message)
    # carries the same attempt+token, so those alone cannot tell it apart —
    # but only the current owner's session_ref is on the row (stored by
    # on_started). An empty result session_ref is an infra fault raised
    # before any session existed: never fence those.
    if (row["status"] == "running" and result.get("session_ref")
            and row["session_ref"]
            and result["session_ref"] != row["session_ref"]):
        return None
    checks = repo_attempts.failed_checks(result)
    extra: dict[str, Any] = {
        "result_json": json.dumps(result),
        "session_ref": result.get("session_ref") or row["session_ref"],
        "commit_sha": result.get("commit_sha") or "",
        "branch": result.get("branch") or "",
    }
    config_class = error_code.startswith(CONFIG_CLASS_ERRORS)
    env_class = bool(error_code) and error_code.startswith(ENV_CLASS_ERRORS)
    if outcome == "success" and gate_passed:
        dst = "success"
    elif outcome == "needs_input":
        dst = "waiting_input"
    elif (error_code.startswith(INFRA_ERROR_CODES)
            or error_code.startswith(INCONCLUSIVE_ERROR_CODES)):
        # infra fault or inconclusive gate verdict: free requeue, attempt
        # preserved (give back the number claim_for_dispatch took at claim
        # time) — neither is the agent's fault, so neither consumes the
        # budget. Deliberately NOT recorded in task_attempts: the attempt
        # number is reused, so a row here would collide with — and suppress —
        # the real result of the retried run.
        extra["lease_token"] = None
        extra["lease_expires_at"] = None
        extra["executor_id"] = None
        extra["attempt"] = max(0, row["attempt"] - 1)
        return transition(conn, task_id, "ready", **extra)
    elif not config_class and row["attempt"] < row["max_attempts"]:
        # failed / gate fail: retry while attempts remain (config-class
        # never) — unless the identical check has already failed on the
        # previous consecutive attempt(s). A third run of the same failing
        # check returns the same verdict, so the ladder circuit-breaks here:
        # terminal 'failed' now, remaining budget never spent.
        sig = repo_attempts.failure_signature(checks)
        streak = (repo_attempts.identical_failure_streak(conn, task_id, sig) + 1
                  if sig else 0)
        if sig and streak >= repo_attempts.CIRCUIT_BREAK_THRESHOLD:
            reason = repo_attempts.circuit_break_reason(checks, streak)
            extra["error_log"] = reason
            extra["result_json"] = json.dumps({
                **result,
                "circuit_break": {"streak": streak,
                                  "threshold": repo_attempts.CIRCUIT_BREAK_THRESHOLD,
                                  "reason": reason}})
            dst = "failed"
        else:
            extra["lease_token"] = None
            extra["lease_expires_at"] = None
            extra["executor_id"] = None
            dst = "ready"
    elif env_class:
        # environment prerequisite missing (exit 127 / "command not found"):
        # the same command in the same image fails identically forever, so the
        # remaining attempts are aborted and the task is parked on 'blocked'
        # with a root cause naming the missing command and its exit code.
        # 'blocked' (not 'failed') because the agent's work was never wrong.
        root_cause = environment_root_cause(result, error_code)
        extra["error_log"] = root_cause
        extra["result_json"] = json.dumps({**result, "root_cause": root_cause})
        dst = "blocked"
    else:
        extra["error_log"] = str(result.get("log_tail", ""))[:4000]
        dst = "failed"
    # append-only attempt history (#2): same fenced transaction as the
    # transition above; idempotent on (task_id, attempt_no) so a replayed
    # result event can neither duplicate nor overwrite the recorded evidence.
    repo_attempts.record_attempt(
        conn, task_id=task_id, workflow_id=row["workflow_id"],
        attempt_no=attempt, lease_token=lease_token, status=dst,
        failure_class=repo_attempts.classify_failure(outcome, gate_passed,
                                                     error_code),
        checks=checks, result=result,
        error_excerpt=str(result.get("log_tail") or error_code or ""),
        branch_name=str(result.get("branch") or ""),
        commit_sha=str(result.get("commit_sha") or ""))
    return transition(conn, task_id, dst, **extra)


def transition_fenced(conn: sqlite3.Connection, task_id: str, attempt: int,
                      lease_token: str, dst: str,
                      from_status: str) -> Optional[sqlite3.Row]:
    row = get_task(conn, task_id)
    if (row is None or row["attempt"] != attempt
            or row["lease_token"] != lease_token or row["status"] != from_status):
        return None
    return transition(conn, task_id, dst)


def requeue_after_lease(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    """Lease expired: attempt<max -> ready else failed."""
    row = get_task(conn, task_id)
    if row is None:
        return None
    extra = {"lease_token": None, "lease_expires_at": None, "executor_id": None}
    if row["attempt"] < row["max_attempts"]:
        return transition(conn, task_id, "ready", **extra)
    return transition(conn, task_id, "failed",
                      error_log="lease expired; attempts exhausted", **extra)


def expire_waiting_input(conn: sqlite3.Connection, hours: int) -> list[str]:
    """waiting_input older than ``hours`` -> blocked (question expiry)."""
    cutoff = plus_s(-hours * 3600)
    rows = conn.execute(
        "SELECT task_id FROM tasks WHERE status='waiting_input' AND updated_at<?",
        (cutoff,)).fetchall()
    for r in rows:
        transition(conn, r["task_id"], "blocked")
    return [r["task_id"] for r in rows]


def expired_leases(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Running tasks whose lease lapsed — last-resort net only: the watchdog
    renews leases from session evidence every probe, so this fires only if
    the planner itself was dead longer than the lease TTL. Dispatched tasks
    are NOT expired: an unclaimed message simply waits in Redis (PEL +
    XAUTOCLAIM redeliver it when an executor returns)."""
    return conn.execute(
        "SELECT * FROM tasks WHERE status = 'running' "
        "AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
        (utcnow_s(),)).fetchall()


def oldest_ready_age_s(conn: sqlite3.Connection) -> Optional[float]:
    import time
    row = conn.execute(
        "SELECT MIN(updated_at) t FROM tasks WHERE status='ready'").fetchone()
    if not row or not row["t"]:
        return None
    from .conn import iso_to_epoch
    return max(0.0, time.time() - iso_to_epoch(row["t"]))


def workflow_tasks_all_terminal(conn: sqlite3.Connection, workflow_id: str) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) n FROM tasks WHERE workflow_id=? AND status NOT IN "
        "('success','failed','cancelled','blocked')", (workflow_id,)).fetchone()
    return row["n"] == 0


def current_plan_keys(conn: sqlite3.Connection,
                      workflow_id: str) -> Optional[frozenset[str]]:
    """Plan keys of the workflow's CURRENT stored plan (``workflows.plan_json``).

    ``plan_json`` is written by ``repo_workflows.set_plan`` on every
    (re)plan - both ``planner.plan.plan_workflow`` and the ``apply_plan``
    command - so it is the authoritative record of what the workflow is
    *supposed* to contain right now.

    Returns ``None`` (meaning "no usable plan", NOT "empty plan") when the
    workflow row is missing, the column is absent on an old schema, the JSON is
    malformed, or the plan carries no task entries. The caller then falls back
    to the replan-event rule in :func:`is_superseded_row`.
    """
    try:
        row = conn.execute(
            "SELECT plan_json FROM workflows WHERE workflow_id=?",
            (workflow_id,)).fetchone()
    except sqlite3.OperationalError:       # schema without workflows.plan_json
        return None
    if row is None:
        return None
    return _plan_keys_from_json(row["plan_json"])


def _plan_keys_from_json(raw: Any) -> Optional[frozenset[str]]:
    """Parse ``workflows.plan_json`` into a set of plan keys (see above)."""
    if not raw:
        return None
    try:
        plan = json.loads(raw)
    except (TypeError, ValueError):
        return None
    tasks = plan.get("tasks") if isinstance(plan, dict) else plan
    if not isinstance(tasks, list) or not tasks:
        return None
    keys: set[str] = set()
    for entry in tasks:
        if isinstance(entry, dict):
            title = entry.get("title") or entry.get("plan_key") or ""
        else:
            title = entry
        key = normalize_plan_key(str(title))
        if key:
            keys.add(key)
    return frozenset(keys) if keys else None


def last_replan_ts(conn: sqlite3.Connection,
                   workflow_id: str) -> Optional[str]:
    """``ts`` of the newest replan event of a workflow, or None if never replanned.

    Sanctioned fallback for workflows with no stored plan: a replan appended
    *after* a row went terminal means the plan that produced that row is gone.
    There is no ``kind`` column on ``events``; every replan path writes a
    workflow-scoped message that starts with 'replan' ("replan 1/3",
    "replan requested by ...", "replan: replaced N superseded tasks ..."), so
    that prefix is the marker. ``ts`` and ``tasks.updated_at`` are both
    UTC 'YYYY-MM-DD HH:MM:SS' text, so MAX()/comparison are chronological.
    """
    try:
        row = conn.execute(
            "SELECT MAX(ts) ts FROM events WHERE scope='workflow' AND ref=? "
            "AND message LIKE 'replan%'", (workflow_id,)).fetchone()
    except sqlite3.OperationalError:       # schema without events
        return None
    if row is None or not row["ts"]:
        return None
    return str(row["ts"])


def is_superseded_row(row: Any, plan_keys: Optional[frozenset[str]],
                      last_replan: Optional[str]) -> bool:
    """True when a terminal failed/blocked row is stale bookkeeping, not live work.

    * With a stored plan: the row is superseded iff its plan key (``plan_key``,
      else ``normalize_plan_key(title)``) is absent from the current plan.
    * Without one: superseded iff the workflow replanned strictly *after* the
      row went terminal (``events.ts`` > ``tasks.updated_at``, both UTC text
      timestamps so the comparison is chronological). A missing timestamp or
      a tie is treated as NOT superseded, i.e. the pre-fix behaviour (report
      'failed'/'blocked') is kept - the conservative direction.
    """
    if _field(row, "status") not in SUPERSEDEABLE_STATUSES:
        return False
    if plan_keys is not None:
        return row_key(row) not in plan_keys
    if not last_replan:
        return False
    updated = _field(row, "updated_at")
    if not updated:
        return False
    return str(updated) < str(last_replan)


def _in_plan_rows(conn: sqlite3.Connection,
                  workflow_id: str) -> list[dict]:
    """Terminal task rows that belong to the workflow's CURRENT plan.

    The supersede filter of :func:`workflow_outcome` factored out: a row whose
    plan key is absent from ``workflows.plan_json`` (or, with no stored plan,
    that went terminal before the last replan) records work the planner no
    longer wants — it is not *required* work and cannot decide the outcome.
    """
    plan_keys = current_plan_keys(conn, workflow_id)
    last_replan = None if plan_keys is not None else last_replan_ts(conn, workflow_id)
    return [r for r in list_tasks(conn, workflow_id)
            if not is_superseded_row(r, plan_keys, last_replan)]


def workflow_outcome(conn: sqlite3.Connection, workflow_id: str) -> str:
    """'done' all required tasks success | 'failed' any required task failed
    *or cancelled* | 'blocked' any blocked and none failed (stranded work needs
    a human, not a replan) | 'cancelled' (every required task cancelled).

    'done' is reachable only when every required task succeeded (#316): a
    cancelled required task is undelivered work, so a workflow that mixed
    successes with a cancellation used to read 'done' while silently missing
    planned work — it now reads 'failed'. A workflow whose required tasks are
    *all* cancelled was abandoned wholesale, not partially delivered, and
    keeps its own 'cancelled' outcome.

    Supersede-aware (cadfa395 / claudio#58). A terminal ``failed``/``blocked``/
    ``cancelled`` row that is *absent from the workflow's current plan* records
    work the planner no longer wants, so it cannot by itself hold the workflow
    at 'failed'/'blocked'/'cancelled'. ``reconcile_plan`` already cancels such
    rows when a replan runs through it; this is the read-side mirror for rows
    that went terminal *before* that fix landed, for workflows replanned by
    delete-and-reinsert, and for the cancelled rows reconcile_plan itself
    writes. Everything else is unchanged: a failed row that IS in the current
    plan still yields 'failed', and in-plan 'blocked' and 'success' rows keep
    their old rules.
    """
    counts: dict[str, int] = {}
    for r in _in_plan_rows(conn, workflow_id):
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    if counts.get("failed", 0):
        return "failed"
    if counts.get("blocked", 0):
        return "blocked"
    if counts.get("cancelled", 0):
        # #316: a cancelled required task alongside successes is a partial
        # delivery — the workflow failed to deliver everything it planned.
        # Only an all-cancelled workflow reads 'cancelled'.
        if counts.get("success", 0):
            return "failed"
        return "cancelled"
    return "done"


def workflow_failed_tasks(conn: sqlite3.Connection,
                          workflow_id: str) -> list[dict]:
    """The required task rows that make :func:`workflow_outcome` say 'failed'.

    Either every in-plan ``failed`` row, or — when nothing failed but the
    outcome is still 'failed' because a required task was cancelled (#316) —
    every in-plan ``cancelled`` row. Empty for any other outcome. The caller
    (``review_workflow``) uses this to tell a replannable failure apart from
    a cancelled-required-task failure, which is terminal as it stands: a
    replan would resurrect work an operator deliberately cancelled.
    """
    rows = _in_plan_rows(conn, workflow_id)
    failed = [r for r in rows if r["status"] == "failed"]
    if failed:
        return failed
    if any(r["status"] == "success" for r in rows):
        return [r for r in rows if r["status"] == "cancelled"]
    return []


def set_brief_field(conn: sqlite3.Connection, task_id: str,
                    updates: dict[str, Any]) -> None:
    """Patch the stored brief_json (e.g. carry an answer + session_ref on resume)."""
    row = get_task(conn, task_id)
    if row is None:
        return
    brief = json.loads(row["brief_json"])
    brief.update(updates)
    conn.execute("UPDATE tasks SET brief_json=?, updated_at=? WHERE task_id=?",
                 (json.dumps(brief), utcnow_s(), task_id))
