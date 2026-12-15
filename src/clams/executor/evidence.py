"""Deterministic evidence gate (§7.6) — Clams-run, never model text.

Checks, all mandatory:
  * every ``run:`` command exits 0 (empty output is flagged, not fatal)
  * >= 1 commit on the task branch vs base_ref — except on a retry whose
    branch head equals the prior attempt's head: there the commands are
    re-run against the current state and, when they pass, the already-
    committed fix is accepted with no new commit (#405,
    :mod:`clams.gate_retry`)
  * ... and on a retry whose head is unchanged and whose prior failure was
    summary-only, the commands are not re-run at all: only the summary
    requirement is re-checked, because the identical commit already passed
    them (#607, :mod:`clams.gate_retry_fastpath`)
  * changed files subset of writable globs and disjoint from forbidden
  * ``git status --porcelain`` empty (everything committed)
Any check missing/unparseable => FAIL (fail-closed).

Every failed verdict falls into exactly one failure class — see
:func:`classify_gate_failure`: ``environment`` (a prerequisite binary is
absent or the gate could not run at all: the identical command fails
identically on every retry, so the ladder is aborted and the task blocked
with an actionable root cause), ``inconclusive`` (the gate never saw a
complete verdict: the log was cut off mid-stream or the process produced no
exit code — never charged as a code failure), or ``code`` (complete failing
evidence: the work is wrong). A code failure that *reproduces on the base
ref* is additionally reported ``pre_existing``: the change did not cause it.

The payload also carries its own provenance: ``evaluated_commit`` is the
exact commit the gate evaluated, and ``changed_files_vs_base`` is the
changed-file set measured against the workflow's ``base_ref`` —
``changed_files`` is the *scope* baseline (the seed ref this attempt started
from) and is deliberately narrower on checkpointed workflows, which starved
the diff summary of change data while the branch had commits. ``diff_summary``
is the per-task diff summary against the task's own baseline: the changed
files classified added/modified/deleted — a non-empty commit records its
paths there, an empty commit an empty list.

Every rejection also carries a structured record (issue #312): the failed
criterion identifier, the expected evidence, the observed evidence, and the
commit the gate evaluated — see :func:`rejection_records`. The records ride
inside the evidence dict, so they are persisted verbatim into
``tasks.result_json`` by the planner's ``task.result`` handler and readable
by downstream consumers without re-running the gate or parsing the free-text
``reason``.

A ``run:`` command that can exit zero without proving the feature works —
a tree-wide string search (``grep -rq``), a tool-existence guard
(``command -v``), or an ``if ...; then ...; fi`` wrapper — is flagged
``vacuous`` on its check entry so the recorded evidence shows the
verification proved nothing. Plans are already rejected at plan time
(``contracts.validate_plan``); the flag is the audit trail for anything
that slips through an operator prompt override or predates the rule
(clams#272: two grep checks passed while the served UI had no Analysis
button, and a go-build guard skipped entirely because the toolchain was
absent).
"""
from __future__ import annotations

import logging
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("clams.executor.evidence")

from ..contracts import is_vacuous_check
# The gate-failure taxonomy lives in exactly one module (#519): the gate path
# and the postmortem path both classify through :mod:`clams.taxonomy`, so the
# gate can never disagree with reporting about "is this the agent's fault?".
# The names are re-exported here (``from .evidence import ...``) for every
# existing consumer — gate_verdict, the executor runner, the DB layer mirrors.
from ..taxonomy import (  # noqa: F401
    ENV_EXIT_CODE, ENV_ROOT_CAUSE_PREFIX, ERROR_CODE_GATE_INCONCLUSIVE,
    ERROR_CODE_GATE_MISSING_TOOL, FAILURE_CLASSES, FAILURE_CODE,
    FAILURE_ENVIRONMENT, FAILURE_INCONCLUSIVE, HARNESS_KILL_EXIT,
    classify_gate_failure, classify_harness_kill, is_environment_failure)
from ..taxonomy import MISSING_TOOL_RE as _MISSING_TOOL_RE
from ..gate_baseline import annotate_verdict_with_baseline
from ..gate_env_setup import frontend_gate_commands, setup_gate_environment
from ..gate_retry import retry_reverify_decision
from ..gate_retry_fastpath import (FAILURE_SUBSTANTIVE,
                                   classify_attempt_failure,
                                   retry_fastpath_decision,
                                   summary_requirement_check)
from ..pre_gate_semantics import evaluate_pre_gate_semantics
from .provision import AUTO_INSTALL as _AUTO_INSTALL, apt_install as _apt_install
from .provision import preflight_toolchains
from .scope import check_harness_scope, check_scope
from .worktree import (WorktreeManager, empty_diff_summary,
                       filter_regenerated_dirt)

#: error_code the runner reports for an environment gap. The string lives in
#: exactly one module — :mod:`clams.taxonomy`, the shared classification
#: (#519) — and is imported, not re-declared: the old "mirrors
#: db.repo_tasks.ENV_CLASS_ERRORS" duplication was a second inline copy of
#: the classification vocabulary, free to drift from the taxonomy that
#: decides with it.
GATE_ENV_ERROR_CODE = ERROR_CODE_GATE_MISSING_TOOL

#: gate verdicts recorded on the evidence payload
OUTCOME_PASSED = "passed"
OUTCOME_FAILED = "failed"
OUTCOME_INCONCLUSIVE = "inconclusive"

#: error_code the runner reports for an inconclusive verdict: distinct from
#: the generic ``gate:<reason>`` code so the planner can tell "rerun the
#: check for free" apart from "the code is wrong, spend an attempt". The
#: string lives in the shared taxonomy (#519); this is the re-export alias.
GATE_INCONCLUSIVE_ERROR_CODE = ERROR_CODE_GATE_INCONCLUSIVE

