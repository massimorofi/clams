"""Versioned post-mortem report contract.

Contract
--------
* ``schema_version`` is ``REPORT_SCHEMA_VERSION`` and is always present.
* Every finding cites at least one evidence reference that exists in the
  report's own ``evidence`` map (``new_finding`` refuses an empty citation
  list, so a finding without evidence cannot be constructed).
* Recommendations are **proposals only**: ``auto_applied`` is always ``False``,
  ``requires_human_approval`` always ``True``, and the report-level flag
  ``recommendations_are_proposals`` is always ``True``. There is no code path
  in this package that applies a recommendation.
* A truncated snapshot produces an explicit ``evidence_truncated`` finding, so
  a bounded report says so instead of looking complete.
* Each task section in ``tasks`` lists one evidence entry per declared
  acceptance criterion — criterion text, pass/fail outcome, and the
  gate/command checks backing it — instead of one aggregate verdict the
  analyst has to map to criteria by hand (#426). A criterion no recorded
  check backs is reported as ``no evidence``, never as a guessed pass.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from .. import taxonomy
from .snapshot import Snapshot, ref_attempt, ref_event, ref_task, ref_workflow

#: bump the minor version for additive changes, the major for breaking ones
#: 1.1.0: cancelled tasks get their own ``task_cancelled`` finding, and
#: cancellation findings carry the explicit ``cancellation_reason`` captured
#: at the point of cancellation (#416).
#: 1.2.0: each task section lists one evidence entry per acceptance criterion
#: (criterion text, pass/fail outcome, backing gate/command evidence) instead
#: of leaving an analyst to map criteria to evidence by hand (#426).
REPORT_SCHEMA_VERSION = "1.2.0"

REPORT_TYPE = "postmortem"

SEVERITIES = ("info", "warn", "error")

FINDING_TYPES = (
    "workflow_failed",
    "workflow_cancelled",
    "task_failed",
    "task_cancelled",
    "repeated_attempts",
    "gate_rejected",
    "infra_failure",
    "excessive_replans",
    "no_attempt_history",
    "evidence_truncated",
)

#: used when a cancelled row predates reason capture (or was cancelled by a
#: path that had no reason to give): the finding stays non-empty and honest
#: about the gap instead of silently omitting the reason field.
NO_CANCELLATION_REASON = "no explicit reason recorded"

#: the only status a recommendation may ever have
PROPOSAL_STATUS = "proposal"

#: the three outcomes a per-criterion evidence entry may carry (#426). A
#: criterion no recorded check backs is ``no evidence`` — an honest gap,
#: never a guessed pass.
CRITERION_PASS = "pass"
CRITERION_FAIL = "fail"
CRITERION_NO_EVIDENCE = "no evidence"


class ReportContractError(ValueError):
    """Raised when a caller tries to build something off-contract."""


def utc_stamp(dt: Optional[datetime] = None) -> str:
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_finding(*, finding_id: str, ftype: str, severity: str,
                summary: str, evidence_refs: Iterable[str],
                workflow_id: str = "",
                cancellation_reason: str = "") -> dict:
    """A finding that cites nothing is not a finding: it is a guess."""
    if ftype not in FINDING_TYPES:
        raise ReportContractError(f"unknown finding type {ftype!r}")
    if severity not in SEVERITIES:
        raise ReportContractError(f"unknown severity {severity!r}")
    refs = [str(r) for r in evidence_refs if str(r).strip()]
    if not refs:
        raise ReportContractError(
            f"finding {finding_id!r} must cite at least one evidence reference")
    finding = {
        "finding_id": finding_id,
        "type": ftype,
        "severity": severity,
        "workflow_id": workflow_id,
        "summary": summary,
        "evidence_refs": sorted(set(refs)),
    }
    if cancellation_reason:
        finding["cancellation_reason"] = cancellation_reason
    return finding


def _cancellation_reason(snapshot: Snapshot, scope: str, ref: str) -> tuple[str, list[str]]:
    """The explicit reason a cancellation event recorded for ``scope``/``ref``.

    Scans the snapshot's event evidence for the newest cancellation event on
    this ref whose payload carries ``cancellation_reason`` (written at the
    point of cancellation by :mod:`clams.planner.cancellation`). Returns
    ``(reason, event_refs)``; ``reason`` is empty when no event carried one,
    and the caller substitutes :data:`NO_CANCELLATION_REASON`.
    """
    best_reason = ""
    best_refs: list[str] = []
    for rec in snapshot.evidence.values():
        if rec.get("kind") != "event":
            continue
        if rec.get("scope") != scope or str(rec.get("ref")) != str(ref):
            continue
        try:
            data = json.loads(rec.get("data") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        reason = str(data.get("cancellation_reason") or "").strip()
        if reason:
            # events are appended in time order; the last word wins
            best_reason = reason
            best_refs = [ref_event(rec.get("event_id"))]
    return best_reason, best_refs


def new_recommendation(*, recommendation_id: str, title: str, rationale: str,
                       finding_id: str = "",
                       evidence_refs: Optional[Iterable[str]] = None) -> dict:
    """A recommendation is a proposal for a human, never an applied change."""
    return {
        "recommendation_id": recommendation_id,
        "finding_id": finding_id,
        "title": title,
        "rationale": rationale,
        "evidence_refs": sorted({str(r) for r in (evidence_refs or [])}),
        "status": PROPOSAL_STATUS,
        "auto_applied": False,
        "requires_human_approval": True,
    }


def _attempts_for(snapshot: Snapshot, task_id: str) -> list[dict]:
    out = []
    for rec in snapshot.evidence.values():
        if rec.get("kind") == "task_attempt" and rec.get("task_id") == task_id:
            out.append(rec)
    return sorted(out, key=lambda r: r.get("attempt_no", 0))


def _tasks_for(snapshot: Snapshot, workflow_id: str) -> list[dict]:
    out = []
    for rec in snapshot.evidence.values():
        if rec.get("kind") == "task" and rec.get("workflow_id") == workflow_id:
            out.append(rec)
    return sorted(out, key=lambda r: (r.get("sequence_index", 0),
                                      str(r.get("task_id"))))


# ------------------------------------------------- per-criterion evidence (#426)
#: a criterion and a recorded check speak about the same thing when they share
#: a distinctive token: a file path, a symbol, a flag, a number — or a long
#: enough word that is not one of the connective vocabulary below.
_TOKEN_RE = re.compile(r"[a-z0-9_./+-]+")
_STOPWORDS = frozenset({
    "accept", "acceptance", "all", "back", "backing", "check", "checks",
    "code", "command", "commands", "commit", "commits", "complete", "completed",
    "completion", "cover", "covered", "covers", "demonstrate", "detail",
    "evidence", "every", "exit", "expect", "expected", "fail", "failed",
    "failing", "fails", "from", "into", "must", "observed", "output",
    "outputs", "pass", "passed", "passes", "passing", "prove", "proves",
    "record", "recorded", "require", "required", "requires", "return",
    "returns", "run", "running", "runs", "should", "show", "shown", "shows",
    "success", "successful", "task", "tasks", "test", "tests", "that",
    "verify", "verified", "when", "which", "workflow", "workflows", "with",
})


def _distinctive_tokens(text: Any) -> set[str]:
    """Tokens that can tie one piece of text to another (see ``_TOKEN_RE``).

    Short bare words ("the", "and", "run") carry no pairing signal; paths,
    symbols, flags and numbers do, and so do long non-stopword words.
    """
    out: set[str] = set()
    for tok in _TOKEN_RE.findall(str(text or "").lower()):
        if any(ch in tok for ch in "._/-+") or any(ch.isdigit() for ch in tok):
            out.add(tok)
        elif len(tok) >= 6 and tok not in _STOPWORDS:
            out.add(tok)
    return out


def _check_text(check: dict) -> str:
    return " ".join(str(check.get(k) or "")
                    for k in ("check", "cmd", "detail", "tail"))


def _check_ok(check: dict) -> bool:
    """A check's verdict: the gate's ``ok`` flag, else an attempt's exit code."""
    if "ok" in check:
        return bool(check.get("ok"))
    if check.get("exit") is not None:
        return check.get("exit") == 0
    return False


