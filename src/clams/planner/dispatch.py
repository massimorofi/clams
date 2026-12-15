"""Dispatch: promote ready tasks and enqueue their bus_publish (§9.5).

Promotion + claim + outbox enqueue happen in ONE transaction, so a crash can
never leave a task 'dispatched' with no queued message (invariant 2: the DB is
truth; the outbox is the only path to Redis).

The workflow's conversation state — session, workspace, checkpoint and capsule —
is stamped onto the brief here, because the executor is bus-only and never reads
the DB. The capsule rides inline only while it fits ``context_max_wire_bytes``;
past that it ships as an opaque ``context_ref`` so an oversized context cannot
blow the wire budget. The one-in-flight-task-per-workflow rule lives in
``repo_tasks.promote_ready`` and is deliberately untouched here.
"""
from __future__ import annotations

import json
import logging
import sqlite3

from .. import contracts, landing
from ..db import (repo_attempts, repo_events, repo_outbox, repo_skills,
                  repo_tasks, repo_workflows)
from ..db.conn import immediate, utcnow_s
from ..gate_retry import summary_only_retry_reason
from . import criteria, dedup, deliverable_scope, premise, retry_dedupe

log = logging.getLogger("clams.dispatch")


def _skill_snapshot(conn, task_id: str, workflow_id: str,
                    phase: str = "dispatch") -> dict:
    """Stamp which skill versions were in force, into task dispatch/result history.

    Post-mortems must attribute an outcome to the artifact that was live *then*,
    not to whatever is current when the report runs. The rows are written beside
    the dispatch (same transaction as the claim) so a task can never be
    dispatched without its skill context being recorded, and a task with no
    active skills records nothing (an empty record is a real answer: "no skill
    was in force").

    Best-effort by construction: a DB that predates migration 015 must still
    dispatch, so a missing table is skipped rather than raised.
    """
    try:
        active = repo_skills.active_skill_versions(conn)
        if active:
            repo_skills.record_task_skills(
                conn, task_id=task_id, workflow_id=workflow_id, phase=phase,
                active=active)
        return active
    except sqlite3.OperationalError as exc:  # pragma: no cover - old schema
        log.warning("skill attribution skipped for %s: %s", task_id, exc)
        return {}


def record_result_skills(conn, task_id: str, workflow_id: str) -> dict:
    """Record the skill set in force when a task's outcome is handled.

    Exposed for the result-ingest path so 'dispatch' and 'result' rows can be
    compared: a difference means the skill changed underneath the task, which is
    exactly the thing a post-mortem should be told about.
    """
    return _skill_snapshot(conn, task_id, workflow_id, phase="result")


def _wf_get(wf, key: str, default=None):
    """``wf[key]`` for a workflows row that may predate a column."""
    if wf is None:
        return default
    try:
        if key not in wf.keys():
            return default
        val = wf[key]
    except (AttributeError, KeyError, IndexError):
        return getattr(wf, key, default)
    return default if val is None else val


def inject_workflow_context(conn, brief: dict, claimed, settings) -> dict:
    """Stamp the workflow's session/workspace/checkpoint/capsule onto ``brief``.

    Whatever the brief already carries wins: a task requeued after a human
    answer holds the ``session_ref`` the question was asked on, and overwriting
    it would silently open a fresh conversation while half the work sits
    uncommitted on disk.
    """
    wf = repo_workflows.get_workflow(conn, claimed["workflow_id"])
    if wf is None:
        return brief
    if not brief.get("session_ref"):
        ref = _wf_get(wf, "session_ref")
        if ref:
            brief["session_ref"] = ref
    if not brief.get("session_gen"):
        brief["session_gen"] = int(_wf_get(wf, "session_gen", 0) or 0)
    if not brief.get("workspace"):
        ws = _wf_get(wf, "workspace_path")
        if ws:
            brief["workspace"] = ws
    if not brief.get("checkpoint_sha"):
        sha = _wf_get(wf, "checkpoint_sha")
        if sha:
            brief["checkpoint_sha"] = sha
    capsule = str(_wf_get(wf, "context_summary", "") or "")
    if capsule.strip():
        from ..commands import ship_capsule
        cap, ref = ship_capsule(
            capsule, getattr(settings, "context_max_wire_bytes", 6144),
            workflow_id=claimed["workflow_id"])
        brief["context_capsule"] = cap
        if ref is not None:
            brief["context_ref"] = ref
    return brief