#: error_code for a failure that reproduces on the base ref: the gate still
#: fails (fail-closed), but the record says the change did not cause it.
GATE_PRE_EXISTING_ERROR_CODE = "gate:pre_existing"

#: the sentence naming why an inconclusive verdict is not the agent's fault
INCONCLUSIVE_ROOT_CAUSE = (
    "gate output truncated or incomplete: the check never produced a full "
    "verdict; rerun with a longer timeout before treating it as a code failure")

#: the sentence naming why a pre-existing failure is not this change's fault
PRE_EXISTING_ROOT_CAUSE_TEMPLATE = (
    "pre-existing failure: the failing check(s) reproduce on the base ref "
    "{base}; not caused by this change")


def output_is_truncated(output: str) -> bool:
    """True when a captured log looks cut off mid-stream.

    A command that ran to completion ends its output with a newline; a process
    killed while writing leaves the last line half-written — the live finding
    was a log ending at ``Installing depend...``. Only meaningful for a check
    that never produced an exit code: a pass carries its verdict in the exit
    code, and a silent completion is empty, not truncated.
    """
    return bool(output) and not output.endswith("\n")


#: Max characters of a ``run:`` command's output kept in the evidence entry
#: (the transcript). Output over this limit used to be silently cut away; now
#: the full text is spilled to a durable artifact file and the entry keeps a
#: bounded excerpt plus ``output_artifact`` pointing at the file, so a whole
#: pytest-suite failure stays recoverable instead of being truncated away.
OUTPUT_TAIL_LIMIT = 2000

#: Subdirectory of the work root holding spilled command output. It lives
#: beside (never inside) the task worktrees: worktrees are removed after a
#: gate pass, and the artifact must outlive them to stay recoverable.
SPILL_SUBDIR = ".clams-output-spill"


def environment_root_cause(checks: Optional[list[dict[str, Any]]]) -> str:
    """The root cause naming the missing command and its exit code, or ''.

    ``'environment prerequisite missing: npm not found (exit 127)'`` — the
    sentence a human needs on the task record: which binary, which exit code.
    Falls back to the command's own program name when the shell did not print
    one (``sh -c`` on a bare path exits 127 silently). A harness kill (#495)
    gets its own sentence naming why the suite was SIGKILLed, so the record
    says "harness kill", not "test failure".
    """
    for c in checks or []:
        if not isinstance(c, dict) or c.get("ok"):
            continue
        if c.get("harness_kill"):
            reason = str(c.get("kill_reason") or "the suite was SIGKILLed")
            return (f"harness kill: {reason} "
                    f"(exit {c.get('exit', HARNESS_KILL_EXIT)}); not a test "
                    f"failure and not charged to the work")
        if not c.get("env_failure"):
            continue
        program = str(c.get("missing_tool") or "").strip()
        if not program:
            argv = str(c.get("cmd") or "").strip().split()
            program = argv[0] if argv else "unknown command"
        return (f"{ENV_ROOT_CAUSE_PREFIX}: {program} not found "
                f"(exit {c.get('exit', ENV_EXIT_CODE)})")
    return ""


def gate_error_code(evidence: dict[str, Any]) -> str:
    """The runner's ``error_code`` for a failed gate verdict.

    Derived from the single taxonomy (:func:`classify_gate_failure`), so the
    error code and the failure class can never disagree: environment gaps get
    the env-class code (the ladder cannot fix them), inconclusive verdicts get
    their own code (rerun for free, do not blame the code), a failure that
    reproduces on the base ref gets the pre-existing code, and everything
    else keeps the generic ``gate:<reason>`` code so the retry budget still
    applies.
    """
    failure_class = classify_gate_failure(evidence)
    if failure_class == FAILURE_ENVIRONMENT:
        return GATE_ENV_ERROR_CODE
    if failure_class == FAILURE_INCONCLUSIVE:
        return GATE_INCONCLUSIVE_ERROR_CODE
    if (evidence or {}).get("pre_existing"):
        return GATE_PRE_EXISTING_ERROR_CODE
    return f"gate:{str((evidence or {}).get('reason') or '')[:40]}"

# --------------------------------------------------------------------------
# Structured rejection records (issue #312)
#
# ``reason`` is a human-readable sentence; a consumer that had to branch on
# *why* the gate refused was parsing prose. Every failed check now also yields
# a machine-readable record: the failed criterion identifier, what the gate
# expected, what it actually observed, and the commit the gate evaluated.
# --------------------------------------------------------------------------

#: One sentence per criterion stating what the gate required of the evidence.
CRITERION_EXPECTED: dict[str, str] = {
    "preflight": ("every toolchain binary the brief declares is available "
                  "in the gate environment (or provisionable by the gate)"),
    "run_commands": "the brief declares at least one run command",
    "run": "the run command exits 0",
    "commits": ("at least 1 commit on the task branch vs the baseline — or, "
                "on a retry whose branch head equals the prior attempt's "
                "head, the required commands re-run against that state and "
                "all pass (#405 re-verify-then-accept)"),
    "retry_reverify": ("the retry's required commands pass against the "
                       "unchanged branch head, proving the already-committed "
                       "fix (#405)"),
    "scope": ("changed files stay inside the writable globs and outside "
              "forbidden paths"),
    "clean_tree": "git status --porcelain is empty (everything committed)",
    "retry_reverify": ("on a retry whose branch head equals the prior "
                       "attempt's head, the required commands re-run against "
                       "the current branch state and all pass; the "
                       "already-committed fix is then accepted with no new "
                       "commit (#503)"),
    "untracked_or_ignored": ("every file the executor touched is tracked and "
                             "visible to git (untracked/ignored changes are "
                             "invisible to the committed diff)"),
    "semantics_check": ("the pre-gate behavior-semantics suites pass when "
                        "the change set touches behavior-semantics paths "
                        "(#529)"),
    "summary": ("the agent summary contains every element the brief's "
                "summary requirement declares (#607)"),
}