def _task_check_pool(snapshot: Snapshot, task_rec: dict,
                     attempts: list[dict]) -> list[tuple[dict, str]]:
    """Every recorded gate/command check of one task, with its evidence ref.

    The task's stored result first (the final gate snapshot), then each
    attempt's checks — a criterion can be demonstrated by an attempt that
    never became the final result.
    """
    tid = str(task_rec.get("task_id"))
    pool: list[tuple[dict, str]] = []
    for c in task_rec.get("gate_checks") or []:
        if isinstance(c, dict):
            pool.append((c, ref_task(tid)))
    for a in attempts:
        for c in a.get("checks") or []:
            if isinstance(c, dict):
                pool.append((c, ref_attempt(tid, a.get("attempt_no"))))
    return pool


def _criterion_entry(criterion: str,
                     pool: list[tuple[dict, str]], task_ref: str) -> dict:
    """One evidence entry for one acceptance criterion (#426).

    Backing checks are those whose distinctive tokens intersect the
    criterion's. Outcome: ``fail`` when any backing check failed, ``pass``
    when all passed, ``no evidence`` when nothing recorded backs the
    criterion — the gap is reported, not papered over.
    """
    ctoks = _distinctive_tokens(criterion)
    backing = [(c, ref) for c, ref in pool
               if ctoks and ctoks & _distinctive_tokens(_check_text(c))]
    if not backing:
        outcome = CRITERION_NO_EVIDENCE
    elif all(_check_ok(c) for c, _ in backing):
        outcome = CRITERION_PASS
    else:
        outcome = CRITERION_FAIL
    return {
        "criterion": criterion,
        "outcome": outcome,
        "evidence": [{"check": str(c.get("check") or ""),
                      "cmd": str(c.get("cmd") or ""),
                      "detail": str(c.get("detail") or c.get("tail") or ""),
                      "ok": _check_ok(c)} for c, _ in backing],
        "evidence_refs": sorted({ref for _, ref in backing}) or [task_ref],
    }


