"""Planning: Claudio-P decomposes a workflow goal into a validated DAG (§8).

Budget: at most ``planning_llm_budget_per_cycle`` LLM calls per planner cycle
(the loop enforces it; this module exposes the call itself).
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, Optional

from .. import contracts, fixgate, prompts
from ..claudio_client import ClaudioUnavailable, is_agent_not_running
from ..contracts import Plan, PlanTask, PlanValidationError, validate_plan
from ..config import MAX_PLAN_TASKS
from ..db import (repo_alerts, repo_events, repo_tasks, repo_workflows)
from ..db.conn import immediate, iso_to_epoch, utcnow_s
from . import contention, criteria, deliverable_scope, reconcile

log = logging.getLogger("clams.plan")

#: Extra repair attempts granted when the plan fails validation only because
#: a run command is vacuous. A vacuous check is the planner's own mistake —
#: it gets a targeted repair budget instead of blocking the workflow, and
#: after that the deferral path (replan-bounded) (#325).
VACUOUS_REPAIR_BUDGET = 2

# The prompt templates are operator-editable (UI Configuration tab ->
# Prompts); the built-in defaults and the render/override machinery live in
# clams.prompts.


def extract_json(text: str) -> dict[str, Any]:
    """Pull the first balanced JSON object out of a model reply."""
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in reply")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:i + 1])
    # A reply that is complete except for a dropped closing brace (the model
    # forgetting it, or an output-token cap clipping the last character) is
    # recoverable: close the open objects and retry. A reply truncated
    # mid-value still fails — the repair only ever appends braces.
    if depth > 0:
        try:
            return json.loads(text[start:] + "}" * depth)
        except ValueError:
            pass
    raise ValueError("unbalanced JSON in reply")


def build_brief(pt: PlanTask, repo: str, base_ref: str, settings,
                repo_layout: Optional[list[str]] = None,
                scope_failure: Optional[list[dict]] = None,
                sibling_briefs: Optional[list[dict]] = None) -> dict:
    """Compose one task's dispatch brief.

    The writable allowlist is built from the repository's actual top-level
    layout and the file locations the spec names (see
    :func:`clams.planner.deliverable_scope.derive_writable_patterns`) — not
    from a generic template the planner emits regardless of the repo. With no
    checkout available (empty layout) the task's declared globs are kept.

    ``scope_failure`` carries the gate checks of a prior attempt that failed
    only on writable scope while its functional checks passed: the allowlist
    is repaired (or the offending file reassigned to its owning task among
    ``sibling_briefs``) instead of re-dispatching the same brief against the
    same list.
    """
    spec = pt.model_dump()
    writable = [str(g) for g in pt.writable]
    if repo_layout:
        derived = deliverable_scope.derive_writable_patterns(
            repo_layout,
            deliverable_scope.spec_file_locations(spec),
            required=deliverable_scope.required_deliverables(spec))
        if derived:
            writable = derived
    forbidden = [str(g) for g in pt.forbidden]
    if scope_failure is not None and \
            deliverable_scope.is_scope_only_failure(scope_failure):
        writable = deliverable_scope.repair_scope_only_failure(
            {"writable": writable}, scope_failure,
            siblings=sibling_briefs).writable
    return {
        "schema_version": contracts.SCHEMA_VERSION,
        "objective": pt.objective,
        "acceptance": pt.acceptance,
        "run": pt.run,
        "writable": writable,
        "forbidden": forbidden,
        "repo": repo,
        "base_ref": base_ref,
        "max_turns": settings.max_turns,
    }


def _wf_workspace(wf) -> str:
    """The workflow's local checkout path ('' when it has none)."""
    try:
        if "workspace_path" in wf.keys():
            return str(wf["workspace_path"] or "")
    except AttributeError:  # pragma: no cover - plain dict in tests
        return str(getattr(wf, "workspace_path", "") or "")
    return ""