#: cap for the observed field: the record must stay small enough to survive
#: the runner's payload trimming alongside every other rejection.
_OBSERVED_MAX = 500


def _observed_for_check(check: dict[str, Any]) -> str:
    """What the gate actually saw, for one failed check."""
    name = str(check.get("check", ""))
    detail = str(check.get("detail") or "").strip()
    if name == "run":
        parts: list[str] = []
        cmd = str(check.get("cmd") or "").strip()
        if cmd:
            parts.append(f"command {cmd!r}")
        if detail:
            parts.append(detail)
        elif check.get("exit") is not None:
            parts.append(f"exit {check['exit']}")
        tail = str(check.get("output_tail") or "").strip()
        if tail:
            parts.append(f"output tail: {tail[-200:]}")
        observed = "; ".join(parts) or "run command failed"
    elif name == "commits":
        if check.get("count") is not None:
            observed = (f"{check['count']} commit(s) ahead of baseline "
                        f"{check.get('baseline', '')}")
            if detail:
                observed += f" ({detail})"
        else:
            observed = detail or "commit count unreadable"
    elif name == "scope":
        violations = check.get("violations") or []
        if violations:
            shown = ", ".join(str(v) for v in list(violations)[:10])
            if len(violations) > 10:
                shown += f" (+{len(violations) - 10} more)"
            observed = f"out-of-scope changes: {shown}"
        else:
            observed = detail or "scope check failed"
    elif name == "clean_tree":
        observed = (f"uncommitted changes: {detail}" if detail
                    else "working tree not clean")
    else:
        observed = detail or "check failed"
    return observed[:_OBSERVED_MAX]


def rejection_records(checks: Optional[list[dict[str, Any]]],
                      evaluated_commit: str = "") -> list[dict[str, str]]:
    """One structured record per failed check ([] when every check passed).

    Each record: ``criterion`` (the failed criterion identifier), ``expected``
    (the evidence the gate required), ``observed`` (the evidence it actually
    got) and ``evaluated_commit`` (the commit the gate was looking at). All
    four are non-empty for every record the gate produces on a real worktree.
    """
    out: list[dict[str, str]] = []
    for c in checks or []:
        if not isinstance(c, dict) or c.get("ok"):
            continue
        name = str(c.get("check", ""))
        out.append({
            "criterion": name,
            "expected": CRITERION_EXPECTED.get(name, "the gate check passes"),
            "observed": _observed_for_check(c),
            "evaluated_commit": evaluated_commit,
        })
    return out


def _missing_tool_name(output: str) -> str:
    ms = _MISSING_TOOL_RE.findall(output or "")
    return ms[-1] if ms else ""


def detect_untracked_or_ignored(worktree: Path,
                                touched_files: list[str]) -> list[dict[str, str]]:
    """Touched files git cannot see (#522): untracked or gitignored.

    The gate commits and evaluates what git tracks. A file the executor
    modified that is *untracked* (never added) or *ignored* (matched by
    .gitignore) is invisible to that diff, so its change silently drops out
    of the verdict — the #434 attempt-1 root package.json case. Returns one
    record ``{"file": path, "reason": "untracked"|"ignored"}`` per offender,
    in input order; [] when every touched file is tracked and visible.
    """
    offenders: list[dict[str, str]] = []
    for f in touched_files:
        if not f:
            continue
        try:
            tracked = subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", f],
                cwd=str(worktree), capture_output=True, text=True,
                check=False).returncode == 0
            if not tracked:
                ignored = subprocess.run(
                    ["git", "check-ignore", "-q", "--", f],
                    cwd=str(worktree), check=False).returncode == 0
                offenders.append({"file": f,
                                  "reason": "ignored" if ignored
                                  else "untracked"})
        except OSError:
            # git unreadable: fail-closed — an unverifiable file is reported
            offenders.append({"file": f, "reason": "untracked"})
    return offenders


