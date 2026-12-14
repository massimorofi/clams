"""Event application (fenced + idempotent) and workflow review/replan (§6)."""
from __future__ import annotations

import json
import logging
from typing import Optional

from .. import contracts, fixgate, landing
from ..db import (repo_alerts, repo_events, repo_executors, repo_outbox,
                  repo_questions, repo_tasks, repo_workflows)
from ..db.conn import immediate

log = logging.getLogger("clams.review")


def apply_event(conn, msg, msg_id: str, settings, *, gh_enabled: bool = False) -> str:
    """Apply one clams:events message idempotently. Returns 'applied'|'dup'|'fenced'.

    The caller XACKs only after this transaction commits.
    """
    pending: list[tuple[str, str]] = []
    with immediate(conn):
        from ..db import repo_events as re_
        if re_.was_processed(conn, msg_id):
            return "dup"
        status = _apply(conn, msg, settings, gh_enabled=gh_enabled,
                        pending=pending)
        re_.mark_processed(conn, msg_id)
    if status == "applied" and msg.type == "task.result":
        _record_context_result(conn, msg, settings)
    # terminal hooks run after the apply transaction commits, same convention
    # as the context recording above: they make LLM round-trips and must not
    # hold the write lock (see review_workflow / review_side_effects).
    for wid, term in pending:
        review_side_effects(conn, wid, settings, term)
    return status


def _record_context_result(conn, msg, settings) -> None:
    """Feed one finished task result into the workflow's context store.

    Appends the change/failure (and checkpoint) events to the tier-1
    ``context_events_v2`` log and refreshes the tier-2 capsule cache on the
    ``workflows`` row, through the single writer :class:`ContextService`.
    Runs after the apply transaction commits — the service owns its own
    ``BEGIN IMMEDIATE`` blocks — so a context failure can never roll back or
    break event application: same convention as the improvements analyzer
    (catch everything, log, move on).

    ``ensure_schema`` is called here (the planner's first production touch of
    the table) so ``context_events_v2`` exists before the first task result
    is recorded, without a migration or any manual seeding.
    """
    try:
        task = repo_tasks.get_task(conn, msg.task_id)
        if task is None:
            return
        from ..context.providers.builtin import ensure_schema
        from ..context.service import ContextService
        ensure_schema(conn)
        ContextService(conn, settings=settings).record_result(
            task["workflow_id"], msg)
    except Exception:  # noqa: BLE001 - context must never break apply
        log.exception("context recording failed for task %s", msg.task_id)


def _apply(conn, msg, settings, *, gh_enabled: bool,
           pending: Optional[list] = None) -> str:
    t = msg.type
    if t == "executor.alive":
        repo_executors.upsert_alive(conn, msg.executor_id, msg.version,
                                    msg.capacity)
        return "applied"

    if t == "workflow.integrated":
        # the executor owns git, so it reports back; a failed merge means the
        # workflow's work is stranded on the integration ref
        if msg.ok:
            repo_events.append_event(
                conn, "workflow", msg.workflow_id, "info",
                f"merged into {msg.base_ref} ({msg.detail})")
            _mark_landed(conn, msg, settings, gh_enabled=gh_enabled)
        else:
            _handle_merge_conflict(conn, msg, settings,
                                   gh_enabled=gh_enabled)
        return "applied"

    if t == "task.started":
        row = repo_tasks.on_started(conn, msg.task_id, msg.attempt,
                                    msg.lease_token, msg.executor_id,
                                    msg.session_ref,
                                    extend_s=settings.lease_running_extend_s)
        if row is None:
            log.info("fenced task.started %s a%s", msg.task_id, msg.attempt)
            return "fenced"
        repo_events.append_event(conn, "task", msg.task_id, "info",
                                 f"started by {msg.executor_id}")
        return "applied"

    if t == "task.heartbeat":
        # metrics only — the watchdog renews the lease from session evidence
        row = repo_tasks.on_heartbeat(conn, msg.task_id, msg.attempt,
                                      msg.lease_token,
                                      turns_used=msg.turns_used,
                                      elapsed_s=msg.elapsed_s)
        return "applied" if row else "fenced"

    if t == "task.question":
        qrow = repo_tasks.get_task(conn, msg.task_id)
        if qrow is None or qrow["attempt"] != msg.attempt \
                or qrow["lease_token"] != msg.lease_token:
            return "fenced"
        repo_questions.open_question(conn, msg.task_id, msg.attempt,
                                     msg.question, msg.options,
                                     msg.idempotency_key,
                                     expires_hours=settings.question_expiry_h)
        row = repo_tasks.on_question(conn, msg.task_id, msg.attempt,
                                     msg.lease_token)
        if row is None:
            return "fenced"
        if getattr(msg, "workspace_removed", False):
            # the executor removed the worktree the asking session is bound
            # to: the ref is unresumable, so drop it — the answer resumes on a
            # fresh session instead of livelocking on a 409 (claudio#256)
            repo_tasks.clear_session(conn, msg.task_id)
        repo_events.append_event(conn, "task", msg.task_id, "warn",
                                 f"question: {msg.question[:200]}")
        if gh_enabled:
            _project_question(conn, msg, settings)
        return "applied"

    if t == "task.session_rolled":
        row = repo_tasks.on_session_rolled(conn, msg.task_id, msg.attempt,
                                           msg.lease_token, msg.session_ref,
                                           msg.session_gen)
        if row is None:
            log.info("fenced task.session_rolled %s a%s", msg.task_id,
                     msg.attempt)
            return "fenced"
        repo_events.append_event(conn, "task", msg.task_id, "info",
                                 f"session rolled to {msg.session_ref[:12]}")
        return "applied"

    if t == "task.result":
        gate_passed = bool(msg.evidence.get("passed"))
        row = repo_tasks.on_result(conn, msg.task_id, msg.attempt,
                                   msg.lease_token, msg.outcome,
                                   gate_passed,
                                   {"outcome": msg.outcome,
                                    "evidence": msg.evidence,
                                    "commit_sha": msg.commit_sha,
                                    "branch": msg.branch,
                                    "changed_files": msg.changed_files,
                                    "log_tail": msg.log_tail[-2000:],
                                    "session_ref": msg.session_ref},
                                   error_code=getattr(msg, "error_code", ""))
        if row is None:
            log.info("fenced task.result %s a%s", msg.task_id, msg.attempt)
            return "fenced"
        if row["status"] == "failed" and getattr(msg, "error_code", "") \
                and msg.error_code.startswith(repo_tasks.CONFIG_CLASS_ERRORS):
            repo_alerts.raise_alert(
                conn, f"config:{msg.error_code}", "error",
                f"task {msg.task_id} failed with config-class error "
                f"{msg.error_code} — fix the configuration, retries were "
                f"skipped: {msg.log_tail[:200]}")
        env_blocked = (row["status"] == "blocked"
                       and getattr(msg, "error_code", "")
                       and msg.error_code.startswith(repo_tasks.ENV_CLASS_ERRORS))
        if env_blocked:
            # the gate aborted the ladder: a human has to provision the
            # missing prerequisite, so say which one and with what exit code.
            root_cause = repo_tasks.environment_root_cause(
                {"evidence": msg.evidence}, msg.error_code)
            repo_alerts.raise_alert(
                conn, f"env:{msg.task_id}", "error",
                f"task {msg.task_id} blocked: {root_cause} — install the "
                "prerequisite in the gate image and retry; remaining attempts "
                "were skipped")
        infra_requeue = (row["status"] == "ready" and getattr(msg, "error_code", "")
                         and msg.error_code.startswith(repo_tasks.INFRA_ERROR_CODES))
        if infra_requeue:
            repo_alerts.raise_alert(
                conn, f"infra:{msg.task_id}", "warn",
                f"task {msg.task_id} requeued without burning attempt "
                f"{msg.attempt}: infrastructure fault ({msg.error_code}) — "
                "claudio unreachable")
        level = "info" if row["status"] == "success" else "warn"
        repo_events.append_event(
            conn, "task", msg.task_id, level,
            f"attempt {msg.attempt} -> {row['status']}"
            + (" (infra requeue, attempt preserved)" if infra_requeue else "")
            + (f" ({msg.evidence.get('reason', '')})"
               if row["status"] == "ready" and not infra_requeue else ""))
        if row["status"] in ("failed", "blocked"):
            # a task blocked by a missing prerequisite strands its dependents
            # exactly like a failed one; they are revived by unblock_stranded
            # once the operator retries the root task.
            strand_dependents(conn, row["workflow_id"])
        if gh_enabled:
            from ..github import projection
            projection.project_task_state(conn, msg.task_id,
                                          _repo_of(conn, msg.task_id),
                                          row["status"], msg.attempt)
        term = review_workflow(conn, row["workflow_id"], settings,
                               gh_enabled=gh_enabled)
        if term is not None and pending is not None:
            pending.append((row["workflow_id"], term))
        return "applied"

    log.warning("ignoring event type %s", t)
    return "applied"