def _sibling_briefs(prior, exclude_title: str) -> list[dict]:
    """Declared scope of the workflow's other tasks, for file reassignment."""
    out: list[dict] = []
    for t in prior:
        if t["title"] == exclude_title:
            continue
        try:
            b = json.loads(t["brief_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(b, dict):
            out.append({"task_id": t["task_id"],
                        "writable": b.get("writable") or [],
                        "forbidden": b.get("forbidden") or []})
    return out


# ---------------------------------------------------------------------------
# Umbrella grouping: issues that trace to the same runtime code path
# ---------------------------------------------------------------------------


def _issue_criteria(issue: dict) -> list[str]:
    """The acceptance criteria one issue declares (a list or a single string)."""
    crits = issue.get("acceptance_criteria")
    if crits is None:
        crits = issue.get("required_outputs")
    if crits is None:
        crits = issue.get("acceptance")
    if isinstance(crits, str):
        crits = [crits]
    if not isinstance(crits, list):
        return []
    return [str(c).strip() for c in crits if str(c).strip()]


def group_by_code_path(issues: Optional[list[dict]]) -> list[dict]:
    """The planner's grouping step, made explicit.

    Issues that trace to the same runtime code path are merged into one
    umbrella workflow carrying the union of their acceptance criteria as a
    shared acceptance list; issues on distinct code paths are never merged on
    symptom similarity alone, and an issue that traces to no code path stays
    on its own. Tracing and path identity are :mod:`clams.planner.criteria`'s
    (:func:`~clams.planner.criteria.code_path`,
    :func:`~clams.planner.criteria.same_code_path`): the same file, a symbol
    anchor inside it, or a package and a module inside it are one code path.

    Group order and member order follow input order. Each umbrella workflow:

    ``code_path``   the traced path ('' for a standalone symptom-only issue)
    ``title``       the first member's title
    ``objective``   the first member's objective (falling back to its body)
    ``acceptance``  the shared criteria: every member's criteria, de-duplicated
    ``members``     the member titles, in input order
    """
    groups: list[dict] = []
    for issue in issues or []:
        if not isinstance(issue, dict):
            continue
        path = criteria.code_path(issue)
        target = None
        if path:
            for g in groups:
                if criteria.same_code_path(g["code_path"], path):
                    target = g
                    break
        if target is None:
            target = {"code_path": path,
                      "title": str(issue.get("title") or ""),
                      "objective": str(issue.get("objective")
                                       or issue.get("body") or ""),
                      "acceptance": [],
                      "members": []}
            groups.append(target)
        for c in _issue_criteria(issue):
            if c not in target["acceptance"]:
                target["acceptance"].append(c)
        title = str(issue.get("title") or "")
        if title and title not in target["members"]:
            target["members"].append(title)
    return groups


#: umbrella goals declare their members as a '## Grouped issues' checklist
#: (the shape the improvement pipeline produces — see the landed umbrella
#: that validated the #558 heuristic). The header and the checkbox lines are
#: matched tolerously: the heuristic must fire on the real shape without
#: vetoing anything when it does not.
_GROUPED_HDR = re.compile(r"^##+\s*Grouped issues\s*$", re.M | re.I)
_ISSUE_CHECK = re.compile(r"^\s*[-*]\s*\[[ xX]?\]\s*(#\d+)", re.M)


def umbrella_code_path_trace(goal: Optional[str]) -> list[dict]:
    """#558: :func:`group_by_code_path` over the issues an umbrella goal groups.

    Each checklist member becomes a pseudo-issue whose text is the goal
    lines naming it — enough for :func:`clams.planner.criteria.code_path`
    to trace a file/symbol anchor. The deterministic grouping rides into
    the planning prompt so the LLM clusters on the codified code-path
    heuristic instead of symptom rhyme. Returns ``[]`` for a goal that
    declares no grouped issues (the overwhelming majority).
    """
    goal = goal or ""
    m = _GROUPED_HDR.search(goal)
    if not m:
        return []
    tail = goal[m.end():]
    nxt = re.search(r"^##\s", tail, re.M)
    block = tail[:nxt.start()] if nxt else tail
    numbers = _ISSUE_CHECK.findall(block)
    if len(numbers) < 2:
        return []
    lines = goal.splitlines()

    def _text_for(num: str) -> str:
        """Goal lines naming `num`, plus their indented continuation lines
        (prose wraps, and the traced path often sits on the wrap)."""
        out: list[str] = []
        keep = False
        for ln in lines:
            if num in ln:
                out.append(ln)
                keep = True
            elif keep and ln[:1] in (" ", "\t") and ln.strip():
                out.append(ln)
            else:
                keep = False
        return "\n".join(out)

    issues = [{"title": f"Issue {num}", "objective": _text_for(num)}
              for num in numbers]
    return group_by_code_path(issues)


def grouping_trace_block(groups: list[dict]) -> str:
    """The planning-prompt rendering of an umbrella code-path trace."""
    lines = ["", "Deterministic code-path trace of this umbrella's grouped",
             "issues (#558 heuristic: same code path -> one umbrella task",
             "with unioned acceptance; distinct paths -> separate tasks;",
             "no traced path -> never merge on symptom similarity alone):"]
    for g in groups:
        lines.append(f"- {', '.join(g['members'])} -> "
                     f"{g['code_path'] or '(no code path traced)'}")
    return "\n".join(lines) + "\n"


def failure_summary(result_json: Optional[str],
                    error_log: Optional[str] = None) -> str:
    """Compact 'why did this attempt fail' line from the evidence gate result.

    Gate-check evidence beats a bare error_log: gate/env failures look
    identical to code failures otherwise. Returns '' when nothing is known.
    """
    detail = ""
    if result_json:
        try:
            res = json.loads(result_json)
            ev = res.get("evidence") or {}
            parts = []
            for c in ev.get("checks", []):
                if c.get("ok"):
                    continue
                cmd = str(c.get("cmd") or c.get("check") or "")[:100]
                tail = [ln for ln in str(c.get("output_tail") or "")
                        .splitlines() if ln.strip()]
                last = f" | {tail[-1][:160]}" if tail else ""
                parts.append(f"gate `{cmd}` exit "
                             f"{c.get('exit', c.get('detail', '?'))}{last}")
            if parts:
                detail = "; ".join(parts[:3])[:400]
            if not detail:
                detail = str(ev.get("reason") or res.get("log_tail") or "")[:200]
        except Exception:  # noqa: BLE001 - malformed result_json must not wedge anything
            detail = ""
    if not detail:
        detail = (error_log or "")[:200]
    return detail


def _prior_task_line(t) -> str:
    """One replan-context line per prior task: status, attempt budget,
    duration, and WHY it failed."""
    detail = failure_summary(t["result_json"], t["error_log"])
    extra = f" (attempt {t['attempt']}/{t['max_attempts']}"
    if t["started_at"] and t["updated_at"]:
        try:
            mins = (iso_to_epoch(t["updated_at"])
                    - iso_to_epoch(t["started_at"])) / 60
            if mins >= 1:
                extra += f", ~{mins:.0f}m"
        except Exception:  # noqa: BLE001
            pass
    extra += ")"
    return (f"- [{t['status']}] {t['title']}{extra}"
            + (f": {detail}" if detail else ""))


def planner_session(conn, workflow_id: str) -> str:
    """The workflow's planning session, minted once and reused across replans.

    A replan is a continuation of the same design conversation, not a new one:
    the planner keeps the engine's memory of what it already planned and why.
    The ref is stored on the workflow row so a restart finds the same session.
    """
    wf = repo_workflows.get_workflow(conn, workflow_id)
    current = ""
    if wf is not None:
        try:
            if "session_ref" in wf.keys():
                current = str(wf["session_ref"] or "")
        except AttributeError:  # pragma: no cover - plain dict in tests
            current = str(getattr(wf, "session_ref", "") or "")
    if current:
        return current
    sid = str(uuid.uuid4())
    with immediate(conn):
        conn.execute(
            "UPDATE workflows SET session_ref=?, updated_at=?"
            " WHERE workflow_id=?", (sid, utcnow_s(), workflow_id))
    return sid


def _planner_context(conn, workflow_id: str, prior, settings,
                     wf=None) -> str:
    """Replan context: the workflow capsule, with the text summary as fallback,
    plus the Planner's own block suggestion when the workflow carries one.

    The capsule is the same rolling summary the executor gets, so the planner is
    not handed a second, differently-worded account of the same history. The
    per-task text summary is only used while no capsule exists yet.

    A workflow that blocked and is being replanned carries the Planner's 'how
    to move forward' suggestion recorded at the block
    (``planner.suggestion.suggest_how_to_proceed``, refreshed from the replan
    command payload by ``planner.commands``). It rides along with the replan
    message so the planning conversation continues from the advice it already
    gave instead of re-deriving it; a successful replan clears it, so it is
    handed exactly once.
    """
    ctx = ""
    if prior:
        from ..commands import context_capsule_for
        capsule = context_capsule_for(conn, workflow_id,
                                      max_chars=getattr(
                                          settings, "context_max_wire_bytes", 6144))
        if capsule.strip():
            ctx = f"\n\n## Workflow context\n{capsule}\n"
        else:
            lines = [_prior_task_line(t) for t in prior]
            ctx = prompts.render(conn, "plan_replan", prior="\n".join(lines))
    if wf is None:
        wf = repo_workflows.get_workflow(conn, workflow_id)
    suggestion = ""
    if wf is not None:
        try:
            if "planner_suggestion" in wf.keys():
                suggestion = str(wf["planner_suggestion"] or "")
        except AttributeError:  # pragma: no cover - plain dict in tests
            suggestion = str(getattr(wf, "planner_suggestion", "") or "")
    if suggestion.strip():
        ctx += ("\n\n## Planner suggestion from the block\n"
                f"{suggestion.strip()}\n")
    return ctx


def _deterministic_replan(conn, workflow_id: str, wf, settings) -> str:
    """Replan a marker-carrying pre-planned workflow without the LLM.

    Returns the new workflow status, or '' when this is not a deterministic
    workflow (or its source is gone — then the LLM path is the fallback).

    Conflict-resolution workflows are created with a hand-built brief whose
    gates are only satisfiable inside the seeded worktree; an LLM replan sees
    just the goal text and re-derives both (badly — live finding: it minted
    ``--is-ancestor ... refs/heads/main``, unsatisfiable in a worktree, and
    burned the resolution budget). Rebuild the identical plan from the
    recorded conflict evidence, swap it in, and re-queue the task the failure
    terminalised — reconcile never resurrects reused rows on its own.
    """
    raw = wf["plan_json"] if "plan_json" in wf.keys() else None
    if not raw:
        return ""
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    from . import review
    if (not isinstance(stored, dict)
            or stored.get("deterministic") != review.RESOLUTION_KIND):
        return ""
    src = stored.get("source_workflow") or ""
    src_wf = repo_workflows.get_workflow(conn, src)
    if src_wf is None:
        return ""
    built = review._resolution_plan(conn, src, src_wf, settings)
    if built is None:
        return ""
    _goal, plan = built
    with immediate(conn):
        result = reconcile.apply_replanned_plan(conn, workflow_id,
                                                [dict(e) for e in
                                                 plan["tasks"]])
        revived = _revive_reused(conn, result)
        repo_workflows.set_plan(conn, workflow_id, plan, status="running")
        repo_events.append_event(
            conn, "workflow", workflow_id, "info",
            "deterministic replan: resolution brief rebuilt from the "
            f"recorded conflict evidence, {revived} task(s) re-queued")
        repo_alerts.clear_alert(conn, "plan")
    return "running"


def _revive_reused(conn, result: dict) -> int:
    """Re-queue reused rows a previous failure terminalised.

    reconcile.apply_replanned_plan keeps task identity on a title match and
    never writes status there, so a reused failed/blocked/cancelled row would
    hold workflow_outcome at 'failed' forever: the LLM replan that re-proposes
    the same titles would burn its budget in seconds with zero execution
    (claudio-vscode #1: replans 1 and 2 consumed in ~90 s, 'reused 4,
    created 0', nothing dispatched). Revival is the caller's explicit decision
    (see reconcile_plan docstring) — every replan path makes it.
    """
    revived = 0
    for task_id in result["reused"].values():
        row = repo_tasks.get_task(conn, task_id)
        if row is not None and row["status"] in ("failed", "blocked",
                                                 "cancelled"):
            conn.execute(
                "UPDATE tasks SET status='pending', attempt=0, "
                "lease_token=NULL, lease_expires_at=NULL, "
                "executor_id=NULL, updated_at=? WHERE task_id=?",
                (utcnow_s(), task_id))
            revived += 1
    return revived


def plan_workflow(conn, claudio_p, settings, workflow_id: str,
                  repo: str, base_ref: str = "main") -> str:
    """Plan one workflow. Returns new workflow status.

    Invalid plan -> one repair retry -> else blocked + alert — except a
    vacuous-check failure, which is the planner's mistake to repair: it gets
    ``VACUOUS_REPAIR_BUDGET`` targeted repairs and, if that runs out, a
    replan-bounded deferral in 'planning', never an on-the-spot block (#325).
    A workflow whose stored plan carries the deterministic marker is
    replanned without any LLM call (_deterministic_replan).
    """
    wf = repo_workflows.get_workflow(conn, workflow_id)
    if wf is None:
        raise ValueError(f"unknown workflow {workflow_id}")
    det = _deterministic_replan(conn, workflow_id, wf, settings)
    if det:
        return det
    goal = wf["goal"]
    session_id = planner_session(conn, workflow_id)
    # the objective is recorded as an event so the capsule carries the goal the
    # plan was measured against, not just its outcomes
    repo_events.append_event(conn, "workflow", workflow_id, "info",
                             f"objective: {goal[:200]}")
    # replan context: the prior task set is superseded by the new plan (§8:
    # the planner receives goal + prior results so it does not redo successes)
    prior = repo_tasks.list_tasks(conn, workflow_id)
    prior_ctx = _planner_context(conn, workflow_id, prior, settings, wf)
    # the repository's actual top-level layout, when a checkout is available:
    # the composition path derives each task's writable allowlist from it plus
    # the spec's file locations instead of trusting a generic template
    repo_layout = deliverable_scope.top_level_layout(_wf_workspace(wf))
    # a prior attempt that failed ONLY on writable scope (functional checks
    # passed) is the planner's allowlist mistake: the replan brief for the
    # same title gets a repaired list, not the same one re-dispatched
    scope_failures: dict[str, list[dict]] = {}
    for t in prior:
        if t["status"] != "failed":
            continue
        checks = deliverable_scope.gate_checks(t["result_json"])
        if deliverable_scope.is_scope_only_failure(checks):
            scope_failures[t["title"]] = checks
    max_tasks = min(settings.max_plan_tasks, MAX_PLAN_TASKS)
    base_prompt = (prompts.render(conn, "plan",
                                  max_tasks=max_tasks,
                                  repo=repo, base_ref=base_ref, goal=goal)
                   + prior_ctx)
    # #558: an umbrella goal gets the deterministic code-path trace of its
    # grouped issues appended, so the grouping heuristic is codified in the
    # runtime planning step (and survives repair retries, which rebuild from
    # base_prompt) instead of living only in the criteria module.
    _trace = umbrella_code_path_trace(goal)
    if _trace:
        base_prompt += grouping_trace_block(_trace)
    prompt = base_prompt
    errors: list[str] = []
    plan: Optional[Plan] = None
    transient = False
    agent_stopped = False
    vacuous = False
    vacuous_repairs = 0
    attempt = 0
    while True:
        attempt += 1
        try:
            # no timeout: planning is agentic work too; the stall
            # probe alerts if it wedges
            reply = claudio_p.chat(prompt, session_id=session_id,
                                   approval_mode="off", timeout=None)
            raw = extract_json(reply.final_output)
            plan = Plan.model_validate(raw)
            validate_plan(plan, max_tasks=max_tasks)
            break
        except contracts.VacuousCheckError as exc:
            # A vacuous check is a weak verification command the planner
            # wrote, not an unplanable goal: it gets a dedicated repair
            # budget instead of consuming the single structural retry, and
            # must never block the workflow on the spot (#325).
            transient = False
            agent_stopped = False
            vacuous = True
            errors.append(str(exc)[:300])
            plan = None
            if vacuous_repairs >= VACUOUS_REPAIR_BUDGET:
                break
            vacuous_repairs += 1
            prompt = base_prompt + prompts.render(conn, "plan_repair",
                                                  error=errors[-1])
        except Exception as exc:  # noqa: BLE001 - any LLM failure -> repair retry
            # an unreachable/timed-out endpoint is an infra fault, not a bad
            # goal; it must not be treated the same as an invalid plan. A
            # stopped agent runtime is the same class: operator-startable,
            # so defer and let the next cycle plan (#334).
            agent_stopped = is_agent_not_running(exc)
            transient = isinstance(exc, ClaudioUnavailable) or agent_stopped
            errors.append(str(exc)[:300])
            plan = None
            if attempt >= 2:  # initial + one repair retry
                break
            # keep the full original prompt (goal + schema) — a bare error
            # message gives the model nothing to repair against
            prompt = base_prompt + prompts.render(conn, "plan_repair",
                                                  error=errors[-1])
    if plan is None:
        # A workflow with no plan and no tasks must never be parked in
        # 'blocked' by a momentary endpoint outage: 'blocked' is a dead end
        # (the loop only revisits intake/planning), so the workflow would
        # wedge forever without ever having had a plan. Transient faults stay
        # retryable, bounded by the replan budget so a sustained outage still
        # escalates instead of hot-looping every cycle. (claudio#136 shape.)
        # A planner that keeps proposing vacuous checks is deferred the same
        # way: the planner owns the mistake and gets another cycle; only a
        # spent replan budget ends in 'blocked' (#325).
        if (transient or vacuous) and wf["replans"] < settings.max_replans:
            with immediate(conn):
                n = repo_workflows.bump_replans(conn, workflow_id)
                repo_workflows.set_status(conn, workflow_id, "planning")
                why = ("claudio planner agent is stopped" if agent_stopped
                       else "claudio planner unreachable" if transient
                       else "planner kept proposing a vacuous check")
                repo_alerts.raise_alert(
                    conn, "plan", "warn",
                    f"workflow {workflow_id}: planning deferred, {why} "
                    f"(retry {n}/{settings.max_replans}): "
                    f"{errors[-1] if errors else 'unknown'}")
                repo_events.append_event(
                    conn, "workflow", workflow_id, "warn",
                    f"planning deferred: {why} "
                    f"(retry {n}/{settings.max_replans})")
            return "planning"
        with immediate(conn):
            repo_workflows.set_status(conn, workflow_id, "blocked")
            # A blocked workflow has no tasks and no gate verdict, so without
            # this the UI shows an empty detail page and the operator cannot
            # tell why it is stuck. The validation error becomes the workflow's
            # structured failure reason, surfaced by the API and the UI.
            reason = fixgate.FailureReason(
                code=fixgate.CODE_PLAN_VALIDATION_FAILED,
                issue_ref=(f"#{wf['gh_issue_number']}"
                           if wf["gh_issue_number"] else ""),
                detail=(errors[-1] if errors else "unknown")[:400])
            repo_workflows.set_failure(conn, workflow_id, reason.to_dict())
            # no task exists yet, so the blocking step is the planning step
            # itself; the validation error is the cause
            repo_workflows.set_block_reason(conn, workflow_id, "planning",
                                            reason.detail)
            # the Planner reviews the block it just hit and leaves a 'how to
            # move forward' suggestion on the record (best-effort, never
            # raises); it already holds the planner client for this call
            from .suggestion import suggest_how_to_proceed
            suggest_how_to_proceed(conn, workflow_id, settings,
                                   client=claudio_p)
            repo_alerts.raise_alert(conn, "plan", "error",
                                    f"workflow {workflow_id} unplanable: "
                                    f"{errors[-1] if errors else 'unknown'}")
            repo_events.append_event(conn, "workflow", workflow_id, "error",
                                     "planning failed after repair retry")
            from ..github import projection
            projection.project_workflow_state(conn, workflow_id, repo,
                                              "blocked")
        return "blocked"

    with immediate(conn):
        # a workflow that was blocked and is now planned (e.g. after an
        # operator replan) must not keep serving the stale block reason —
        # or the suggestion that was advice for that stale block
        repo_workflows.set_failure(conn, workflow_id, None)
        repo_workflows.set_block_reason(conn, workflow_id, None, None)
        repo_workflows.set_planner_suggestion(conn, workflow_id, None)
        # replan swap: the fresh plan is reconciled into the existing task set
        # rather than replacing it. Deleting the old rows minted a new task_id
        # per replan, which made the gh_subissue outbox key look unseen and
        # duplicated GitHub sub-issues for work that already had one.
        # reconcile keeps task identity and assigns the sequence_index ladder
        # itself, so UNIQUE(workflow_id, sequence_index) / UNIQUE(workflow_id,
        # title) still hold and the workflow cannot stick in 'planning'.
        planned = []
        for pt in plan.tasks:
            checks = scope_failures.get(pt.title)
            planned.append({
                **pt.model_dump(),
                "brief": build_brief(pt, repo, base_ref, settings,
                                     repo_layout=repo_layout,
                                     scope_failure=checks,
                                     sibling_briefs=(
                                         _sibling_briefs(prior, pt.title)
                                         if checks else None)),
                "max_attempts": settings.max_attempts})
        # Contention-aware scheduling: before the plan's tasks are written,
        # compare each task's target-file set against the in-flight file sets
        # from the contention store. Overlapping tasks are serialized (moved
        # after the wave-0 work, behind their holder's barrier) and each
        # overlap lands as a warn event — the plan output names the holder
        # and the shared paths instead of silently dispatching concurrent
        # edits to the same file.
        sched = contention.plan_schedule(conn, planned,
                                         exclude_workflow=workflow_id)
        planned = sched.tasks
        # NOTE: tasks must NOT inherit the workflow's gh_issue_number —
        # project_tasks_created skips tasks that already carry one, so
        # stamping the parent here silently disabled sub-issue creation.
        # Each task gets its own sub-issue number via the outbox callback.
        # apply_replanned_plan logs its own summary event ("replan: reused N,
        # created M, cancelled K"), so no extra timeline line is needed here.
        result = reconcile.apply_replanned_plan(conn, workflow_id, planned)
        # same revival the deterministic path does: a replan that re-proposes
        # failed titles must re-queue them, or the budget burns unexecuted
        _revive_reused(conn, result)
        # the stored plan document mirrors the scheduled order (contention
        # serialization included) and carries the warnings, so the plan
        # output itself records what was serialized and why
        plan_doc = plan.model_dump()
        by_title = {pt["title"]: pt for pt in plan_doc["tasks"]}
        plan_doc["tasks"] = [{**by_title[td["title"]],
                              "depends_on": list(td["depends_on"])}
                             for td in sched.tasks]
        if sched.warnings:
            plan_doc["contention_warnings"] = list(sched.warnings)
        repo_workflows.set_plan(conn, workflow_id, plan_doc, status="running")
        for w in sched.warnings:
            repo_events.append_event(conn, "workflow", workflow_id, "warn", w)
        # the plan itself is an event, so the next replan's capsule can say what
        # was committed last time, not only how each task ended
        repo_events.append_event(
            conn, "workflow", workflow_id, "info",
            "plan: " + "; ".join(pt.title[:60] for pt in plan.tasks)[:400])
        # a successful plan resolves any earlier deferral/block alert on this
        # probe, so the alert reflects the *current* planning state
        repo_alerts.clear_alert(conn, "plan")
    return "running"
