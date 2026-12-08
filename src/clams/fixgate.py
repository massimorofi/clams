"""Workflow-level fix-verification gate (issue #201/#290).

Ported from the Go reference package ``internal/workflow`` (now removed
from this repository — the running system is Python; a parallel Go port
that nothing compiles or serves only hides the truth, which is what
clams#272 was about).

Root cause (docs/issue-201-root-cause.md): the planner marks a workflow
'done' when every task passed the activity gate (run commands exit 0, a
commit exists, scope clean) — but none of that proves the reported defect
stopped reproducing. A workflow whose only "verification" was a tree-wide
grep or a ``command -v`` guard still reached 'done' and closed the issue.

This module is the completion-time half of the fix: a workflow may reach
'done' only when at least one piece of concrete fix evidence was recorded
by its own tasks — a run command that actually executed, passed, produced
an observed result, and is not vacuous (:func:`clams.contracts.is_vacuous_check`).
Without accepted evidence the workflow lands in 'failed' with a structured,
non-empty :class:`FailureReason` (code, issue_ref, missing kinds, rejected
evidence with reasons) that the control-plane API and the UI surface
verbatim.

Mapping from the Go reference (every divergence is deliberate):

* Go's Workflow state machine (intake→planning→running→review→success) is
  not ported — the live planner already owns those transitions in
  :mod:`clams.planner.review`; the load-bearing invariant "success is
  reachable only through the gate" maps to the single writer of 'done'
  there, which calls :func:`apply_gate` first.
* Go's callers record FixEvidence explicitly via RecordFixEvidence; here
  evidence is DERIVED at review time from the run checks the executor
  already wrote into ``tasks.result_json`` (kind ``verification``; the tie
  to the workflow's issue is structural — the check ran inside the
  workflow that carries the issue). The ``regression_test`` kind stays in
  the model for explicit validation and tests.
* A harness-run check that produced no stdout still counts as observed:
  the recorded exit status is the observation (detail becomes
  ``"exit 0 (no output recorded)"``). Go rejected an empty Detail because
  "it passed" with nothing observed is model text; here the harness ran
  the command and recorded the verdict, so the observation exists even
  when the command is silent (``test -s file``, ``git merge-base``).
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Optional

from . import contracts
from .db import repo_tasks, repo_workflows

#: The two accepted shapes of fix evidence (Go: KindRegressionTest /
#: KindVerification). A workflow without at least one accepted record of
#: either kind cannot succeed.
KIND_REGRESSION_TEST = "regression_test"
KIND_VERIFICATION = "verification"
REQUIRED_KINDS = (KIND_REGRESSION_TEST, KIND_VERIFICATION)

#: Failure codes reported by the gate (Go: CodeFixVerificationMissing /
#: CodeFixVerificationRejected / CodeUnspecifiedFailure).
CODE_FIX_VERIFICATION_MISSING = "fix_verification_missing"
CODE_FIX_VERIFICATION_REJECTED = "fix_verification_rejected"
CODE_UNSPECIFIED_FAILURE = "failure_unspecified"
#: Recorded when the planner could not produce a valid plan and the workflow
#: was parked in 'blocked' — the reason is stored in ``detail`` so the UI can
#: show why a zero-task workflow is stuck instead of rendering it as empty.
#: Vacuous-check failures no longer land here on the spot: the planner gets a
#: repair budget and a replan-bounded deferral first (#325); this code remains
#: for structurally invalid plans and last-resort budget exhaustion.
CODE_PLAN_VALIDATION_FAILED = "plan_validation_failed"
#: Recorded when the automated replan budget ran out (review_workflow's
#: exhausted branch) — without it the UI shows a bare 'blocked' chip and the
#: operator cannot tell why without querying the DB (claudio-vscode #1).
CODE_REPLANS_EXHAUSTED = "replans_exhausted"
#: Recorded when the workflow blocks because tasks are stranded (question
#: expiry, or a dependency cascade) and a replan would discard successes.
CODE_TASKS_STRANDED = "tasks_stranded"
#: Recorded when the workflow fails because a *required* task ended cancelled
#: (#316): the plan's work was not all delivered, and a replan would resurrect
#: work an operator deliberately cancelled. ``blocking_task_id`` names the
#: cancelled task and ``detail`` says why the workflow could not be done.
CODE_REQUIRED_TASK_CANCELLED = "required_task_cancelled"


@dataclass
class FixEvidence:
    """A concrete record that the reported defect no longer reproduces.

    This is the only thing that can carry a workflow into 'done'.
    """

    kind: str
    issue_ref: str
    reference: str
    ran: bool
    passed: bool
    detail: str


@dataclass
class RejectedEvidence:
    """One piece of evidence the gate refused, with the reason, so the
    failure is diagnosable instead of opaque."""

    kind: str
    reference: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "reference": self.reference,
                "reason": self.reason}


@dataclass
class FailureReason:
    """The structured, always non-empty explanation of why a workflow could
    not be verified as fixed (Go: FailureReason, workflow.go:39-61)."""

    code: str
    issue_ref: str = ""
    missing: list[str] = field(default_factory=list)
    rejected: list[RejectedEvidence] = field(default_factory=list)
    #: Free-text explanation used by non-gate codes (e.g.
    #: ``plan_validation_failed``); when set it replaces the gate's fixed
    #: "could not be verified as fixed" sentence.
    detail: str = ""
    #: Which task/step blocks the workflow (issue #293/#312 follow-up): the
    #: id of the task whose failed evidence-gate check stranded the workflow.
    #: Empty when no single task can be named (e.g. a question-expiry stranding
    #: that carries no gate result at all).
    blocking_task_id: str = ""
    #: The structured rejection records (:mod:`clams.executor.evidence`
    #: ``rejection_records`` shape: criterion / expected / observed /
    #: evaluated_commit) of the blocking task's failed gate, persisted on the
    #: workflow record so the cause is machine-readable and never re-derived
    #: from truncated free text.
    rejections: list[dict[str, str]] = field(default_factory=list)

    def render(self) -> str:
        """Human-readable rendering (Go: Error()). Never empty for a
        gate-produced value."""
        if self.detail:
            parts = [f"{self.code}: {self.detail}"]
        else:
            parts = [f"{self.code}: workflow could not be verified as fixed"]
        if self.issue_ref:
            parts.append(f" (issue {self.issue_ref})")
        if self.missing:
            parts.append("; missing fix evidence of kind(s): "
                         + ", ".join(self.missing))
        for r in self.rejected:
            parts.append(f"; rejected {r.kind} {json.dumps(r.reference)}: "
                         f"{r.reason}")
        return "".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """Wire form (Go JSON tags, omitempty on the optional members)."""
        out: dict[str, Any] = {"code": self.code}
        if self.issue_ref:
            out["issue_ref"] = self.issue_ref
        if self.missing:
            out["missing"] = list(self.missing)
        if self.rejected:
            out["rejected"] = [r.to_dict() for r in self.rejected]
        if self.detail:
            out["detail"] = self.detail
        if self.blocking_task_id:
            out["blocking_task_id"] = self.blocking_task_id
        if self.rejections:
            out["rejections"] = [dict(r) for r in self.rejections]
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FailureReason":
        rejected = []
        for r in data.get("rejected") or []:
            if isinstance(r, dict):
                rejected.append(RejectedEvidence(
                    kind=str(r.get("kind", "")),
                    reference=str(r.get("reference", "")),
                    reason=str(r.get("reason", ""))))
        rejections = [dict(r) for r in (data.get("rejections") or [])
                      if isinstance(r, dict)]
        return cls(code=str(data.get("code", "")),
                   issue_ref=str(data.get("issue_ref", "")),
                   missing=[str(m) for m in (data.get("missing") or [])],
                   rejected=rejected,
                   detail=str(data.get("detail", "")),
                   blocking_task_id=str(data.get("blocking_task_id", "")),
                   rejections=rejections)


def render_rejection_cause(rejections: Optional[list[dict[str, str]]],
                           *, task_ref: str = "") -> str:
    """Human-readable blocking cause built from structured rejection records.

    The sentence is derived exclusively from the machine-readable fields
    (criterion, expected, observed, evaluated_commit) — never from truncated
    executor narration — so what an operator reads in the UI is exactly what
    the gate recorded. Returns '' when there is nothing to render.
    """
    parts: list[str] = []
    for r in rejections or []:
        if not isinstance(r, dict):
            continue
        criterion = str(r.get("criterion") or "check")
        expected = str(r.get("expected") or "").strip()
        observed = str(r.get("observed") or "").strip()
        commit = str(r.get("evaluated_commit") or "").strip()
        seg = f"[{criterion}] expected: {expected or 'the check to pass'}; " \
              f"observed: {observed or 'check failed'}"
        if commit:
            seg += f" (commit {commit[:12]})"
        parts.append(seg)
    if not parts:
        return ""
    prefix = f"task {task_ref}: " if task_ref else ""
    return f"{prefix}evidence gate rejected — " + "; ".join(parts)


def normalize_issue_ref(ref: str) -> str:
    """Reduce issue references ("#201", "issue 201", "201") to a comparable
    form; empty input stays empty (Go: NormalizeIssueRef, evidence.go:65-71).
    """
    r = (ref or "").strip()
    if r.startswith("#"):
        r = r[1:]
    r = r.lower()
    if r.startswith("issue "):
        r = r[len("issue "):]
    r = r.strip()
    if r.startswith("#"):
        r = r[1:]
    return r.strip()


def _quote(s: str) -> str:
    return '"' + s + '"'


def validate_evidence(ev: FixEvidence, issue_ref: str) -> str:
    """Check one piece of evidence against the workflow's issue reference.

    Returns "" when the evidence is concrete enough to satisfy the gate,
    otherwise the rejection reason. Every rule fails closed: an
    unverifiable claim is not evidence. Rule order and wording mirror the
    Go ValidateEvidence (evidence.go:77-111).
    """
    if ev.kind not in REQUIRED_KINDS:
        return f"unknown evidence kind {_quote(ev.kind)}"
    if not (ev.reference or "").strip():
        return ("evidence has no reference: name the regression test or "
                "the command that was run")
    if not (ev.detail or "").strip():
        return "evidence has no observed result: an empty detail proves nothing"
    if not ev.ran:
        return (f"evidence was not run (reference {_quote(ev.reference)}): "
                "a skipped check proves nothing")
    if not ev.passed:
        return f"evidence did not pass (reference {_quote(ev.reference)})"
    if ev.kind == KIND_VERIFICATION and contracts.is_vacuous_check(
            ev.reference):
        return ("verification command can exit zero without proving the fix "
                f"(reference {_quote(ev.reference)}): a tree-wide grep, a "
                "`command -v` guard or an if-wrapper is not evidence")
    want = normalize_issue_ref(issue_ref)
    if want:
        got = normalize_issue_ref(ev.issue_ref)
        if not got:
            return (f"evidence does not reference the workflow's issue "
                    f"{_quote(issue_ref)}")
        if got != want:
            return (f"evidence references issue {_quote(ev.issue_ref)}, not "
                    f"the workflow's issue {_quote(issue_ref)}")
    return ""


def missing_kinds(rejected: list[RejectedEvidence]) -> list[str]:
    """The required evidence kinds the gate could not verify (Go:
    missingKinds, workflow.go:185-204). Never empty: when every kind was
    attempted and rejected, all kinds are reported as unverified."""
    seen = {r.kind for r in rejected}
    missing = [k for k in REQUIRED_KINDS if k not in seen]
    if not missing:
        missing = list(REQUIRED_KINDS)
    return missing


def collect_fix_evidence(conn: sqlite3.Connection,
                         workflow_id: str) -> list[FixEvidence]:
    """Derive fix evidence from the workflow's recorded task results.

    Every run check that exited 0 becomes a ``verification`` FixEvidence
    tied to the workflow's issue: reference is the command, detail is the
    observed output tail (or the recorded exit verdict when the command
    was silent). Checks the executor flagged ``vacuous`` are collected too
    — validate_evidence rejects them, which is exactly the #272/#201 case
    this gate must catch.
    """
    wf = repo_workflows.get_workflow(conn, workflow_id)
    issue_ref = ""
    if wf is not None and wf["gh_issue_number"]:
        issue_ref = f"#{wf['gh_issue_number']}"
    out: list[FixEvidence] = []
    for task in repo_tasks.list_tasks(conn, workflow_id):
        try:
            result = json.loads(task["result_json"] or "{}")
        except (TypeError, ValueError):
            continue
        evidence = result.get("evidence") or {}
        for check in evidence.get("checks") or []:
            if not isinstance(check, dict) or check.get("check") != "run":
                continue
            if int(check.get("exit", 1) or 0) != 0:
                continue
            cmd = str(check.get("cmd", ""))
            detail = str(check.get("output_tail") or "").strip()
            out.append(FixEvidence(
                kind=KIND_VERIFICATION, issue_ref=issue_ref,
                reference=cmd, ran=True, passed=True,
                detail=detail or "exit 0 (no output recorded)"))
    return out


def apply_gate(conn: sqlite3.Connection,
               workflow_id: str) -> Optional[dict[str, Any]]:
    """Run the fix-verification gate for a workflow whose tasks all passed.

    Returns None when the gate is satisfied (at least one accepted piece of
    fix evidence), otherwise the structured failure reason as a dict —
    code ``fix_verification_rejected`` when evidence was attempted and
    refused, ``fix_verification_missing`` when nothing was recorded at all
    (Go: Workflow.Complete, workflow.go:161-181).
    """
    wf = repo_workflows.get_workflow(conn, workflow_id)
    issue_ref = ""
    if wf is not None and wf["gh_issue_number"]:
        issue_ref = f"#{wf['gh_issue_number']}"
    accepted = 0
    rejected: list[RejectedEvidence] = []
    for ev in collect_fix_evidence(conn, workflow_id):
        reason = validate_evidence(ev, issue_ref)
        if reason:
            rejected.append(RejectedEvidence(kind=ev.kind,
                                             reference=ev.reference,
                                             reason=reason))
        else:
            accepted += 1
    if accepted:
        return None
    code = (CODE_FIX_VERIFICATION_REJECTED if rejected
            else CODE_FIX_VERIFICATION_MISSING)
    return FailureReason(code=code, issue_ref=issue_ref,
                         missing=missing_kinds(rejected),
                         rejected=rejected).to_dict()