def strand_dependents(conn, workflow_id: str) -> list[str]:
    """Cascade-block pending/ready tasks stranded by a failed/blocked/cancelled
    dependency, with audit events. Idempotent; caller holds the transaction."""
    blocked = repo_tasks.block_dependents(conn, workflow_id)
    for tid in blocked:
        repo_events.append_event(conn, "task", tid, "warn",
                                 "blocked: dependency failed")
    return blocked


def _blocking_info(conn, workflow_id: str,
                   statuses: tuple[str, ...]) -> Optional[dict]:
    """The task that blocks the workflow, with the gate's structured rejections.

    Reads the rejection records the evidence gate produced (#312) and that
    the ``task.result`` handler persisted verbatim into
    ``tasks.result_json["evidence"]["rejections"]`` — the machine-readable
    twin of the gate's free-text reason. The block cause is derived from
    these records (criterion / expected / observed / evaluated_commit), never
    reconstructed from truncated check narration. Returns None when no task
    in ``statuses`` carries rejections (a question-expiry stranding has no
    gate result at all).
    """
    for t in repo_tasks.list_tasks(conn, workflow_id):
        if t["status"] not in statuses:
            continue
        try:
            res = json.loads(t["result_json"] or "{}")
        except (ValueError, TypeError):
            continue
        ev = res.get("evidence") if isinstance(res, dict) else None
        rejections = [r for r in ((ev or {}).get("rejections") or [])
                      if isinstance(r, dict)]
        if rejections:
            return {"task_id": t["task_id"], "rejections": rejections}
    return None


def _blocking_step_id(conn, workflow_id: str,
                      statuses: tuple[str, ...]) -> str:
    """Id of the first task in ``statuses`` — the step that blocks the workflow.

    Used for the block reason when no task carries structured rejections
    (``_blocking_info`` returns None): the blocking step is still nameable
    from task status alone, so the block reason never has to invent one.
    """
    for t in repo_tasks.list_tasks(conn, workflow_id):
        if t["status"] in statuses:
            return t["task_id"]
    return ""


def _stranded_summary(conn, workflow_id: str,
                      statuses: tuple[str, ...]) -> str:
    """Fallback block line when no task carries structured rejections.

    Names the tasks that need attention (status + title) and invents no
    cause: without a gate result there is nothing to derive from, and the
    old path of stitching truncated check details into the sentence is gone.
    """
    parts = [f"[{t['status']}] {(t['title'] or '')[:60]}"
             for t in repo_tasks.list_tasks(conn, workflow_id)
             if t["status"] in statuses]
    return "; ".join(parts[:3])[:400]


