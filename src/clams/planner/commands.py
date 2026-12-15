"""Command drain — the API's writes reach the planner only through here (§9.1)."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from ..db import (repo_commands, repo_events, repo_outbox, repo_projects,
                  repo_questions, repo_runtime, repo_tasks, repo_workflows)
from ..db import repo_handoffs, repo_progress
from ..handoffs import Handoff, WorkerProgress
from ..db.conn import immediate
from . import cancellation, reconcile

log = logging.getLogger("clams.commands")

TERMINAL_TASK = {"success", "failed", "cancelled"}

# https://github.com/users/<owner>/projects/<n> | /organizations/<owner>/... | <owner>/...
_BOARD_URL_RE = re.compile(
    r"github\.com/(?:users/|organizations/|orgs/)?([^/]+)/projects/(\d+)")


def drain_commands(conn, *, adhoc_handler=None, gh_client=None,
                   claudio_e=None) -> int:
    """Apply all new commands. Returns count applied. claudio_e (if given)
    enables cooperative cancellation of in-flight agent runs."""
    rows = repo_commands.fetch_new(conn)
    n = 0
    for row in rows:
        try:
            with immediate(conn):
                result = _apply(conn, row, adhoc_handler=adhoc_handler,
                                gh_client=gh_client, claudio_e=claudio_e)
            repo_commands.mark(conn, row["command_id"], "applied", result)
            n += 1
        except Exception as exc:  # noqa: BLE001
            repo_commands.mark(conn, row["command_id"], "rejected",
                               {"error": str(exc)[:500]})
            log.warning("command %s (%s) rejected: %s",
                        row["command_id"], row["kind"], exc)
    return n


def _apply(conn, row, *, adhoc_handler=None, gh_client=None,
           claudio_e=None) -> dict[str, Any]:
    kind = row["kind"]
    target = row["target"]
    payload = json.loads(row["payload"]) if row["payload"] else {}
    issuer = row["issued_by"]

    if kind == "pause":
        repo_runtime.pause(conn, "operator")
        repo_events.append_event(conn, "system", "runtime", "info",
                                 f"paused by {issuer}")
        return {"paused": True}

    if kind == "resume":
        ok = repo_runtime.resume(conn, "operator")
        repo_events.append_event(conn, "system", "runtime", "info",
                                 f"resumed by {issuer}")
        return {"resumed": ok}

    if kind == "cancel":
        return _cancel(conn, target, payload, issuer, claudio_e=claudio_e)

    if kind == "replan":
        wf = repo_workflows.get_workflow(conn, target or "")
        if wf is None:
            raise ValueError(f"unknown workflow {target}")
        # 'blocked' stays replannable on purpose: that is exactly the state a
        # workflow reaches when the automated budget ran out
        # (review.review_workflow -> 'blocked: replans exhausted'), and an
        # operator replan is how a human hands it a fresh budget.
        if wf["status"] not in ("failed", "blocked", "review", "running"):
            raise ValueError(f"workflow {target} not replannable from {wf['status']}")
        # Operator override: start from a full budget. Without the reset the
        # counter is still at max_replans, so the first poisoned outcome after
        # this replan re-triggers the replan path and blocks immediately with
        # 'replans exhausted'. Automated/planner-issued replans keep
        # incrementing the counter in review.review_workflow (bump_replans).
        prev_replans = repo_workflows.reset_replan_budget(
            conn, wf["workflow_id"], reason=f"operator_replan by {issuer}")
        # The replan request hands the Planner's block suggestion back
        # alongside the replan message: refreshing the stored column from the
        # payload keeps the advice the operator saw at the block with the
        # replan, and plan_workflow appends it to the replan context sent to
        # the Planner (plan._planner_context). A payload without a suggestion
        # leaves whatever the block transition stored untouched.
        suggestion = str(payload.get("planner_suggestion") or "").strip()
        if suggestion:
            repo_workflows.set_planner_suggestion(conn, wf["workflow_id"],
                                                  suggestion)
        message = str(payload.get("message") or "").strip()
        repo_workflows.set_status(conn, wf["workflow_id"], "planning")
        repo_events.append_event(conn, "workflow", wf["workflow_id"], "info",
                                 f"replan requested by {issuer}"
                                 + (f": {message[:200]}" if message else ""))
        return {"workflow": wf["workflow_id"], "status": "planning",
                "replan_budget_reset": prev_replans}

    if kind == "retry":
        task = repo_tasks.get_task(conn, target or "")
        if task is None:
            raise ValueError(f"unknown task {target}")
        if task["status"] not in ("failed", "blocked"):
            raise ValueError(
                f"task {target} is {task['status']}, not failed/blocked")
        # operator override: re-open a failed task with a fresh attempt budget
        conn.execute(
            "UPDATE tasks SET status='ready', attempt=0, lease_token=NULL, "
            "lease_expires_at=NULL, executor_id=NULL, updated_at=CURRENT_TIMESTAMP "
            "WHERE task_id=?", (task["task_id"],))
        repo_events.append_event(conn, "task", task["task_id"], "info",
                                 f"retried by {issuer}")
        # A retry re-opens the workflow it came from. review_workflow returns
        # early for 'blocked', so without this the workflow could never reach
        # done/replan again even after every task succeeded.
        wf = repo_workflows.get_workflow(conn, task["workflow_id"])
        if wf is not None and wf["status"] == "blocked":
            repo_workflows.set_status(conn, wf["workflow_id"], "running")
            repo_events.append_event(conn, "workflow", wf["workflow_id"],
                                     "info", f"reopened by retry from {issuer}")
        return {"task": task["task_id"], "status": "ready"}

    if kind == "answer":
        qid = payload.get("question_id")
        answer = payload.get("answer", "")
        q = conn.execute("SELECT * FROM questions WHERE question_id=?",
                         (qid,)).fetchone()
        if q is None:
            raise ValueError(f"unknown question {qid}")
        if not repo_questions.answer(conn, qid, answer, issuer):
            raise ValueError(f"question {qid} not open")
        task = repo_tasks.get_task(conn, q["task_id"])
        if task and task["status"] == "waiting_input":
            repo_tasks.set_brief_field(
                conn, task["task_id"],
                {"answer": answer,
                 "session_ref": task["session_ref"] or None})
            repo_tasks.transition(conn, task["task_id"], "ready")
        repo_events.append_event(conn, "question", str(qid), "info",
                                 f"answered by {issuer}")
        return {"question": qid, "task": q["task_id"]}

    if kind == "adhoc":
        goal = payload.get("goal", "").strip()
        if not goal:
            raise ValueError("adhoc command needs payload.goal")
        repo = payload.get("repo") or "adhoc/local"
        pid = repo_projects.upsert_project(conn, repo)
        wf = repo_workflows.create_workflow(conn, pid, "adhoc", goal)
        repo_events.append_event(conn, "workflow", wf, "info",
                                 f"adhoc workflow created by {issuer}")
        if adhoc_handler:
            adhoc_handler(conn, wf)
        return {"workflow": wf}

    if kind == "config_patch":
        return _config_patch(conn, payload, issuer, gh_client=gh_client)

    if kind == "settings_patch":
        return _settings_patch(conn, payload, issuer)

    if kind == "prompt_patch":
        return _prompt_patch(conn, payload, issuer)

    if kind == "apply_plan":
        return _apply_plan(conn, payload, issuer, target)

    if kind == "recover":
        return _recover(conn, target, issuer, gh_client=gh_client)

    if kind == "integrate":
        return _integrate(conn, target, issuer, row["command_id"],
                          payload=payload)

    if kind == "dispose_handoff":
        return _dispose_handoff(conn, payload, issuer, target)

    if kind == "github_event":
        return _github_event(conn, payload)

    if kind == "file_improvements":
        from .improvements_command import file_improvements
        return file_improvements(conn, payload, issuer)

    raise ValueError(f"unhandled command kind {kind}")


def _recover(conn, target: Optional[str], issuer: str,
             *, gh_client=None) -> dict[str, Any]:
    """Recovery sweep on a workflow that stalled (``recover`` command).

    A blocked/failed workflow can leave two kinds of open sub-issue behind:

    ``orphan``        still open on GitHub, no task owns it any more (a replan
                      dropped the task, or the projection half-completed).
                      Closed with a "superseded by recovery" comment.
    ``stale success`` still open although its task reached ``success`` — created
                      before auto-close-on-success existed. Closed with the
                      standard "Task succeeded" comment.

    Both go out as ``gh_close`` outbox rows, so the relay stays the only path to
    GitHub (invariant 3) and a re-run dedups on the idempotency key.

    After the sweep the plan tail is rebuilt from the surviving task rows and
    pushed through the identity-preserving reconciler (nothing is ever deleted,
    and it runs even when there is nothing left to re-plan, so "identity
    preserved" is proven on every recover), and the workflow is moved to
    ``planning`` so the planner loop picks the replan up: that hand-back is the
    retry-from-the-last-successful-step.

    Re-running ``recover`` on a workflow that is already ``planning``/``running``
    with empty sweeps is a no-op: one ``recovery: nothing to recover`` event and
    zero writes (no outbox row, no task row, no status change).

    Deliberately *not* done here: deleting task rows, and anything that touches
    a git branch.
    """
    from . import recovery

    wf = repo_workflows.get_workflow(conn, target or "")
    if wf is None:
        raise ValueError(f"unknown workflow {target}")

    wf_id = wf["workflow_id"]
    status = wf["status"]
    # read-only classification first: it decides both the sweeps and whether a
    # re-run on an already-recovered workflow is a no-op.
    plan = recovery.plan_recovery(conn, wf_id, gh_client)

    if status not in ("blocked", "failed"):
        # Idempotent re-run. A workflow already handed back to the planner
        # ('planning'/'running') whose sweeps come back empty has nothing left
        # for recovery to do: it gets one noop line on the timeline and zero
        # writes, instead of a rejected command.
        if status in ("planning", "running") and plan["noop"]:
            repo_events.append_event(
                conn, "workflow", wf_id, "info",
                f"recovery: nothing to recover by {issuer}",
                {"noop": True, "orphan_count": 0, "stale_success_count": 0,
                 "outbox_rows": 0, "status": status})
            log.info("recovery on %s by %s: nothing to recover", wf_id, issuer)
            return {"workflow": wf_id, "noop": True, "orphan_count": 0,
                    "stale_success_count": 0, "outbox_rows": 0,
                    "status": status}
        raise ValueError(f"workflow {target} is {status}, not blocked/failed")

    repo_name = recovery.workflow_repo(conn, wf_id)

    orphans_closed: list[int] = []
    stale_closed: list[int] = []
    outbox_rows = 0

    if plan["noop"]:
        # Idempotent path: both sweeps are empty, so recovery must queue
        # *nothing*. A re-run on an already-swept workflow therefore adds zero
        # outbox rows and says so on the timeline instead of staying silent.
        repo_events.append_event(
            conn, "workflow", wf_id, "info",
            f"nothing to recover by {issuer}",
            {"orphans_closed": [], "stale_success_closed": [],
             "orphan_count": 0, "stale_success_count": 0, "outbox_rows": 0})
    else:
        for sub in plan["orphans"]:
            number = sub.get("number")
            if not number:
                continue
            if recovery.enqueue_close(
                    conn, repo=repo_name, number=number,
                    comment=recovery.SUPERSEDED_COMMENT, reason="superseded",
                    idempotency_key=f"gh:gh_close:{wf_id}:{number}:orphan"):
                outbox_rows += 1
            orphans_closed.append(int(number))

        for sub in plan["stale_success"]:
            number = sub.get("number")
            if not number:
                continue
            if recovery.enqueue_close(
                    conn, repo=repo_name, number=number,
                    comment=recovery.SUCCESS_CLOSE_COMMENT,
                    reason="stale_success",
                    idempotency_key=f"gh:gh_close:{wf_id}:{number}:stale_success"):
                outbox_rows += 1
            stale_closed.append(int(number))

    # plan-tail rebuild: recovery has no LLM plan, so it reconciles the plan
    # back from the task rows that still represent work. Matching is by
    # plan_key, so task_id / gh_issue_number / status survive and no row is
    # deleted; the ladder is re-numbered 1..N and dangling deps are dropped.
    tail = recovery.plan_tail(conn, wf_id)
    # Always push the tail through the reconciler, even when it is empty: that
    # is what proves identity preservation on every recover, not only the ones
    # that happened to have work left to re-plan.
    recon = reconcile.apply_replanned_plan(conn, wf_id, tail, actor=issuer)

    # hand the workflow back to the planner: 'planning' is what the loop picks up
    repo_workflows.set_status(conn, wf_id, "planning")
    repo_events.append_event(conn, "workflow", wf_id, "info",
                             f"replan requested by {issuer}")

    data = {
        "orphans_closed": orphans_closed,
        "stale_success_closed": stale_closed,
        "orphan_count": plan["orphan_count"],
        "stale_success_count": plan["stale_success_count"],
        "preserved_success": list(plan.get("preserved_success") or []),
        "outbox_rows": outbox_rows,
        "noop": bool(plan["noop"]),
        "tasks_created": recon["created_count"],
        "tasks_reused": recon["reused_count"],
        "tasks_cancelled": recon["cancelled_count"],
        # the WorkflowIntegrated-style summary line
        "tasks_preserved": len(recovery.success_task_ids(conn, wf_id)),
        "replanned": len(tail),
        "status": "planning",
    }
    repo_events.append_event(
        conn, "workflow", wf_id, "info",
        f"workflow recovered: {wf_id} by {issuer} \u2014 closed "
        f"{len(orphans_closed)} orphan(s), {len(stale_closed)} stale-success "
        f"sub-issue(s), replanned {len(tail)} task(s)", data)
    log.info("recovery on %s by %s: %d orphan(s), %d stale-success "
             "sub-issue(s), %d task(s) replanned", wf_id, issuer,
             len(orphans_closed), len(stale_closed), len(tail))

    return {
        "workflow": wf_id,
        "status": "planning",
        "orphans_closed": orphans_closed,
        "stale_success_closed": stale_closed,
        "orphan_count": plan["orphan_count"],
        "stale_success_count": plan["stale_success_count"],
        "tasks_created": recon["created_count"],
        "tasks_reused": recon["reused_count"],
        "tasks_cancelled": recon["cancelled_count"],
        "tasks_preserved": data["tasks_preserved"],
        "replanned": data["replanned"],
        "outbox_rows": outbox_rows,
        "noop": bool(plan["noop"]),
    }


def _integrate(conn, target: Optional[str], issuer: str,
               command_id: int, *, payload: Optional[dict] = None
               ) -> dict[str, Any]:
    """Re-ask the executor to merge a done workflow onto its base branch.

    The automatic integration on 'done' is best-effort by design: a conflict
    with a main that moved under the workflow is acked, alerted and never
    retried — so after a human resolves the drift there was no way to make
    Clams land the work short of doing the merge by hand. This command is
    that way: it enqueues the same ``WorkflowIntegrate`` request the done
    path enqueues, keyed on this command's id because the automatic
    idempotency key was spent when the first request was sent.

    ``payload["agent"]`` (the CLI's ``--agent``) is the answer to a merge
    conflict question: instead of re-asking for the same merge that just
    conflicted, it creates a resolution workflow whose agent performs the
    merge and resolves the conflicts as gate-checked task work.

    Only 'needs_landing' workflows qualify: gate-green work waiting on its
    merge, the state this command exists to recover. 'done' is strictly
    terminal — it means green with nothing produced, so there is nothing to
    land; the legacy repair path that once re-integrated pre-landing-states
    'done' workflows was retired on 2026-12-15 once the backfill of those
    records completed. Merging anything else onto the base branch is a human
    call that belongs in git, not in a control command.
    """
    from ..config import get_settings
    from .review import enqueue_conflict_resolution, enqueue_integration

    wf = repo_workflows.get_workflow(conn, target or "")
    if wf is None:
        raise ValueError(f"unknown workflow {target}")
    if wf["status"] != "needs_landing":
        raise ValueError(f"workflow {target} is {wf['status']}, not "
                         "needs_landing")
    if (payload or {}).get("agent"):
        wf2 = enqueue_conflict_resolution(conn, wf["workflow_id"], wf,
                                          get_settings())
        if wf2 is None:
            raise ValueError(f"workflow {target} has no resolvable repo")
        repo_events.append_event(
            conn, "workflow", wf["workflow_id"], "info",
            f"agent conflict resolution requested by {issuer}")
        return {"workflow": wf["workflow_id"], "resolution_workflow": wf2}
    enqueue_integration(conn, wf["workflow_id"], wf, get_settings(),
                        key_suffix=f":manual:{command_id}")
    repo_events.append_event(conn, "workflow", wf["workflow_id"], "info",
                             f"integration re-requested by {issuer}")
    return {"workflow": wf["workflow_id"], "enqueued": True}


def _github_event(conn, payload: dict) -> dict:
    """Consume one normalized GitHub delivery (the planner side of intake).

    Correlation, classification and routing all live in
    ``clams.planner.github_feedback``; this is only the inbox adapter. The
    verdict is stored on the command row so an operator can see what happened.
    """
    from . import github_feedback
    return github_feedback.handle_command(conn, payload)


def _settings_patch(conn, payload: dict, issuer: str) -> dict:
    """Runtime tuning of planner-side execution-flow settings.

    Overrides persist in runtime_state and are re-applied by the planner loop
    at the start of every cycle, so they survive restarts. Env/infra settings
    (paths, URLs, tokens) are intentionally not editable here.
    """
    from ..db.conn import get_runtime_state, set_runtime_state
    from ..config import EDITABLE_SETTINGS, coerce_setting
    patch = payload.get("settings") or {}
    if not isinstance(patch, dict) or not patch:
        raise ValueError("settings_patch needs payload.settings {name: value}")
    unknown = [k for k in patch if k not in EDITABLE_SETTINGS]
    if unknown:
        raise ValueError(f"not editable at runtime: {', '.join(unknown)}")
    merged = json.loads(get_runtime_state(conn, "settings_overrides") or "{}")
    applied = {}
    for k, v in patch.items():
        merged[k] = coerce_setting(k, v)
        applied[k] = merged[k]
    set_runtime_state(conn, "settings_overrides", json.dumps(merged))
    repo_events.append_event(conn, "system", "settings", "info",
                             f"settings_patch by {issuer}: "
                             + ", ".join(f"{k}={v}" for k, v in applied.items()))
    return {"applied": applied, "overrides": merged}


def _prompt_patch(conn, payload: dict, issuer: str) -> dict:
    """Install (or reset) an operator prompt template.

    Overrides persist in runtime_state and are read at every render, so they
    take effect from the next planning call / dispatch onward. An empty or
    null template resets that prompt to the built-in default.
    """
    from .. import prompts
    name = payload.get("name")
    if not isinstance(name, str) or name not in prompts.PROMPTS:
        raise ValueError(f"prompt_patch needs payload.name in "
                         f"{', '.join(prompts.PROMPTS)}")
    template = payload.get("template")
    if template is not None and not isinstance(template, str):
        raise ValueError("prompt_patch payload.template must be a string or null")
    error = prompts.validate(name, template)
    if error:
        raise ValueError(error)
    merged = prompts.set_override(conn, name, template)
    action = "reset to default" if not template else "updated"
    repo_events.append_event(conn, "system", "prompts", "info",
                             f"prompt_patch by {issuer}: {name} {action}")
    return {"name": name, "action": action,
            "overridden": sorted(merged.keys())}


def _apply_plan(conn, payload: dict, issuer: str,
                target: Optional[str]) -> dict:
    """Install an operator-approved plan directly — no LLM call.

    Closes the loop for plans authored by the planner agent (or by hand):
    the plan must pass the exact validation LLM plans go through, then the
    swap mirrors plan_workflow: the new plan is reconciled into the existing
    task set atomically (no deletes, task identity preserved). NOTE:
    runs inside drain_commands' BEGIN IMMEDIATE — must not open its own.
    """
    from .. import contracts
    from ..config import MAX_PLAN_TASKS, get_settings
    from .plan import build_brief

    wf_id = payload.get("workflow_id") or target or ""
    wf = repo_workflows.get_workflow(conn, wf_id)
    if wf is None:
        raise ValueError(f"unknown workflow {wf_id}")
    if wf["status"] not in ("failed", "blocked", "review", "running"):
        raise ValueError(f"workflow {wf_id} not replannable from {wf['status']}")
    raw = payload.get("plan")
    if not isinstance(raw, dict):
        raise ValueError("apply_plan needs payload.plan {tasks: [...]}")
    s = get_settings()
    try:
        plan = contracts.Plan.model_validate(raw)
        contracts.validate_plan(
            plan, max_tasks=min(s.max_plan_tasks, MAX_PLAN_TASKS))
    except Exception as exc:  # noqa: BLE001 - surfaced as command rejection
        raise ValueError(f"invalid plan: {str(exc)[:300]}") from exc
    row = conn.execute("SELECT repo FROM projects WHERE project_id=?",
                       (wf["project_id"],)).fetchone()
    repo = row["repo"] if row else "unknown/repo"
    base_ref = "main"
    for p in s.load_projects_yaml().get("projects", []):
        if p.get("repo") == repo:
            base_ref = p.get("base_ref", "main")
            break
    # Reconcile, never delete: the old task set is superseded in place so a
    # re-planned title keeps its task_id (and its GitHub sub-issue). The
    # sequence_index ladder is assigned by reconcile, which keeps
    # UNIQUE(workflow_id, sequence_index) intact across the swap.
    planned = [{**pt.model_dump(),
                "brief": build_brief(pt, repo, base_ref, s),
                "max_attempts": s.max_attempts}
               for pt in plan.tasks]
    # NOTE: tasks must NOT inherit the workflow's gh_issue_number —
    # project_tasks_created skips tasks that already carry one, so stamping
    # the parent here silently disabled sub-issue creation. Each task gets its
    # own sub-issue number via the outbox callback.
    res = reconcile.apply_replanned_plan(conn, wf_id, planned, actor=issuer)
    # same revival the planner's replan paths make (plan.py): a re-proposed
    # title that previously failed keeps its task_id but must return to the
    # queue, or set_plan flips the workflow to 'running' around a terminal
    # row that is never dispatched and the budget burns with zero execution
    from .plan import _revive_reused
    _revive_reused(conn, res)
    repo_workflows.set_plan(conn, wf_id, plan.model_dump(), status="running")
    log.info("apply_plan on %s by %s: %d tasks", wf_id, issuer, len(plan.tasks))
    return {"workflow": wf_id, "tasks": len(plan.tasks),
            "replaced": res["cancelled_count"],
            "reused": res["reused_count"], "created": res["created_count"],
            "cancelled": res["cancelled_count"]}


def _stop_agent_run(claudio_e, session_ref: str) -> bool:
    """Best-effort: ask Claudio to abort the session's in-flight run so the
    agent actually stops instead of burning turns until its chat call ends.
    The DB cancel already fenced the task; this is the courtesy stop."""
    if claudio_e is None or not session_ref:
        return False
    run_id = claudio_e.active_run(session_ref)
    return bool(run_id) and claudio_e.cancel(run_id)


def _purge_queue(conn, task) -> None:
    """Remove a cancelled task's queued dispatch message from clams:tasks.

    The relay executes the XACK+XDEL through the outbox (invariant 3: the
    outbox is the only path to Redis), so the purge is crash-safe and
    idempotent. Without it a dispatch message outlives its task and a runner
    later executes work for a cancelled workflow — the DB fence rejects the
    result, but the session already burned LLM (live finding 2026-11-28:
    workflow cancelled 19:07, its task picked up from the queue at 20:54).
    """
    if not task["dispatch_msg_id"]:
        return
    from ..config import get_settings
    s = get_settings()
    repo_outbox.enqueue(
        conn, "bus_purge",
        {"stream": s.stream_tasks, "group": s.group_executors,
         "msg_id": task["dispatch_msg_id"]},
        idempotency_key=f"purge:{task['task_id']}:{task['attempt']}")
    conn.execute("UPDATE tasks SET dispatch_msg_id=NULL WHERE task_id=?",
                 (task["task_id"],))


def _notify_carryover(conn, task) -> None:
    """Tell the runner a running task was cancelled so it can capture that
    task's partial diff for its successor (cancellation carryover).

    The runner owns the worktrees; the planner only knows the task row. This
    publishes a ``task.cancel`` message carrying the repo + workflow scope
    the runner needs to locate the tree and file the patch under the right
    workflow. Enqueued through the outbox (invariant 3: the outbox is the
    only path to Redis), idempotent per task attempt so a command replay
    cannot double-publish. Best-effort: a task with no repo in its brief is
    skipped — there is no tree to capture."""
    try:
        brief = json.loads(task["brief_json"] or "{}")
    except (TypeError, ValueError):
        brief = {}
    repo = str(brief.get("repo") or "").strip()
    if not repo:
        return
    from .. import contracts
    from ..config import get_settings
    s = get_settings()
    msg = contracts.TaskCancel(
        task_id=task["task_id"], attempt=int(task["attempt"] or 1),
        lease_token=str(task["lease_token"] or ""),
        workflow_id=str(task["workflow_id"]), repo=repo)
    repo_outbox.enqueue(
        conn, "bus_publish",
        {"stream": s.stream_tasks,
         "msg": json.loads(contracts.dump_message(msg))},
        idempotency_key=f"cancel:{task['task_id']}:{task['attempt']}")


def _cancel(conn, target: Optional[str], payload: dict, issuer: str,
            *, claudio_e=None) -> dict:
    if not target:
        raise ValueError("cancel needs a target (workflow or task id)")
    # #416: the reason is captured here, at the point of cancellation, and
    # travels into every event this command writes (data key
    # ``cancellation_reason``) so the postmortem can state *why*, not just
    # *that* the work was cancelled.
    reason = cancellation.extract_cancellation_reason(payload, issuer=issuer)
    task = repo_tasks.get_task(conn, target)
    if task is not None:
        if task["status"] in TERMINAL_TASK:
            raise ValueError(f"task {target} already {task['status']}")
        was_running = task["status"] == "running"
        # #417: reconcile against gate evidence before recording cancelled —
        # a task whose gates actually passed is recorded success, not
        # cancelled, and its dependents keep waiting on delivered work.
        final = cancellation.reconcile_before_cancel(
            conn, target, reason=reason, actor=issuer)
        if final == "success":
            if was_running and _stop_agent_run(claudio_e,
                                               task["session_ref"]):
                repo_events.append_event(conn, "task", target, "info",
                                         "claudio run cancelled")
            return {"task": target, "status": "success",
                    "cancellation_reason": reason,
                    "reconciled_by": "gate_evidence"}
        repo_questions.cancel_open_for_task(conn, target)
        _purge_queue(conn, task)
        if was_running:
            # a running task may hold uncommitted work its successor should
            # inherit — tell the runner to capture it (cancellation carryover)
            _notify_carryover(conn, task)
        if was_running and _stop_agent_run(claudio_e, task["session_ref"]):
            repo_events.append_event(conn, "task", target, "info",
                                     "claudio run cancelled")
        # a cancelled task strands its dependents just like a failure; the
        # loop's sweep reviews the workflow once all tasks are terminal
        from .review import strand_dependents
        strand_dependents(conn, task["workflow_id"])
        return {"task": target, "status": "cancelled",
                "cancellation_reason": reason}
    wf = repo_workflows.get_workflow(conn, target)
    if wf is None:
        raise ValueError(f"unknown cancel target {target}")
    stopped = 0
    rescued = 0
    for t in repo_tasks.list_tasks(conn, target):
        if t["status"] not in TERMINAL_TASK:
            was_running = t["status"] == "running"
            final = cancellation.reconcile_before_cancel(
                conn, t["task_id"], reason=reason, actor=issuer)
            if final == "success":
                rescued += 1
            _purge_queue(conn, t)
            if was_running and final != "success":
                _notify_carryover(conn, t)
            if was_running and _stop_agent_run(claudio_e, t["session_ref"]):
                stopped += 1
    repo_workflows.set_status(conn, target, "cancelled")
    repo_events.append_event(
        conn, "workflow", target, "info",
        f"cancelled by {issuer}: {reason}"
        + (f" ({stopped} running agent run(s) stopped)" if stopped else "")
        + (f"; {rescued} task(s) kept as success on gate evidence"
           if rescued else ""),
        {"cancellation_reason": reason, "cancelled_by": issuer,
         "tasks_rescued_by_gate_evidence": rescued})
    return {"workflow": target, "status": "cancelled",
            "cancellation_reason": reason,
            "agent_runs_stopped": stopped,
            "tasks_rescued_by_gate_evidence": rescued}


def _resolve_board(gh_client, board_url: str) -> dict:
    """Turn a Projects V2 board URL into stored node IDs.

    Returns a dict with gh_project_node_id / status_field_id / ready_option_id.
    Raises ValueError with an operator-readable reason on any failure.
    """
    if gh_client is None:
        raise ValueError("gh_board_url needs a configured GitHub client "
                         "(CLAMS_GITHUB_TOKEN)")
    m = _BOARD_URL_RE.search(str(board_url))
    if not m:
        raise ValueError(f"cannot parse board URL {board_url!r} "
                         "(expected github.com/users/<owner>/projects/<n>)")
    owner, number = m.group(1), int(m.group(2))
    try:
        info = gh_client.resolve_project(owner, number)
    except Exception as exc:  # noqa: BLE001 — raw GraphQL/HTTP dumps are noise
        raise ValueError(
            f"could not resolve board {owner}/projects/{number} — is it a "
            "user board, and does the GitHub token have the 'project' scope? "
            f"({str(exc)[:120]})") from exc
    if info is None:
        raise ValueError(
            f"board {owner}/projects/{number} not found — user boards only, "
            "and the token needs the 'project' scope")
    options = info.get("options", {})
    if "Ready" not in options:
        raise ValueError(f"board {owner}/projects/{number} has no 'Ready' "
                         f"Status option (has: {sorted(options)})")
    return {"gh_project_node_id": info["node_id"],
            "status_field_id": info["status_field_id"],
            "ready_option_id": options["Ready"]}


def _config_patch(conn, payload: dict, issuer: str,
                  gh_client=None) -> dict:
    """Register/remove projects. Every registration is validated against
    GitHub (repo reachable with the Clams token, node id resolves to a
    ProjectV2, Status field carries the expected options) *before* any DB
    write: a rejected patch leaves the projects table untouched. The
    validator lives in clams.project_registration and is the single write
    path (register_project) for GitHub project registration."""
    from ..project_registration import (register_project,
                                        supports_registration_validation,
                                        validate_project_registration)
    projects = payload.get("projects")
    if not isinstance(projects, list):
        raise ValueError("config_patch needs projects: [...]")
    # pass 1 — resolve + validate everything (read-only; no DB writes here)
    prepared = []
    for p in projects:
        repo = p.get("repo")
        if not repo or "/" not in repo:
            raise ValueError(f"bad project repo {repo!r}")
        if p.get("gh_board_url") and not p.get("gh_project_node_id"):
            p = {**p, **_resolve_board(gh_client, p["gh_board_url"])}
        if not p.get("remove"):
            node_id = p.get("gh_project_node_id")
            if not node_id and supports_registration_validation(gh_client):
                # toggling an already-registered project keeps its stored
                # board binding; a brand-new one must declare one
                existing = repo_projects.get_project(conn, repo)
                node_id = existing["gh_project_node_id"] if existing else None
            validate_project_registration(gh_client, repo, node_id)
        prepared.append((repo, p))
    # pass 2 — all checks passed; apply the writes
    applied, removed = [], []
    for repo, p in prepared:
        if p.get("remove"):
            existing = repo_projects.get_project(conn, repo)
            if existing is None:
                raise ValueError(f"project {repo!r} is not registered")
            n = repo_workflows.count_for_project(conn, existing["project_id"])
            if n:
                raise ValueError(
                    f"{repo} has {n} workflow(s) — cancel them before removing")
            repo_projects.delete_project(conn, repo)
            removed.append(repo)
            continue
        register_project(
            conn, repo, gh=gh_client,
            gh_project_node_id=p.get("gh_project_node_id"),
            status_field_id=p.get("status_field_id"),
            ready_option_id=p.get("ready_option_id"),
            enabled=bool(p.get("enabled", True)))
        applied.append(repo)
    repo_events.append_event(conn, "system", "config", "info",
                             f"config_patch by {issuer}: "
                             f"applied={applied} removed={removed}")
    return {"projects": applied, "removed": removed}


# ------------------------------------------------------------- handoffs
def _dispose_handoff(conn, payload: dict, issuer: str,
                     target: Optional[str]) -> dict:
    """Operator disposition of a worker handoff (open -> acknowledged -> ...).

    The API never touches the handoffs table: it enqueues this command and the
    planner (the only domain-state writer) applies the transition. Idempotent:
    re-running the same disposition is a no-op, so a replayed command cannot
    corrupt the history. A handoff that asked for a scope change is *answered*
    here; the task brief is never edited by this path.
    """
    hid = payload.get("handoff_id")
    if hid is None and target is not None:
        try:
            hid = int(target)
        except (TypeError, ValueError):
            raise ValueError("dispose_handoff needs payload.handoff_id")
    if hid is None:
        raise ValueError("dispose_handoff needs payload.handoff_id")
    try:
        hid = int(hid)
    except (TypeError, ValueError):
        raise ValueError(f"bad handoff id {hid!r}")
    to_status = payload.get("status") or payload.get("to_status") or ""
    if not to_status:
        raise ValueError("dispose_handoff needs payload.status "
                         "(acknowledged|resolved|rejected)")
    res = repo_handoffs.dispose(
        conn, hid, to_status,
        disposition=payload.get("disposition") or "",
        disposed_by=issuer or "operator",
        note=payload.get("note") or "")
    if not res.get("ok"):
        reason = res.get("reason", "failed")
        raise ValueError(f"cannot dispose handoff {hid}: {reason}")
    return {"handoff": hid, "status": res["status"],
            "changed": res.get("changed", False),
            "disposition": res.get("disposition", "")}


# ------------------------------------------------- worker narration ingest
#: bus event types that carry worker progress / handoff requests
WORKER_NARRATION_TYPES = ("task.progress", "task.handoff")


def _decode_payload(raw) -> Optional[dict]:
    """Best-effort decode of a bus payload into a dict (None if not one)."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


def worker_narration_type(raw) -> Optional[str]:
    """The narration type if this payload is worker progress/handoff, else None.

    Checked on the *raw* payload (before the pydantic message contracts, which
    only know the core event types) so the loop can route these messages
    without a contract change.
    """
    data = _decode_payload(raw)
    if not data:
        return None
    etype = data.get("type") or data.get("event")
    return etype if etype in WORKER_NARRATION_TYPES else None


def ingest_worker_payload(conn, raw, *, msg_id: Optional[str] = None) -> dict:
    """Persist one worker progress/handoff message and surface it.

    Called by the planner loop when it reads clams:events. Returns a result
    dict ``{"kind", "accepted"/"id", ...}``. Raises ValueError on a malformed
    payload so the caller can leave the message unacked / DLQ it.

    Idempotent on redelivery: progress is fenced on (task, attempt, lease, seq)
    and a duplicate seq is rejected without writing; handoffs dedupe on their
    natural key.
    """
    data = _decode_payload(raw)
    if data is None:
        raise ValueError("worker narration payload is not a JSON object")
    if msg_id and repo_events.was_processed(conn, msg_id):
        return {"kind": data.get("type"), "duplicate": True}
    etype = data.get("type") or data.get("event")
    body = data.get("payload") if isinstance(data.get("payload"), dict) else data
    if etype == "task.progress":
        res = _ingest_progress(conn, body, data)
    elif etype == "task.handoff":
        res = _ingest_handoff(conn, body, data)
    else:
        raise ValueError(f"not a worker narration message: {etype!r}")
    if msg_id:
        repo_events.mark_processed(conn, msg_id)
    return res


def _task_workflow_id(conn, task_id: str) -> str:
    row = conn.execute("SELECT workflow_id FROM tasks WHERE task_id=?",
                       (task_id,)).fetchone()
    return row["workflow_id"] if row else ""


def _ingest_progress(conn, body: dict, envelope: dict) -> dict:
    """Fenced append of one worker progress line."""
    rec = WorkerProgress.from_payload({
        "task_id": body.get("task_id") or envelope.get("task_id"),
        "attempt_no": body.get("attempt_no", envelope.get("attempt", 0)),
        "seq": body.get("seq", envelope.get("seq", 0)),
        "kind": body.get("kind") or "log",
        "text": body.get("text", envelope.get("text", "")),
        "lease_token": body.get("lease_token") or envelope.get("lease_token") or "",
    })
    res = repo_progress.append_progress_record(conn, rec)
    if res["accepted"]:
        log.debug("progress %s/%s seq=%s %s", rec.task_id, rec.attempt_no,
                  rec.seq, rec.kind)
    else:
        # surfaced (never silent): a stale executor is worth seeing in the
        # timeline, but it changes no state
        repo_events.append_event(
            conn, "task", rec.task_id, "warn",
            f"rejected stale progress ({res['reason']}, attempt "
            f"{rec.attempt_no}, seq {rec.seq})",
            {"reason": res["reason"], "attempt_no": rec.attempt_no,
             "seq": rec.seq})
        log.info("rejected progress for %s: %s", rec.task_id, res["reason"])
    return {"kind": "task.progress", **res}


def _ingest_handoff(conn, body: dict, envelope: dict) -> dict:
    """Record a handoff request. Never edits the task brief."""
    payload = {
        "task_id": body.get("task_id") or envelope.get("task_id"),
        "workflow_id": (body.get("workflow_id") or envelope.get("workflow_id")
                        or ""),
        "attempt_no": body.get("attempt_no", envelope.get("attempt", 0)),
        "kind": body.get("kind") or "other",
        "reason": body.get("reason", ""),
        "requested_action": body.get("requested_action", ""),
    }
    if not payload["workflow_id"]:
        payload["workflow_id"] = _task_workflow_id(conn, payload["task_id"])
    if not payload["workflow_id"]:
        raise ValueError(f"handoff for unknown task {payload['task_id']!r}")
    handoff = Handoff.from_payload(payload)
    res = repo_handoffs.record_handoff(conn, handoff)
    if handoff.asks_scope_change:
        # Explicitly NOT an edit: the brief stays exactly as planned. The
        # operator answers by disposing the handoff (and, if they agree,
        # replanning / apply_plan through the normal path).
        repo_events.append_event(
            conn, "task", handoff.task_id, "warn",
            f"scope change requested (handoff #{res['id']}); brief left "
            "immutable - answer via dispose_handoff or replan",
            {"handoff_id": res["id"],
             "requested_action": handoff.requested_action})
    log.info("handoff #%s recorded for %s (%s)", res["id"], handoff.task_id,
             handoff.kind)
    return {"kind": "task.handoff", **res}
