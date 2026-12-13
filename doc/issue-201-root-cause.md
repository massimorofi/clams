# Issue #201 root cause: a workflow can end `done` without the bug being fixed

## Summary

A Clams workflow that processed a GitHub issue (e.g. #201) can reach the
successful terminal state (`done`) while the reported bug is still present,
because **no stage of the lifecycle ever requires evidence that the reported
defect is fixed**. The evidence gate measures *activity and hygiene* — the
agent's own `run:` commands exited 0, at least one commit exists, changed
files are in scope, the tree is clean — and none of those checks is linked to
the issue the workflow was opened for. Success is reachable with **zero
fix evidence**.

**Root cause (named): the evidence gate is fix-agnostic.** Task success is
derived from generic activity checks chosen by the planner/agent, so a
workflow can satisfy every gate with commits and checks that have nothing to
do with the reported bug.

## Lifecycle trace

1. **Intake.** A GitHub issue opens a workflow carrying the issue number:
   `create_workflow(..., gh_issue_number=201)` stores it with status
   `intake` (`src/clams/db/repo_workflows.py:16`). From this point on the
   issue number is only used for projection/dedup — nothing downstream
   requires evidence *about that issue*.
2. **Planning.** The planner emits tasks with `run:` verification commands
   (`src/clams/contracts.py` `PlanTask`); status → `running`.
3. **Execution + evidence gate.** The runner runs the agent session, then
   `EvidenceGate.run()` (`src/clams/executor/evidence.py:38`) evaluates
   exactly four checks:
   - every `run:` command exits 0 (`evidence.py:70`),
   - ≥ 1 commit since the checkpoint (`evidence.py:108`),
   - changed files within writable/forbidden globs (`evidence.py:131`),
   - clean worktree (`evidence.py:146`).
   `outcome = "success" if evidence["passed"] else "failed"`
   (`src/clams/executor/runner.py:650`).
4. **Task terminal.** `on_result` maps `outcome == "success" and
   gate_passed` to task status `success`
   (`src/clams/db/repo_tasks.py:726`).
5. **Workflow terminal.** When all tasks are terminal, review computes
   `workflow_outcome` — "all success ⇒ `done`"
   (`src/clams/db/repo_tasks.py:921`) — and sets the workflow to `done`
   (`src/clams/planner/review.py:269`).

## Why #201 slipped through

Every check in step 3 can pass while the bug is unfixed:

* **The `run:` commands are authored by the planner/agent for the task, not
  derived from the issue.** Nothing requires a regression test that
  reproduces #201 (fails before the fix, passes after). The agent can pick
  commands that pass regardless of the fix — a build, a lint, a `grep` guard.
* **Vacuous commands only get flagged, never failed, at run time.** A
  tree-wide `grep`, a `command -v` guard or an `if ...; then ...; fi`
  wrapper exits 0 even when the feature/fix is absent
  (`contracts.py:358` `is_vacuous_check`). Plan-time rejection was added for
  clams#272, but the runtime gate keeps the legacy behaviour: the flag is
  "audit, not a verdict" (`evidence.py:80-82`), so anything that predates
  the rule or slips through an operator override still passes.
* **The commit check counts any commit.** "≥ 1 commit" proves work
  happened, not that the right work happened.
* **Scope and clean-tree checks are hygiene**, orthogonal to correctness.

So the chain *issue #201 → commits → agent-chosen checks exit 0 → task
success → workflow `done`* never asks "did a test that reproduces #201
pass?". The workflow reports success; the bug ships.

## Gate design: fix-verification gate

A workflow may transition to the successful terminal state **only** when it
has recorded at least one concrete, accepted piece of **fix evidence**
tied to the issue it processed. Otherwise the transition must land in
`failed` with a **structured, non-empty failure reason** describing exactly
what could not be verified.

Accepted evidence is one of:

| Kind | Meaning | Must satisfy |
|---|---|---|
| `regression_test` | a test that reproduces the reported defect | named (`reference` non-empty), actually **ran** (not skipped), **passed**, non-empty observed `detail`, references the workflow's issue |
| `verification` | an explicit verification result (command run against the fix) | same, and the command must **not be vacuous** — the `grep` / `command -v` / `if`-wrapper patterns of `is_vacuous_check` are rejected, because they can exit 0 with the bug present |

Rules (fail-closed, mirroring the evidence gate's philosophy):

1. Evidence missing → no success. Failure reason code
   `fix_verification_missing`, listing both required kinds as missing.
2. Evidence present but invalid (empty reference/detail, skipped, failed,
   vacuous command, wrong issue) → recorded as *rejected* with the reason;
   if nothing is accepted the workflow fails with code
   `fix_verification_rejected` and the per-item rejection reasons.
3. The success transition is only reachable through the gate — the state
   machine has no other edge into `success`.
4. The failure reason is structured (`code`, `issue_ref`, `missing[]`,
   `rejected[]`) and renders a non-empty human-readable message, so the
   postmortem and the GitHub projection can say *what could not be
   verified*, not just "failed".

### Implementation (Python)

The gate lives in the running system: `src/clams/fixgate.py` (ported from a
short-lived Go reference package that was removed — a parallel language
nothing compiles or serves only hides the truth, which is what clams#272 was
about). It defines `FixEvidence` validation (`validate_evidence`, reusing
`contracts.is_vacuous_check` for the vacuous-command rule), `FailureReason`
(`code`, `issue_ref`, `missing[]`, `rejected[]`, with a non-empty rendered
message) and `apply_gate`, which derives the workflow's evidence from the
run checks its tasks already recorded in `tasks.result_json`.

The enforcement point is the planner's **sole success edge**: in
`src/clams/planner/review.py`, `fixgate.apply_gate` runs before the only
`set_status(..., "done")` write. Without accepted evidence the workflow
lands in `failed` with the structured reason persisted on
`workflows.failure_reason_json` (migration 028, `repo_workflows.set_failure`),
an error event and an alert are raised, and the issue stays open. The
control-plane API (`src/clams/api/app.py`) serves the reason as
`failure_reason` / `failure_message` on every failed workflow (fallback code
`failure_unspecified` when no reason was recorded), and the workflow view
(`frontend/src/components/WorkflowDetail.tsx`) renders it so operators see
exactly why an issue was not fixed.

`tests/unit/test_fixgate.py` proves a workflow that records no accepted fix
evidence ends in `failed` with a non-empty failure reason, and
`tests/unit/test_workflow_gate_review.py` proves the review path cannot
reach `done` without passing the gate.