#: Workflow states that end the workflow's life. The landing states are
#: terminal for the review loop: a gate-green workflow stops being reviewed
#: once it is persisted as 'landed' (work on main) or 'needs_landing' (work
#: awaiting its merge); the merge confirmation arrives as a
#: 'workflow.integrated' event, not as another review pass.
TERMINAL_WORKFLOW = ("done", "landed", "needs_landing", "failed", "blocked",
                     "cancelled")


def review_workflow(conn, workflow_id: str, settings,
                    *, gh_enabled: bool = False) -> Optional[str]:
    """Review a workflow; report the terminal hooks the caller must run.

    Returns the workflow's terminal status when this call took it from
    non-terminal to terminal — the hooks fire on that transition and on
    nothing else, so each runs exactly once however many times the review
    path runs over a workflow (the core review below also returns early for
    an already-terminal workflow) — and ``None`` when nothing is pending.

    A caller that wraps this in a transaction MUST then call
    :func:`review_side_effects` with the returned status, after the
    transaction commits. The hooks make LLM round-trips, and running them
    inside the caller's ``BEGIN IMMEDIATE`` starves every other SQLite
    writer for the whole round-trip (live finding: a postmortem analysis
    held the write lock for minutes, failing the improvements queue passes
    and the planner's own heartbeat).
    """
    before = repo_workflows.get_workflow(conn, workflow_id)
    was_terminal = before is not None and before["status"] in TERMINAL_WORKFLOW
    _review_workflow(conn, workflow_id, settings, gh_enabled=gh_enabled)
    if was_terminal:
        return None
    after = repo_workflows.get_workflow(conn, workflow_id)
    if after is None or after["status"] not in TERMINAL_WORKFLOW:
        return None
    return after["status"]


def review_side_effects(conn, workflow_id: str, settings, status: str) -> None:
    """The terminal hooks of :func:`review_workflow`, run after its
    transaction commits.

    * on a transition into 'blocked': the Planner reviews the recorded
      ``block_reason`` and its 'how to move forward' reply is stored on the
      workflow record as ``planner_suggestion``
      (:func:`clams.planner.suggestion.suggest_how_to_proceed`);
    * the self-improvement analysis, gated by ``improvements_analysis_enabled``;
    * durable memory promotion (``settings.memory_promote``), which feeds the
      finished workflow's small facts into ``project_memories`` through
      :func:`clams.context.promote.promote_workflow_memory`.

    All are best-effort: they never raise and can never change a workflow's
    outcome. They make LLM round-trips and must run with no write
    transaction open (see :func:`review_workflow`); a stray open
    transaction is logged as a warning rather than silently holding the
    write lock across the round-trips.
    """
    try:
        if conn.in_transaction:  # tripwire for callers that forgot to commit
            log.warning("review side effects for workflow %s run inside an "
                        "open transaction: the write lock will be held "
                        "across the LLM round-trips", workflow_id)
    except AttributeError:  # pragma: no cover - test doubles without the attr
        pass
    if status == "blocked":
        # the run just blocked: hand the recorded block_reason (blocking step
        # + cause) back to the Planner and store its 'how to move forward'
        # suggestion on the workflow record as planner_suggestion. Best-effort
        # — it never raises and can never change the block itself.
        from .suggestion import suggest_how_to_proceed
        suggest_how_to_proceed(conn, workflow_id, settings)
    from ..improvements.analyzer import analyze_on_terminal
    analyze_on_terminal(conn, workflow_id, settings)
    try:
        from ..context.promote import promote_workflow_memory
        promote_workflow_memory(conn, workflow_id, settings)
    except Exception:  # noqa: BLE001 - promotion must never break review
        log.exception("memory promotion failed for workflow %s", workflow_id)