def derive_acceptance_sections(snapshot: Snapshot) -> list[dict]:
    """One section per task: one evidence entry per acceptance criterion.

    Before #426 a task's postmortem said only *that* it ended (its status) —
    proving which acceptance criterion the recorded gate evidence actually
    demonstrates meant mapping test files to criteria by hand afterwards.
    Each section lists the task's declared criteria (the #313 brief list,
    else the split ``acceptance`` text) with, per criterion, its outcome and
    the gate/command checks backing it. A task that declared no criteria
    yields an empty list — nothing is invented.
    """
    sections: list[dict] = []
    wf_recs = [r for r in snapshot.evidence.values() if r.get("kind") == "workflow"]
    wf_recs.sort(key=lambda r: str(r.get("workflow_id")))
    for wf in wf_recs:
        wid = str(wf["workflow_id"])
        for t in _tasks_for(snapshot, wid):
            tid = str(t["task_id"])
            task_ref = ref_task(tid)
            pool = _task_check_pool(snapshot, t, _attempts_for(snapshot, tid))
            entries = []
            for criterion in t.get("acceptance_criteria") or []:
                text = " ".join(str(criterion or "").split())
                if text:
                    entries.append(_criterion_entry(text, pool, task_ref))
            sections.append({
                "task_id": tid,
                "workflow_id": wid,
                "title": t.get("title"),
                "status": t.get("status"),
                "acceptance_evidence": entries,
            })
    return sections


