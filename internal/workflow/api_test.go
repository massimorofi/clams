package workflow

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// decodeDetail unmarshals a status/detail payload and returns the raw
// object so tests can assert on the wire field names.
func decodeDetail(t *testing.T, body []byte) map[string]interface{} {
	t.Helper()
	var obj map[string]interface{}
	if err := json.Unmarshal(body, &obj); err != nil {
		t.Fatalf("detail response is not valid JSON: %v", err)
	}
	return obj
}

// TestStatusDetailIncludesFailureReasonForFailedWorkflow proves the API
// field: a workflow the fix-verification gate rejected serializes its
// structured failure_reason (code, missing kinds, rejected evidence) plus
// the human-readable failure_message.
func TestStatusDetailIncludesFailureReasonForFailedWorkflow(t *testing.T) {
	w := runToReview(t, "#201")
	w.RecordFixEvidence(FixEvidence{Kind: KindRegressionTest, IssueRef: "#999",
		Reference: "TestUnrelated", Ran: true, Passed: true, Detail: "ok"})
	if err := w.Complete(); err == nil {
		t.Fatal("workflow without accepted fix evidence must fail")
	}

	d := DetailFor(w)
	if d.FailureReason == nil {
		t.Fatal("failed workflow detail must include failure_reason")
	}
	if d.FailureReason.Code != CodeFixVerificationRejected {
		t.Errorf("failure_reason.code = %q, want %q",
			d.FailureReason.Code, CodeFixVerificationRejected)
	}
	if len(d.FailureReason.Missing) == 0 {
		t.Error("failure_reason.missing must list the unverified kinds")
	}
	if len(d.FailureReason.Rejected) == 0 {
		t.Error("failure_reason.rejected must list the rejected evidence")
	}
	if strings.TrimSpace(d.FailureMessage) == "" {
		t.Error("failure_message must render the reason for the UI")
	}

	b, err := json.Marshal(d)
	if err != nil {
		t.Fatalf("marshal detail: %v", err)
	}
	obj := decodeDetail(t, b)
	fr, ok := obj["failure_reason"].(map[string]interface{})
	if !ok {
		t.Fatalf("serialized response must carry a failure_reason object, got %s", b)
	}
	if fr["code"] != CodeFixVerificationRejected {
		t.Errorf("wire failure_reason.code = %v, want %q", fr["code"], CodeFixVerificationRejected)
	}
	if _, ok := fr["missing"].([]interface{}); !ok {
		t.Errorf("wire failure_reason.missing must be an array, got %v", fr["missing"])
	}
	if _, ok := fr["rejected"].([]interface{}); !ok {
		t.Errorf("wire failure_reason.rejected must be an array, got %v", fr["rejected"])
	}
	if msg, _ := obj["failure_message"].(string); msg == "" {
		t.Error("wire failure_message must be non-empty for a failed workflow")
	}
}

// TestStatusDetailOmitsFailureReasonForSucceededWorkflow: the field is a
// failure signal only; a gate-satisfied workflow serializes without it.
func TestStatusDetailOmitsFailureReasonForSucceededWorkflow(t *testing.T) {
	w := runToReview(t, "#201")
	if reason := w.RecordFixEvidence(passingRegression()); reason != "" {
		t.Fatalf("evidence rejected: %s", reason)
	}
	if err := w.Complete(); err != nil {
		t.Fatalf("workflow with accepted fix evidence must succeed: %v", err)
	}

	d := DetailFor(w)
	if d.FailureReason != nil {
		t.Errorf("succeeded workflow must not carry a failure_reason: %+v", d.FailureReason)
	}
	b, err := json.Marshal(d)
	if err != nil {
		t.Fatalf("marshal detail: %v", err)
	}
	if strings.Contains(string(b), "failure_reason") {
		t.Errorf("serialized success detail must omit failure_reason, got %s", b)
	}
}

// TestStatusDetailFailedWithoutGateReasonStillCarriesField: the field is
// never silently absent for a failed workflow, even when no structured
// reason was recorded.
func TestStatusDetailFailedWithoutGateReasonStillCarriesField(t *testing.T) {
	w := New("wf-raw", "#201")
	for _, step := range []func() error{w.Plan, w.Start} {
		if err := step(); err != nil {
			t.Fatalf("lifecycle step failed: %v", err)
		}
	}
	if err := w.Fail("task_failed", "executor exited 1"); err != nil {
		t.Fatalf("Fail: %v", err)
	}
	d := DetailFor(w)
	if d.FailureReason == nil || d.FailureReason.Code != "task_failed" {
		t.Fatalf("detail must carry the recorded reason, got %+v", d.FailureReason)
	}
	b, _ := json.Marshal(d)
	if !strings.Contains(string(b), `"failure_reason"`) {
		t.Errorf("serialized response must include failure_reason, got %s", b)
	}
}

// TestWorkflowDetailHandlerServesFailureReason drives the HTTP endpoint
// end to end: a failed workflow's GET response carries failure_reason.
func TestWorkflowDetailHandlerServesFailureReason(t *testing.T) {
	w := runToReview(t, "#201")
	if err := w.Complete(); err == nil {
		t.Fatal("workflow without fix evidence must fail")
	}
	lookup := func(id string) *Workflow {
		if id == w.ID() {
			return w
		}
		return nil
	}

	mux := http.NewServeMux()
	RegisterWorkflowDetail(mux, lookup)
	srv := httptest.NewServer(mux)
	defer srv.Close()

	resp, err := http.Get(srv.URL + WorkflowDetailPathPrefix + w.ID())
	if err != nil {
		t.Fatalf("GET detail: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	var d StatusDetail
	if err := json.NewDecoder(resp.Body).Decode(&d); err != nil {
		t.Fatalf("decode detail: %v", err)
	}
	if d.Status != StatusFailed {
		t.Errorf("status = %s, want %s", d.Status, StatusFailed)
	}
	if d.FailureReason == nil {
		t.Fatal("failed workflow response must include failure_reason")
	}
	if d.FailureReason.Code != CodeFixVerificationMissing {
		t.Errorf("failure_reason.code = %q, want %q",
			d.FailureReason.Code, CodeFixVerificationMissing)
	}

	unknown, err := http.Get(srv.URL + WorkflowDetailPathPrefix + "nope")
	if err != nil {
		t.Fatalf("GET unknown: %v", err)
	}
	unknown.Body.Close()
	if unknown.StatusCode != http.StatusNotFound {
		t.Errorf("unknown workflow status = %d, want 404", unknown.StatusCode)
	}

	bad, err := http.Post(srv.URL+WorkflowDetailPathPrefix+w.ID(), "application/json", nil)
	if err != nil {
		t.Fatalf("POST detail: %v", err)
	}
	bad.Body.Close()
	if bad.StatusCode != http.StatusMethodNotAllowed {
		t.Errorf("POST status = %d, want 405", bad.StatusCode)
	}
}