def _review_workflow(conn, workflow_id: str, settings,
                     *, gh_enabled: bool = False) -> None:
    """When all tasks terminal: done / replan (<=max) / blocked + alert (§6).

    Public: called from event application, the lease reaper, command handling
    and the loop's self-heal sweep. A workflow mid-planning (replan in flight)
    or in intake is never reviewed here.
    """
    wf = repo_workflows.get_workflow(conn, workflow_id)
    if wf is None or wf["status"] in ("cancelled", "paused", "done", "blocked",
                                      "intake", "planning", "landed",
                                      "needs_landing"):
        return
    if not repo_tasks.workflow_tasks_all_terminal(conn, workflow_id):
        return
    repo_workflows.set_status(conn, workflow_id, "review")
    outcome = repo_tasks.workflow_outcome(conn, workflow_id)
    if outcome == "blocked":
        # stranded work (question expiry / cancelled dep): needs a human,
        # not a replan — replanning would discard successes and re-ask.
        info = _blocking_info(conn, workflow_id, ("blocked", "failed"))
        cause = (fixgate.render_rejection_cause(
            info["rejections"], task_ref=info["task_id"])
            if info else "")
        detail = (cause
                  or _stranded_summary(conn, workflow_id,
                                       ("blocked", "failed"))
                  or "task(s) need attention")
        step_id = ((info["task_id"] if info else "")
                   or _blocking_step_id(conn, workflow_id,
                                        ("blocked", "failed")))
        repo_workflows.set_status(conn, workflow_id, "blocked")
        repo_workflows.set_failure(conn, workflow_id, fixgate.FailureReason(
            code=fixgate.CODE_TASKS_STRANDED,
            issue_ref=(f"#{wf['gh_issue_number']}"
                       if wf["gh_issue_number"] else ""),
            detail=detail,
            blocking_task_id=info["task_id"] if info else "",
            rejections=info["rejections"] if info else [],
        ).to_dict())
        # where and why the run blocked, persisted on the workflow record
        repo_workflows.set_block_reason(conn, workflow_id, step_id, detail)
        repo_alerts.raise_alert(conn, "workflow", "error",
                                f"workflow {workflow_id} blocked: "
                                "task(s) need attention")
        repo_events.append_event(conn, "workflow", workflow_id, "error",
                                 "blocked: task(s) need attention")
        if gh_enabled:
            _project_blocked(conn, workflow_id, settings)
            from ..github import projection
            projection.project_workflow_state(conn, workflow_id,
                                              _wf_repo(conn, wf), "blocked")
        return
    if outcome == "done":
        # Fix-verification gate (issue #201/#290): every task passed the
        # activity gate, but that only proves commands exited 0 — not that
        # the reported defect stopped reproducing. 'done' is reachable only
        # through this line, so the gate runs here: without at least one
        # accepted piece of concrete fix evidence the workflow fails closed,
        # the structured reason is recorded and surfaced by the API/UI, and
        # the issue stays open. No replan — the work is finished, it is the
        # verification that is missing; a human decides what to re-task.
        failure = fixgate.apply_gate(conn, workflow_id)
        if failure is not None:
            message = fixgate.FailureReason.from_dict(failure).render()
            repo_workflows.set_status(conn, workflow_id, "failed")
            repo_workflows.set_failure(conn, workflow_id, failure)
            repo_events.append_event(conn, "workflow", workflow_id, "error",
                                     message, failure)
            repo_alerts.raise_alert(conn, "workflow", "error",
                                    f"workflow {workflow_id} failed the "
                                    f"fix-verification gate: {message}")
            if gh_enabled:
                from ..github import projection
                projection.project_workflow_state(conn, workflow_id,
                                                  _wf_repo(conn, wf), "failed")
            return
        repo_workflows.set_failure(conn, workflow_id, None)
        # 'done' is no longer the unqualified success it was: a workflow whose
        # tasks produced changes is only successful once those changes are on
        # the base branch. The landing step classifies it — 'landed' (merge
        # commit recorded) or 'needs_landing' (conflicting paths recorded,
        # branch intact) — and only a workflow with nothing to land keeps the
        # plain 'done'.
        status, landing_info = _landing_transition(conn, workflow_id, wf,
                                                   settings)
        repo_workflows.set_status(conn, workflow_id, status)
        repo_events.append_event(conn, "workflow", workflow_id, "info",
                                 status, landing_info)
        if status != "landed" and getattr(settings, "merge_to_base_on_done",
                                         False):
            # the executor owns git: ask it to do (or redo) the merge; its
            # workflow.integrated report completes the landing
            enqueue_integration(conn, workflow_id, wf, settings)
        if gh_enabled and status in ("done", "landed"):
            # the issue is only closed when the work is actually on main (or
            # there was nothing to land); needs_landing keeps it open and the
            # conflict path below questions it instead
            _project_done(conn, workflow_id, settings)
            from ..github import projection
            projection.project_workflow_state(conn, workflow_id,
                                              _wf_repo(conn, wf), "done")
        return
    if outcome == "cancelled":
        repo_workflows.set_status(conn, workflow_id, "cancelled")
        if gh_enabled:
            from ..github import projection
            projection.project_workflow_state(conn, workflow_id,
                                              _wf_repo(conn, wf), "cancelled")
        return
    # failed -> replan or block
    offenders = repo_tasks.workflow_failed_tasks(conn, workflow_id)
    if offenders and all(t["status"] == "cancelled" for t in offenders):
        # #316: nothing failed — the workflow reads 'failed' because a
        # required task ended cancelled while other work succeeded. That is
        # deliberate, terminal abandonment, not failed work: replanning
        # would resurrect the cancelled task and discard the successes, so
        # the workflow fails now, naming the offending task and the cause
        # through the same blocking-details path the blocked workflows use.
        _fail_cancelled_required(conn, workflow_id, wf, settings, offenders,
                                 gh_enabled=gh_enabled)
        return
    if wf["replans"] < settings.max_replans:
        n = repo_workflows.bump_replans(conn, workflow_id)
        repo_workflows.set_status(conn, workflow_id, "planning")
        repo_events.append_event(conn, "workflow", workflow_id, "warn",
                                 f"replan {n}/{settings.max_replans}")
    else:
        info = _blocking_info(conn, workflow_id, ("failed", "blocked"))
        cause = (fixgate.render_rejection_cause(
            info["rejections"], task_ref=info["task_id"])
            if info else "")
        if cause:
            # the gate's structured records are the cause — rendered in full,
            # never clipped into a narration fragment
            detail = f"blocked after {settings.max_replans} replans; {cause}"
        else:
            detail = (f"blocked after {settings.max_replans} replans; last "
                      "failures: "
                      + (_stranded_summary(conn, workflow_id,
                                           ("failed", "blocked"))
                         or "unknown"))[:400]
        repo_workflows.set_status(conn, workflow_id, "blocked")
        repo_workflows.set_failure(conn, workflow_id, fixgate.FailureReason(
            code=fixgate.CODE_REPLANS_EXHAUSTED,
            issue_ref=(f"#{wf['gh_issue_number']}"
                       if wf["gh_issue_number"] else ""),
            detail=detail,
            blocking_task_id=info["task_id"] if info else "",
            rejections=info["rejections"] if info else [],
        ).to_dict())
        # where and why the run blocked, persisted on the workflow record
        repo_workflows.set_block_reason(
            conn, workflow_id,
            (info["task_id"] if info else "")
            or _blocking_step_id(conn, workflow_id, ("failed", "blocked")),
            detail)
        repo_alerts.raise_alert(conn, "workflow", "error",
                                f"workflow {workflow_id} blocked after "
                                f"{settings.max_replans} replans")
        repo_events.append_event(conn, "workflow", workflow_id, "error",
                                 "blocked: replans exhausted")
        if gh_enabled:
            _project_blocked(conn, workflow_id, settings)
            from ..github import projection
            projection.project_workflow_state(conn, workflow_id,
                                              _wf_repo(conn, wf), "blocked")


