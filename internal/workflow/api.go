package workflow

import (
	"encoding/json"
	"net/http"
	"strings"
)

// CodeUnspecifiedFailure is reported when a workflow sits in the failed
// status without a gate-produced reason, so the API field is still
// populated and never silently empty.
const CodeUnspecifiedFailure = "failure_unspecified"

// WorkflowDetailPathPrefix is the control-plane API route prefix serving
// per-workflow status/detail responses: GET /api/workflows/{id}.
const WorkflowDetailPathPrefix = "/api/workflows/"

// StatusDetail is the control-plane API payload of a workflow status/detail
// response. FailureReason propagates the structured reason produced by the
// fix-verification gate so operators see exactly why an issue was not
// fixed; it is always present for failed workflows.
type StatusDetail struct {
	ID       string `json:"id"`
	IssueRef string `json:"issue_ref,omitempty"`
	Status   Status `json:"status"`
	// FailureReason is the structured gate output (code, issue_ref,
	// missing kinds, rejected evidence). Non-nil for every failed
	// workflow, omitted otherwise.
	FailureReason *FailureReason `json:"failure_reason,omitempty"`
	// FailureMessage is the human-readable rendering of FailureReason,
	// ready for the UI banner.
	FailureMessage string `json:"failure_message,omitempty"`
}

// DetailFor projects a workflow onto its control-plane status/detail
// response. A failed workflow always carries a non-nil failure_reason: the
// gate's structured reason when present, a fallback code otherwise.
func DetailFor(w *Workflow) StatusDetail {
	d := StatusDetail{
		ID:       w.ID(),
		IssueRef: w.IssueRef(),
		Status:   w.Status(),
	}
	if d.Status == StatusFailed {
		fr := w.Failure()
		if fr == nil {
			fr = &FailureReason{Code: CodeUnspecifiedFailure, IssueRef: w.IssueRef()}
		}
		d.FailureReason = fr
		d.FailureMessage = fr.Error()
	}
	return d
}

// WorkflowDetailHandler serves workflow status/detail responses. lookup
// resolves a workflow id to its current state (nil when unknown).
func WorkflowDetailHandler(lookup func(id string) *Workflow) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			w.Header().Set("Allow", "GET")
			http.Error(w, "workflows detail: method not allowed", http.StatusMethodNotAllowed)
			return
		}
		id := strings.TrimPrefix(r.URL.Path, WorkflowDetailPathPrefix)
		if id == "" || strings.Contains(id, "/") {
			http.Error(w, "workflows detail: workflow id required", http.StatusBadRequest)
			return
		}
		wf := lookup(id)
		if wf == nil {
			http.Error(w, "workflows detail: workflow "+id+" not found", http.StatusNotFound)
			return
		}
		detail := DetailFor(wf)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(detail)
	}
}

// RegisterWorkflowDetail mounts the workflow status/detail endpoint on mux
// at [WorkflowDetailPathPrefix].
func RegisterWorkflowDetail(mux *http.ServeMux, lookup func(id string) *Workflow) {
	mux.Handle(WorkflowDetailPathPrefix, WorkflowDetailHandler(lookup))
}
