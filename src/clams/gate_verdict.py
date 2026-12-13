"""Gate verdict parsing path (issue #414).

Root cause (#414): task cd261abb was recorded as a gate failure on attempt 1
although its verification report passed. The captured "failure" text was the
agent's own success summary — "All checks were run directly in this worktree
and everything already passes — no edits to the verification scripts were
needed", followed by *passing* ``verify_clams_logo.sh`` results — and the
report was cut off mid-sentence at ``verify_analyze…``. The verdict parser
keyed on prose and diff heuristics: a report with no file edits, or a log
truncated mid-word, flipped a passing report into a failure.

The fix: the verdict is derived **exclusively from the report's structured
pass/fail fields** — each check's ``ok`` flag, or its ``exit`` code when no
``ok`` flag is present (the exit code *is* the verdict, mirroring the
evidence gate) — and, on a failure, the cause is carried by the structured
rejection records of the #312 taxonomy (``criterion`` / ``expected`` /
``observed`` / ``evaluated_commit``, see
:func:`clams.executor.evidence.rejection_records`). The free-text summary is
never consulted: not its wording, not its completeness, not whether the task
touched any files. A pass is a pass even when the report says "no edits were
needed" and even when the captured text ends mid-sentence.

Fail-closed, like every other gate in this codebase: a report with no
structured pass/fail fields at all proves nothing and yields a fail verdict
with a rejection record saying so — prose alone is not evidence.

The failure classes and rejection records are imported from
:mod:`clams.executor.evidence` so this path and the gate that produced the
report can never disagree about the taxonomy (#312).
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from . import gate_baseline as gb
from .executor.evidence import classify_gate_failure, rejection_records

#: the two verdicts this path can produce
VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"

#: criterion identifier used when a report carries no structured evidence at
#: all (the #312 record shape still applies: criterion / expected / observed)
CRITERION_STRUCTURED_EVIDENCE = "structured_evidence"


def _check_passed(check: Any) -> bool:
    """Structured pass/fail fields only, never prose.

    ``ok`` (the gate's own verdict flag) wins; otherwise the exit code is the
    verdict (``exit == 0`` passes); anything else — a check that never
    produced either — fails closed, mirroring the evidence gate's rule that
    an unparseable check is a FAIL.
    """
    if not isinstance(check, dict):
        return False
    ok = check.get("ok")
    if isinstance(ok, bool):
        return ok
    exit_code = check.get("exit")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return exit_code == 0
    return False


def verdict_from_report(report: Optional[dict[str, Any]],
                        baseline: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """Derive the gate verdict from a verification report's structured fields.

    Accepts the report shape the evidence gate records (``checks`` entries
    with ``ok``/``exit``, plus the optional ``rejections`` records and
    ``evaluated_commit`` of #312). ``baseline`` is the clean-main baseline of
    :mod:`clams.gate_baseline` (#523): failing checks fully covered by it
    are pre-existing/environment conditions, not this change's, and are
    **excluded from the verdict** — a report whose every failure reproduces
    on untouched main yields a pass, with the excluded ids recorded under
    ``baseline_pre_existing``. Without a baseline the verdict is exactly as
    the report declares (fail-closed). Returns::

        {"verdict": "pass" | "fail",
         "failure_class": "" | "code" | "environment" | "inconclusive",
         "rejections": [ {criterion, expected, observed, evaluated_commit}, ... ]}

    The verdict is ``pass`` iff every structured check passed. The report's
    free-text summary, its truncation, and whether the task produced any
    file edits are never consulted — that is precisely the #414
    misclassification this path replaces. On a failure the rejection records
    travel with the verdict: the report's own structured ``rejections`` when
    it carries them, otherwise records derived from the failing checks via
    :func:`clams.executor.evidence.rejection_records`.
    """
    if not isinstance(report, dict):
        return {
            "verdict": VERDICT_FAIL,
            "failure_class": classify_gate_failure({"passed": False,
                                                    "checks": []}),
            "rejections": [{
                "criterion": CRITERION_STRUCTURED_EVIDENCE,
                "expected": "a verification report with structured check "
                            "results",
                "observed": "no structured evidence: the report carries no "
                            "check results to derive a verdict from",
                "evaluated_commit": "",
            }],
        }

    checks = [c for c in (report.get("checks") or []) if isinstance(c, dict)]
    evaluated_commit = str(report.get("evaluated_commit") or "")

    # #523: a failing check that reproduces on the clean-main baseline is a
    # pre-existing/environment condition — it cannot have been caused by this
    # change, so it is excluded from the verdict (recorded, not charged).
    baseline_set = {str(b).strip() for b in (baseline or []) if str(b).strip()}
    baselined: list[str] = []
    if baseline_set and checks:
        kept: list[dict[str, Any]] = []
        for c in checks:
            if not _check_passed(c) and gb.check_is_baselined(c, baseline_set):
                baselined.append(str(c.get("cmd") or c.get("check")
                                    or c.get("test") or ""))
            else:
                kept.append(c)
        checks = kept

    if checks:
        passed = all(_check_passed(c) for c in checks)
    elif baselined:
        # every failing check was excluded as pre-existing: nothing is left
        # to fail on, and the report's own `passed` flag counted them — the
        # baseline overrides it (#523)
        passed = True
    elif isinstance(report.get("passed"), bool):
        # no per-check records: fall back to the report's own structured
        # pass/fail field — still never its prose
        passed = report["passed"]
        checks = []
    else:
        passed = False
        checks = []
        no_evidence = {
            "criterion": CRITERION_STRUCTURED_EVIDENCE,
            "expected": "a verification report with structured check "
                        "results",
            "observed": "no structured evidence: the report carries no "
                        "check results to derive a verdict from",
            "evaluated_commit": evaluated_commit,
        }
        return {"verdict": VERDICT_FAIL,
                "failure_class": classify_gate_failure(
                    {"passed": False, "checks": []}),
                "rejections": [no_evidence]}

    if passed:
        out: dict[str, Any] = {"verdict": VERDICT_PASS, "failure_class": "",
                               "rejections": []}
        if baselined:
            out["baseline_pre_existing"] = baselined
        return out

    rejections = [dict(r) for r in (report.get("rejections") or [])
                  if isinstance(r, dict)]
    if not rejections:
        rejections = rejection_records(checks, evaluated_commit)
    if not rejections:
        # a declared failure with no per-check records: still say so in the
        # #312 record shape — a fail verdict never travels without a cause
        rejections = [{
            "criterion": CRITERION_STRUCTURED_EVIDENCE,
            "expected": "a verification report with structured check "
                        "results",
            "observed": "the report declares a failure but carries no "
                        "per-check records",
            "evaluated_commit": evaluated_commit,
        }]
    out = {"verdict": VERDICT_FAIL,
           "failure_class": classify_gate_failure(
               {"passed": False, "checks": checks}),
           "rejections": rejections}
    if baselined:
        # the excluded failures stay on the record: the verdict is not
        # charged for them, but the retry context still names them (#523)
        out["baseline_pre_existing"] = baselined
    return out
