"""Executor-runner main loop (§7): consumes clams:tasks, drives Claudio-E over
HTTP, runs the evidence gate, emits events. Stateless: no DB access.

Ack rule: ``task.dispatch`` is XACKed only after ``task.result`` (or
``task.question``) has been emitted, or on fence rejection. Start-up replays
own PEL then XAUTOCLAIMs entries idle > 2x heartbeat. Poison / over-limit
messages go to the DLQ.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Optional

from .. import contracts, gate_baseline, landing, prompts
from ..bus import Bus, Delivered
from ..claudio_client import (ChatResponse, ClaudioClient, ClaudioError,
                              ClaudioUnavailable, SessionNotFound)
from ..context.sessions import EXECUTOR_SCOPE
from ..taxonomy import (ERROR_CODE_AUTH, ERROR_CODE_GENERIC,
                        ERROR_CODE_UNAVAILABLE)
from ..context.workspace import WorkflowLock
from . import budget as budget_mod
from . import carryover
from . import evidence as evidence_mod
from .evidence import EvidenceGate
from .pre_dispatch import auto_complete_evidence, detect_already_done
from .reuse import EvidenceReuseCache, gate_with_reuse
from .worktree import WorktreeManager

log = logging.getLogger("clams.executor")

NEEDS_INPUT_RE = re.compile(
    r"^NEEDS_INPUT:\s*(?P<q>.+?)(?:\nOPTIONS:\s*(?P<opts>.+))?\s*$",
    re.MULTILINE)

#: An agent that correctly concluded "nothing to change" says so with this line;
#: it is the decision event the evidence gate requires for a zero-diff pass.
DECISION_RE = re.compile(r"^DECISION:\s*(?P<d>.+?)\s*$", re.MULTILINE)

#: A merge-landing conflict-resolution task reports its resolution on this
#: single JSON line (the instruction ships in the objective built by
#: clams.planner.review._resolution_plan). Parsed into
#: contracts.MergeResolutionReport and recorded in the evidence, it persists
#: the conflicted-file list, the per-file resolution notes, and the
#: post-resolution verification commands alongside the task result.
MERGE_RESOLUTION_RE = re.compile(
    r"^MERGE_RESOLUTION:\s*(?P<json>\{.*\})\s*$", re.MULTILINE)


def parse_merge_resolution(text: str) -> Optional[dict[str, Any]]:
    """Extract the structured merge-resolution report from the agent's final
    message, or None when absent or malformed.

    Best-effort by design: a missing or broken report must never sink an
    otherwise gate-passing result — the gate (ancestor check + no conflict
    markers + clean tree) is what proves the merge landed; this record is the
    audit trail of how.
    """
    m = MERGE_RESOLUTION_RE.search(text or "")
    if not m:
        return None
    try:
        raw = json.loads(m.group("json"))
        return contracts.MergeResolutionReport.model_validate(raw).model_dump()
    except ValueError:  # json.JSONDecodeError and pydantic ValidationError
        return None


def _utcnow() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def prompt_vars(brief: contracts.Brief) -> dict:
    """Placeholder values for the executor prompt template (clams.prompts)."""
    forbidden_line = (
        f"Forbidden paths (never touch): {', '.join(brief.forbidden)}\n"
        if brief.forbidden else "")
    answer_block = (
        f"\nThe human answered your earlier question: {brief.answer}\n"
        if brief.answer else "")
    prior_failure_block = (
        "PREVIOUS ATTEMPT FAILED THE EVIDENCE GATE "
        "(cumulative history, oldest first):\n"
        f"{brief.prior_failure}\n"
        "The previous attempt's committed work is already on this branch — "
        "inspect it first and fix exactly these failures instead of redoing "
        "the task from scratch.\n\n"
        if brief.prior_failure else "")
    return {
        "objective": brief.objective,
        "acceptance": brief.acceptance,
        "prior_failure_block": prior_failure_block,
        "writable": ", ".join(brief.writable),
        "forbidden_line": forbidden_line,
        # one numbered command per line: the gate executes each list entry
        # separately, and a "; "-joined line is ambiguous when a command
        # itself contains shell separators
        "run": "\n".join(f"{i}. {cmd}"
                         for i, cmd in enumerate(brief.run, 1)),
        "max_turns": brief.max_turns,
        "answer_block": answer_block,
        "context_block": context_block(brief),
    }


def context_block(brief: contracts.Brief) -> str:
    """The rendered workflow capsule, formatted for prompt injection.

    Empty string when the planner shipped no capsule (per_task mode, or a
    workflow with no context yet), so a prompt that does not want it is
    byte-identical to the historical one.
    """
    capsule = (getattr(brief, "context_capsule", None) or "").strip()
    if not capsule:
        return ""
    return ("WORKFLOW CONTEXT (already-established state from earlier tasks of "
            "this session — do not redo it):\n" + capsule + "\n")


def learnings_block(brief: contracts.Brief) -> str:
    """The Recorded Learnings section the planner shipped, already rendered.

    Empty when the task is not a patch or the learnings store had nothing to
    say, so the prompt stays byte-identical to the pre-feature one.
    """
    return str(getattr(brief, "learnings_block", None) or "")


def prompt_excerpt_block(brief: contracts.Brief) -> str:
    """The current prompt-paragraph excerpt + replace-in-place instruction the
    planner shipped for a task that edits clams.prompts itself.

    Empty for every other task, so its prompt stays byte-identical to the
    pre-feature one.
    """
    return str(getattr(brief, "prompt_excerpt", None) or "")


def build_prompt(brief: contracts.Brief) -> str:
    # the planner may ship an operator-edited template on the brief;
    # otherwise the built-in default from clams.prompts is rendered
    template = brief.prompt_template or prompts.PROMPTS["executor_task"].default
    text = prompts.render_template(template, "executor_task",
                                   **prompt_vars(brief))
    # The built-in template has no {context_block} placeholder (an operator
    # template may add one), so the capsule is appended here — appending is the
    # only way it reaches the agent without editing every stored template.
    block = context_block(brief)
    if block and block.strip() not in text:
        text = f"{text}\n\n{block}"
    # same discipline for the recorded learnings the planner injected
    learnings = learnings_block(brief)
    if learnings and learnings.strip() not in text:
        text = f"{text}\n\n{learnings}"
    # and for the prompt-text excerpt: the agent hardening a paragraph in
    # clams.prompts sees the current text and edits it in place
    excerpt = prompt_excerpt_block(brief)
    if excerpt and excerpt.strip() not in text:
        text = f"{text}\n\n{excerpt}"
    return text


def detect_needs_input(text: str) -> Optional[tuple[str, list[str]]]:
    m = NEEDS_INPUT_RE.search(text or "")
    if not m:
        return None
    opts = [o.strip() for o in (m.group("opts") or "").split("|") if o.strip()]
    return m.group("q").strip(), opts


#: The executor stops with this marker when the session is waiting on a human
#: approval (a gated tool call, a sign-off only a person may give). The work
#: is neither done nor wrong, so running the evidence gate over the
#: half-finished tree would fail the attempt for something the agent was
#: never allowed to finish — burning a retry and, at the end of the ladder,
#: marking the task failed. Like NEEDS_INPUT the marker parks the task in the
#: resumable ``waiting_input`` state: the attempt count is untouched, the
#: worktree is kept, and the human approval resumes the same session.
AWAITING_APPROVAL_RE = re.compile(
    r"^[ \t]*AWAITING[ _-]*APPROVAL\b[ \t]*:?[ \t]*(?P<reason>.*)$",
    re.IGNORECASE | re.MULTILINE)

#: Reason recorded when the marker carries none of its own.
AWAITING_APPROVAL_DEFAULT_REASON = ("the executor stopped pending a human "
                                    "approval")


def detect_awaiting_approval(text: str) -> Optional[str]:
    """Return the approval reason when the final output carries the
    awaiting-approval marker, else ``None``.

    The marker must start its own line (like ``NEEDS_INPUT:``) so prose that
    merely mentions an approval — "the PR is awaiting approval" — never parks
    a task that actually finished its work.
    """
    m = AWAITING_APPROVAL_RE.search(text or "")
    if not m:
        return None
    reason = " ".join((m.group("reason") or "").split())
    return reason or AWAITING_APPROVAL_DEFAULT_REASON


class ExecutorRunner:
    def __init__(self, settings, bus: Bus, claudio: ClaudioClient,
                 wt: WorktreeManager, *, version: str = "2.0.0",
                 context=None, usage_sink=None, contention_sink=None):
        self.s = settings
        self.bus = bus
        self.claudio = claudio
        self.wt = wt
        self.version = version
        self.executor_id = settings.executor_id
        self._stop = threading.Event()
        self._last_reap = 0.0
        # dispatches held back by the operator-pause gate, in arrival order.
        # Their messages stay unacked, so a runner restart while paused
        # redelivers them instead of losing the work.
        self._deferred: list[Delivered] = []
        # Optional ContextService-like collaborator (session_for /
        # invalidate_session / capsule / checkpoint_sha / set_checkpoint). The
        # runner stays bus-only by default; when a context is wired (per_workflow
        # mode) it becomes the authority on the workflow's session and
        # checkpoint instead of a per-task uuid4.
        self.context = context
        # Where one row per chat call goes: a sqlite3.Connection (upserts
        # context_usage) or any object exposing record(**row).
        self.usage_sink = usage_sink
        # The file-contention store (clams.db.repo_contention): where the
        # paths a task actually edited are recorded as its workflow's claim
        # on those files, and from which the claim is dropped when the
        # workflow ends. Same injection pattern as usage_sink: a
        # sqlite3.Connection (the runner calls repo_contention and commits)
        # or any object exposing record_touches(workflow_id, paths) and
        # clear(workflow_id). None keeps the runner store-free — contention
        # accounting is an optimisation for the planner, never a verdict.
        self.contention_sink = contention_sink
        #: every usage row this runner wrote, in call order (tests + forensics)
        self.usage_rows: list[dict] = []
        # Passing gate evidence, keyed on the exact evaluated commit plus the
        # gate-input fingerprint (base ref, changed-file set, toolchain state,
        # run commands). A redelivered task whose HEAD already carries matching
        # PASS evidence is completed from the cache without re-running any gate
        # command; any fingerprint change misses and re-runs (see executor.reuse).
        self.evidence_cache = EvidenceReuseCache()
        # Cumulative transcript usage per executor session. Once a session's
        # total crosses the warn threshold, the next prompt for that session
        # carries a budget warning (keep output compact / redirect to files).
        # Configured off Settings when the operator added the fields; the
        # module defaults apply otherwise.
        self.transcript = budget_mod.TranscriptBudget.from_settings(settings)

    # ------------------------------------------------------------------ setup
    def startup(self) -> None:
        if hasattr(self.bus, "ensure_group"):
            self.bus.ensure_group(self.s.stream_tasks, self.s.group_executors)
        # replay own PEL, then claim stragglers from dead runners
        for d in self.bus.replay_pending(self.s.stream_tasks,
                                         self.s.group_executors,
                                         self.executor_id):
            self._handle(d)
        # A LIVE task's dispatch message stays unacked in the PEL for its whole
        # duration, so PEL idle time alone never proves the owner dead — a
        # short threshold lets a booting runner steal another runner's
        # in-flight task and run it twice (the on_started owner fence now
        # rejects the DB takeover, but the duplicate session still burns LLM).
        # Only claim stragglers once their running lease could not still be
        # renewed by the watchdog: lease TTL + one probe of slack.
        idle_ms = (self.s.lease_running_extend_s
                   + self.s.watchdog_probe_interval_s) * 1000
        for d in self.bus.autoclaim(self.s.stream_tasks, self.s.group_executors,
                                    self.executor_id, idle_ms):
            self._handle(d)

    def run_forever(self) -> None:
        # executor.alive must flow even while a task blocks the loop (no
        # duration timeout anymore) — including startup PEL replay; otherwise
        # the watchdog's executors probe declares the runner dead mid-task
        threading.Thread(target=self._alive_beat, daemon=True,
                         name="clams-alive").start()
        self.startup()
        while not self._stop.is_set():
            self._cycle()

    def _alive_beat(self) -> None:
        while not self._stop.wait(self.s.executor_alive_interval_s):
            try:
                self._emit_alive()
            except Exception:  # noqa: BLE001
                log.exception("alive beat failed")

    def stop(self) -> None:
        self._stop.set()

    def _cycle(self) -> None:
        self._maybe_reap()
        self._drain_deferred()
        got = self.bus.read(self.s.stream_tasks, self.s.group_executors,
                            self.executor_id, count=self.s.executor_capacity,
                            block_ms=1000)
        for d in got:
            self._handle(d)

    # ------------------------------------------------------------- pause gate
    def _paused(self) -> bool:
        """Is an operator pause active? The runner is stateless (no DB), so it
        reads the flag the planner projects from runtime_state each cycle.

        Fails open: a bus error must not wedge a healthy runner, and the
        planner already refuses to *dispatch* while paused — this gate only
        closes the gap for dispatches that were queued before the pause.
        """
        try:
            return self.bus.get_flag(self.s.pause_flag_key) is not None
        except Exception:  # noqa: BLE001 - bus hiccup is not a pause
            log.warning("pause flag read failed; treating as not paused")
            return False

    def _drain_deferred(self) -> None:
        """Run the dispatches the pause gate held back, in arrival order.

        A message purged from the stream while deferred (its task was cancelled
        — cancel is the one case that XDELs a queued dispatch) is dropped:
        running it would burn a session only for the DB fence to reject the
        result, which is exactly the live finding the purge exists to prevent.
        """
        if not self._deferred or self._paused():
            return
        deferred, self._deferred = self._deferred, []
        for d in deferred:
            if not self.bus.contains(self.s.stream_tasks, d.id):
                log.info("dispatch %s purged while paused: dropped", d.id)
                continue
            self._handle(d)

    # ---------------------------------------------------------------- handlers
    def _retry_base(self, brief, task_id: str, attempt: int,
                    workflow_id: str = "") -> str:
        """Base ref for a new worktree.

        Precedence: attempt N>1 seeds from attempt N-1's branch (work reuse);
        otherwise the workflow's integration ref, which carries every
        predecessor task's gate-passed work; otherwise the workflow base ref.

        The integration tier is what stops a chained task from wasting its
        first attempt: seeded from base_ref it finds none of its dependencies'
        files, recreates them, and is then failed by the scope gate for the
        recreation (claudio#133 T5, T6).
        """
        if attempt > 1:
            prev = self.wt.branch_name(task_id, attempt - 1)
            if self.wt.ref_exists(brief.repo, prev):
                log.info("task %s attempt %d: seeding from %s",
                         task_id, attempt, prev)
                return prev
        if workflow_id:
            integ = self.wt.integration_branch(workflow_id)
            if self.wt.ref_exists(brief.repo, integ):
                log.info("task %s attempt %d: seeding from %s",
                         task_id, attempt, integ)
                return integ
        return brief.base_ref

    def _integrate_workflow(self, msg: contracts.WorkflowIntegrate) -> None:
        """Land a finished workflow's merged work on the base branch.

        Best-effort by construction: the message is acked either way, so a
        conflict or a protected branch cannot replay forever, and the outcome
        travels back to the planner as an event so it becomes an alert instead
        of a log line nobody reads.
        """
        # The workflow reached 'done' — that request is the runner's completion
        # signal — so its claim on files ends here whatever the merge decides.
        self._clear_contention(msg.workflow_id)
        sha = ""
        # #496: check branch ancestry before landing. An integration ref that
        # is already an ancestor of the base tip means the work landed
        # already (operator merge, or a re-triggered integrate) — merging
        # again is a no-op push at best. A ref that does not contain the
        # current base tip is stale: the landing will be a real merge (and
        # may conflict), which the log line below makes visible instead of
        # letting it surface only as a conflict alert later. The check is
        # best-effort: an unresolvable ref must not block the merge attempt.
        try:
            status = landing.branch_ancestry_status(
                self.wt.repo_dir(msg.repo), msg.integration_branch,
                msg.base_ref)
        except Exception:  # noqa: BLE001
            status = landing.BRANCH_UNKNOWN
        if status == landing.BRANCH_ALREADY_LANDED:
            log.info("workflow %s: %s already landed on %s; nothing to merge",
                     msg.workflow_id, msg.integration_branch, msg.base_ref)
            ok, detail = True, f"already landed on {msg.base_ref}"
            # The base tip is the cleanup anchor the real merge would have
            # returned: task branches merged into it are still litter to
            # delete, so the no-op path must not skip branch cleanup.
            try:
                sha = landing.base_tip(self.wt.repo_dir(msg.repo),
                                       msg.base_ref) or ""
            except Exception:  # noqa: BLE001
                sha = ""
        else:
            if status == landing.BRANCH_STALE:
                log.warning("workflow %s: %s is stale against %s (base moved "
                            "ahead); landing will be a merge, not a ff",
                            msg.workflow_id, msg.integration_branch,
                            msg.base_ref)
            auto_resolved: list[dict] = []
            try:
                sha = self.wt.merge_to_base(msg.repo, msg.integration_branch,
                                            msg.base_ref,
                                            auto_resolved=auto_resolved)
                ok, detail = True, sha[:10]
                if auto_resolved:
                    # the hotspot driver resolved conflicts on the landing
                    # merge; name what it took (file + strategy) in the
                    # landing result so the workflow event log shows what was
                    # auto-resolved
                    detail += "; auto-resolved: " + ", ".join(
                        f"{r['file']} ({r['strategy']})"
                        for r in auto_resolved)
            except Exception as exc:  # noqa: BLE001
                log.warning("workflow %s: merge into %s failed: %s",
                            msg.workflow_id, msg.base_ref, exc)
                ok, detail = False, str(exc)[:600]
        if ok and sha and getattr(self.s, "cleanup_merged_branches", False):
            # The workflow landed on the base branch; its pushed task
            # branches are now merged litter (their commits and shas live
            # on the base branch and in the attempt history). Best-effort:
            # a cleanup failure must not change the integration outcome.
            try:
                deleted = self.wt.cleanup_merged_branches(msg.repo, sha)
                if deleted:
                    log.info("workflow %s: deleted %d merged task "
                             "branch(es): %s", msg.workflow_id, len(deleted),
                             ", ".join(deleted))
            except Exception as exc:  # noqa: BLE001
                log.warning("workflow %s: merged-branch cleanup failed: %s",
                            msg.workflow_id, exc)
        try:
            self.bus.publish(
                self.s.stream_events,
                contracts.dump_message(contracts.WorkflowIntegrated(
                    workflow_id=msg.workflow_id, base_ref=msg.base_ref,
                    ok=ok, detail=detail)))
        except Exception:  # noqa: BLE001
            log.exception("workflow %s: could not report integration outcome",
                          msg.workflow_id)

    def _handle(self, d: Delivered) -> None:
        try:
            msg = contracts.parse_message(d.payload)
        except contracts.ContractError as exc:
            log.error("poison message %s: %s", d.id, exc)
            self.bus.push_dlq(self.s.stream_dlq, d.payload, f"undecodable: {exc}")
            self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
            return
        if d.deliveries > self.s.dlq_max_deliveries:
            self.bus.push_dlq(self.s.stream_dlq, d.payload,
                              f"max deliveries {d.deliveries}")
            self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
            return
        if msg.type == "task.cancel":
            self._capture_carryover(msg)
            self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
            return
        if msg.type == "workflow.integrate":
            self._integrate_workflow(msg)
            self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
            return
        if msg.type != "task.dispatch":
            self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
            return
        if self._paused():
            # Operator pause: do not start a claudio session for queued work.
            # Leave the message unacked (it stays in the stream + PEL) and
            # hold it in memory; _drain_deferred runs it on resume, and a
            # restart while paused replays it through this same gate.
            log.info("task %s: paused — dispatch %s deferred until resume",
                     msg.task_id, d.id)
            if not any(x.id == d.id for x in self._deferred):
                self._deferred.append(d)
            return
        try:
            self.run_task(msg, d)
        except Exception:  # noqa: BLE001 - a runner bug must never kill the
            # process: an unacked message would autoclaim-replay and re-run
            # the whole task on every restart (crash loop, claudio#133)
            log.exception("task %s: unhandled runner error", msg.task_id)
            try:
                self._emit_result(msg, "failed", session_ref="", branch="",
                                  evidence={"reason": "runner: internal "
                                              "error (see runner logs)"},
                                  log_tail="runner internal error",
                                  error_code="infra:runner")
                self.bus.ack(self.s.stream_tasks, self.s.group_executors,
                             d.id)
            except Exception:  # noqa: BLE001 - leave unacked for redelivery
                log.exception("task %s: degraded result emit failed",
                              msg.task_id)

    # ------------------------------------------------------ cancellation carryover
    def _capture_carryover(self, msg: contracts.TaskCancel) -> None:
        """Snapshot a cancelled task's uncommitted work for its successor.

        When a task is cancelled mid-run, its worktree (kept after the run
        until the reaper ages it out) may hold a partial diff the successor
        should start from. Capture it into the carryover store so the next
        task of the same workflow seeds from it. Best-effort: a missing
        worktree, a clean tree, or a git error all just mean nothing to carry
        and never affect the ack.
        """
        if not getattr(msg, "repo", "") or not getattr(msg, "workflow_id", ""):
            return  # legacy cancel message without carryover scope fields
        try:
            carryover.capture_cancelled_worktree(
                self.wt, msg.repo, msg.task_id, msg.attempt, msg.workflow_id)
        except Exception:  # noqa: BLE001 - carryover must never block the ack
            log.exception("task %s: cancellation carryover capture failed",
                          msg.task_id)

    # ---------------------------------------------------------- contention store
    def _record_contention(self, workflow_id: str,
                           paths: Iterable[str]) -> None:
        """Claim *paths* for *workflow_id* in the file-contention store.

        Called with the paths the task actually edited (the gate's
        ``changed_files``, derived from the git diff of the task's worktree)
        so the planner's next plan can serialize against this workflow's
        in-flight files (see clams.planner.contention). Recorded for failed
        outcomes too: a failed attempt's worktree is kept for the retry, so
        the workflow is still touching those paths.

        Best-effort by construction — the contention view is an optimisation
        for future planning, never this task's verdict: any store error is
        logged and swallowed, never allowed to change the result or the ack.
        """
        sink = self.contention_sink
        if sink is None or not workflow_id:
            return
        try:
            record = getattr(sink, "record_touches", None)
            if callable(record):
                record(workflow_id, list(paths))
            elif hasattr(sink, "execute"):
                from ..db import repo_contention
                repo_contention.record_touches(sink, workflow_id, paths)
                sink.commit()
        except Exception:  # noqa: BLE001 - never fatal, see above
            log.exception("workflow %s: contention record failed",
                          workflow_id)

    def _clear_contention(self, workflow_id: str) -> None:
        """Drop *workflow_id*'s entries from the contention store: the
        workflow reached a terminal state, so its claim on files is over.

        Best-effort, same contract as :meth:`_record_contention`.
        """
        sink = self.contention_sink
        if sink is None or not workflow_id:
            return
        try:
            clear = getattr(sink, "clear", None)
            if callable(clear):
                clear(workflow_id)
            elif hasattr(sink, "execute"):
                from ..db import repo_contention
                repo_contention.clear(sink, workflow_id)
                sink.commit()
        except Exception:  # noqa: BLE001 - never fatal
            log.exception("workflow %s: contention clear failed", workflow_id)

    def _sweep_terminal_contention(self) -> None:
        """Clear the store's entries for workflows whose status has ended
        their claim on files (done/failed/blocked/cancelled).

        'completed' reaches the runner as a ``workflow.integrate`` request
        (cleared directly in :meth:`_integrate_workflow`), but a workflow
        that *failed* produces no message on the executor stream — the
        runner learns its terminal status from the ``workflows`` table. So
        whenever the runner touches the store it also sweeps rows whose
        workflow has gone terminal since the last sweep. The store's own
        ``in_flight_file_sets`` already hides those workflows from readers;
        this is the physical removal the store's docstring reserves
        ``clear`` for, driven from the runner side.

        Connection sinks only (a duck-typed sink owns its own lifecycle), and
        only when the sink's database carries the ``workflows`` table;
        anything else is a silent no-op.
        """
        sink = self.contention_sink
        if sink is None or not hasattr(sink, "execute"):
            return
        if callable(getattr(sink, "record_touches", None)):
            return  # duck-typed sink: it decides what terminal means
        try:
            from ..db import repo_contention
            marks = ",".join("?" * len(repo_contention.NOT_IN_FLIGHT_STATUSES))
            sink.execute(
                f"DELETE FROM {repo_contention.TABLE} WHERE workflow_id IN "
                f"(SELECT workflow_id FROM workflows WHERE status IN ({marks}))",
                repo_contention.NOT_IN_FLIGHT_STATUSES)
            sink.commit()
        except Exception:  # noqa: BLE001 - housekeeping, never fatal
            log.debug("contention terminal sweep skipped (no workflows "
                      "table on the sink?)", exc_info=True)

    # ------------------------------------------------------- workflow context
    @property
    def _per_workflow(self) -> bool:
        return str(getattr(self.s, "workflow_session_mode", "per_task")) \
            == "per_workflow"

    def _session_live(self, session_ref: str) -> bool:
        """Is ``session_ref`` still resumable on the agent?"""
        if not session_ref:
            return False
        probe = getattr(self.claudio, "session_exists", None)
        if not callable(probe):
            return True          # no probe available: let chat() be the judge
        try:
            return bool(probe(session_ref))
        except Exception:  # noqa: BLE001 - a failing probe is not "dead"
            return True

    def _resolve_session(self, msg: contracts.TaskDispatch,
                         per_wf: bool) -> tuple[str, int]:
        """The session to run this task on, and its generation.

        Order (the unconditional uuid4 mint is gone from here):
          1. ``brief.session_ref`` when the agent says it is still live — this
             is what makes a retry continue the same conversation;
          2. the workflow's stored session (the context registry allocates it
             once and hands the same ref to every later task of the workflow);
          3. a freshly created ref, recorded on the registry when there is one.
        """
        brief = msg.brief
        wf = msg.workflow_id
        if brief.session_ref and self._session_live(brief.session_ref):
            gen = int(brief.session_gen or 0) or 1
            return brief.session_ref, gen
        if self.context is not None:
            try:
                rec = self.context.session_record(
                    wf, EXECUTOR_SCOPE, task_id=msg.task_id)
                return rec.session_ref, int(rec.session_gen)
            except Exception:  # noqa: BLE001 - fall through to a fresh mint
                log.exception("task %s: context session lookup failed",
                              msg.task_id)
        # No registry and no live ref: mint one. Also the last resort after a
        # SessionNotFound rollover (see _roll_session).
        return str(uuid.uuid4()), max(1, int(brief.session_gen or 1))

    def _roll_session(self, msg: contracts.TaskDispatch,
                      per_wf: bool) -> tuple[str, int]:
        """Replace a dead session and return the new ``(ref, gen)``.

        The task is still doable — only the agent's memory of it is gone — so the
        runner rolls the session and retries instead of failing the task.
        """
        if self.context is not None:
            try:
                rec = self.context.invalidate_session(
                    msg.workflow_id, EXECUTOR_SCOPE, task_id=msg.task_id,
                    reason="session_not_found")
                # ContextService.invalidate_session returns the bare new ref
                # (str); the session-record API returns a record. Accept both
                # so the rolled ref/gen always come from the registry — a
                # swallowed AttributeError here would silently mint an
                # unrecorded uuid and diverge from the planner's view.
                if isinstance(rec, str):
                    rec = self.context.session_record(
                        msg.workflow_id, EXECUTOR_SCOPE, task_id=msg.task_id)
                return rec.session_ref, int(rec.session_gen)
            except Exception:  # noqa: BLE001
                log.exception("task %s: session rollover failed", msg.task_id)
        return str(uuid.uuid4()), max(1, int(msg.brief.session_gen or 1)) + 1

    def _checkpoint_sha(self, workflow_id: str,
                        brief: contracts.Brief) -> str:
        """The commit the workflow context is consistent with (may be empty)."""
        if self.context is not None and workflow_id:
            try:
                sha = self.context.checkpoint_sha(workflow_id)
                if sha:
                    return str(sha)
            except Exception:  # noqa: BLE001
                log.exception("task: checkpoint_sha lookup failed")
        return str(brief.checkpoint_sha or "")

    def _advance_checkpoint(self, workflow_id: str, sha: str) -> str:
        """Move the checkpoint forward after a gate pass; returns the new sha."""
        if not sha:
            return ""
        if self.context is not None and workflow_id:
            try:
                self.context.set_checkpoint(workflow_id, sha,
                                            reason="gate pass")
            except Exception:  # noqa: BLE001
                log.exception("task %s: checkpoint advance failed", workflow_id)
        return sha

    def _context_tokens(self, brief: contracts.Brief, workflow_id: str) -> int:
        capsule = (brief.context_capsule or "")
        if not capsule and self.context is not None and workflow_id:
            try:
                cached = self.context.cached_capsule(workflow_id)
                capsule = (cached[0] or "") if cached else ""
            except Exception:  # noqa: BLE001
                capsule = ""
        if not capsule:
            return 0
        try:
            from ..context.capsule import count_tokens
            return int(count_tokens(capsule))
        except Exception:  # noqa: BLE001
            return len(capsule) // 4

    def _decision_event(self, msg: contracts.TaskDispatch,
                        final: str) -> Optional[dict[str, Any]]:
        """Why a task legitimately needed no file change, if there is one.

        Sourced from the workflow's context events (a recorded ``decision``) and
        otherwise from an explicit ``DECISION:`` line in the agent's answer. A
        zero-diff task with no decision behind it stays a gate failure, so a
        session that quietly did nothing cannot pass.
        """
        if self.context is not None and msg.workflow_id:
            try:
                for ev in self.context.events(msg.workflow_id, limit=200):
                    if getattr(ev, "task_id", None) not in (None, msg.task_id):
                        continue
                    if str(getattr(ev, "kind", "")) == "decision":
                        return {"kind": "decision",
                                "task_id": msg.task_id,
                                "detail": getattr(ev, "body", "")
                                          or getattr(ev, "title", "")}
            except Exception:  # noqa: BLE001
                pass
        m = DECISION_RE.search(final or "")
        if not m:
            return None
        return {"kind": "decision", "task_id": msg.task_id,
                "detail": m.group("d").strip()}

    def _acquire_lock(self, workspace: Any, workflow_id: str):
        """Exclusive lock on the workflow workspace (per_workflow mode).

        Two tasks of one workflow sharing a session must not run in the same
        directory at the same time; the lock is bounded, and a timeout is a
        requeue (WorkspaceLockTimeout is a TimeoutError), never a task failure.

        The lock file sits *beside* the shared worktree (``wf-<id>.clams.lock``
        in the project directory) rather than inside it: a lock file in the
        worktree would dirty the tree the clean-tree gate checks, and creating
        the directory early would make ``git worktree add`` refuse it.
        """
        workspace = Path(workspace)
        return WorkflowLock(workspace.parent,
                            lock_filename=f"{workspace.name}.clams.lock",
                            settings=self.s).acquire()

    @staticmethod
    def _release(lock) -> None:
        if lock is None:
            return
        try:
            lock.release()
        except Exception:  # noqa: BLE001
            pass

    def _executor_prompt(self, brief: contracts.Brief, session_ref: str) -> str:
        """The task prompt, with the transcript-budget warning appended.

        The warning is injected into the executor's context (the prompt)
        when the session's cumulative transcript usage crosses the
        configured threshold — before the practical size budget is reached —
        so the agent can switch to compact output / file redirection while
        there is still room to finish. It is injected once per crossing:
        later prompts on the same crossing stay silent. A rolled-over
        session has a fresh transcript, so its usage starts at zero again
        and a future crossing warns afresh.
        """
        text = build_prompt(brief)
        warning = self.transcript.warning_for(session_ref)
        if warning:
            text = f"{text}\n\n{warning}"
        return text

    def _pre_dispatch_detection(self, msg: contracts.TaskDispatch,
                                brief: contracts.Brief,
                                worktree: Any,
                                base_ref: str) -> Optional[dict[str, Any]]:
        """Consult the pre-dispatch already-done detector for a first attempt.

        ``base_ref`` is the same base the gate will record under (``gate_base``
        in :meth:`run_task`): the reuse-cache key is computed from the base
        ref, so the detector and the gate must derive it from one value for
        pre-dispatch and gate evidence to be shared (#527).

        Returns the verdict dict when the work is already true of the current
        HEAD (gate commands already pass on the tree the attempt would start
        from, or the declared deliverables are already implemented), else
        None. A detector error is not-done: a check that cannot be made must
        never block the dispatch that used to happen unconditionally.
        """
        try:
            detection = detect_already_done(
                worktree, brief.model_dump(), base_ref,
                cache=self.evidence_cache,
                request_id=f"{msg.task_id}:{msg.attempt}")
        except Exception:  # noqa: BLE001 - a failed check is not-done
            log.exception("task %s: pre-dispatch detection failed; "
                          "dispatching normally", msg.task_id)
            return None
        return detection if detection.get("already_done") else None

    def run_task(self, msg: contracts.TaskDispatch, d: Delivered) -> None:
        brief = msg.brief
        per_wf = self._per_workflow
        wf = msg.workflow_id
        wt_name = self.wt.workflow_name(wf) if per_wf else None
        lock: Optional[Any] = None
        worktree: Optional[Any] = None
        session_ref, session_gen = self._resolve_session(msg, per_wf)
        checkpoint_before = self._checkpoint_sha(wf, brief)
        context_tokens = self._context_tokens(brief, wf)
        usage: dict[str, Any] = {}
        try:
            if per_wf:
                lock = self._acquire_lock(
                    self.wt.worktree_path(brief.repo, msg.task_id,
                                          msg.attempt, name=wt_name), wf)
            # retry work reuse: seed attempt N>1 from attempt N-1's branch so
            # correct work is kept and the agent fixes only what failed
            # (live finding, claudio#58 T2: a 90-min committed attempt was
            # redone from scratch because the retry started from base_ref)
            if per_wf:
                # one workspace for the whole workflow: it is seeded once, from
                # the checkpoint, and every later task re-opens the same tree
                base = checkpoint_before or brief.base_ref
            else:
                base = self._retry_base(brief, msg.task_id, msg.attempt,
                                        msg.workflow_id)
            worktree, branch = self.wt.add(brief.repo, msg.task_id,
                                           msg.attempt, base,
                                           name=wt_name, reuse=per_wf)
            # The exact commit this attempt starts from: add() branches from
            # the current HEAD of the seed ref, and the gate must measure
            # against that same commit — a clone-local base ref that lags the
            # branch tip would hide commits already on the branch from the
            # gate's run checks and charge them to this task's diff.
            try:
                seed_sha = self.wt.head_commit(worktree)
            except Exception:  # noqa: BLE001 - provenance, never fatal
                seed_sha = ""
        except Exception as exc:  # noqa: BLE001
            self._release(lock)
            self._emit_result(msg, "failed", session_ref=session_ref, branch="",
                              evidence={"reason": f"worktree: {exc}"},
                              log_tail=str(exc), error_code="infra:worktree")
            self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
            return

        try:
            # cancellation carryover: a fresh per-task tree of this workflow
            # starts from the partial diffs its cancelled predecessors left
            # (per_workflow mode shares one workspace, so the uncommitted
            # changes are already in the tree and there is nothing to seed).
            # Best-effort: a conflicting patch is parked, never fatal.
            if not per_wf:
                try:
                    carried = carryover.seed_successor_from_carryover(
                        self.wt, msg.workflow_id, worktree)
                    if carried:
                        log.info("task %s: seeded from cancelled-task "
                                 "carryover: %s", msg.task_id,
                                 ", ".join(carried))
                except Exception:  # noqa: BLE001 - seeding never blocks dispatch
                    log.exception("task %s: carryover seeding failed",
                                  msg.task_id)
            # pre-dispatch already-done gate (#332, #431): a task about to
            # receive its FIRST attempt is checked against the current HEAD
            # before any session is paid for. When the gate commands already
            # pass, or the brief's declared deliverables are already
            # implemented on this tree, the task is completed without
            # dispatching an attempt at all — no session, no gate re-run.
            # A not-done verdict (or a detector error) falls straight through:
            # dispatch proceeds exactly as before.
            # #527: the reuse-cache key is computed from the base ref, so the
            # pre-dispatch detector must consult the cache with the SAME base
            # the gate records under — one shared key derivation, one shared
            # evidence. gate_base only reads values already resolved above,
            # so it is computed here and reused by the gate below.
            gate_base = brief.base_ref
            if seed_sha and not checkpoint_before and base == brief.base_ref:
                gate_base = seed_sha
            if msg.attempt == 1:
                detection = self._pre_dispatch_detection(
                    msg, brief, worktree, gate_base)
                if detection is not None:
                    evidence = auto_complete_evidence(detection)
                    log.info("task %s: %s", msg.task_id, evidence["reason"])
                    self._emit_result(msg, "success", session_ref=session_ref,
                                      branch=branch,
                                      commit_sha=str(
                                          detection.get("head_commit") or ""),
                                      evidence=evidence, changed_files=[],
                                      log_tail="", error_code="",
                                      session_gen=session_gen,
                                      checkpoint_before=checkpoint_before,
                                      checkpoint_after=checkpoint_before,
                                      context_tokens=context_tokens,
                                      usage={})
                    self.bus.ack(self.s.stream_tasks, self.s.group_executors,
                                 d.id)
                    if not per_wf:
                        self.wt.remove(brief.repo, msg.task_id, msg.attempt)
                    return
            self._emit("task.started", msg, session_ref=session_ref,
                       extra={"executor_id": self.executor_id,
                              "session_gen": session_gen,
                              "checkpoint_before": checkpoint_before,
                              "checkpoint_after": checkpoint_before,
                              "context_tokens": context_tokens})
            hb = self._start_heartbeat(msg, session_ref)
            cold_start = 0
            try:
                # no duration timeout: a complex task runs as long as it keeps
                # emitting heartbeats; the agent's own max_turns bounds the work.
                # Death is detected planner-side (heartbeat silence), not here.
                prompt = self._executor_prompt(brief, session_ref)
                try:
                    resp = self._chat(msg, prompt, session_ref,
                                      session_gen, worktree, cold_start=0)
                except SessionNotFound as exc:
                    # The stored ref is dead (pruned, lost when the agent
                    # container was recreated, or its bound workspace was
                    # deleted). Roll the session and finish the task on the
                    # new one: the work is still doable, only the memory is
                    # gone — failing the task here burned an attempt for
                    # nothing.
                    log.info("task %s: session %s is gone (%s); rolling over",
                             msg.task_id, session_ref, exc)
                    session_ref, session_gen = self._roll_session(msg, per_wf)
                    # Persist the rolled ref: the row/brief still point at the
                    # dead one, and without this every redelivery re-picks it,
                    # re-rolls, and the task livelocks (claudio#256).
                    self._emit("task.session_rolled", msg,
                               session_ref=session_ref,
                               extra={"session_gen": session_gen})
                    # The heartbeat was started on the dead ref and would keep
                    # reporting "no session progress" forever, so the watchdog
                    # orphan-requeues the task mid-work on every cycle.
                    self._stop_heartbeat(hb)
                    hb = self._start_heartbeat(msg, session_ref)
                    cold_start = 1
                    # the rolled session has an empty transcript: rebuild the
                    # prompt against the new session's (zero) budget usage
                    prompt = self._executor_prompt(brief, session_ref)
                    resp = self._chat(msg, prompt, session_ref,
                                      session_gen, worktree, cold_start=1)
                final = resp.final_output
                usage = dict(resp.usage or {})
                # the exchange itself is transcript: prompt + answer chars
                # accumulate onto the session's cumulative usage
                self.transcript.add(session_ref,
                                    len(prompt) + len(final or ""))
            except ClaudioUnavailable as exc:      # subclass: must come first
                self._stop_heartbeat(hb)
                self._emit_result(msg, "failed", session_ref=session_ref,
                                  branch=str(worktree),
                                  evidence={"reason": f"claudio: {exc}"},
                                  log_tail=str(exc),
                                  error_code=ERROR_CODE_UNAVAILABLE)
                self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
                return
            except ClaudioError as exc:
                self._stop_heartbeat(hb)
                code = (ERROR_CODE_AUTH if getattr(exc, "status", 0) in (401, 403)
                        else ERROR_CODE_GENERIC)
                self._emit_result(msg, "failed", session_ref=session_ref,
                                  branch=str(worktree),
                                  evidence={"reason": f"claudio: {exc}"},
                                  log_tail=str(exc), error_code=code)
                self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
                return
            self._stop_heartbeat(hb)

            ni = detect_needs_input(final)
            if ni:
                question, options = ni
                self._emit("task.question", msg, session_ref=session_ref,
                           extra={"question": question, "options": options,
                                  "idempotency_key":
                                      f"q:{msg.task_id}:{msg.attempt}",
                                  # the removal below unbinds (destroys) the
                                  # session's workspace: tell the consumer so
                                  # it drops the now-dead ref instead of
                                  # resuming into a 409 (claudio#256)
                                  "workspace_removed": not per_wf})
                self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
                if not per_wf:
                    self.wt.remove(brief.repo, msg.task_id, msg.attempt)
                return

            approval = detect_awaiting_approval(final)
            if approval:
                # An approval wait is a parked state, not a verdict: the gate
                # would reject the half-finished tree, burn a retry and — at
                # the end of the ladder — mark the task failed for work the
                # agent was never allowed to finish. Park it resumable on the
                # same machinery NEEDS_INPUT uses (task.question →
                # waiting_input; the answer command requeues to ready without
                # touching the attempt count) and keep the worktree, so the
                # approval resumes on the tree the marker stopped on.
                question = f"AWAITING_APPROVAL: {approval}"
                self._emit("task.question", msg, session_ref=session_ref,
                           extra={"question": question,
                                  "options": ["approve", "reject"],
                                  "idempotency_key":
                                      f"approval:{msg.task_id}:{msg.attempt}",
                                  # the worktree is deliberately kept: the
                                  # session and its half-finished files are
                                  # resumable, nothing was destroyed
                                  "workspace_removed": False})
                self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
                return

            gate = EvidenceGate(self.wt)
            # scope is measured from the seed ref — the exact commit this
            # attempt was branched from (`seed_sha`), not the workflow base:
            # on retry work reuse the branch already carries the previous
            # attempt's files, and charging them to this attempt is
            # unsatisfiable. For a base task (no checkpoint, seeded from the
            # workflow base ref) the commit gate's baseline is that same seed
            # HEAD: the base ref name can resolve to a clone-local ref that
            # lags the branch tip, and measuring from it would charge the task
            # with upstream commits and files it never touched. (gate_base was
            # computed before the pre-dispatch check so the detector and the
            # gate share one reuse-cache key derivation — #527.)
            evidence = gate_with_reuse(
                gate, worktree, brief.model_dump(), gate_base,
                self.evidence_cache,
                scope_base=seed_sha or base,
                checkpoint_sha=checkpoint_before or None,
                decision_event=self._decision_event(msg, final),
                # evidence belongs to a request, not just to a tree: two tasks
                # can stand on the same HEAD with the same diff, and one's pass
                # is not the other's proof
                request_id=f"{msg.task_id}:{msg.attempt}",
                # #405/#503 retry re-verify: on attempt N>1 the seed head IS
                # the prior attempt's head (per-task mode seeds from attempt
                # N-1's branch, per-workflow mode reopens the same tree), so
                # a gate that finds the head unmoved re-runs the required
                # commands against that state and accepts the
                # already-committed fix instead of mandating a new commit
                prior_attempt_head=(seed_sha if msg.attempt > 1 else None),
                # #607 retry fast path: the classification the prior attempt's
                # gate recorded rides the brief (dispatch ships it from
                # result_json); with an unchanged head and a summary-only prior
                # failure the gate re-checks only the summary requirement
                # instead of re-running the required commands
                prior_failure_classification=(
                    brief.prior_failure_classification
                    if msg.attempt > 1 else None),
                # the summary the fast path re-checks (and the full path
                # checks when the brief declares a summary requirement)
                agent_summary=final)
            # the gate's command output is transcript too; spilled output
            # counts at its full size (output_chars), not the bounded excerpt
            self.transcript.add(session_ref,
                                budget_mod.evidence_output_chars(evidence))
            # merge-landing conflict-resolution report: when the agent emitted
            # the MERGE_RESOLUTION line its objective demands, capture the
            # structured record (conflicted files, per-file resolutions,
            # verification commands) into the evidence so it travels with the
            # task result and persists in result_json.
            report = parse_merge_resolution(final)
            if report:
                evidence["merge_resolution"] = report
            outcome = "success" if evidence["passed"] else "failed"
            # contention store: the paths this task actually edited (the gate
            # measured them from the worktree's diff against its seed) are the
            # workflow's claim on those files while it is in flight. Recorded
            # for failed outcomes too — the retry keeps the worktree and will
            # touch the same paths.
            self._record_contention(msg.workflow_id,
                                    evidence.get("changed_files") or [])
            if outcome == "failed":
                # a failing check that reproduces on the base ref was not
                # caused by this change — annotate before the error code is
                # derived so the record says "pre-existing", not "code"
                self._compare_against_base(msg, brief, gate, evidence)
            gate_code = "" if outcome == "success" else \
                evidence_mod.gate_error_code(evidence)
            if gate_code == evidence_mod.GATE_ENV_ERROR_CODE:
                # A binary absent from the gate env fails identically on
                # every retry: env-class skips the attempt ladder so the
                # workflow reaches a human (or a toolchain-aware replan)
                # after one attempt instead of max_attempts x (replans+1).
                # The root cause names the missing prerequisite and the exit
                # code so the blocked task is actionable without the log.
                evidence["root_cause"] = (
                    evidence.get("root_cause")
                    or evidence_mod.environment_root_cause(
                        evidence.get("checks", [])))
            elif gate_code == evidence_mod.GATE_INCONCLUSIVE_ERROR_CODE:
                # the ladder must never land on an inconclusive verdict
                # without its cause string: the rerun is free, but the record
                # still has to say why this round proved nothing
                evidence["root_cause"] = (
                    evidence.get("root_cause")
                    or evidence_mod.INCONCLUSIVE_ROOT_CAUSE)
            commit_sha = ""
            try:
                commit_sha = self.wt.head_commit(worktree)
            except Exception:  # noqa: BLE001
                pass
            checkpoint_after = checkpoint_before
            if outcome == "success" and commit_sha \
                    and commit_sha != checkpoint_before:
                # the checkpoint moves only on a gate pass: a failed attempt's
                # commit is not a state the next task should be told is "here"
                checkpoint_after = self._advance_checkpoint(wf, commit_sha)
            if outcome == "success":
                try:
                    self.wt.push(worktree, branch)
                except Exception as exc:  # noqa: BLE001
                    evidence["push_error"] = str(exc)
                if not per_wf:
                    # Chain the work onward: the next task's first attempt
                    # seeds from this ref instead of base_ref, so it neither
                    # regenerates this task's files nor is charged for them by
                    # the scope gate. Non-fatal by design, like push_error — a
                    # task that passed the gate stays passed, and a later
                    # dependent just seeds from the older tip. Must run before
                    # wt.remove below: a non-ff integration merges inside this
                    # worktree. In per_workflow mode the shared workspace and
                    # the checkpoint already chain the work, so this is skipped.
                    try:
                        self.wt.integrate(brief.repo, msg.workflow_id,
                                          worktree, branch)
                    except Exception as exc:  # noqa: BLE001
                        evidence["integration_error"] = str(exc)
            self._emit_result(msg, outcome, session_ref=session_ref,
                              branch=branch,
                              commit_sha=commit_sha, evidence=evidence,
                              changed_files=evidence.get("changed_files", []),
                              log_tail=final[-2000:], error_code=gate_code,
                              session_gen=session_gen,
                              checkpoint_before=checkpoint_before,
                              checkpoint_after=checkpoint_after,
                              context_tokens=context_tokens, usage=usage,
                              cold_start=cold_start)
            self.bus.ack(self.s.stream_tasks, self.s.group_executors, d.id)
            if outcome == "success" and not per_wf:
                self.wt.remove(brief.repo, msg.task_id, msg.attempt)
            # failed worktree kept for keep_failed_worktree_hours; a
            # per_workflow workspace is shared and is never removed here
        finally:
            self._release(lock)
            # a workflow that failed (or was cancelled/blocked) sends the
            # runner no message; its contention rows go the next time the
            # runner touches the store (see _sweep_terminal_contention)
            self._sweep_terminal_contention()

    def _compare_against_base(self, msg: contracts.TaskDispatch,
                              brief: contracts.Brief, gate: EvidenceGate,
                              evidence: dict) -> None:
        """Re-run the gate's failing run-checks against the base ref.

        A check that fails on ``base_ref`` too — before any of this task's
        work — is a pre-existing failure, not a defect this change caused, and
        the evidence says so (``pre_existing`` on the check and the verdict).
        Only code-class failures with a re-runnable run check are compared:
        an environment gap or a truncated log has no meaningful base verdict,
        and the comparison worktree must never be paid for on those.

        Best-effort by construction: any git/worktree problem leaves the
        verdict exactly as the gate recorded it.
        """
        if evidence_mod.classify_gate_failure(evidence) \
                != evidence_mod.FAILURE_CODE:
            return
        if not any(c.get("check") == "run" and not c.get("ok")
                   and c.get("exit") is not None
                   for c in evidence.get("checks") or []):
            return
        name = f"cmp-{msg.task_id}-a{msg.attempt}"
        try:
            base_wt, _ = self.wt.add(brief.repo, msg.task_id, msg.attempt,
                                     brief.base_ref, name=name)
        except Exception as exc:  # noqa: BLE001 - comparison is informational
            log.warning("task %s: base-ref comparison worktree failed: %s",
                        msg.task_id, exc)
            return
        try:
            # #523: when a clean-main baseline has been persisted
            # (CLAMS_GATE_BASELINE_FILE, the JSON that
            # gate_baseline.baseline_preexisting_failures returns), the
            # verdict is also partitioned against it — a failure the repo
            # already had on untouched main is excluded from this attempt's
            # blame even when the live re-run above could not reproduce it.
            gate.annotate_pre_existing(evidence, base_wt,
                                       baseline=gate_baseline.baseline_from_env())
        except Exception:  # noqa: BLE001
            log.exception("task %s: base-ref comparison failed", msg.task_id)
        finally:
            try:
                self.wt.remove(brief.repo, msg.task_id, msg.attempt, name=name)
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------------- chat
    def _chat(self, msg: contracts.TaskDispatch, prompt: str, session_ref: str,
              session_gen: int, worktree: Any, *,
              cold_start: int = 0) -> ChatResponse:
        """One chat call, with its usage recorded.

        Every call writes a context_usage row -- including the ones that raise --
        so the count of rows tracks the count of calls and a failed call is
        visible in the budget rather than invisible.
        """
        try:
            resp = self.claudio.chat(prompt, session_id=session_ref,
                                     approval_mode="off",
                                     workspace_dir=str(worktree),
                                     timeout=None)
        except BaseException:
            self._record_usage(msg, session_ref=session_ref,
                               session_gen=session_gen, resp=None,
                               cold_start=cold_start)
            raise
        self._record_usage(msg, session_ref=session_ref, session_gen=session_gen,
                           resp=resp, cold_start=cold_start)
        return resp

    def _record_usage(self, msg: contracts.TaskDispatch, *, session_ref: str,
                      session_gen: int, resp: Optional[ChatResponse],
                      cold_start: int) -> dict[str, Any]:
        """Accumulate one chat call into ``context_usage`` for the workflow."""
        row: dict[str, Any] = {
            "workflow_id": msg.workflow_id,
            "task_id": msg.task_id,
            "session_ref": session_ref,
            "session_gen": int(session_gen or 0),
            "input_tokens": int(getattr(resp, "input_tokens", 0) or 0),
            "output_tokens": int(getattr(resp, "output_tokens", 0) or 0),
            "context_tokens": int(getattr(resp, "total_tokens", 0) or 0),
            "peak_wire_bytes": int(getattr(resp, "wire_bytes", 0) or 0),
            "cold_start": int(cold_start),
        }
        self.usage_rows.append(row)
        sink = self.usage_sink
        if sink is None:
            return row
        record = getattr(sink, "record", None)
        if callable(record):
            record(**row)
            return row
        if hasattr(sink, "execute"):
            self._record_usage_sql(sink, row)
        return row

    @staticmethod
    def _record_usage_sql(conn, row: dict[str, Any]) -> None:
        """Upsert one call into the per-workflow ``context_usage`` rollup.

        The table is keyed by workflow_id (migration 022), so "a row per chat
        call" is expressed as an upsert that counts the calls in ``events``.
        ``cold_start`` is written when the column exists and skipped when it
        does not: adding the column is a migration, which this change must not
        touch, so the rollup degrades to ignoring the flag rather than failing
        the task.
        """
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(context_usage)").fetchall()}
        if not cols:
            return
        has_cold = "cold_start" in cols
        sets = ["session_ref=excluded.session_ref",
                "session_gen=excluded.session_gen",
                "events=context_usage.events+1",
                "input_tokens=context_usage.input_tokens+excluded.input_tokens",
                "output_tokens=context_usage.output_tokens+excluded.output_tokens",
                "context_tokens=excluded.context_tokens",
                "peak_wire_bytes=MAX(context_usage.peak_wire_bytes,"
                " excluded.peak_wire_bytes)",
                "updated_at=excluded.updated_at"]
        if has_cold:
            sets.append("cold_start=context_usage.cold_start+excluded.cold_start")
        # ``events`` is seeded at 1 on insert: the column default is 0, so an
        # insert that omits it leaves the first call uncounted and every
        # workflow under-reports its chat calls by exactly one.
        names = ["workflow_id", "session_ref", "session_gen", "events",
                 "input_tokens", "output_tokens", "context_tokens",
                 "peak_wire_bytes", "updated_at"] \
            + (["cold_start"] if has_cold else [])
        values = [row["workflow_id"], row["session_ref"], row["session_gen"], 1,
                  row["input_tokens"], row["output_tokens"],
                  row["context_tokens"], row["peak_wire_bytes"],
                  _utcnow()] + ([row["cold_start"]] if has_cold else [])
        conn.execute(
            f"INSERT INTO context_usage ({', '.join(names)}) "
            f"VALUES ({', '.join('?' for _ in names)}) "
            f"ON CONFLICT(workflow_id) DO UPDATE SET {', '.join(sets)}",
            values)
        conn.commit()

    # ----------------------------------------------------------------- events
    def _emit(self, mtype: str, msg: contracts.TaskDispatch, *,
              session_ref: str = "", extra: Optional[dict] = None) -> None:
        cls = {
            "task.started": contracts.TaskStarted,
            "task.heartbeat": contracts.TaskHeartbeat,
            "task.question": contracts.TaskQuestion,
            "task.session_rolled": contracts.TaskSessionRolled,
            "task.result": contracts.TaskResult,
        }[mtype]
        fields: dict[str, Any] = {
            "task_id": msg.task_id, "attempt": msg.attempt,
            "lease_token": msg.lease_token,
            **(extra or {}),
        }
        if "session_ref" in cls.model_fields:
            fields["session_ref"] = session_ref
        m = cls(**fields)
        self.bus.publish(self.s.stream_events, contracts.dump_message(m))

    @staticmethod
    def _shrink_evidence(evidence: dict, tail: int) -> dict:
        ev = dict(evidence)
        checks = []
        for c in ev.get("checks", []):
            c = dict(c)
            ot = str(c.get("output_tail") or "")
            # A spill-failure entry has no artifact: its excerpt is the only
            # copy of the output left anywhere. Cutting it here to fit the
            # payload cap must be recorded on the entry — discarding the last
            # copy in silence is the exact failure the spill report exists to
            # prevent.
            spill_only = "spill_error" in c and "output_artifact" not in c
            if tail <= 0:
                c.pop("output_tail", None)
                if spill_only and ot:
                    c["output_tail_shrunk"] = (
                        f"output excerpt ({len(ot)} chars) discarded by the "
                        "payload cap: no spill artifact exists to recover "
                        "the full output")
            elif len(ot) > tail:
                c["output_tail"] = "..." + ot[-tail:]
                if spill_only:
                    c["output_tail_shrunk"] = (
                        f"output excerpt ({len(ot)} chars) cut to its last "
                        f"{tail} chars by the payload cap: no spill artifact "
                        "exists to recover the full output")
            # the scope check embeds the whole changed-file list; a task that
            # commits dozens of artifacts made that list alone exceed the cap,
            # so stage 2 still overflowed and fell through to the stage that
            # discards every check — hiding the culprit (claudio#133).
            ch = c.get("changed")
            if isinstance(ch, list) and len(ch) > 20:
                c["changed"] = ch[:20] + [f"(+{len(ch) - 20} more)"]
            checks.append(c)
        ev["checks"] = checks
        return ev

    @staticmethod
    def _spill_reports(evidence: dict) -> list:
        """Compact spill-failure records for the last-resort trim stages.

        Stages 3-4 of the payload-cap ladder discard every check entry — and
        with them ``spill_error``, the record that says the artifact write
        failed. A green run check is not in ``failed`` either, so without
        this summary the executor would learn nothing about the missing
        artifact at the final stage. Bounded so stage 4 stays
        guaranteed-to-fit, and the bound is honest: reports past the cap are
        counted in an explicit omission note, never dropped in silence.
        """
        out = []
        omitted = 0
        for c in ((evidence or {}).get("checks") or []):
            if not c.get("spill_error"):
                continue
            if len(out) >= 4:
                omitted += 1
                continue
            who = str(c.get("cmd") or c.get("check") or "?")[:120]
            out.append(
                f"{who}: {str(c['spill_error'])[:240]}; this result's trim "
                "stages then discarded the check entries — the excerpt kept "
                "in the entry is not in this payload")
        if omitted:
            out.append(f"(+{omitted} more spill failure(s) not individually "
                       "reported: each left its command's full output with "
                       "no artifact and no copy in this payload)")
        return out

    def _emit_result(self, msg: contracts.TaskDispatch, outcome: str, *,
                     session_ref: str, branch: str, evidence: dict,
                     commit_sha: str = "", changed_files: Optional[list] = None,
                     log_tail: str = "", error_code: str = "",
                     session_gen: int = 0, checkpoint_before: str = "",
                     checkpoint_after: str = "", context_tokens: int = 0,
                     usage: Optional[dict] = None,
                     cold_start: int = 0) -> None:
        # live finding (claudio#133): a whole-suite pytest gate produced
        # evidence far over the 16 KiB contract cap; dump_message raised and
        # the unhandled error killed the runner mid-task -> autoclaim re-run
        # -> crash loop that burned the same attempt for hours. Trim
        # progressively instead of ever dying.
        base = {"outcome": outcome, "commit_sha": commit_sha, "branch": branch,
                "error_code": error_code,
                # context/usage accounting: which session ran, which checkpoint
                # it started and ended on, and what the chat call cost
                "session_gen": int(session_gen or 0),
                "checkpoint_before": checkpoint_before,
                "checkpoint_after": checkpoint_after,
                "context_tokens": int(context_tokens or 0),
                "usage": dict(usage or {}),
                "cold_start": int(cold_start or 0)}
        # Even the last-resort payload has to name the culprit: stage 3 used to
        # keep only `reason`, so "run: empty output" arrived with every check
        # discarded and no way to tell WHICH command failed (claudio#133).
        reason = str((evidence or {}).get("reason") or outcome)[:300]
        # survives every trim stage: the root cause is the one line a human
        # needs on a task blocked by a missing environment prerequisite, and
        # the ladder must never land on 'blocked' without it.
        root_cause = str((evidence or {}).get("root_cause") or "")[:300]
        # the failure class and the evaluated commit survive every trim
        # stage: the class is what the ladder branches on, and a rejection
        # that cannot say which commit it measured is not evidence
        failure_class = str((evidence or {}).get("failure_class") or "")
        evaluated_commit = str((evidence or {}).get("evaluated_commit") or "")
        fails = []
        for c in ((evidence or {}).get("checks") or []):
            if c.get("ok"):
                continue
            f = {"check": c.get("check"), "detail": c.get("detail", ""),
                 "cmd": str(c.get("cmd") or "")[:160]}
            # scope failures carry their data in `violations`, not `detail`,
            # so the last-resort payload reported "scope: failed" with nothing
            # naming the offending files (claudio#133 T5).
            v = c.get("violations")
            if v:
                f["violations"] = [str(x)[:80] for x in list(v)[:15]]
                f["violation_count"] = len(v)
            fails.append(f)
            if len(fails) >= 8:
                break
        # structured rejection records (#312) survive every trim stage that
        # still keeps a dict: they are the machine-readable twin of `reason`
        # and the whole point is that consumers never have to parse prose.
        rejections = [r for r in ((evidence or {}).get("rejections") or [])
                      if isinstance(r, dict)][:8]
        # the spill-failure report survives even the stages that discard
        # every check: the executor must still learn the artifact is missing
        # and that the entry's fallback excerpt did not make it into the
        # payload
        spill_errors = self._spill_reports(evidence)
        last_resort = {"reason": reason, "failed": fails,
                       "root_cause": root_cause, "rejections": rejections,
                       "failure_class": failure_class,
                       "evaluated_commit": evaluated_commit, "trimmed": True}
        # guaranteed to fit: reason alone, so the ladder can never exhaust
        bare = {"reason": reason, "root_cause": root_cause,
                "failure_class": failure_class,
                "evaluated_commit": evaluated_commit, "trimmed": True}
        if spill_errors:
            last_resort["spill_errors"] = spill_errors
            bare["spill_errors"] = spill_errors
        attempts = [
            {**base, "evidence": evidence,
             "changed_files": (changed_files or [])[:200],
             "log_tail": log_tail[-4000:]},
            {**base, "evidence": {**self._shrink_evidence(evidence, 300),
                                  "trimmed": True},
             "changed_files": (changed_files or [])[:50],
             "log_tail": log_tail[-1000:]},
            {**base, "evidence": {**self._shrink_evidence(evidence, 0),
                                  "trimmed": True},
             "changed_files": [f"{len(changed_files or [])} files "
                               "(list omitted)"],
             "log_tail": ""},
            {**base, "evidence": last_resort,
             "changed_files": [], "log_tail": ""},
            {**base, "evidence": bare,
             "changed_files": [], "log_tail": ""},
        ]
        for i, extra in enumerate(attempts):
            try:
                self._emit("task.result", msg, session_ref=session_ref,
                           extra=extra)
                if i:
                    log.info("task %s result emitted with evidence trimmed "
                             "(stage %d)", msg.task_id, i)
                return
            except contracts.ContractError:
                log.warning("task %s result over payload cap, trimming "
                            "(stage %d)", msg.task_id, i)

    def _session_progress(self, session_ref: str) -> int:
        """Real progress signal: count of session messages (turns/tool calls).
        -1 when unreadable — the planner's stall probe ignores unknown."""
        try:
            return len(self.claudio.session_messages(session_ref, limit=500))
        except Exception:  # noqa: BLE001
            return -1

    def _start_heartbeat(self, msg: contracts.TaskDispatch,
                         session_ref: str) -> tuple:
        done = threading.Event()

        def beat():
            t0 = time.monotonic()
            while not done.wait(self.s.heartbeat_interval_s):
                self._emit("task.heartbeat", msg,
                           extra={"turns_used":
                                      self._session_progress(session_ref),
                                  "elapsed_s": int(time.monotonic() - t0)})
        t = threading.Thread(target=beat, daemon=True)
        t.start()
        return (done, t)

    @staticmethod
    def _stop_heartbeat(hb: tuple) -> None:
        hb[0].set()

    def _emit_alive(self) -> None:
        m = contracts.ExecutorAlive(executor_id=self.executor_id,
                                    capacity=self.s.executor_capacity,
                                    version=self.version)
        self.bus.publish(self.s.stream_events, contracts.dump_message(m))

    def _maybe_reap(self) -> None:
        now = time.monotonic()
        if now - self._last_reap < 300:
            return
        self._last_reap = now
        self.wt.reap_old_failures(self.s.keep_failed_worktree_hours)
