"""Retry fast path (issue #607, merged proposal #215): skip full
re-verification when the branch head is unchanged and the prior failure was
summary-only.

Root cause (#402/#294 pattern): a retry re-ran the *whole* verification from
scratch even when the previous attempt had already run every required command
against the exact same commit and every one of them passed — the only thing
that had tripped the gate was the report/summary. Attempt 3 re-verifying
identical commits bought nothing but minutes of single-capacity runner time.

The rule: every gate attempt records its branch head SHA (``evaluated_commit``)
and a failure classification on the summary-vs-code axis — ``summary_only``
(every required code check passed; only the summary requirement tripped) or
``substantive`` (anything else, fail-closed). On a retry whose branch head is
unchanged since the prior gate run and whose prior failure was summary-only,
the gate re-checks **only the summary requirement** instead of re-running the
required commands: the code state is byte-identical to the state that already
passed them, so re-running proves nothing new. Any other state — the head
moved, the prior failure was substantive, the classification is unknown, or
the brief declares no summary requirement to re-check — falls back to the
full re-verification path introduced for #405
(:func:`clams.gate_retry.retry_reverify_decision`), which re-runs the
required commands and accepts the already-committed fix when they pass.

Fail-closed on every unknown, like every other gate rule here: an unreadable
head, an empty prior head (not a retry), an unrecognized classification, or
a brief with no declared summary requirement all keep the full verification
in force. The fast path only ever *skips* the required-command re-run; scope,
commits, clean-tree and the provenance records keep running and keep deciding.

The rejection a failing summary re-check carries uses the #312 record shape
(``criterion`` / ``expected`` / ``observed`` / ``evaluated_commit``),
mirroring :mod:`clams.gate_retry` and :mod:`clams.gate_changed_since`.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from .gate_retry import retry_reverify_decision

#: failure classification on the summary-vs-code axis, recorded with each
#: gate attempt (#607). Orthogonal to the env/inconclusive/code taxonomy in
#: :mod:`clams.taxonomy`: this axis answers "could re-checking the agent's
#: summary alone clear this failure?" — the precondition for the fast path.
FAILURE_SUMMARY_ONLY = "summary_only"
FAILURE_SUBSTANTIVE = "substantive"

#: the check name the summary requirement check records under
CHECK_SUMMARY = "summary"

#: the two paths a retry gate evaluation can take
PATH_SUMMARY_FASTPATH = "summary_fastpath"
PATH_FULL_REVERIFY = "full_reverify"

#: criterion identifier for a fast-path rejection (#312 record shape)
CRITERION_RETRY_FASTPATH = "retry_fastpath"

_EXPECTED_FASTPATH = (
    "on a retry whose branch head equals the prior gate run's head and whose "
    "prior failure was summary-only, the summary requirement is re-checked "
    "and the agent summary contains every required element; the required "
    "commands are not re-run because the identical commit already passed them")


def classify_attempt_failure(verdict: Optional[dict[str, Any]]) -> str:
    """Classify one gate attempt's failure: summary-only vs substantive.

    ``verdict`` is a gate verdict/evidence dict as produced by
    :meth:`clams.executor.evidence.EvidenceGate.run`. Returns ``""`` for a
    passing attempt, :data:`FAILURE_SUMMARY_ONLY` when every failing check
    is the summary requirement (all required code checks passed — the gate
    tripped on the report alone), and :data:`FAILURE_SUBSTANTIVE` otherwise.
    Fail-closed: a missing verdict, a failed verdict with no identifiable
    failing check, or any non-summary failure is substantive.
    """
    if not isinstance(verdict, dict):
        return FAILURE_SUBSTANTIVE
    if verdict.get("passed"):
        return ""
    checks = [c for c in (verdict.get("checks") or []) if isinstance(c, dict)]
    failing = [c for c in checks if not c.get("ok")]
    if failing and all(c.get("check") == CHECK_SUMMARY for c in failing):
        return FAILURE_SUMMARY_ONLY
    return FAILURE_SUBSTANTIVE


def gate_attempt_record(verdict: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The per-attempt record the proposal requires: the branch head SHA and
    the failure classification, alongside the verdict flag.

    ``evaluated_commit`` is the gate's existing provenance field — the exact
    branch head the verdict was measured at — so the record names the head
    without a second SHA to drift from it.
    """
    v = verdict if isinstance(verdict, dict) else {}
    return {"head": str(v.get("evaluated_commit") or ""),
            "failure_classification": classify_attempt_failure(v),
            "passed": bool(v.get("passed"))}


