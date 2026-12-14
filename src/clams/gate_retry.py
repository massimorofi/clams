"""Retry-path gate rules: summary-only classification (#499) and the
re-verify-then-accept path for an already-committed fix (#503).

Both rules answer "what should a *retry* be charged with?", because the
gate's first-attempt rules are the wrong question on a retry.

#499 — summary-only vs substantive. A gate failure whose every required
command passed and whose only failing check is the summary requirement is a
failure of the *report*, not of the work: classifying it as a code failure
sent the retry to re-diagnose code that had already proven good. This axis
is orthogonal to the env/inconclusive/code taxonomy in
:mod:`clams.taxonomy` — it answers "could re-checking the agent's summary
alone clear this failure?" — and it never re-derives the coarse class. The
planner's dispatch path (:mod:`clams.planner.dispatch`) asks
:func:`summary_only_retry_reason` when it builds a retry brief, so the
retry task carries an actionable reason instead of a bare gate rejection.

#503 — re-verify-then-accept. The gate's ``commits`` check mandates >= 1
commit vs the attempt's baseline. On a retry the branch is seeded from the
prior attempt's head (retry work reuse), so when the prior attempt already
committed the correct fix and only the gate failed to notice, demanding a
*new* commit pushes the retry agent to fabricate work the task never asked
for. When the branch head still equals the prior attempt's head and the
required commands — just re-run by the gate against the current tree — all
pass, the already-committed fix is accepted and no new commit is mandated.
Fail-closed on every unknown: no prior head (not a retry), no run commands,
or any failing required command leaves the original mandate in force. The
rule only ever *relaxes* the commits check; scope, clean-tree and every
other gate check keep running and keep deciding.

Rejections carry the #312 record shape (``criterion`` / ``expected`` /
``observed`` / ``evaluated_commit``) that :mod:`clams.gate_verdict` and the
evidence gate use, mirroring how :mod:`clams.gate_changed_since` ships its
check as a standalone module the gate calls.
"""
from __future__ import annotations

from typing import Any, Optional

# ---------------------------------------------------------------------------
# #499 — the summary-vs-code axis
# ---------------------------------------------------------------------------

#: the failure tripped on the summary/report alone: every required command
#: passed and no code check failed — the work is not proven wrong
FAILURE_SUMMARY_ONLY = "summary_only"
#: anything else: a complete failing code check (or an unclassifiable
#: failure) — fail-closed, the retry ladder applies to the work
FAILURE_SUBSTANTIVE = "substantive"

#: check names that are summary-shaped: a verdict whose every failing check
#: carries one of these names is a summary-only failure
SUMMARY_CHECK_NAMES = ("summary",)

#: the actionable sentence the retry task carries for a summary-only failure
SUMMARY_ONLY_RETRY_REASON = (
    "summary-only gate failure: every required command passed and no code "
    "check failed — the gate rejected the previous attempt on its summary "
    "alone, not on the work. Do not redo the code: re-run the required "
    "commands, record their structured results, and restate the summary so "
    "it covers each acceptance criterion and the checks actually run.")


def classify_attempt_failure(verdict: Optional[dict[str, Any]]) -> str:
    """Classify one gate attempt's failure on the summary-vs-code axis.

    ``verdict`` is a gate verdict/evidence dict as produced by
    :meth:`clams.executor.evidence.EvidenceGate.run` (or stored on a task's
    result). Returns ``""`` for a passing attempt,
    :data:`FAILURE_SUMMARY_ONLY` when every failing check is the summary
    requirement (all required code checks passed — the gate tripped on the
    report alone), and :data:`FAILURE_SUBSTANTIVE` otherwise. Fail-closed:
    a missing verdict, a failed verdict with no identifiable failing check,
    or any non-summary failure is substantive.
    """
    if not isinstance(verdict, dict):
        return FAILURE_SUBSTANTIVE
    if verdict.get("passed"):
        return ""
    checks = [c for c in (verdict.get("checks") or []) if isinstance(c, dict)]
    failing = [c for c in checks if not c.get("ok")]
    if failing and all(c.get("check") in SUMMARY_CHECK_NAMES for c in failing):
        return FAILURE_SUMMARY_ONLY
    return FAILURE_SUBSTANTIVE


