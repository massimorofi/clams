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
from . import (criteria, dedup, dedupe_child, dedupe_issue,
               deliverable_scope, premise, retry_dedupe)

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
    # prompt-text tasks: a task whose writable scope reaches the composed
    # prompt text (src/clams/prompts.py) hardens a paragraph that already
    # exists there. Ship the current excerpt of that paragraph plus a
    # replace-in-place instruction so the executor edits the existing text
    # instead of appending parallel prose (clams.planner.prompt_excerpt).
    # A task that does not touch the file ships nothing: brief unchanged.
    if not brief.get("prompt_excerpt"):
        from .prompt_excerpt import prompt_excerpt_block
        block = prompt_excerpt_block(conn, brief)
        if block:
            brief["prompt_excerpt"] = block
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
        # #607: ship the prior attempt's summary-vs-code classification (the
        # gate records it in its evidence, persisted verbatim into
        # result_json) so the retry fast path can decide on an unchanged head
        # without the bus-only executor reading the DB.
        try:
            _prev_ev = (json.loads(claimed["result_json"] or "{}")
                        .get("evidence") or {})
            _fc = str(_prev_ev.get("failure_classification") or "")
        except (ValueError, TypeError, AttributeError):
            _fc = ""
        if _fc:
            brief["prior_failure_classification"] = _fc
    return brief


# ------------------------------------------------------------------- landing
# A workflow flagged 'needs_landing' is gate-green work stranded on the
# integration ref: the merge into the base branch conflicted, or the git-less
# planner could not prove it. Legacy behaviour left an operator to raise a
# bespoke resolution workflow by hand. The dispatch pass closes that gap:
# every needs_landing workflow immediately yields a landing follow-up task —
# merge the integration ref, resolve the recorded conflicts, commit — whose
# writable scope is exactly the recorded conflicting paths plus the
# workflow's declared deliverable files
# (:func:`clams.planner.deliverable_scope.landing_scope`), and whose
# verification is the same machine check the manual path uses: the
# integration ref is an ancestor of HEAD and no conflict marker survives.

#: Marker stamped on the follow-up brief: identifies the task as the
#: workflow's landing follow-up, so the pass never mints a second one and the
#: follow-up's own declared deliverables stay out of the workflow's
#: deliverable set.
LANDING_FOLLOWUP_KIND = "landing_followup"


def _brief_of_task_row(row: Any) -> dict:
    try:
        brief = json.loads(row["brief_json"] or "{}")
    except (TypeError, ValueError):
        return {}
    return brief if isinstance(brief, dict) else {}