def _workflow_produced_changes(conn, workflow_id: str) -> bool:
    """True when any task result of the workflow recorded changed files.

    The 'did this workflow touch anything' test for the landing rule: a
    green workflow that changed no files has nothing to land and keeps the
    plain 'done'. The record read is the one the task.result handler
    persisted in ``tasks.result_json`` — the gate's own account of the
    attempt, not a re-derivation.
    """
    for t in repo_tasks.list_tasks(conn, workflow_id):
        try:
            res = json.loads(t["result_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(res, dict) and res.get("changed_files"):
            return True
    return False


def _landing_transition(conn, workflow_id: str, wf, settings):
    """Classify a gate-green workflow by whether its work is on main.

    Returns ``(status, event_data)`` for the completion path:

    * nothing produced -> ``('done', None)``: there is no work to land, the
      unqualified success stays honest;
    * changes produced and a landing worktree is reachable -> the result of
      :func:`clams.landing.land`: ``('landed', {merge_commit, ...})`` on a
      clean merge, ``('needs_landing', {conflicts, ...})`` on a conflict
      (the merge was aborted, the branch left intact);
    * changes produced but no worktree reachable -> ``('needs_landing',
      ...)``: the shipped planner has no git access at all (no /work volume,
      no credentials), so it cannot prove the merge from here and must not
      claim success it cannot verify. The executor's ``workflow.integrated``
      report (:func:`_mark_landed`) completes the landing.

    A deployment whose planner process can see the repository checkout may
    expose a ``landing_worktree`` attribute on its settings object (the
    shipped ``Settings`` deliberately carries no such field — the env-parity
    check pins the field set to ``.env.example``); when present, the merge
    is attempted here instead of being deferred to the executor.
    """
    if not _workflow_produced_changes(conn, workflow_id):
        return "done", None
    branch = contracts.integration_branch(workflow_id)
    base = _wf_base_ref(conn, workflow_id)
    worktree = str(getattr(settings, "landing_worktree", "") or "")
    if worktree:
        try:
            result = landing.land(worktree, branch, base)
        except landing.LandingError as exc:
            return "needs_landing", {"reason": str(exc), "branch": branch,
                                     "base_ref": base}
        if result.status == landing.LANDED:
            return "landed", {"merge_commit": result.merge_commit,
                              "branch": branch, "base_ref": base}
        return "needs_landing", {"conflicts": result.conflicts,
                                 "branch": branch, "base_ref": base,
                                 "detail": result.detail}
    return "needs_landing", {
        "reason": f"work is green but not proven on {base}",
        "branch": branch, "base_ref": base}


def _mark_landed(conn, msg, settings, *, gh_enabled: bool) -> None:
    """Executor confirmed the merge: complete the landing on the record.

    Only a workflow still waiting on its merge changes state: 'needs_landing'
    (the completion path's deferral) and the legacy 'done' (a workflow that
    finished before the landing states existed, or one re-integrated by the
    operator command) become 'landed', with the pushed sha recorded from the
    report. Anything else (a stray report for a running workflow) is ignored
    — the report describes the merge, it does not resurrect a workflow.
    """
    wf = repo_workflows.get_workflow(conn, msg.workflow_id)
    if wf is None or wf["status"] not in ("needs_landing", "done"):
        return
    repo_workflows.set_status(conn, msg.workflow_id, "landed")
    repo_events.append_event(
        conn, "workflow", msg.workflow_id, "info", "landed",
        {"merge_commit": (msg.detail or "")[:64], "base_ref": msg.base_ref})
    if gh_enabled:
        # the issue closes now: the work is on main
        _project_done(conn, msg.workflow_id, settings)
        from ..github import projection
        projection.project_workflow_state(conn, msg.workflow_id,
                                          _wf_repo(conn, wf), "done")


def _cancelled_required_summary(offenders) -> str:
    """Cause line for a cancelled-required-task failure with no gate records.

    Names the offending tasks (title + id) and invents no cause beyond the
    cancellation itself: a cancelled task carries no gate result, so there is
    nothing structured to derive from.
    """
    parts = [f"[cancelled] {(t['title'] or '')[:60]} (task {t['task_id']})"
             for t in offenders[:3]]
    return ("required task(s) cancelled before success: "
            + "; ".join(parts))[:400]


def _fail_cancelled_required(conn, workflow_id: str, wf, settings,
                             offenders, *, gh_enabled: bool) -> None:
    """Terminal 'failed' for a cancelled required task (#316).

    Records the offending task and its cause on the workflow the same way the
    blocked paths do — ``blocking_task_id`` plus either the gate's structured
    rejections (when the cancelled task somehow carries them) or a summary
    naming it — so the existing details API/UI (``blocking_task_id`` /
    ``blocking_cause`` / ``failure_reason`` / ``failure_message``) surfaces
    which task kept the workflow from 'done' and why.
    """
    info = _blocking_info(conn, workflow_id, ("cancelled",))
    primary = info["task_id"] if info else offenders[0]["task_id"]
    cause = (fixgate.render_rejection_cause(info["rejections"],
                                            task_ref=info["task_id"])
             if info else _cancelled_required_summary(offenders))
    failure = fixgate.FailureReason(
        code=fixgate.CODE_REQUIRED_TASK_CANCELLED,
        issue_ref=(f"#{wf['gh_issue_number']}"
                   if wf["gh_issue_number"] else ""),
        detail=cause,
        blocking_task_id=primary,
        rejections=info["rejections"] if info else [],
    )
    repo_workflows.set_status(conn, workflow_id, "failed")
    repo_workflows.set_failure(conn, workflow_id, failure.to_dict())
    repo_events.append_event(conn, "workflow", workflow_id, "error",
                             failure.render(), failure.to_dict())
    repo_alerts.raise_alert(
        conn, "workflow", "error",
        f"workflow {workflow_id} failed: required task {primary} was "
        "cancelled before it succeeded")
    if gh_enabled:
        from ..github import projection
        projection.project_workflow_state(conn, workflow_id,
                                          _wf_repo(conn, wf), "failed")


# --------------------------------------------------------------- projections
def _task_issue(conn, task_id: str) -> Optional[int]:
    row = repo_tasks.get_task(conn, task_id)
    return row["gh_issue_number"] if row else None


def _project_question(conn, msg, settings) -> None:
    issue = _task_issue(conn, msg.task_id)
    if issue is None:
        return
    repo_outbox.enqueue(
        conn, "gh_comment",
        {"repo": _repo_of(conn, msg.task_id), "issue": issue,
         "body": f"**Clams needs input** (attempt {msg.attempt}): "
                 f"{msg.question}\nOptions: {', '.join(msg.options) or '-'}\n"
                 f"<!-- gh:gh_comment:{msg.task_id}:{msg.attempt}:question -->",
         "idempotency_key": f"gh:gh_comment:{msg.task_id}:{msg.attempt}:question"},
        idempotency_key=f"gh:gh_comment:{msg.task_id}:{msg.attempt}:question")


def _project_done(conn, workflow_id: str, settings) -> None:
    wf = repo_workflows.get_workflow(conn, workflow_id)
    if wf and wf["gh_issue_number"]:
        repo_outbox.enqueue(
            conn, "gh_comment",
            {"repo": _wf_repo(conn, wf), "issue": wf["gh_issue_number"],
             "body": "Clams: workflow complete, all tasks passed the evidence "
                     f"gate. <!-- gh:gh_comment:{workflow_id}:done -->",
             "idempotency_key": f"gh:gh_comment:{workflow_id}:done"},
            idempotency_key=f"gh:gh_comment:{workflow_id}:done")


def _project_blocked(conn, workflow_id: str, settings) -> None:
    wf = repo_workflows.get_workflow(conn, workflow_id)
    if wf and wf["gh_issue_number"]:
        code = ""
        try:
            code = json.loads(wf["failure_reason_json"] or "{}").get("code", "")
        except (ValueError, TypeError):
            pass
        # the comment must not contradict the recorded reason: stranded tasks
        # block with zero replans spent, and telling the operator to replan
        # sends them down the path that discards landed work
        if code == fixgate.CODE_TASKS_STRANDED:
            body = ("Clams: workflow blocked — task(s) need a human "
                    "(unanswered question or blocked dependents). Replanning "
                    "would discard landed work; answer the question or "
                    "recover the task instead.")
        else:
            body = "Clams: workflow blocked after exhausting replans."
        repo_outbox.enqueue(
            conn, "gh_comment",
            {"repo": _wf_repo(conn, wf), "issue": wf["gh_issue_number"],
             "body": f"{body} "
                     f"<!-- gh:gh_comment:{workflow_id}:blocked -->",
             "idempotency_key": f"gh:gh_comment:{workflow_id}:blocked"},
            idempotency_key=f"gh:gh_comment:{workflow_id}:blocked")


def _repo_of(conn, task_id: str) -> str:
    row = repo_tasks.get_task(conn, task_id)
    if row:
        try:
            return json.loads(row["brief_json"]).get("repo", "")
        except Exception:  # noqa: BLE001
            return ""
    return ""


def _wf_repo(conn, wf) -> str:
    from ..db import repo_projects
    p = conn.execute("SELECT repo FROM projects WHERE project_id=?",
                     (wf["project_id"],)).fetchone()
    return p["repo"] if p else ""


def enqueue_integration(conn, workflow_id: str, wf, settings,
                         *, key_suffix: str = "") -> None:
    """Ask the executor to merge the workflow's integration ref onto the base
    branch.

    A request, never an action: the planner has no git access at all (no /work
    volume, no credentials), so only the executor-runner can do it. Enqueued in
    the same transaction that set 'done', so the outbox keeps its usual
    at-most-once delivery via the idempotency key.

    ``key_suffix`` exists for the operator re-trigger (the ``integrate``
    command): the automatic key is spent once sent, so a manual retry needs a
    distinct one — the caller passes something unique (the command id).
    """
    repo = _wf_repo(conn, wf)
    if not repo:
        return
    base_ref = _wf_base_ref(conn, workflow_id)
    msg = contracts.WorkflowIntegrate(
        workflow_id=workflow_id, repo=repo,
        integration_branch=contracts.integration_branch(workflow_id),
        base_ref=base_ref)
    repo_outbox.enqueue(
        conn, "bus_publish",
        {"stream": settings.stream_tasks,
         "msg": json.loads(contracts.dump_message(msg))},
        idempotency_key=f"integrate:{workflow_id}{key_suffix}")


def _wf_base_ref(conn, workflow_id: str) -> str:
    """The workflow's base branch: the first task brief that names one, else
    'main'. Shared by the integrate request and the conflict resolution."""
    for t in repo_tasks.list_tasks(conn, workflow_id):
        try:
            brief = json.loads(t["brief_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if brief.get("base_ref"):
            return brief["base_ref"]
    return "main"


def _conflict_files(detail: str) -> list[str]:
    """Pull the conflicted paths out of a git merge failure message.

    Plain string scan (no regex): git prints ``CONFLICT (content): Merge
    conflict in <path>`` and ``CONFLICT (add/add): Merge conflict in <path>``
    lines; anything whose tail after ' in ' looks like a path is collected,
    de-duplicated, order preserved. Best-effort: an unparseable detail just
    yields an empty list and the raw text still travels to the operator.
    """
    files: list[str] = []
    for line in (detail or "").splitlines():
        if "CONFLICT" not in line or " in " not in line:
            continue
        tail = line.rsplit(" in ", 1)[1].strip()
        # a path looks like it has a dir separator or a file extension
        if tail and ("/" in tail or "." in tail) and tail not in files:
            files.append(tail)
    return files


def _handle_merge_conflict(conn, msg, settings, *, gh_enabled: bool) -> None:
    """A conflicted done-path merge: alert, then act per merge_conflict_policy.

    The merge is aborted and nothing pushed (merge_to_base is transactional by
    construction), so the workflow's work sits on the integration ref. Legacy
    behaviour stopped at the alert — an operator had to resolve the conflict by
    hand. Now the default ('question') also asks on the workflow's GitHub issue
    how to proceed, and 'auto' answers it itself by creating a resolution
    workflow whose agent does the merge and the conflict resolution as normal
    gate-checked task work.
    """
    wf = repo_workflows.get_workflow(conn, msg.workflow_id)
    if wf is not None and wf["status"] == "done":
        # a workflow whose merge conflicted cannot claim unqualified
        # success: its work is stranded on the integration ref. 'needs_landing'
        # is the first-class state for exactly that — the conflicting paths
        # are recorded with the event below and the branch is intact.
        repo_workflows.set_status(conn, msg.workflow_id, "needs_landing")
    files = _conflict_files(msg.detail)
    file_list = ", ".join(f"`{f}`" for f in files) if files else "(see merge output)"
    policy = getattr(settings, "merge_conflict_policy", "question")
    repo_alerts.raise_alert(
        conn, "workflow", "error",
        f"workflow {msg.workflow_id}: could not merge into "
        f"{msg.base_ref}: {msg.detail[:600]} — options: let Clams' agent "
        f"resolve it (clams workflow integrate {msg.workflow_id} --agent) "
        f"or resolve manually then run: clams workflow integrate "
        f"{msg.workflow_id}")
    repo_events.append_event(
        conn, "workflow", msg.workflow_id, "error",
        f"merge into {msg.base_ref} failed (conflicts: "
        f"{', '.join(files) if files else 'unparsed'})",
        data={"conflicted": files, "detail": (msg.detail or "")[:1500]})
    if policy == "auto" and wf is not None:
        enqueue_conflict_resolution(conn, msg.workflow_id, wf, settings,
                                    conflicted=files, detail=msg.detail)
    elif (policy == "question" and gh_enabled and wf is not None
          and wf["gh_issue_number"]):
        key = f"gh:gh_comment:{msg.workflow_id}:merge-conflict"
        repo_outbox.enqueue(
            conn, "gh_comment",
            {"repo": _wf_repo(conn, wf), "issue": wf["gh_issue_number"],
             "body": f"**Clams needs input: automatic merge into "
                     f"`{msg.base_ref}` conflicted.**\n\n"
                     f"Conflicting files: {file_list}\n\n"
                     f"How should Clams land this workflow?\n"
                     f"1. `clams workflow integrate {msg.workflow_id} "
                     f"--agent` — an agent resolves the conflicts (both "
                     f"sides preserved) and the work re-lands automatically\n"
                     f"2. resolve manually on a branch, then "
                     f"`clams workflow integrate {msg.workflow_id}`\n\n"
                     f"<!-- {key} -->",
             "idempotency_key": key},
            idempotency_key=key)


def _recover_conflict(conn, workflow_id: str) -> tuple[Optional[list[str]], str]:
    """Recover the conflict context recorded when the merge failed.

    The ``integrate --agent`` command path carries no merge output — the
    conflict happened earlier, possibly long before the operator answers the
    question. Without the file list the agent burns its turn budget
    rediscovering the conflicts (live finding: #191 resolution attempts died
    mid-discovery). Prefer the structured event the conflict handler wrote;
    fall back to parsing the alert text (which embeds the raw git output) so
    conflicts recorded before the event carried data are still recoverable.
    """
    for e in conn.execute(
            "SELECT data FROM events WHERE scope='workflow' AND ref=? "
            "AND data IS NOT NULL ORDER BY ts DESC", (workflow_id,)):
        try:
            d = json.loads(e["data"])
        except (TypeError, ValueError):
            continue
        if isinstance(d, dict) and "conflicted" in d:
            return d["conflicted"], d.get("detail", "")
    row = conn.execute(
        "SELECT message FROM alerts WHERE message LIKE ? "
        "ORDER BY created_at DESC LIMIT 1",
        (f"workflow {workflow_id}: could not merge into%",)).fetchone()
    if row:
        return _conflict_files(row["message"]), row["message"]
    return None, ""


#: plan_json marker for pre-planned workflows whose replan must bypass the
#: LLM (see _resolution_plan and plan._deterministic_replan).
RESOLUTION_KIND = "merge_conflict_resolution"

#: Node manifest files whose conflict makes the merged result machine-
#: checkable: npm can prove manifest/lockfile sync and script integrity with
#: a runnable command, so the resolution brief must demand that instead of
#: eyeballing the hunks (a hand-eyeballed manifest merge silently drops
#: dependencies or scripts and nothing downstream notices until install).
MANIFEST_CONFLICT_FILES = ("package.json", "package-lock.json")

#: Appended to the resolution objective when a manifest is among the
#: conflicts: the executor must verify the merged manifest with runnable
#: machine checks, never by declaring it unverifiable.
MANIFEST_VERIFICATION_REQUIREMENT = (
    "\n\nManifest conflict: package.json and/or package-lock.json is among "
    "the conflicted files, so the merged manifest must be verified with "
    "machine checks instead of manual eyeballing:\n"
    "1. Run a runnable lockfile check — `npm ci --dry-run` or `npm ls` — "
    "and confirm it exits 0, proving the merged package.json and "
    "package-lock.json are in sync.\n"
    "2. Confirm the merged package.json scripts are runnable (execute the "
    "scripts the merge touched, e.g. `npm run <script>`); do not declare "
    "them unverifiable.")

#: The acceptance-side twin of MANIFEST_VERIFICATION_REQUIREMENT, so the
#: gate's acceptance text states the same machine check the objective demands.
MANIFEST_VERIFICATION_ACCEPTANCE = (
    " Additionally, the merged manifest is machine-verified: a runnable "
    "lockfile check (`npm ci --dry-run` or `npm ls`) exits 0 and the merged "
    "package.json scripts are confirmed runnable.")


def _manifest_conflict(files: Optional[list[str]]) -> bool:
    """True when any conflicted path is a Node manifest.

    Matched on the basename so nested workspaces (``frontend/package.json``)
    count the same as a root manifest.
    """
    return any((f or "").rsplit("/", 1)[-1] in MANIFEST_CONFLICT_FILES
               for f in files or [])


def _resolution_plan(conn, workflow_id: str, wf, settings,
                     *, conflicted: Optional[list[str]] = None,
                     detail: str = "") -> Optional[tuple[str, dict]]:
    """Build the deterministic single-task plan resolving workflow_id's
    merge conflict. Returns ``(goal, plan)`` or None when the repo cannot be
    resolved.

    The plan document doubles as the workflow's ``plan_json``: the
    ``deterministic`` marker tells ``plan_workflow`` to rebuild this same
    brief on replan instead of letting the LLM re-derive it from the goal
    text alone (live finding: an LLM replan of a resolution workflow
    discarded the hand-built brief and minted an unsatisfiable gate —
    ``--is-ancestor ... refs/heads/main`` inside a worktree — burning the
    whole resolution budget). The conflicted files and merge output are
    re-recovered from the recorded evidence, so a replan sees the same
    context the original creation did.
    """
    repo = _wf_repo(conn, wf)
    if not repo:
        return None
    base_ref = _wf_base_ref(conn, workflow_id)
    integ = contracts.integration_branch(workflow_id)
    if conflicted is None and not detail:
        conflicted, detail = _recover_conflict(conn, workflow_id)
    files = ", ".join(conflicted or []) or "(see the merge output below)"
    goal = f"Land workflow {workflow_id} on {base_ref} (resolve merge conflicts)"
    objective = (
        f"The finished workflow {workflow_id} could not be merged into "
        f"`{base_ref}` automatically: the merge conflicted.\n\n"
        f"Conflicting files: {files}\n\n"
        f"Merge output:\n```\n{(detail or '')[:1500]}\n```\n\n"
        f"In this worktree run `git merge --no-edit {integ}` — the ref "
        f"exists in the shared clone. Resolve every conflict preserving "
        f"BOTH sides' intent: the base branch moved and this workflow's "
        f"gate-passed work must survive; read the conflicted hunks instead "
        f"of picking a side blindly. After resolving, `git add` the files "
        f"and `git commit --no-edit` to conclude the merge. Do not push, do "
        f"not rebase, do not squash.")
    acceptance = (
        f"HEAD has {integ} as an ancestor, no conflict markers remain "
        f"anywhere in the tree, and the worktree is clean.")
    if _manifest_conflict(conflicted):
        # a manifest among the conflicts is machine-checkable: the brief must
        # require the runnable lockfile/script checks, not a visual pass
        objective += MANIFEST_VERIFICATION_REQUIREMENT
        acceptance += MANIFEST_VERIFICATION_ACCEPTANCE
    brief = {
        "objective": objective,
        "acceptance": acceptance,
        "repo": repo,
        "base_ref": base_ref,
        "writable": ["**"],
        "forbidden": [".env", "**/*.db"],
        "run": [
            f"git merge-base --is-ancestor {integ} HEAD",
            "! grep -rIl '^<<<<<<< ' . --exclude-dir=.git",
        ],
    }
    entry = {
        "title": goal,
        "objective": objective,
        "acceptance": acceptance,
        "depends_on": [],
        "max_attempts": getattr(settings, "max_attempts", 3),
        "brief": brief,
    }
    return goal, {"tasks": [entry], "deterministic": RESOLUTION_KIND,
                  "source_workflow": workflow_id, "repo": repo,
                  "base_ref": base_ref}


def enqueue_conflict_resolution(conn, workflow_id: str, wf, settings,
                                *, conflicted: Optional[list[str]] = None,
                                detail: str = "") -> Optional[str]:
    """Create a pre-planned single-task workflow that resolves the conflict.

    The planner cannot touch git, so the resolution is ordinary task work:
    the executor seeds a fresh worktree from the current base tip, the agent
    runs ``git merge <integration_ref>``, resolves the conflicts preserving
    both sides, and commits. The evidence gate proves the merge landed
    (ancestor check + no conflict markers + clean tree), and the done path
    then merges that task's branch onto the base branch for real — which also
    makes cleanup_merged_branches delete the now-merged stranded branches.

    The plan is stamped into ``plan_json`` with the deterministic marker so a
    later replan rebuilds this brief instead of asking the LLM (§ _resolution_plan).

    Returns the new workflow id, or None when the repo cannot be resolved.
    """
    built = _resolution_plan(conn, workflow_id, wf, settings,
                             conflicted=conflicted, detail=detail)
    if built is None:
        return None
    goal, plan = built
    entry = plan["tasks"][0]
    wf2 = repo_workflows.create_workflow(conn, wf["project_id"], "adhoc", goal)
    repo_tasks.create_task(conn, wf2, 1, entry["title"], entry["objective"],
                           entry["acceptance"], entry["brief"],
                           depends_on=[], max_attempts=entry["max_attempts"])
    repo_workflows.set_plan(conn, wf2, plan, status="running")
    repo_events.append_event(conn, "workflow", workflow_id, "info",
                             f"conflict-resolution workflow {wf2} created")
    repo_events.append_event(conn, "workflow", wf2, "info",
                             f"resolves the merge conflict of {workflow_id}")
    return wf2