def summary_only_retry_reason(verdict: Optional[dict[str, Any]]) -> str:
    """The actionable reason a retry task carries when the prior attempt's
    failure was summary-only ('' for anything else).

    The retry must be told what actually clears the failure — restate the
    summary with structured evidence — instead of re-diagnosing code that
    already passed every required command.
    """
    if classify_attempt_failure(verdict) != FAILURE_SUMMARY_ONLY:
        return ""
    reason = str((verdict or {}).get("reason") or "").strip()
    if reason:
        return f"{SUMMARY_ONLY_RETRY_REASON} (prior gate reason: {reason[:200]})"
    return SUMMARY_ONLY_RETRY_REASON


# ---------------------------------------------------------------------------
# #503 — re-verify-then-accept for an already-committed fix
# ---------------------------------------------------------------------------

#: criterion identifier for this check (#312 record shape, like
#: ``CRITERION_CHANGED_SINCE`` in :mod:`clams.gate_changed_since`)
CRITERION_RETRY_REVERIFY = "retry_reverify"

#: what the rule required, stated once for every rejection record
_EXPECTED = ("on a retry whose branch head equals the prior attempt's head, "
             "the task's required commands re-run against the current branch "
             "state and all pass; the already-committed fix is then accepted "
             "and no new commit is mandated")


def retry_reverify_decision(*, head: str, prior_attempt_head: Optional[str],
                            run_checks: Optional[list[dict[str, Any]]],
                            evaluated_commit: str = "") -> dict[str, Any]:
    """Decide the re-verify-then-accept path for one retry gate evaluation.

    ``head`` is the branch head the gate is evaluating, ``prior_attempt_head``
    the head the previous attempt left on this branch (empty/None when this
    is not a retry or the prior head is unknown), and ``run_checks`` the
    gate's own ``check == "run"`` entries from re-running the brief's
    required commands against the current tree — in execution order.

    Returns ``{"applies": bool, "accepted": bool, "commands_passed": bool,
    "reason": str, "rejections": [...]}``. ``applies`` is True only for a
    retry whose head is unchanged from the prior attempt's head — the exact
    "fix already committed, no new commit made" state. ``accepted``
    additionally requires that at least one required command ran and every
    one of them passed. When the rule applies but cannot accept, the
    rejection names the failing re-verification in the #312 record shape;
    when it does not apply the gate's original commits mandate stays in
    force and no rejection is added here (the commits check records its own).
    """
    head = str(head or "")
    prior = str(prior_attempt_head or "")
    applies = bool(prior) and head == prior

    ran = [c for c in (run_checks or []) if isinstance(c, dict)]
    commands_passed = bool(ran) and all(bool(c.get("ok")) for c in ran)

    if not applies:
        return {"applies": False, "accepted": False,
                "commands_passed": commands_passed, "reason": "",
                "rejections": []}

    if commands_passed:
        return {"applies": True, "accepted": True, "commands_passed": True,
                "reason": (
                    f"retry re-verify: branch head {head[:12]} equals the "
                    "prior attempt's head and all "
                    f"{len(ran)} required command(s) passed against the "
                    "current branch state — the already-committed fix is "
                    "accepted, no new commit required"),
                "rejections": []}

    failed = [str(c.get("cmd") or c.get("detail") or "required command")
              for c in ran if not c.get("ok")]
    shown = ", ".join(failed[:5]) or "(no required command was run)"
    return {"applies": True, "accepted": False,
            "commands_passed": False,
            "reason": (
                f"retry re-verify: branch head {head[:12]} equals the prior "
                f"attempt's head but the required commands did not all pass "
                f"against the current branch state (failed: {shown}); the "
                "already-committed fix is not accepted and the commits "
                "mandate stays in force"),
            "rejections": [{
                "criterion": CRITERION_RETRY_REVERIFY,
                "expected": _EXPECTED,
                "observed": (f"head unchanged from the prior attempt "
                             f"({head[:12]}) but re-verification failed: "
                             f"{shown}")[:500],
                "evaluated_commit": evaluated_commit or head,
            }]}
