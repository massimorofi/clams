package workflow

import (
	"regexp"
	"strings"
)

// EvidenceKind names the two accepted shapes of fix evidence.
type EvidenceKind string

const (
	// KindRegressionTest is a test that reproduces the reported defect and
	// passes only when the fix is in place.
	KindRegressionTest EvidenceKind = "regression_test"
	// KindVerification is an explicit verification result: a command run
	// against the fixed tree whose exit status decides.
	KindVerification EvidenceKind = "verification"
)

// RequiredEvidenceKinds lists the kinds the gate accepts; a workflow without
// any accepted evidence of one of these kinds cannot succeed.
var RequiredEvidenceKinds = []EvidenceKind{KindRegressionTest, KindVerification}

// FixEvidence is a concrete record that the reported defect no longer
// reproduces. It is the only thing that can carry a workflow into
// StatusSuccess.
type FixEvidence struct {
	// Kind selects the validation rules; must be a Kind* value.
	Kind EvidenceKind
	// IssueRef ties the evidence to the defect it covers, e.g. "#201".
	// When the workflow has an issue reference the evidence must name the
	// same one — evidence about something else proves nothing here.
	IssueRef string
	// Reference names the regression test, or the command that was run for
	// a verification. Must be non-empty.
	Reference string
	// Ran reports whether the check actually executed. A skipped or
	// never-invoked check proves nothing (clams#272: an `if command -v go`
	// guard exited 0 because the container had no Go toolchain).
	Ran bool
	// Passed reports the observed verdict.
	Passed bool
	// Detail is the observed output/result (test summary, command tail).
	// Empty detail is rejected: "it passed" with nothing observed is model
	// text, not evidence.
	Detail string
}

// vacuousCommandRE matches commands that can exit zero without demonstrating
// the fix works: a tree-wide string search, a tool-existence guard, or an
// `if ...; then ...; fi` wrapper whose status is zero even when the check
// never ran. Port of contracts._VACUOUS_RUN_RE (src/clams/contracts.py:358);
// anchored on command position so `! grep` and compound commands ending in
// real work do not match.
var vacuousCommandRE = regexp.MustCompile(`(?:^|[;&|(]\s*)(?:grep\b|command\s+-v\b|if\s)`)

// IsVacuousCommand reports whether cmd could exit zero with the bug still
// present.
func IsVacuousCommand(cmd string) bool {
	return vacuousCommandRE.MatchString(cmd)
}

// NormalizeIssueRef reduces issue references ("#201", "issue 201", "201")
// to a comparable form. Empty input stays empty.
func NormalizeIssueRef(ref string) string {
	r := strings.TrimSpace(ref)
	r = strings.TrimPrefix(r, "#")
	r = strings.TrimPrefix(strings.ToLower(r), "issue ")
	r = strings.TrimPrefix(strings.TrimSpace(r), "#")
	return strings.TrimSpace(r)
}

// ValidateEvidence checks one piece of evidence against the workflow's
// issue reference and returns a rejection reason, or "" when the evidence
// is concrete enough to satisfy the gate. Every rule fails closed: an
// unverifiable claim is not evidence.
func ValidateEvidence(ev FixEvidence, issueRef string) string {
	switch ev.Kind {
	case KindRegressionTest, KindVerification:
	default:
		return "unknown evidence kind " + quote(string(ev.Kind))
	}
	if strings.TrimSpace(ev.Reference) == "" {
		return "evidence has no reference: name the regression test or the command that was run"
	}
	if strings.TrimSpace(ev.Detail) == "" {
		return "evidence has no observed result: an empty detail proves nothing"
	}
	if !ev.Ran {
		return "evidence was not run (reference " + quote(ev.Reference) + "): a skipped check proves nothing"
	}
	if !ev.Passed {
		return "evidence did not pass (reference " + quote(ev.Reference) + ")"
	}
	if ev.Kind == KindVerification && IsVacuousCommand(ev.Reference) {
		return "verification command can exit zero without proving the fix (reference " +
			quote(ev.Reference) + "): a tree-wide grep, a `command -v` guard or an if-wrapper is not evidence"
	}
	want := NormalizeIssueRef(issueRef)
	if want != "" {
		got := NormalizeIssueRef(ev.IssueRef)
		if got == "" {
			return "evidence does not reference the workflow's issue " + quote(issueRef)
		}
		if got != want {
			return "evidence references issue " + quote(ev.IssueRef) +
				", not the workflow's issue " + quote(issueRef)
		}
	}
	return ""
}

func quote(s string) string { return "\"" + s + "\"" }