def derive_findings(snapshot: Snapshot) -> list[dict]:
    """Deterministic findings from the snapshot (no LLM, no guessing)."""
    findings: list[dict] = []
    n = 0

    def fid() -> str:
        nonlocal n
        n += 1
        return f"F{n:03d}"

    wf_recs = [r for r in snapshot.evidence.values() if r.get("kind") == "workflow"]
    wf_recs.sort(key=lambda r: str(r.get("workflow_id")))

    for wf in wf_recs:
        wid = str(wf["workflow_id"])
        wf_ref = ref_workflow(wid)
        tasks = _tasks_for(snapshot, wid)
        failed_tasks = [t for t in tasks if t.get("status") == "failed"]

        if wf.get("status") == "failed":
            refs = [wf_ref] + [ref_task(str(t["task_id"])) for t in failed_tasks]
            findings.append(new_finding(
                finding_id=fid(), ftype="workflow_failed", severity="error",
                workflow_id=wid,
                summary=(f"workflow {wid} ended 'failed' with "
                         f"{len(failed_tasks)} failed task(s)"),
                evidence_refs=refs))
        elif wf.get("status") == "cancelled":
            reason, ev_refs = _cancellation_reason(snapshot, "workflow", wid)
            reason = reason or NO_CANCELLATION_REASON
            findings.append(new_finding(
                finding_id=fid(), ftype="workflow_cancelled", severity="warn",
                workflow_id=wid,
                summary=(f"workflow {wid} was cancelled before completing — "
                         f"reason: {reason}"),
                evidence_refs=[wf_ref] + ev_refs,
                cancellation_reason=reason))

        if int(wf.get("replans") or 0) > 0:
            findings.append(new_finding(
                finding_id=fid(), ftype="excessive_replans", severity="warn",
                workflow_id=wid,
                summary=(f"workflow {wid} was replanned "
                         f"{wf['replans']} time(s)"),
                evidence_refs=[wf_ref]))

        for t in tasks:
            tid = str(t["task_id"])
            t_ref = ref_task(tid)
            atts = _attempts_for(snapshot, tid)
            a_refs = [ref_attempt(tid, a.get("attempt_no")) for a in atts]

            if t.get("status") == "failed":
                findings.append(new_finding(
                    finding_id=fid(), ftype="task_failed", severity="error",
                    workflow_id=wid,
                    summary=(f"task {tid} ('{str(t.get('title'))[:60]}') "
                             f"ended 'failed' after {t.get('attempt')} "
                             f"attempt(s)"),
                    evidence_refs=[t_ref] + a_refs))
            if t.get("status") == "cancelled":
                # #416: a cancelled task must say *why* in the postmortem,
                # not just *that* it stopped — the reason was captured at
                # the point of cancellation and rides in the event payload.
                reason, ev_refs = _cancellation_reason(snapshot, "task", tid)
                reason = reason or NO_CANCELLATION_REASON
                findings.append(new_finding(
                    finding_id=fid(), ftype="task_cancelled", severity="warn",
                    workflow_id=wid,
                    summary=(f"task {tid} "
                             f"('{str(t.get('title'))[:60]}') was cancelled — "
                             f"reason: {reason}"),
                    evidence_refs=[t_ref] + ev_refs,
                    cancellation_reason=reason))
            if int(t.get("attempt") or 0) > 1:
                findings.append(new_finding(
                    finding_id=fid(), ftype="repeated_attempts",
                    severity="warn", workflow_id=wid,
                    summary=(f"task {tid} needed {t['attempt']} attempts "
                             f"(max {t.get('max_attempts')})"),
                    evidence_refs=[t_ref] + a_refs))
            gate = [a for a in atts if a.get("failure_class") == "gate"]
            if gate:
                findings.append(new_finding(
                    finding_id=fid(), ftype="gate_rejected", severity="warn",
                    workflow_id=wid,
                    summary=(f"task {tid} had {len(gate)} attempt(s) rejected "
                             f"by the evidence gate"),
                    evidence_refs=[t_ref] +
                    [ref_attempt(tid, a.get("attempt_no")) for a in gate]))
            # #517: the class stored on the attempt row is only a fallback.
            # Gate/provider env failures (missing tool, budget limit, engine
            # or transport drop) are re-derived from the shared taxonomy
            # (:mod:`clams.taxonomy`) so postmortem reporting can never
            # attribute an env failure to the task — the epic invariant
            # holds in reporting, not only at dispatch.
            infra = [a for a in atts
                     if a.get("failure_class")
                     in taxonomy.POSTMORTEM_INFRA_FAILURE_CLASSES
                     or taxonomy.detect_infra_kind(
                         message=str(a.get("error_excerpt") or ""))
                     is not None]
            if infra:
                findings.append(new_finding(
                    finding_id=fid(), ftype="infra_failure", severity="warn",
                    workflow_id=wid,
                    summary=(f"task {tid} hit {len(infra)} infra/config "
                             f"failure class(es)"),
                    evidence_refs=[t_ref] +
                    [ref_attempt(tid, a.get("attempt_no")) for a in infra]))
            if not atts and t.get("status") in ("failed", "success"):
                findings.append(new_finding(
                    finding_id=fid(), ftype="no_attempt_history",
                    severity="info", workflow_id=wid,
                    summary=(f"no task_attempts rows recorded for task {tid}"),
                    evidence_refs=[t_ref]))

    if snapshot.truncated:
        refs = [ref_workflow(str(w["workflow_id"])) for w in wf_recs]
        if refs:
            findings.append(new_finding(
                finding_id=fid(), ftype="evidence_truncated", severity="warn",
                summary=("the evidence snapshot hit its budget and was "
                         f"truncated ({len(snapshot.truncations)} bound(s))"),
                evidence_refs=refs))
    return findings