def _prior_evidence(claimed) -> dict:
    """The gate evidence recorded on the prior attempt's result ({} when
    there is none or it is unreadable)."""
    try:
        res = json.loads(claimed["result_json"] or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(res, dict):
        return {}
    ev = res.get("evidence")
    return ev if isinstance(ev, dict) else res


def build_dispatch_brief(conn, claimed, settings) -> dict:
    """The brief one dispatch carries: stored brief + workflow context."""
    brief = json.loads(claimed["brief_json"])
    # operator-edited executor prompt (if any) rides the dispatch so
    # the bus-only executor never reads the DB; absent -> built-in
    # default in the executor
    from ..prompts import get_override
    override = get_override(conn, "executor_task")
    if override:
        brief["prompt_template"] = override
    brief = inject_workflow_context(conn, brief, claimed, settings)
    # Recorded Learnings: a task that patches existing working code carries
    # only the *validated* learnings whose applicability context matches the
    # task — never a pending lesson, never a lesson earned on unrelated code
    # (clams.prompt.relevant_learnings_block). The executor is bus-only, so
    # the section is rendered here and rides the dispatch (like the prompt
    # override and the capsule); a greenfield task, a store with nothing
    # validated, or nothing that matches this task ships nothing and the
    # prompt is unchanged.
    if not brief.get("learnings_block"):
        from ..prompt import relevant_learnings_block
        block = relevant_learnings_block(conn, brief,
                                         workspace=brief.get("workspace"))
        if block:
            brief["learnings_block"] = block
    # retry work reuse: tell attempt N>1 exactly why attempt N-1 failed the
    # gate, as the capsule's titled *Previous failure* section rather than the
    # bare prior_failure blob, so the agent orients on a heading it recognises
    # (the gate summary is only the fallback for a workflow with no capsule).
    if claimed["attempt"] > 1:
        from ..commands import retry_failure_block
        from .plan import failure_summary
        wf = repo_workflows.get_workflow(conn, claimed["workflow_id"])
        capsule = str(_wf_get(wf, "context_summary", "") or "")
        # cumulative history from task_attempts (#2); falls back to the
        # last-result summary for tasks that predate the attempt table
        fs = repo_attempts.cumulative_retry_summary(conn, claimed["task_id"])
        if not fs:
            fs = failure_summary(claimed["result_json"], claimed["error_log"])
        # #499: a summary-only gate failure is not a code failure — the
        # retry must be told what actually clears it (restate the summary
        # with structured evidence) instead of re-diagnosing code that
        # already passed every required command.
        reason = summary_only_retry_reason(_prior_evidence(claimed))
        if reason:
            fs = f"{reason}\n{fs}" if fs else reason
        block = retry_failure_block(capsule, fs)
        if block:
            brief["prior_failure"] = block
    return brief


def dispatch_ready(conn, bus, settings) -> list[str]:
    """pending->ready (deps) then ready->dispatched + outbox publish."""
    with immediate(conn):
        promoted = repo_tasks.promote_ready(conn)
        for tid in promoted:
            repo_events.append_event(conn, "task", tid, "info", "ready")
        # A promotion can mean a stranded workflow is live again: an operator
        # retry let unblock_stranded revive cascade-blocked dependents.
        # review_workflow returns early for 'blocked', so without this the
        # workflow could never reach done/replan however many tasks then
        # succeeded (claudio#133).
        for wf_id in {repo_tasks.get_task(conn, tid)["workflow_id"]
                      for tid in promoted}:
            wf = repo_workflows.get_workflow(conn, wf_id)
            if wf is not None and wf["status"] == "blocked":
                repo_workflows.set_status(conn, wf_id, "running")
                repo_events.append_event(conn, "workflow", wf_id, "warn",
                                         "reopened: dependents unblocked")
    dispatched: list[str] = []
    # One task in flight per workflow (issue #175): a workflow is sequential —
    # two runners executing tasks of the same workflow concurrently break the
    # plan's dependency ladder and the integration-ref chain. A workflow with
    # a dispatched/running/waiting_input task gets no further dispatch until
    # that task reaches a terminal state.
    inflight = repo_tasks.workflows_with_inflight(conn)
    for row in repo_tasks.by_status(conn, "ready"):
        task_id = row["task_id"]
        if row["workflow_id"] in inflight:
            continue
        # The ready set was read before this loop started, and a gate below can
        # rewrite *another* ready task's brief in the same pass: a #314 merge
        # folds a subsumed task's acceptance into a live sibling that may sit
        # later in this very list. Re-read the row so every gate judges the
        # brief that would actually ship (and a task cancelled or dispatched
        # mid-pass is not gated a second time).
        current = repo_tasks.get_task(conn, task_id)
        if current is None or current["status"] != "ready":
            continue
        row = current
        # Pre-dispatch duplicate gate (#314): a task that repeats a live
        # sibling's work must never reach an executor. An exact duplicate of
        # an earlier sibling (or of already-delivered work) is dropped; a
        # task wholly inside a live sibling is merged into it — the
        # sibling's stored brief absorbs the extra acceptance — and dropped.
        dup = dedup.check_task(conn, row)
        if dup.status == dedup.DROPPED:
            with immediate(conn):
                repo_tasks.transition(conn, task_id, "cancelled",
                                      error_log=dup.reason)
                repo_events.append_event(
                    conn, "task", task_id, "warn",
                    f"duplicate task dropped before dispatch: {dup.reason}")
            continue
        if dup.status == dedup.MERGED:
            with immediate(conn):
                conn.execute(
                    "UPDATE tasks SET brief_json=?, acceptance=?, "
                    "updated_at=? WHERE task_id=?",
                    (json.dumps(dup.merged_brief),
                     dup.merged_brief.get("acceptance", ""), utcnow_s(),
                     dup.other_task_id))
                repo_tasks.transition(conn, task_id, "cancelled",
                                      error_log=dup.reason)
                repo_events.append_event(
                    conn, "task", dup.other_task_id, "info",
                    f"subsumed task merged in: {dup.reason}")
                repo_events.append_event(
                    conn, "task", task_id, "warn",
                    f"subsumed task dropped before dispatch: {dup.reason}")
            continue
        # Pre-dispatch retry dedupe (#502): a retry must not reach an
        # executor while an earlier task for the same GitHub issue is
        # already live or already delivered — two dispatches for one issue
        # is exactly the duplicate this gate exists to prevent. Keyed on the
        # issue number, so reworded objectives cannot slip a duplicate past
        # the text-comparing dedup gate above.
        rd = retry_dedupe.check_task(conn, row)
        if rd.status == retry_dedupe.DROPPED:
            with immediate(conn):
                repo_tasks.transition(conn, task_id, "cancelled",
                                      error_log=rd.reason)
                repo_events.append_event(
                    conn, "task", task_id, "warn",
                    f"duplicate retry for issue #{rd.issue_number} dropped "
                    f"before dispatch: {rd.reason}")
            continue
        # Pre-dispatch acceptance-criteria gate (#313): a spec must declare
        # its language/stack and concrete required outputs before it may
        # reach an executor. A spec missing them, or whose only criterion is
        # generic ("works"), gives the completion gate nothing to verify, so
        # it is rejected here; a declared stack that conflicts with the
        # codebase evidence is flagged as drift.
        wf = repo_workflows.get_workflow(conn, row["workflow_id"])
        ws_path = _wf_get(wf, "workspace_path")
        spec = criteria.check_spec(json.loads(row["brief_json"]), ws_path)
        if spec.status == criteria.REJECTED:
            with immediate(conn):
                repo_tasks.transition(conn, task_id, "blocked",
                                      error_log=spec.reason)
                repo_events.append_event(
                    conn, "task", task_id, "warn",
                    f"acceptance criteria gate rejected task before dispatch: "
                    f"{spec.reason}")
            continue
        if spec.status == criteria.DRIFT:
            with immediate(conn):
                repo_tasks.transition(conn, task_id, "blocked",
                                      error_log=spec.reason)
                repo_events.append_event(
                    conn, "task", task_id, "warn",
                    f"stack drift flagged before dispatch: {spec.reason}")
            continue
        # Pre-dispatch premise gate (#311): resolve the task's file, symbol
        # and consumer references against the workflow's workspace BEFORE the
        # claim, so a task built on a false premise never reaches an
        # executor. Fixable references are corrected into the stored brief;
        # unresolvable ones block the task with the reason recorded on it.
        verdict = premise.check_brief(json.loads(row["brief_json"]),
                                      ws_path)
        if verdict.status == premise.DROPPED:
            with immediate(conn):
                repo_tasks.transition(conn, task_id, "blocked",
                                      error_log=verdict.reason)
                repo_events.append_event(
                    conn, "task", task_id, "warn",
                    f"premise check dropped task before dispatch: "
                    f"{verdict.reason}")
            continue
        if verdict.status == premise.REFRAMED:
            with immediate(conn):
                conn.execute(
                    "UPDATE tasks SET brief_json=?, objective=?, "
                    "acceptance=?, updated_at=? WHERE task_id=?",
                    (json.dumps(verdict.brief), verdict.brief["objective"],
                     verdict.brief["acceptance"], utcnow_s(), task_id))
                repo_events.append_event(
                    conn, "task", task_id, "info",
                    "premise check reframed: "
                    + "; ".join(f"'{o}' -> '{n}'" for o, n in verdict.fixes))
        # Pre-dispatch writable-glob gate (#435): the task's declared writable
        # globs must cover every deliverable its spec requires — the files it
        # must create or modify and the test file it must produce. A
        # deliverable outside every glob cannot be written without leaving
        # scope, so the dispatch is rejected here instead of burning an
        # attempt on an agent that is forbidden from finishing the job.
        scope = deliverable_scope.check_brief(json.loads(row["brief_json"]))
        if scope.status == deliverable_scope.REJECTED:
            with immediate(conn):
                repo_tasks.transition(conn, task_id, "blocked",
                                      error_log=scope.reason)
                repo_events.append_event(
                    conn, "task", task_id, "warn",
                    f"writable-glob gate rejected task before dispatch: "
                    f"{scope.reason}")
            continue
        # File contention warning (#512): if another in-flight workflow's
        # live tasks declare writable globs that could touch the same files,
        # warn the planner *before* this task starts editing — overlapping
        # concurrent edits are the raw material for the merge conflicts the
        # landing track then has to resolve. Warning only, never a block:
        # the merge-time conflict path stays the arbiter.
        try:
            cand_globs = json.loads(row["brief_json"] or "{}").get(
                "writable", [])
        except (TypeError, ValueError):
            cand_globs = []
        if cand_globs:
            with immediate(conn):
                landing.warn_planner_contention(conn, row["workflow_id"],
                                                cand_globs)
        with immediate(conn):
            claimed = repo_tasks.claim_for_dispatch(conn, task_id,
                                                    settings.lease_dispatch_s)
            if claimed is None:
                continue
            inflight.add(row["workflow_id"])
            brief = build_dispatch_brief(conn, claimed, settings)
            msg = contracts.TaskDispatch(
                task_id=task_id, workflow_id=claimed["workflow_id"],
                attempt=claimed["attempt"], lease_token=claimed["lease_token"],
                brief=contracts.Brief(**brief))
            # lease_token is unique per dispatch: without it, a retry that
            # resets attempt numbering would dedup against the original
            # publish and the task would never reach the executor.
            repo_outbox.enqueue(
                conn, "bus_publish",
                {"stream": settings.stream_tasks,
                 "msg": json.loads(contracts.dump_message(msg))},
                idempotency_key=f"dispatch:{task_id}:{claimed['attempt']}"
                                f":{claimed['lease_token'][:12]}")
            repo_events.append_event(conn, "task", task_id, "info",
                                     f"dispatched attempt {claimed['attempt']}")
            # skill attribution, in the same transaction as the claim: the
            # dispatch and the record of what was live are one atomic fact
            active = _skill_snapshot(conn, task_id, claimed["workflow_id"])
            if active:
                repo_events.append_event(
                    conn, "task", task_id, "info",
                    "skills live: " + ",".join(
                        f"{k}@{v['version']}" for k, v in sorted(active.items())))
        dispatched.append(task_id)
    return dispatched


def rebuild_dispatch(conn, bus, settings) -> list[str]:
    """Invariant 2 recovery: re-enqueue dispatched/ready tasks after Redis loss.

    Called at planner start-up: any task stuck in 'ready' or 'dispatched' with
    an expired lease gets a fresh dispatch message (new attempt on re-claim).
    """
    return dispatch_ready(conn, bus, settings)
