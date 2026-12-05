// Package workflow models the Clams workflow lifecycle and enforces the
// fix-verification gate introduced after issue #201.
//
// Root cause (see docs/issue-201-root-cause.md): the evidence gate measured
// activity (run commands exit 0, >=1 commit, scope, clean tree) and never
// required evidence that the reported defect was actually fixed, so a
// workflow processing a GitHub issue could end in success with the bug
// still present.
//
// The gate in this package closes that hole: a workflow may transition to
// StatusSuccess only when it has recorded at least one accepted piece of
// fix evidence — a passing regression test or an explicit, non-vacuous
// verification result — tied to the issue it processed. Without accepted
// evidence the transition lands in StatusFailed with a structured,
// non-empty FailureReason describing exactly what could not be verified.
//
// That reason is propagated to operators: DetailFor projects it onto the
// control-plane API status/detail response (api.go, failure_reason field,
// served at /api/workflows/{id}), and the workflow view
// (ui/workflow_detail.html) renders it so an operator sees exactly why an
// issue was not fixed when a workflow fails.
package workflow