def retry_fastpath_decision(*, head: str, prior_attempt_head: Optional[str],
                            prior_failure_classification: Optional[str],
                            has_summary_requirement: bool = False
                            ) -> dict[str, Any]:
    """Decide whether one retry gate evaluation may take the summary fast path.

    ``head`` is the branch head the gate is evaluating, ``prior_attempt_head``
    the head the prior gate run recorded (empty/None when this is not a retry
    or the prior head is unknown), ``prior_failure_classification`` the
    classification that run recorded (see
    :func:`classify_attempt_failure`), and ``has_summary_requirement`` whether
    the brief declares a summary requirement at all — with nothing to
    re-check there is no fast path to take.

    Returns ``{"applies": bool, "path": str, "reason": str}``. ``applies`` is
    True only when all four conditions hold: a prior head is known, the head
    is unchanged, the prior failure was summary-only, and a summary
    requirement exists to re-check. Every unknown fails closed to the full
    re-verification path.
    """
    head = str(head or "")
    prior = str(prior_attempt_head or "")
    classification = str(prior_failure_classification or "")

    applies = (bool(prior) and bool(head) and head == prior
               and classification == FAILURE_SUMMARY_ONLY
               and bool(has_summary_requirement))

    if applies:
        return {"applies": True, "path": PATH_SUMMARY_FASTPATH,
                "reason": (
                    f"retry fast path: branch head {head[:12]} is unchanged "
                    "since the prior gate run and that failure was "
                    "summary-only — only the summary requirement is "
                    "re-checked; the required commands already passed "
                    "against this exact commit and are not re-run")}
    if not prior:
        why = "no prior attempt head (not a retry, or the prior head is " \
              "unknown)"
    elif not head or head != prior:
        why = (f"branch head {head[:12] or '(unreadable)'} differs from the "
               "prior gate run's head")
    elif classification != FAILURE_SUMMARY_ONLY:
        why = (f"prior failure classification is "
               f"{classification or '(unknown)'}, not summary-only")
    else:
        why = "the brief declares no summary requirement to re-check"
    return {"applies": False, "path": PATH_FULL_REVERIFY,
            "reason": f"retry fast path not applicable: {why}; the full "
                      "re-verification path (#405) stays in force"}


def summary_requirement_check(summary: Optional[str],
                              required: Optional[list[str]]) -> dict[str, Any]:
    """Check the agent's summary against the brief's summary requirement.

    Every element of ``required`` must appear (case-insensitively) in the
    agent's final summary text. Returns a gate check entry
    (``{"check": "summary", "ok": ..., "missing": [...], "detail": ...}``)
    naming exactly which elements are missing — the actionable reason the
    retry context needs. An empty requirement has nothing to trip on and
    passes; that case never reaches the fast path anyway
    (:func:`retry_fastpath_decision` fails closed without a requirement).
    """
    text = str(summary or "")
    missing = [str(r) for r in (required or [])
               if str(r).strip() and str(r).lower() not in text.lower()]
    entry: dict[str, Any] = {"check": CHECK_SUMMARY, "ok": not missing}
    if missing:
        entry["missing"] = missing
        entry["detail"] = (
            "summary requirement not met: the agent summary omits: "
            + ", ".join(missing))[:500]
    return entry


def evaluate_retry_gate(*, head: str, prior_attempt_head: Optional[str],
                        prior_failure_classification: Optional[str],
                        run_required_commands: Callable[[], Any],
                        check_summary: Callable[[], Any],
                        has_summary_requirement: bool = False,
                        evaluated_commit: str = "") -> dict[str, Any]:
    """Route one retry gate evaluation down the fast path or the full path.

    ``run_required_commands`` is the required-command runner (the callable
    that re-runs the brief's ``run:`` commands and returns their check
    entries); ``check_summary`` is the summary requirement check. The fast
    path calls **only** ``check_summary`` — the required-command runner is
    never invoked; the full path calls ``run_required_commands`` and feeds
    its results to the #405 re-verify-then-accept decision.

    Returns ``{"path", "applies", "accepted", "checks", "rejections",
    "reason"}`` (plus ``"reverify"`` on the full path: the
    :func:`~clams.gate_retry.retry_reverify_decision` result).
    """
    decision = retry_fastpath_decision(
        head=head, prior_attempt_head=prior_attempt_head,
        prior_failure_classification=prior_failure_classification,
        has_summary_requirement=has_summary_requirement)

    if decision["applies"]:
        raw = check_summary()
        entry = dict(raw) if isinstance(raw, dict) else {
            "check": CHECK_SUMMARY, "ok": bool(raw)}
        entry.setdefault("check", CHECK_SUMMARY)
        entry["fastpath"] = True
        accepted = bool(entry.get("ok"))
        rejections: list[dict[str, str]] = []
        reason = decision["reason"]
        if not accepted:
            detail = str(entry.get("detail") or "summary re-check failed")
            reason = f"{reason}; the summary re-check failed: {detail}"
            rejections = [{
                "criterion": CRITERION_RETRY_FASTPATH,
                "expected": _EXPECTED_FASTPATH,
                "observed": detail[:500],
                "evaluated_commit": evaluated_commit or str(head or ""),
            }]
        return {"path": PATH_SUMMARY_FASTPATH, "applies": True,
                "accepted": accepted, "checks": [entry],
                "rejections": rejections, "reason": reason}

    ran = [c for c in (run_required_commands() or []) if isinstance(c, dict)]
    rv = retry_reverify_decision(
        head=str(head or ""), prior_attempt_head=prior_attempt_head,
        run_checks=ran,
        evaluated_commit=evaluated_commit or str(head or ""))
    return {"path": PATH_FULL_REVERIFY, "applies": False,
            "accepted": bool(rv.get("accepted")), "checks": ran,
            "reverify": rv, "reason": decision["reason"]}
