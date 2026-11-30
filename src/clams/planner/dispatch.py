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

from .. import contracts
from ..db import repo_events, repo_outbox, repo_tasks, repo_workflows
from ..db.conn import immediate

log = logging.getLogger("clams.dispatch")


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
    # retry work reuse: tell attempt N>1 exactly why attempt N-1 failed the
    # gate, as the capsule's titled *Previous failure* section rather than the
    # bare prior_failure blob, so the agent orients on a heading it recognises
    # (the gate summary is only the fallback for a workflow with no capsule).
    if claimed["attempt"] > 1:
        from ..commands import retry_failure_block
        from .plan import failure_summary
        wf = repo_workflows.get_workflow(conn, claimed["workflow_id"])
        capsule = str(_wf_get(wf, "context_summary", "") or "")
        block = retry_failure_block(
            capsule, failure_summary(claimed["result_json"],
                                     claimed["error_log"]))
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
    for row in repo_tasks.by_status(conn, "ready"):
        task_id = row["task_id"]
        with immediate(conn):
            claimed = repo_tasks.claim_for_dispatch(conn, task_id,
                                                    settings.lease_dispatch_s)
            if claimed is None:
                continue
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
        dispatched.append(task_id)
    return dispatched


def rebuild_dispatch(conn, bus, settings) -> list[str]:
    """Invariant 2 recovery: re-enqueue dispatched/ready tasks after Redis loss.

    Called at planner start-up: any task stuck in 'ready' or 'dispatched' with
    an expired lease gets a fresh dispatch message (new attempt on re-claim).
    """
    return dispatch_ready(conn, bus, settings)