def derive_recommendations(findings: list[dict]) -> list[dict]:
    """One proposal per finding type. Proposals only - nothing is applied."""
    by_type: dict[str, dict] = {}
    for f in findings:
        by_type.setdefault(f["type"], f)

    playbook = {
        "workflow_failed": (
            "Review the failed workflow's goal and acceptance criteria",
            "A failed workflow usually means the plan or the acceptance bar "
            "was wrong; a human should decide which."),
        "workflow_cancelled": (
            "Confirm the cancellation was intentional",
            "Cancelled work is invisible unless someone records why."),
        "task_failed": (
            "Re-run the failed task with a tightened brief",
            "The recorded evidence points at a brief that was too vague to "
            "satisfy the gate."),
        "task_cancelled": (
            "Confirm each task cancellation states its reason",
            "A cancelled task whose reason was never captured cannot be "
            "audited; if the reason reads as a placeholder, the cancelling "
            "caller should pass one."),
        "repeated_attempts": (
            "Consider splitting the task or raising its attempt budget",
            "Repeated attempts burn budget; a human should pick which."),
        "gate_rejected": (
            "Align the task's verification command with the evidence gate",
            "Gate rejections mean the agent's own checks disagreed with the "
            "verifier."),
        "infra_failure": (
            "Check executor/model-server health before retrying",
            "Infra-class failures are not the agent's fault."),
        "excessive_replans": (
            "Tighten the intake prompt so the first plan holds",
            "Replanning is a symptom of an under-specified goal."),
        "no_attempt_history": (
            "Backfill attempt history for tasks predating migration 011",
            "Without attempt rows the root cause cannot be reconstructed."),
        "evidence_truncated": (
            "Re-run with a narrower --since window or a larger budget",
            "A truncated snapshot can hide the decisive event."),
    }

    recs: list[dict] = []
    for i, ftype in enumerate(sorted(by_type), start=1):
        f = by_type[ftype]
        title, rationale = playbook[ftype]
        recs.append(new_recommendation(
            recommendation_id=f"R{i:03d}", title=title, rationale=rationale,
            finding_id=f["finding_id"], evidence_refs=f["evidence_refs"]))
    return recs


def build_report(snapshot: Snapshot, *,
                 generated_at: Optional[str] = None,
                 selection: Optional[dict[str, Any]] = None) -> dict:
    """Assemble the versioned report for one snapshot."""
    findings = derive_findings(snapshot)
    recommendations = derive_recommendations(findings)
    wf_recs = [r for r in snapshot.evidence.values()
               if r.get("kind") == "workflow"]
    wf_recs.sort(key=lambda r: str(r.get("workflow_id")))
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "report_type": REPORT_TYPE,
        "generated_at": generated_at or utc_stamp(),
        "selection": dict(selection or {}),
        "workflow_ids": list(snapshot.workflow_ids),
        "workflows": [{k: w.get(k) for k in
                       ("workflow_id", "status", "goal", "replans",
                        "created_at", "updated_at")} for w in wf_recs],
        "tasks": derive_acceptance_sections(snapshot),
        "findings": findings,
        "recommendations": recommendations,
        "recommendations_are_proposals": True,
        "truncated": snapshot.truncated,
        "truncations": list(snapshot.truncations),
        "evidence": snapshot.evidence,
        "evidence_refs": snapshot.refs(),
    }