def _landing_conflicting_paths(conn, workflow_id: str) -> list[str]:
    """The conflicting paths recorded with the workflow's landing events.

    Two writers use this vocabulary: the completion path persists the
    ``needs_landing`` transition with ``{"conflicts": [...]}`` (the aborted
    merge's unmerged index), and the merge-conflict handler records
    ``{"conflicted": [...]}`` on the failed-merge event. Newest record
    first; the first non-empty list wins. An empty result means the workflow
    is needs_landing without a recorded conflict (the git-less planner's
    deferral) — the follow-up is then scoped to the deliverable files only.
    """
    for e in conn.execute(
            "SELECT data FROM events WHERE scope='workflow' AND ref=? "
            "AND data IS NOT NULL ORDER BY event_id DESC", (workflow_id,)):
        try:
            d = json.loads(e["data"])
        except (TypeError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        paths = d.get("conflicts") or d.get("conflicted")
        if paths:
            return [str(p) for p in paths if str(p).strip()]
    return []


def workflow_deliverable_files(conn, workflow_id: str) -> list[str]:
    """The deliverable files the workflow's own tasks declared (#435): each
    brief's ``deliverables`` plus its required ``test_file``, de-duplicated
    in task order. The landing follow-up's own brief is skipped — its scope
    is derived from this set, never added to it."""
    out: list[str] = []
    for t in repo_tasks.list_tasks(conn, workflow_id):
        brief = _brief_of_task_row(t)
        if not brief or brief.get("task_kind") == LANDING_FOLLOWUP_KIND:
            continue
        for d in deliverable_scope.required_deliverables(brief):
            if d not in out:
                out.append(d)
    return out


def _landing_base_ref(conn, workflow_id: str) -> str:
    """The workflow's base branch: the first task brief that names one, else
    'main' — the same rule the completion path's integrate request uses."""
    for t in repo_tasks.list_tasks(conn, workflow_id):
        base = _brief_of_task_row(t).get("base_ref")
        if base:
            return str(base)
    return "main"


def _landing_repo(conn, wf) -> str:
    p = conn.execute("SELECT repo FROM projects WHERE project_id=?",
                     (wf["project_id"],)).fetchone()
    return p["repo"] if p else ""


def landing_followup_plan(conn, workflow_id: str,
                          settings=None) -> Optional[dict]:
    """The follow-up plan a needs_landing workflow yields, or ``None``.

    ``None`` unless the workflow is flagged ``needs_landing`` — green work
    not proven on the base branch. The plan is a single landing task whose
    objective names the recorded conflicting paths and whose writable globs
    (and declared ``deliverables``, so the writable-glob gate validates it
    like any other task) are exactly those paths plus the workflow's
    deliverable files — nothing broader. The plan carries the workflow's
    distinguishing status payload
    (:func:`clams.contracts.workflow_status_payload`) under ``landing``.

    #638: before emitting the merge contract the planner runs the same
    ``git merge-base --is-ancestor`` pre-check the executor uses, against
    the shared clone. When the integration ref is already an ancestor of
    the base tip the work has provably landed, so the task becomes an
    explicit verification-only contract (confirm the ancestry, change
    nothing) instead of a merge that can only no-op — the verdict rides on
    the landing payload as ``ancestry``.
    """
    wf = repo_workflows.get_workflow(conn, workflow_id)
    if wf is None or wf["status"] != contracts.WORKFLOW_NEEDS_LANDING:
        return None
    conflicts = _landing_conflicting_paths(conn, workflow_id)
    deliverables = workflow_deliverable_files(conn, workflow_id)
    scope = deliverable_scope.landing_scope(conflicts, deliverables)
    base_ref = _landing_base_ref(conn, workflow_id)
    branch = contracts.integration_branch(workflow_id)
    repo = _landing_repo(conn, wf)
    if settings is None:
        from ..config import get_settings
        settings = get_settings()
    ancestry = landing.clone_ancestry_status(settings, repo, branch, base_ref)
    files_text = (", ".join(f"`{p}`" for p in conflicts)
                  or "(no conflicting paths were recorded — run the merge "
                     "and resolve whatever conflicts)")
    if ancestry == landing.BRANCH_ALREADY_LANDED:
        objective = (
            f"The finished workflow {workflow_id} is green and its "
            f"integration ref `{branch}` is ALREADY an ancestor of "
            f"`{base_ref}` — verified at plan time with "
            f"`git merge-base --is-ancestor {branch} {base_ref}` against "
            f"the shared clone. This is a verification-only contract: do "
            f"NOT merge, commit or push. Confirm the ancestry in this "
            f"worktree (`git merge-base --is-ancestor {branch} HEAD`) and "
            f"report; the work is on `{base_ref}` already.")
    else:
        objective = (
            f"The finished workflow {workflow_id} is green but not landed "
            f"on `{base_ref}`: its work sits on the integration ref "
            f"`{branch}` and the merge did not complete.\n\n"
            f"Conflicting files: {files_text}\n\n"
            f"In this worktree run `git merge --no-edit {branch}` — the ref "
            f"exists in the shared clone. Resolve every conflict preserving "
            f"BOTH sides' intent: the base branch moved and this workflow's "
            f"gate-passed work must survive; read the conflicted hunks "
            f"instead of picking a side blindly. After resolving, `git add` "
            f"the files and `git commit --no-edit` to conclude the merge. "
            f"Do not push, do not rebase, do not squash.")
    acceptance = (
        f"HEAD has `{branch}` as an ancestor, no conflict markers remain "
        f"anywhere in the tree, and the worktree is clean.")
    brief = {
        "objective": objective,
        "acceptance": acceptance,
        "repo": repo,
        "base_ref": base_ref,
        # an empty scope (no conflicts recorded, no deliverables declared)
        # falls back to the broad merge scope the manual path uses: a brief
        # with no writable glob cannot ship at all
        "writable": list(scope) or ["**"],
        "forbidden": [".env", "**/*.db"],
        "run": [
            f"git merge-base --is-ancestor {branch} HEAD",
            "! grep -rIl '^<<<<<<< ' . --exclude-dir=.git",
        ],
        "deliverables": list(scope),
        "task_kind": LANDING_FOLLOWUP_KIND,
    }
    entry = {
        "title": f"Land workflow {workflow_id} on {base_ref}",
        "objective": objective,
        "acceptance": acceptance,
        "depends_on": [],
        "brief": brief,
    }
    return {
        "tasks": [entry],
        "landing": contracts.workflow_status_payload(
            contracts.WORKFLOW_NEEDS_LANDING,
            {"conflicts": conflicts, "base_ref": base_ref,
             "ancestry": ancestry}),
        "source_workflow": workflow_id,
        "repo": brief["repo"],
        "base_ref": base_ref,
    }


def ensure_landing_followup(conn, workflow_id: str,
                            settings=None) -> Optional[str]:
    """Create the workflow's landing follow-up task, once. Returns the new
    task id, or ``None`` when the workflow is not needs_landing or already
    has its follow-up (open or finished — a second one would re-merge work
    the first already carried)."""
    tasks = repo_tasks.list_tasks(conn, workflow_id)
    for t in tasks:
        if _brief_of_task_row(t).get("task_kind") == LANDING_FOLLOWUP_KIND:
            return None
    plan = landing_followup_plan(conn, workflow_id, settings)
    if plan is None:
        return None
    entry = plan["tasks"][0]
    seq = max((t["sequence_index"] for t in tasks), default=0) + 1
    task_id = repo_tasks.create_task(
        conn, workflow_id, seq, entry["title"], entry["objective"],
        entry["acceptance"], entry["brief"], depends_on=[], max_attempts=3)
    repo_events.append_event(conn, "workflow", workflow_id, "info",
                             f"landing follow-up task {task_id} created"
                             f" (ancestry: "
                             f"{plan['landing'].get('ancestry', 'unknown')})",
                             plan["landing"])
    return task_id


def _close_duplicate_before_dispatch(conn, task_id: str, reason: str,
                                     note: str) -> None:
    """Close a pre-dispatch duplicate through the legal terminal transition.

    The shared close the pre-dispatch dedupe gates use (issue-level
    dedupe-issue, child-goal dedupe-child): the tasks CHECK constraint fixes
    the row-level status vocabulary, so the gate's verdict lives in the event
    and the reason naming what already holds the work rides on the row.
    """
    with immediate(conn):
        repo_tasks.transition(conn, task_id, "cancelled", error_log=reason)
        repo_events.append_event(conn, "task", task_id, "warn",
                                 f"{note}: {reason}")


def dispatch_ready(conn, bus, settings) -> list[str]:
    """pending->ready (deps) then ready->dispatched + outbox publish."""
    with immediate(conn):
        # A needs_landing workflow is actionable on its own, without an
        # operator raising a bespoke resolution workflow by hand: before any
        # promotion, give every workflow stranded in 'needs_landing' its
        # landing follow-up task, so it rides this same dispatch pass.
        for nl in repo_workflows.list_by_status(
                conn, contracts.WORKFLOW_NEEDS_LANDING):
            ensure_landing_followup(conn, nl["workflow_id"], settings)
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
        # Pre-dispatch child-goal dedupe (dedupe-child): a second task for a
        # child goal another task of this workflow already owns must never run
        # beside it. An equivalent task (same child id and task kind/goal
        # signature) that is still open holds the slot: the duplicate is
        # closed, not dispatched in parallel. One that already succeeded
        # delivered the work: the proposal is closed as superseded-already-
        # done through the same terminal closure the issue-level dedupe uses,
        # not re-run (#296 triple land tasks, #400 duplicate confirm tasks).
        # This gate runs *before* the one-in-flight skip below so a duplicate
        # is closed even while its workflow is busy — it must never queue
        # behind its original to be dispatched on a later pass.
        child_dup = dedupe_child.check_task(conn, row)
        if child_dup.status == dedupe_child.DUPLICATE_OPEN:
            _close_duplicate_before_dispatch(
                conn, task_id, child_dup.reason,
                "duplicate task closed before dispatch: equivalent task for "
                "the same child goal is already open")
            continue
        if child_dup.status == dedupe_child.SUPERSEDED:
            _close_duplicate_before_dispatch(
                conn, task_id, child_dup.reason,
                "duplicate task closed as superseded-already-done before "
                "dispatch")
            continue
        if row["workflow_id"] in inflight:
            continue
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
        # Pre-dispatch issue dedupe (dedupe-issue): a second task or retry
        # for an issue whose fix is already on the target branch must never
        # reach an executor. When the branch carries a commit referencing the
        # task's issue and that commit's required checks pass, the work is
        # delivered: the task is closed with the gate's 'already-done'
        # terminal verdict, its reason naming the existing commit, and no
        # dispatch is queued. Anything else — no issue, no referencing commit,
        # checks failing or unconfirmable — dispatches exactly as before.
        # (The row closes as 'cancelled', the legal terminal transition for
        # pre-dispatch closures; the tasks CHECK constraint fixes the status
        # vocabulary, so 'already-done' is the verdict and the commit-
        # referencing reason rides on the row.)
        wf = repo_workflows.get_workflow(conn, row["workflow_id"])
        issue_dup = dedupe_issue.check_task(
            row,
            worktree=_wf_get(wf, "workspace_path"),
            branch=json.loads(row["brief_json"]).get("base_ref") or "main")
        if issue_dup.status == dedupe_issue.ALREADY_DONE:
            _close_duplicate_before_dispatch(
                conn, task_id, issue_dup.reason,
                "duplicate task closed as already-done before dispatch")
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