class EvidenceGate:
    def __init__(self, wt: WorktreeManager,
                 command_timeout_s: Optional[int] = 900,
                 scratch_dir: Optional[str | Path] = None):
        # A per-command timeout is mandatory, not optional: without one a hung
        # check (network stall during npm install) wedges the single-capacity
        # runner indefinitely with no event and no lease expiry.
        self.wt = wt
        self.command_timeout_s = command_timeout_s
        self._installed: set[str] = set()
        # failed installs are memoized too: a dead mirror must cost one apt
        # attempt per tool per task, not one per check (each attempt is
        # minutes of single-capacity runner stall)
        self._install_failed: set[str] = set()
        # Where oversized command output is spilled so the full text survives
        # the transcript's bounded excerpt. Defaults beside the worktrees (the
        # durable work root), not inside them: a passed task's worktree is
        # removed, and the artifact must outlive it.
        self.scratch_dir = (Path(scratch_dir) if scratch_dir is not None
                            else Path(wt.work_root) / SPILL_SUBDIR)

    def _exec(self, cmd: str, worktree: Path) -> tuple[Optional[int], str, str]:
        """Run one check command. Returns (rc, output, error_detail).

        error_detail is non-empty only when the process never produced an
        exit code (timeout / unrunnable); rc is None in that case. On a
        timeout the partial capture rides back in ``output`` — a log that
        ends mid-word is the proof the verdict was cut off, not a defect.
        """
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(worktree),
                capture_output=True, text=True,
                timeout=self.command_timeout_s, env=self._env())
            return proc.returncode, (proc.stdout or "") + (proc.stderr or ""), ""
        except subprocess.TimeoutExpired as exc:
            def _text(x: Any) -> str:
                if isinstance(x, bytes):
                    return x.decode(errors="replace")
                return x or ""
            partial = _text(exc.stdout) + _text(exc.stderr)
            if not partial:
                partial = _text(exc.output)
            return None, partial, f"timeout > {self.command_timeout_s}s"
        except Exception as exc:  # noqa: BLE001
            return None, "", f"unrunnable: {exc}"

    def _record_output(self, entry: dict[str, Any], output: str, *,
                       cmd_index: int) -> None:
        """Put a command's output into the evidence entry, spilling overflow.

        Output within ``OUTPUT_TAIL_LIMIT`` is stored verbatim — normal-sized
        output is untouched. Anything larger keeps only a bounded excerpt in
        the entry (``output_tail_truncated`` says so) and the full text goes
        to a scratch artifact file whose path is recorded as
        ``output_artifact``.

        A spill failure (read-only volume, disk full) must never fail an
        otherwise-green check, but it must never pass in silence either: the
        artifact was the only complete copy of the output, so its failure is
        recorded on the entry as ``spill_error`` — which rides back with the
        verdict to the executor and planner — and logged at error level. The
        entry keeps the bounded excerpt and the true ``output_chars``, and
        the record states plainly that the full text is not recoverable.
        """
        if len(output) <= OUTPUT_TAIL_LIMIT:
            entry["output_tail"] = output
            return
        # the recorded tail is a cut of a longer log: the verdict (the exit
        # code) is still complete, but the record is not — say so instead of
        # letting a trimmed log read as the whole story
        entry["output_tail"] = output[-OUTPUT_TAIL_LIMIT:]
        entry["output_tail_truncated"] = True
        # Full size of the command's output, recorded even when the spill
        # itself fails: the transcript keeps only the bounded excerpt, but
        # the session still produced all of it, and the per-session
        # transcript budget (executor.budget) accounts spilled output at
        # this size so a verbose session warns before it outgrows the agent.
        entry["output_chars"] = len(output)
        try:
            self.scratch_dir.mkdir(parents=True, exist_ok=True)
            path = self.scratch_dir / f"run{cmd_index}-{uuid.uuid4().hex[:12]}.txt"
            path.write_text(output, encoding="utf-8", errors="replace")
        except OSError as exc:
            # No artifact exists, so the complete output is gone. That loss
            # must be explicit — on the entry the executor reads and in the
            # log — never a quiet degradation a bounded excerpt hides.
            entry["spill_error"] = (
                f"output spill to {self.scratch_dir} failed: {exc}; the "
                f"complete output ({len(output)} chars) has no artifact and "
                f"is not recoverable — the entry keeps only its last "
                f"{OUTPUT_TAIL_LIMIT} chars")
            log.error("output spill to %s failed: %s", self.scratch_dir, exc)
            return
        entry["output_artifact"] = str(path)

    def run(self, worktree: Path, brief: dict[str, Any],
            base_ref: str, scope_base: Optional[str] = None,
            checkpoint_sha: Optional[str] = None,
            decision_event: Optional[dict[str, Any]] = None,
            prior_attempt_head: Optional[str] = None,
            prior_failure_classification: Optional[str] = None,
            agent_summary: Optional[str] = None) -> dict[str, Any]:
        """`checkpoint_sha` anchors "did this task do any work" (>=1 commit).

        The baseline used to be `base_ref` — the workflow's starting commit — so
        in per_workflow mode task 3 was measured against the state before task 1
        and credited (or charged) for work its predecessors had already landed.
        The workflow checkpoint is the state the context says we are on, so the
        diff is taken from there and it moves forward only when a gate passes
        (the runner owns that advance). `base_ref` remains the fallback for a
        workflow with no checkpoint yet.

        `scope_base` anchors "what may this task touch" and is the ref the
        worktree was SEEDED from. They differ on retry work reuse: attempt N
        starts from attempt N-1's branch, so charging a task every file its
        predecessors committed makes the scope check unsatisfiable — the
        violations are already on the branch it was handed and no agent edit
        can remove them (claudio#133 T5: 172 of 176 files).

        `decision_event`: a task that legitimately changes nothing (a verification
        or audit step) can never satisfy ">=1 commit". A zero diff is accepted
        only when the caller supplies the decision event that records *why* no
        change was needed — an empty diff with no decision behind it stays a fail,
        so a session that silently did nothing cannot pass the gate.

        `prior_attempt_head`: the branch head the previous attempt left behind,
        supplied on a retry (attempt N>1). When it equals the head the gate is
        evaluating — no new commit was made this attempt — the commits mandate
        is replaced by a re-verify-then-accept path: the required commands were
        just re-run against the current branch state, and when they all passed
        the already-committed fix is accepted (#405: attempt 2 had the fix
        committed and the commands passing, but the new-commit mandate pushed
        it to fabricate a "residual gap"). A retry whose commands fail still
        fails. Empty/None keeps the original mandate (not a retry).
        See :mod:`clams.gate_retry`.

        `prior_failure_classification` (#607): the failure classification the
        prior attempt's gate run recorded — ``summary_only`` or ``substantive``
        (see :func:`clams.gate_retry_fastpath.classify_attempt_failure`). With
        an unchanged branch head and a summary-only prior failure the gate
        takes the retry fast path: it re-checks only the summary requirement
        (the brief's ``summary_required`` elements against `agent_summary`)
        instead of re-running the required commands, which already passed
        against this exact commit (#402/#294: attempt 3 re-verified identical
        commits from scratch). Any other state falls back to the #405 full
        re-verification path. Every verdict records its own
        ``failure_classification`` alongside ``evaluated_commit`` (the branch
        head SHA), so the next attempt's record can be built from it.
        See :mod:`clams.gate_retry_fastpath`.
        """
        baseline = checkpoint_sha or base_ref
        scope_base = scope_base or baseline
        checks: list[dict[str, Any]] = []
        passed = True

        # 0a. #607 retry fast path: on a retry whose branch head is unchanged
        # since the prior gate run and whose prior failure was summary-only
        # (every required command passed at this exact commit; only the report
        # tripped), re-running the required commands proves nothing new — the
        # #402/#294 pattern of re-verifying identical commits from scratch.
        # Only the summary requirement is re-checked. Every other state (head
        # moved, substantive prior failure, unknown classification, no
        # declared summary requirement) fails closed to the full
        # re-verification path below (#405). See clams.gate_retry_fastpath.
        try:
            _head_now = self.wt.head_commit(worktree)
        except Exception:  # noqa: BLE001
            _head_now = ""
        fast = retry_fastpath_decision(
            head=_head_now, prior_attempt_head=prior_attempt_head,
            prior_failure_classification=prior_failure_classification,
            has_summary_requirement=bool(brief.get("summary_required")))
        if fast["applies"]:
            fast_entry = summary_requirement_check(
                agent_summary, brief.get("summary_required") or [])
            fast_entry["fastpath"] = True
            fast_entry["prior_attempt_head"] = str(prior_attempt_head)
            checks.append(fast_entry)
            passed = passed and fast_entry["ok"]
        else:
            # 0. toolchain preflight (#315): every binary the brief *declares*
            # must be available before a single check command runs. A missing one
            # that the gate cannot provision is an environment gap — the identical
            # command fails identically on every retry — so the run aborts here,
            # env-class, before any attempt is consumed, with a root cause naming
            # the prerequisite and how to provide it.
            pre = preflight_toolchains(brief)
            pre_entry: dict[str, Any] = {"check": "preflight", "ok": pre["ok"],
                                         "declared": pre["declared"]}
            if pre["provisioned"]:
                pre_entry["provisioned"] = ",".join(pre["provisioned"])
            if not pre["ok"]:
                tool = pre["missing"][0]
                pre_entry.update(ok=False, missing_tool=tool, env_failure=True,
                                 exit=ENV_EXIT_CODE, detail=pre["root_cause"])
                checks.append(pre_entry)
                try:
                    evaluated_commit = self.wt.head_commit(worktree)
                except Exception:  # noqa: BLE001
                    evaluated_commit = ""
                # Provenance is not a pass-only nicety: the preflight abort is the
                # one verdict that never reaches the check loop, and a task parked
                # on 'blocked' by it must still record the evaluated commit and
                # the changed-file sets (scope baseline and base ref) — otherwise
                # the blocked task says nothing about the tree it stopped on.
                try:
                    changed = self.wt.changed_files(worktree, scope_base)
                except Exception:  # noqa: BLE001
                    changed = []
                try:
                    changed_vs_base = self.wt.changed_files(worktree, base_ref)
                except Exception:  # noqa: BLE001
                    changed_vs_base = []
                try:
                    diff_summary = self.wt.diff_summary(worktree, baseline)
                except Exception:  # noqa: BLE001
                    diff_summary = empty_diff_summary()
                return {"passed": False, "outcome": OUTCOME_FAILED,
                        "failure_class": FAILURE_ENVIRONMENT,
                        # a preflight abort is never summary-only: the
                        # required commands never ran (#607 classification)
                        "failure_classification": FAILURE_SUBSTANTIVE,
                        "reason": f"preflight: {pre['root_cause']}"[:1000],
                        "checks": checks,
                        "rejections": rejection_records(checks, evaluated_commit),
                        "root_cause": environment_root_cause(checks),
                        "changed_files": changed,
                        "evaluated_commit": evaluated_commit,
                        "base_ref": base_ref,
                        "changed_files_vs_base": changed_vs_base,
                        "diff_summary": diff_summary}
            if pre["provisioned"]:
                # a clean no-op preflight adds no evidence; a provisioning it
                # performed is audit-relevant, so only that case is recorded
                checks.append(pre_entry)

            # 0b. pre-gate behavior-semantics check (#529): superseded-behavior
            # assertions must surface BEFORE the gate's run commands, not late
            # inside them. The trigger logic lives in the worktree's
            # scripts/pre-gate-semantics.sh (single source — the gate re-implements
            # none of the path matching); this step only calls it and records the
            # outcome as a semantics_check entry. A change set that touches no
            # behavior-semantics path records nothing, so the verdict shape of a
            # docs/test-only task is unchanged. The suites run read-only; their
            # bytecode dirt is the class the clean_tree filter already tolerates
            # (#501), and the script suppresses pytest's cache for the same reason.
            semantics = evaluate_pre_gate_semantics(worktree, baseline)
            if semantics is not None:
                checks.append(semantics)
                passed = passed and semantics["ok"]

            # 1. run: commands
            run_cmds = [str(c) for c in (brief.get("run") or [])]
            # #530: a task that touches frontend/ gets the repo's own frontend
            # suite appended to the gate checks even when the brief's run list
            # omitted it — the vitest runner was added precisely because
            # executors could not verify frontend component work, and coverage
            # that nothing invokes prevents nothing. Detection is shared with
            # the executor (clams.gate_env_setup), so both sides agree.
            try:
                _early_changed = self.wt.changed_files(worktree, scope_base)
            except Exception:  # noqa: BLE001
                _early_changed = []
            for fe_cmd in frontend_gate_commands(worktree, _early_changed):
                if fe_cmd not in run_cmds:
                    run_cmds.append(fe_cmd)

            # 1a. gate environment setup (#518): the merged detection+install
            # pipeline is consulted on every gate evaluation whose own diff
            # touches a dependency manifest, and its plan is recorded as gate
            # evidence. Detection and install share ONE package-manager choice
            # (select_package_manager), so the runner the gate reports and the
            # installs the branch-added manifests need can no longer disagree —
            # the exact #518 failure mode. The plan is recorded, not executed:
            # running installs inside the gate would dirty the worktree (npm's
            # lockfile, pip's egg-info) and collide with the clean_tree check
            # the gate itself owns (#501); execution stays with the
            # provision/auto-install paths. A task that touches no manifest
            # records nothing — the verdict shape of a pure-code task is
            # unchanged.
            try:
                _ds = self.wt.diff_summary(worktree, baseline)
                _manifest_changed = (
                    [(p, "added") for p in _ds.get("added") or []]
                    + [(p, "modified") for p in _ds.get("modified") or []])
            except Exception:  # noqa: BLE001
                _manifest_changed = []
            _setup = setup_gate_environment(worktree, _manifest_changed,
                                            execute=False)
            if _setup["install_steps"]:
                checks.append({
                    "check": "gate_env_setup", "ok": True,
                    "runner": _setup["runner"], "command": _setup["command"],
                    "detected": _setup["detected"], "signals": _setup["signals"],
                    "install_steps": _setup["install_steps"],
                    "commands_log": _setup["commands_log"]})

            if not run_cmds:
                checks.append({"check": "run_commands", "ok": False,
                               "detail": "no run commands in brief"})
                passed = False
            for cmd_index, cmd in enumerate(run_cmds):
                entry: dict[str, Any] = {"check": "run", "cmd": cmd}
                # Audit flag, not a verdict: the command still runs and its exit
                # code still decides, but the recorded evidence shows that this
                # check could have passed with the feature absent.
                if is_vacuous_check(cmd):
                    entry["vacuous"] = True
                rc, output, err = self._exec(cmd, worktree)
                if rc == ENV_EXIT_CODE and not err:
                    # A missing binary is an environment gap, not the agent's
                    # fault: the gate container is root with network, so it
                    # installs allowlisted tools and reruns the check. Bounded at
                    # two installs per check, re-parsing after every rerun — the
                    # rerun may exit 127 on a *different* tool than the first pass
                    # (`npm ci && rg ...` with both absent), and a stale name would
                    # tag an installed tool and skip the one still missing.
                    installed_here: list[str] = []
                    for _ in range(2):
                        tool = _missing_tool_name(output)
                        if (not tool or tool not in _AUTO_INSTALL
                                or tool in self._installed
                                or tool in self._install_failed):
                            break
                        if not _apt_install(_AUTO_INSTALL[tool]):
                            self._install_failed.add(tool)
                            break
                        self._installed.add(tool)
                        installed_here.append(tool)
                        rc, output, err = self._exec(cmd, worktree)
                        if rc != ENV_EXIT_CODE or err:
                            break
                    if installed_here:
                        entry["auto_installed"] = ",".join(installed_here)
                    if rc == ENV_EXIT_CODE and not err:
                        tool = _missing_tool_name(output)
                        if tool:
                            # still missing (not allowlisted, install failed, or a
                            # third tool): tag it so the runner fails the task
                            # fast instead of burning the attempt ladder on a
                            # check that can only repeat (claudio-vscode #1: 3
                            # attempts x 2 plans all died on `npm: not found`).
                            entry["missing_tool"] = tool
                if not err and rc != 0 and is_environment_failure(rc, output):
                    # Environment gap, not bad work: the same command in the same
                    # image fails identically on every retry, so the ladder is
                    # aborted (see ``gate_error_code``) and the task is blocked
                    # with a root cause naming the missing prerequisite.
                    entry["env_failure"] = True
                    if "missing_tool" not in entry:
                        tool = _missing_tool_name(output)
                        if tool:
                            entry["missing_tool"] = tool
                if not err and rc == HARNESS_KILL_EXIT:
                    # #495: exit 137 is SIGKILL — the suite never rendered a
                    # verdict of its own. Capture WHY (timeout limit, OOM, bare
                    # external kill) so the gate report says "harness kill" and
                    # the taxonomy classes it environment: a kill is not a test
                    # failure and must not consume executor attempts.
                    entry["harness_kill"] = True
                    entry["kill_reason"] = classify_harness_kill(rc, output)
                if err:
                    # No exit code at all (timeout / unrunnable): the gate never
                    # saw a verdict, so the failure cannot be charged to the code.
                    entry.update(ok=False, detail=err, incomplete=True)
                    if output:
                        entry["output_tail"] = output[-2000:]
                        if output_is_truncated(output):
                            entry["truncated"] = True
                else:
                    entry["exit"] = rc
                    # _record_output owns the excerpt/artifact split and marks
                    # ``output_tail_truncated`` whenever the entry holds a cut of
                    # a longer log; a failed spill additionally records
                    # ``spill_error`` so the missing artifact is explicit.
                    self._record_output(entry, output, cmd_index=cmd_index)
                    # The exit code is the verdict. Requiring non-empty output made
                    # any silent-by-design command unsatisfiable: claudio#133 T4
                    # burned 3 attempts on `git commit -q ... || true`, which
                    # succeeded, printed nothing, and was therefore "failed".
                    # Emptiness is recorded as a flag for the planner, never fatal.
                    entry["ok"] = rc == 0
                    if rc != 0:
                        entry["detail"] = (
                            f"exit {rc}: {entry['kill_reason']}"
                            if entry.get("harness_kill") else f"exit {rc}")
                    elif not output.strip():
                        entry["empty_output"] = True
                checks.append(entry)
                passed = passed and entry["ok"]

                # 1b. summary requirement (#607): when the brief declares one, the
                # agent's summary is a gate check on the full path too — a run
                # whose every required command passed but whose summary tripped is
                # classified summary_only, which is what arms the retry fast path
                # on the next attempt.
                if brief.get("summary_required"):
                    summary_entry = summary_requirement_check(
                        agent_summary, brief.get("summary_required") or [])
                    checks.append(summary_entry)
                    passed = passed and summary_entry["ok"]

        # 2. >= 1 commit since the checkpoint (zero diff needs a decision).
        #    #405 retry re-verify: on a retry whose branch head still equals
        #    the prior attempt's head, the new-commit mandate is replaced by a
        #    re-verify-then-accept path — the required commands were just
        #    re-run against the current branch state (step 1); when they all
        #    passed, the already-committed fix is accepted and no new commit
        #    is demanded. A retry whose required commands fail still fails.
        retry_rv: Optional[dict[str, Any]] = None
        try:
            ahead = self.wt.commits_ahead(worktree, baseline)
            ok = ahead >= 1
            entry: dict[str, Any] = {"check": "commits", "count": ahead,
                                     "ok": ok or bool(decision_event),
                                     "baseline": baseline,
                                     "baseline_kind": ("checkpoint_sha"
                                                       if checkpoint_sha
                                                       else "base_ref")}
            if not ok:
                try:
                    head_now = self.wt.head_commit(worktree)
                except Exception:  # noqa: BLE001
                    head_now = ""
                retry_rv = retry_reverify_decision(
                    head=head_now, prior_attempt_head=prior_attempt_head,
                    run_checks=[c for c in checks
                                if c.get("check") == "run"],
                    evaluated_commit=head_now)
                if retry_rv["applies"]:
                    # #503: the re-verification outcome rides on the entry
                    # so the retry's already-committed fix is auditable
                    entry["retry_reverify"] = retry_rv["reason"][:500]
                    if retry_rv["accepted"]:
                        ok = True
                        entry["ok"] = True
                        entry["retry_reverified"] = True
                        entry["prior_attempt_head"] = str(prior_attempt_head)
                    else:
                        entry["retry_reverified"] = False
                        entry["detail"] = retry_rv["reason"]
            if not ok and decision_event:
                entry["zero_diff"] = True
                entry["decision"] = str(
                    (decision_event or {}).get("detail", ""))[:300]
            elif not ok and "detail" not in entry:
                entry["detail"] = "no commit on branch"
            checks.append(entry)
            passed = passed and entry["ok"]
        except Exception as exc:  # noqa: BLE001
            checks.append({"check": "commits", "ok": False,
                           "detail": f"unparseable: {exc}"})
            passed = False

        # 3. scope
        try:
            changed = self.wt.changed_files(worktree, scope_base)
            ok, violations = check_scope(
                changed, brief.get("writable") or [],
                brief.get("forbidden") or [])
            checks.append({"check": "scope", "changed": changed, "ok": ok,
                           **({"violations": violations} if violations else {})})
            passed = passed and ok
            # #564: gate/harness files in the diff are SURFACED, not vetoed.
            # writable globs decide what a task may change; this decides what
            # deserves a second look — a feature task whose retry pressure
            # ended in editing the machinery that judges it (taxonomy.py,
            # executor/runner.py, ...) must be visible in the gate evidence
            # instead of riding along silently. Non-blocking by design: the
            # harness does get fixed sometimes; the point is a deliberate,
            # reviewable edit.
            _h_ok, _flagged = check_harness_scope(changed)
            if _flagged:
                checks.append({"check": "harness_scope", "ok": True,
                               "flagged": _flagged,
                               "detail": "diff touches gate/harness "
                                         "internals; review deliberately"})
        except Exception as exc:  # noqa: BLE001
            changed = []
            checks.append({"check": "scope", "ok": False,
                           "detail": f"unparseable: {exc}"})
            passed = False

        # 4. clean tree. The #405 bytecode-dirt filter lives HERE, at the
        # gate check (#501) — not in the shared status_porcelain accessor:
        # the gate's own verification re-runs regenerate __pycache__/*.pyc
        # after the agent committed, and that dirt is the gate measuring
        # itself, so only the gate may ignore it. status_porcelain keeps raw
        # semantics for every other consumer.
        try:
            dirty = filter_regenerated_dirt(
                self.wt.status_porcelain(worktree)).strip()
            ok = not dirty
            checks.append({"check": "clean_tree", "ok": ok,
                           **({"detail": dirty[:500]} if not ok else {})})
            passed = passed and ok
        except Exception as exc:  # noqa: BLE001
            checks.append({"check": "clean_tree", "ok": False,
                           "detail": f"unparseable: {exc}"})
            passed = False

        # 5. touched files visible to git (#522): a file the executor touched
        # that is untracked or gitignored is invisible to the committed diff
        # the gate evaluates — the #434 attempt-1 root package.json case,
        # where a modified file silently dropped out of the gate's view.
        # Fail the gate with an explicit reason naming each offender instead
        # of letting the change vanish.
        touched = [str(f) for f in (brief.get("touched_files") or [])]
        offenders = detect_untracked_or_ignored(worktree, touched)
        if touched:
            ok = not offenders
            checks.append({
                "check": "untracked_or_ignored", "ok": ok,
                **({"offenders": offenders,
                    "detail": "; ".join(
                        f"{o['file']} is {o['reason']}" for o in offenders)}
                   if offenders else {})})
            passed = passed and ok

        # Provenance: name the exact commit evaluated and the changed-file set
        # against the workflow's base ref. `changed_files` above is the SCOPE
        # baseline (this attempt's seed ref) and is deliberately narrower on
        # checkpointed workflows; without this pair the diff summary showed
        # commits with "0 file(s) changed" because the only recorded diff was
        # the empty one against the checkpoint. Best-effort — a worktree whose
        # HEAD cannot be read still gets its verdict and rejection records,
        # with an empty commit.
        try:
            evaluated_commit = self.wt.head_commit(worktree)
        except Exception:  # noqa: BLE001
            evaluated_commit = ""
        try:
            changed_vs_base = self.wt.changed_files(worktree, base_ref)
        except Exception:  # noqa: BLE001
            changed_vs_base = []
        # The per-task diff summary: this task's own commits (vs the baseline
        # the commits check used) recorded as changed paths classified
        # added/modified/deleted. A non-empty commit records its files here
        # even when the scope-baseline diff above is empty (checkpointed
        # workflows); an empty commit yields an empty list — the emptiness is
        # the evidence, not a gap.
        try:
            diff_summary = self.wt.diff_summary(worktree, baseline)
        except Exception:  # noqa: BLE001
            diff_summary = empty_diff_summary()

        # Verdict class: a failure whose every failing check was cut off
        # (truncated log / no exit code) is inconclusive — the gate never saw
        # a verdict, so the work is not proven wrong. One complete failing
        # check makes it a code failure.
        failing = [c for c in checks if not c.get("ok")]
        if passed:
            outcome = OUTCOME_PASSED
        elif failing and all(c.get("incomplete") or c.get("truncated")
                             for c in failing):
            outcome = OUTCOME_INCONCLUSIVE
        else:
            outcome = OUTCOME_FAILED

        reason = "" if passed else "; ".join(
            f"{c['check']}: {c.get('detail', 'failed')}" for c in failing)
        rejections: list[dict[str, str]] = []
        if not passed:
            rejections = rejection_records(checks, evaluated_commit)
            if retry_rv and retry_rv["applies"] and not retry_rv["accepted"]:
                # the retry rule was in play and could not accept: name the
                # failed re-verification alongside the run/commits records
                rejections.extend(retry_rv["rejections"])
        root_cause = ""
        if not passed:
            root_cause = environment_root_cause(checks) or (
                INCONCLUSIVE_ROOT_CAUSE if outcome == OUTCOME_INCONCLUSIVE
                else "")
        verdict: dict[str, Any] = {
            "passed": passed, "outcome": outcome,
            "reason": reason[:1000], "checks": checks,
            "rejections": rejections,
            "root_cause": root_cause,
            "changed_files": changed,
            "evaluated_commit": evaluated_commit,
            "base_ref": base_ref,
            "changed_files_vs_base": changed_vs_base,
            "diff_summary": diff_summary}
        # one taxonomy, one source of truth
        verdict["failure_class"] = classify_gate_failure(verdict)
        # #607: the summary-vs-code classification recorded with every gate
        # attempt (alongside evaluated_commit, the branch head SHA) so a retry
        # can decide the fast path from the prior attempt's record
        verdict["failure_classification"] = classify_attempt_failure(verdict)
        return verdict

    def annotate_pre_existing(self, evidence: dict[str, Any],
                              base_worktree: Path,
                              baseline: Optional[list[str]] = None
                              ) -> dict[str, Any]:
        """Re-run failing run-checks against a base-ref worktree.

        A run check that also fails on the base ref reproduces without this
        change, so it cannot have been caused by it: the check is marked
        ``pre_existing`` and, when *every* failing check reproduces, the
        verdict is reported ``pre_existing`` too (distinct error code
        ``gate:pre_existing``). The gate still fails — fail-closed: a broken
        verification is a broken verification — but the record says where the
        blame lies instead of charging the work. Mutates and returns
        ``evidence``; a verdict with no re-runnable failing run check (env
        gap, truncated log, scope/commits failure) is left untouched.

        ``baseline`` (#523): the persisted clean-main baseline — failing test
        ids / check commands recorded once on an untouched main checkout, see
        :mod:`clams.gate_baseline`. When supplied, the verdict is additionally
        partitioned against it (``baseline_pre_existing`` /
        ``baseline_introduced``), so a failure the repo already had is
        excluded from this attempt's blame even when the live base-ref
        re-run could not reproduce it.
        """
        checks = evidence.get("checks") or []
        failing = [c for c in checks if isinstance(c, dict) and not c.get("ok")]
        # only complete, non-environment run failures can "reproduce": an env
        # gap or a cut-off log says nothing about the base ref's health
        candidates = [c for c in failing
                      if c.get("check") == "run" and c.get("exit") is not None
                      and not c.get("env_failure") and not c.get("missing_tool")
                      and not c.get("incomplete") and not c.get("truncated")]
        for c in candidates:
            rc, _out, err = self._exec(str(c.get("cmd") or ""), base_worktree)
            if not err and rc is not None and rc != 0:
                c["pre_existing"] = True
        if failing and all(c.get("check") == "run" and c.get("pre_existing")
                           for c in failing):
            evidence["pre_existing"] = True
            base = str(evidence.get("base_ref") or "the base ref")
            evidence["root_cause"] = (
                PRE_EXISTING_ROOT_CAUSE_TEMPLATE.format(base=base[:80]))
        if baseline:
            # #523: subtract the persisted clean-main baseline from the
            # verdict's blame — the exclusion the baseline module computes
            # but nothing else could reach. Fail-closed preserved: this only
            # ever shifts root cause, never flips a failed verdict to pass.
            annotate_verdict_with_baseline(evidence, baseline)
        return evidence

    def _env(self) -> dict[str, str]:
        import os
        from .worktree import trust_env
        # brief run: commands may call git; the trees are agent-owned while
        # the gate runs as root -> same trust config as the worktree ops
        env = trust_env(dict(os.environ))
        env.update(self.wt.git_env)
        # The gate must measure the repo the way a clean checkout would. The
        # runner container exports Clams' own wiring (CLAMS_DB_PATH=/data/...,
        # CLAMS_REDIS_URL, CLAMS_API_HOST, ...), and pydantic-settings reads
        # the process environment — so a repo test that compares shipped
        # defaults against .env.example fails on an untouched tree. Live
        # finding: #209/#191/#206 all blocked on test_env_parity's
        # `assert './data' == '/data'` burning every attempt of three
        # workflows, while the agent's own verification stayed green because
        # the Claudio container has no CLAMS_* vars. A repo's conftest scrub
        # only helps worktrees cut from a base that contains it; the gate's
        # own environment is Clams' to own, so scrub here as well.
        for key in [k for k in env if k.startswith("CLAMS_")]:
            del env[key]
        return env
