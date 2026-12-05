package workflow

import (
	"strings"
	"testing"
)

// runToReview drives a workflow through the lifecycle up to the review
// state, where the fix-verification gate decides the terminal status.
func runToReview(t *testing.T, issueRef string) *Workflow {
	t.Helper()
	w := New("wf-201", issueRef)
	for _, step := range []func() error{w.Plan, w.Start, w.Review} {
		if err := step(); err != nil {
			t.Fatalf("lifecycle step failed: %v", err)
		}
	}
	return w
}

func passingRegression() FixEvidence {
	return FixEvidence{
		Kind:      KindRegressionTest,
		IssueRef:  "#201",
		Reference: "TestIssue201BugIsFixed",
		Ran:       true,
		Passed:    true,
		Detail:    "--- PASS: TestIssue201BugIsFixed (0.04s)",
	}
}

// TestWorkflowFailsWithoutFixVerification proves the gate: a workflow that
// processed issue #201, committed work and ran its checks, but recorded no
// fix evidence, must end in failure with a structured, non-empty failure
// reason describing what could not be verified.
func TestWorkflowFailsWithoutFixVerification(t *testing.T) {
	w := runToReview(t, "#201")

	err := w.Complete()
	if err == nil {
		t.Fatal("workflow without fix evidence must not succeed")
	}
	if w.Status() != StatusFailed {
		t.Fatalf("status = %s, want %s", w.Status(), StatusFailed)
	}

	fr := w.Failure()
	if fr == nil {
		t.Fatal("failed workflow must carry a failure reason")
	}
	if strings.TrimSpace(fr.Error()) == "" {
		t.Fatal("failure reason must be non-empty")
	}
	if fr.Code != CodeFixVerificationMissing {
		t.Errorf("failure code = %q, want %q", fr.Code, CodeFixVerificationMissing)
	}
	if fr.IssueRef != "#201" {
		t.Errorf("failure issue ref = %q, want #201", fr.IssueRef)
	}
	if len(fr.Missing) == 0 {
		t.Error("failure reason must list the evidence kinds that could not be verified")
	}
	for _, want := range []string{string(KindRegressionTest), string(KindVerification)} {
		found := false
		for _, m := range fr.Missing {
			if m == want {
				found = true
			}
		}
		if !found {
			t.Errorf("failure reason missing kind %q in %v", want, fr.Missing)
		}
	}
	if !strings.Contains(fr.Error(), "regression_test") {
		t.Errorf("failure message must name the missing evidence: %s", fr.Error())
	}
}

func TestWorkflowSucceedsWithPassingRegressionTest(t *testing.T) {
	w := runToReview(t, "#201")
	if reason := w.RecordFixEvidence(passingRegression()); reason != "" {
		t.Fatalf("valid regression test rejected: %s", reason)
	}
	if err := w.Complete(); err != nil {
		t.Fatalf("workflow with accepted fix evidence must succeed: %v", err)
	}
	if w.Status() != StatusSuccess {
		t.Fatalf("status = %s, want %s", w.Status(), StatusSuccess)
	}
	if w.Failure() != nil {
		t.Errorf("successful workflow must not carry a failure reason: %v", w.Failure())
	}
}

func TestWorkflowSucceedsWithExplicitVerification(t *testing.T) {
	w := runToReview(t, "#201")
	ev := FixEvidence{
		Kind:      KindVerification,
		IssueRef:  "#201",
		Reference: "pytest tests/test_issue_201.py",
		Ran:       true,
		Passed:    true,
		Detail:    "1 passed in 0.12s",
	}
	if reason := w.RecordFixEvidence(ev); reason != "" {
		t.Fatalf("valid verification rejected: %s", reason)
	}
	if err := w.Complete(); err != nil {
		t.Fatalf("explicit verification must satisfy the gate: %v", err)
	}
	if w.Status() != StatusSuccess {
		t.Fatalf("status = %s, want %s", w.Status(), StatusSuccess)
	}
}

func TestWorkflowFailsWithVacuousVerification(t *testing.T) {
	w := runToReview(t, "#201")
	ev := FixEvidence{
		Kind:      KindVerification,
		IssueRef:  "#201",
		Reference: "grep -rq analysis templates/improvements.html",
		Ran:       true,
		Passed:    true,
		Detail:    "exit 0",
	}
	if reason := w.RecordFixEvidence(ev); reason == "" {
		t.Fatal("a grep guard must not count as fix evidence")
	}
	err := w.Complete()
	if err == nil || w.Status() != StatusFailed {
		t.Fatalf("vacuous verification must not satisfy the gate (err=%v status=%s)", err, w.Status())
	}
	if w.Failure().Code != CodeFixVerificationRejected {
		t.Errorf("failure code = %q, want %q", w.Failure().Code, CodeFixVerificationRejected)
	}
	if len(w.Failure().Rejected) != 1 || !strings.Contains(w.Failure().Rejected[0].Reason, "exit zero") {
		t.Errorf("failure must record the rejection reason, got %+v", w.Failure().Rejected)
	}
}

func TestWorkflowFailsWithSkippedOrFailedEvidence(t *testing.T) {
	cases := []struct {
		name string
		mut  func(ev *FixEvidence)
	}{
		{"skipped", func(ev *FixEvidence) { ev.Ran = false }},
		{"failed", func(ev *FixEvidence) { ev.Passed = false }},
		{"empty detail", func(ev *FixEvidence) { ev.Detail = "  " }},
		{"empty reference", func(ev *FixEvidence) { ev.Reference = "" }},
		{"wrong issue", func(ev *FixEvidence) { ev.IssueRef = "#999" }},
		{"no issue ref", func(ev *FixEvidence) { ev.IssueRef = "" }},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			w := runToReview(t, "#201")
			ev := passingRegression()
			tc.mut(&ev)
			if reason := w.RecordFixEvidence(ev); reason == "" {
				t.Fatalf("evidence (%s) must be rejected", tc.name)
			}
			if err := w.Complete(); err == nil || w.Status() != StatusFailed {
				t.Fatalf("workflow must fail (err=%v status=%s)", err, w.Status())
			}
			if w.Failure() == nil || strings.TrimSpace(w.Failure().Error()) == "" {
				t.Fatal("failure reason must be non-empty")
			}
		})
	}
}

func TestSuccessIsOnlyReachableThroughTheGate(t *testing.T) {
	w := runToReview(t, "#201")
	if err := w.setStatus(StatusSuccess); err == nil {
		t.Fatal("state machine must not expose an edge into success outside the gate")
	}
	if w.Status() != StatusReview {
		t.Fatalf("illegal transition must not move the workflow, status = %s", w.Status())
	}
}

func TestCompleteOutsideReviewIsRejected(t *testing.T) {
	w := New("wf-x", "#201")
	if err := w.Complete(); err == nil {
		t.Fatal("complete from intake must be rejected")
	}
	if w.Status() != StatusIntake {
		t.Fatalf("status = %s, want %s", w.Status(), StatusIntake)
	}
}

func TestIsVacuousCommand(t *testing.T) {
	vacuous := []string{
		"grep -rq foo src/",
		"command -v go",
		"if command -v go; then go build ./...; fi",
		"true; grep something",
	}
	real := []string{
		"go test ./... -count=1",
		"pytest tests/test_issue_201.py",
		"! grep -rq TODO src/",
		"go build ./... && go test ./...",
	}
	for _, c := range vacuous {
		if !IsVacuousCommand(c) {
			t.Errorf("%q should be vacuous", c)
		}
	}
	for _, c := range real {
		if IsVacuousCommand(c) {
			t.Errorf("%q should not be vacuous", c)
		}
	}
}
