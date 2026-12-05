package workflow

import (
	"fmt"
	"strings"
)

// Status is a workflow lifecycle state, mirroring WF_STATUSES in
// src/clams/db/repo_workflows.py.
type Status string

const (
	StatusIntake    Status = "intake"
	StatusPlanning  Status = "planning"
	StatusRunning   Status = "running"
	StatusReview    Status = "review"
	StatusSuccess   Status = "success"
	StatusFailed    Status = "failed"
	StatusBlocked   Status = "blocked"
	StatusCancelled Status = "cancelled"
)

// Failure codes reported by the fix-verification gate.
const (
	CodeFixVerificationMissing  = "fix_verification_missing"
	CodeFixVerificationRejected = "fix_verification_rejected"
)

// RejectedEvidence records a piece of evidence the gate refused, with the
// reason, so the failure is diagnosable instead of opaque.
type RejectedEvidence struct {
	Kind      EvidenceKind `json:"kind"`
	Reference string       `json:"reference"`
	Reason    string       `json:"reason"`
}

// FailureReason is the structured, always non-empty explanation of why a
// workflow could not be verified as fixed. It implements error.
type FailureReason struct {
	Code     string             `json:"code"`
	IssueRef string             `json:"issue_ref,omitempty"`
	Missing  []string           `json:"missing,omitempty"`
	Rejected []RejectedEvidence `json:"rejected,omitempty"`
}

// Error renders the reason; it is never empty for a gate-produced value.
func (f *FailureReason) Error() string {
	var b strings.Builder
	fmt.Fprintf(&b, "%s: workflow could not be verified as fixed", f.Code)
	if f.IssueRef != "" {
		fmt.Fprintf(&b, " (issue %s)", f.IssueRef)
	}
	if len(f.Missing) > 0 {
		fmt.Fprintf(&b, "; missing fix evidence of kind(s): %s",
			strings.Join(f.Missing, ", "))
	}
	for _, r := range f.Rejected {
		fmt.Fprintf(&b, "; rejected %s %q: %s", r.Kind, r.Reference, r.Reason)
	}
	return b.String()
}

// Workflow is a single Clams workflow under the fix-verification gate.
// The only edge into StatusSuccess is Complete(), which admits it solely
// when accepted fix evidence exists; every other path out of review lands
// in a failure state.
type Workflow struct {
	id       string
	issueRef string
	status   Status

	accepted []FixEvidence
	rejected []RejectedEvidence
	failure  *FailureReason
}

// New starts a workflow for the given GitHub issue reference ("" when the
// workflow is not issue-driven).
func New(id, issueRef string) *Workflow {
	return &Workflow{id: id, issueRef: issueRef, status: StatusIntake}
}

func (w *Workflow) ID() string              { return w.id }
func (w *Workflow) IssueRef() string        { return w.issueRef }
func (w *Workflow) Status() Status          { return w.status }
func (w *Workflow) Failure() *FailureReason { return w.failure }

// Accepted returns the fix evidence the gate accepted.
func (w *Workflow) Accepted() []FixEvidence { return append([]FixEvidence(nil), w.accepted...) }

func (w *Workflow) setStatus(s Status) error {
	if !canTransition(w.status, s) {
		return fmt.Errorf("workflow %s: illegal transition %s -> %s", w.id, w.status, s)
	}
	w.status = s
	return nil
}

// canTransition mirrors the workflow status flow: the success edge exists
// only via the gate (Complete), so no other call can reach StatusSuccess.
func canTransition(from, to Status) bool {
	switch from {
	case StatusIntake:
		return to == StatusPlanning || to == StatusCancelled
	case StatusPlanning:
		return to == StatusRunning || to == StatusBlocked || to == StatusCancelled
	case StatusRunning:
		return to == StatusReview || to == StatusFailed || to == StatusBlocked || to == StatusCancelled
	case StatusReview:
		// StatusSuccess is deliberately absent: only the gate may grant it.
		return to == StatusFailed || to == StatusBlocked || to == StatusCancelled
	default:
		return false
	}
}

// Plan moves intake -> planning.
func (w *Workflow) Plan() error { return w.setStatus(StatusPlanning) }

// Start moves planning -> running.
func (w *Workflow) Start() error { return w.setStatus(StatusRunning) }

// Review moves running -> review (all tasks terminal).
func (w *Workflow) Review() error { return w.setStatus(StatusReview) }

// Fail moves the workflow to failed with a structured reason, used for
// ordinary task failures independent of the fix gate.
func (w *Workflow) Fail(code, message string) error {
	if err := w.setStatus(StatusFailed); err != nil {
		return err
	}
	w.failure = &FailureReason{Code: code, IssueRef: w.issueRef,
		Missing: []string{message}}
	return nil
}

// RecordFixEvidence validates one piece of evidence against the workflow's
// issue and records it. Accepted evidence counts toward the gate; rejected
// evidence is kept only for the failure report. It returns "" when accepted,
// otherwise the rejection reason. Recording is only possible while work is
// in flight (running or review).
func (w *Workflow) RecordFixEvidence(ev FixEvidence) string {
	if w.status != StatusRunning && w.status != StatusReview {
		return "workflow " + w.id + " is " + string(w.status) +
			": fix evidence can only be recorded while the workflow is running or in review"
	}
	if reason := ValidateEvidence(ev, w.issueRef); reason != "" {
		w.rejected = append(w.rejected, RejectedEvidence{
			Kind: ev.Kind, Reference: ev.Reference, Reason: reason})
		return reason
	}
	w.accepted = append(w.accepted, ev)
	return ""
}

// Complete applies the fix-verification gate at the review -> terminal
// transition. With accepted fix evidence the workflow succeeds; without it
// the workflow fails with a structured, non-empty FailureReason describing
// what could not be verified. The returned error is that reason (nil on
// success).
func (w *Workflow) Complete() error {
	if w.status != StatusReview {
		return fmt.Errorf("workflow %s: cannot complete from status %s", w.id, w.status)
	}
	if len(w.accepted) > 0 {
		w.status = StatusSuccess
		w.failure = nil
		return nil
	}
	reason := &FailureReason{IssueRef: w.issueRef}
	if len(w.rejected) > 0 {
		reason.Code = CodeFixVerificationRejected
		reason.Rejected = append([]RejectedEvidence(nil), w.rejected...)
	} else {
		reason.Code = CodeFixVerificationMissing
	}
	reason.Missing = missingKinds(w.rejected)
	w.failure = reason
	w.status = StatusFailed
	return reason
}

// missingKinds lists the required evidence kinds with no accepted (or
// merely-rejected) record — what the gate could not verify.
func missingKinds(rejected []RejectedEvidence) []string {
	seen := map[EvidenceKind]bool{}
	for _, r := range rejected {
		seen[r.Kind] = true
	}
	var missing []string
	for _, k := range RequiredEvidenceKinds {
		if !seen[k] {
			missing = append(missing, string(k))
		}
	}
	if len(missing) == 0 {
		// Every kind was attempted and rejected: the gate still verified
		// nothing, so report the kinds as unverified rather than empty.
		for _, k := range RequiredEvidenceKindStrings() {
			missing = append(missing, k)
		}
	}
	return missing
}

// RequiredEvidenceKindStrings returns the required kinds as strings.
func RequiredEvidenceKindStrings() []string {
	out := make([]string, 0, len(RequiredEvidenceKinds))
	for _, k := range RequiredEvidenceKinds {
		out = append(out, string(k))
	}
	return out
}
