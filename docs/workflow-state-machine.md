# The workflow state machine

A Clams workflow is a small, closed **state machine**: eleven statuses, one
writer, and transitions that are each triggered by exactly one kind of
event — a planner loop step, an executor event, a review classification, or
an operator command. This page enumerates every state, every transition and
its trigger, and the implementation strategy that keeps the machine honest.

The status vocabulary is the `WF_STATUSES` tuple in
[`src/clams/db/repo_workflows.py`](../src/clams/db/repo_workflows.py),
mirrored into the SQLite `workflows.status` CHECK constraint
(`ensure_landing_status_check`, same file). Every status write goes through
`set_status()` there — one UPDATE point for the whole system. The
line-level code map lives in
[../doc/workflow-statuses.md](../doc/workflow-statuses.md); this page is
the state-machine view of it.

## The state diagram

```mermaid
stateDiagram-v2
    [*] --> intake: create_workflow (adhoc / issue / landing)
    intake --> planning: planner loop picks it up
    planning --> running: plan accepted (set_plan)
    running --> review: every task terminal
    review --> done: green · nothing produced
    review --> needs_landing: green · changes, not on main
    review --> landed: green · clean merge at completion
    needs_landing --> landed: landing follow-up ok (merged / already on main)
    review --> failed: fix gate rejects · all-offenders-cancelled (#316)
    review --> blocked: stranded work · replans exhausted
    review --> cancelled: every required task cancelled
    review --> planning: replan (budget left)
    blocked --> running: retry · dependents unblocked
    blocked --> planning: recover / replan
    failed --> planning: recover / replan
    running --> planning: replan
    note right of blocked: cancel command can fire from any non-terminal state
```

Solid arrows are automatic (planner/executor); the reopen edges out of
`failed`/`blocked` are operator commands (`replan`, `recover`, `retry`).
The same graph is rendered in the UI: **Overview → "Active workflows" info
(ⓘ) → Status graph** (`frontend/src/components/StatusGraph.tsx`).

## Every state

| status | class | meaning |
|---|---|---|
| `intake` | active | row created (`create_workflow` INSERTs `'intake'`), waiting for the planner |
| `planning` | active | planner is producing or revising the plan |
| `running` | active | tasks dispatched to executors |
| `review` | active, transient | all tasks terminal; outcome classification and gates running |
| `needs_landing` | **active** | green, changes produced, **not proven on the base branch** — a landing follow-up is pending |
| `done` | terminal (strict) | green, but nothing was produced (nothing to land); no command can re-open it |
| `landed` | terminal | green **and proven on the base branch**; merge commit recorded, issue closed |
| `failed` | terminal | fix gate rejected the evidence, or required tasks failed with no recovery; operator can replan/recover |
| `blocked` | terminal | stranded work (question expiry, replans exhausted); operator can retry/recover |
| `cancelled` | terminal | operator cancel, or every required task ended cancelled |
| `paused` | vestigial | **no code path ever assigns it**; orchestrator pause is a runtime flag (`repo_runtime.KEY_PAUSED`). Kept in `WF_STATUSES` and the DB CHECK for schema compatibility only |

The three green outcomes (`done`, `landed`, `needs_landing`) are all
successes — only their landing state differs
(`WORKFLOW_SUCCESS_STATUSES` in
[`src/clams/contracts.py`](../src/clams/contracts.py)). "Terminal" means
**no automatic exit**: the planner/executor never moves a workflow out of a
terminal state on its own. `done` and `landed` are final even for
operators; `failed` and `blocked` can be deliberately re-opened by command.

## Transitions and their triggers

### Forward path (automatic)

| from → to | trigger | implementation |
|---|---|---|
| (created) → `intake` | `create_workflow` INSERT | `db/repo_workflows.py` |
| `intake` → `planning` | planner loop step 4 picks the workflow up | `planner/loop.py` |
| `planning` → `running` | validated plan applied via `set_plan(status='running')` | `planner/plan.py` → `db/repo_workflows.py` |
| `running` → `review` | a `task.result` arrives and every task of the workflow is terminal | `planner/review.py` (`review_workflow`) |

### Out of `review` (classification in `planner/review.py`)

| from → to | trigger |
|---|---|
| → `done` | outcome green and no task produced changes (nothing to land) |
| → `landed` | green + changes + clean merge at completion (`landing.land`, merge commit recorded) |
| → `needs_landing` | green + changes but the merge conflicted or is unprovable; a landing follow-up is enqueued |
| → `failed` | the fix-verification gate (`fixgate.apply_gate`) rejects the evidence |
| → `failed` | outcome failed but every offender is a cancelled required task (#316) |
| → `blocked` | outcome blocked (stranded work: question expiry, cancelled cascade) |
| → `blocked` | outcome failed and the replan budget is exhausted |
| → `cancelled` | every required task ended cancelled |
| → `planning` | outcome failed with replan budget left: `bump_replans` + replan |

### Landing completion (`workflow.integrated` event)

| from → to | trigger |
|---|---|
| `needs_landing` → `landed` | the executor's `WorkflowIntegrated(ok=True)`; `_mark_landed` flips status, writes the `landed` event, closes the issue |
| `needs_landing` → (stays) | integrate attempt merged with conflicts (`ok=False`); conflicting paths are recorded |

The executor proves landing with `landing.branch_ancestry_status(repo_dir,
integration_branch, base_ref)`; `BRANCH_ALREADY_LANDED` is a no-op that
still reports `ok=True`.

### Operator commands (`planner/commands.py`, `POST /api/v1/commands`)

| command | accepted statuses | effect |
|---|---|---|
| `replan` | `failed`, `blocked`, `review`, `running` | reset replan budget → `planning` |
| `recover` | `failed`, `blocked` | reconcile plan tail → `planning` |
| `retry` (task) | parent `blocked` | task re-queued, parent → `running` |
| `integrate` | `needs_landing` only | enqueue `WorkflowIntegrate`; status changes only via the `workflow.integrated` event. `done` is rejected — strictly terminal |
| `cancel` | any non-terminal | non-terminal tasks reconciled/cancelled, workflow → `cancelled` |
| `apply_plan` | `failed`, `blocked`, `review`, `running` | install an operator-approved plan, straight to `running` via `set_plan` |
| `pause` / `resume` | — | runtime-level flag only; **no workflow status change** |

### Automatic reopen

| from → to | trigger | implementation |
|---|---|---|
| `blocked` → `running` | `promote_ready` revives a workflow whose dependents got unblocked (`unblock_stranded`) | `planner/dispatch.py` |

## Implementation strategy

The machine is deliberately boring, and that is the point:

1. **One vocabulary, defined once.** `WF_STATUSES` is the contract;
   `set_status()` is the only writer; the SQLite CHECK constraint makes an
   out-of-contract status impossible to persist even for hand-written SQL.
   The landing states were added by rebuilding the table's CHECK from its
   own stored DDL (`ensure_landing_status_check`) — idempotent, no guessing.
2. **One writer process.** Only the planner mutates workflow state
   (single-writer invariant). Executors report through `clams:events`; the
   API only queues commands. Event application is fenced and idempotent
   (`apply_event` checks `was_processed(msg_id)` inside the transaction),
   so replays after a crash cannot double-apply a transition.
3. **Transitions are reactions to durable facts.** Every edge fires from a
   persisted event: a `task.result` (→ review), a `workflow.integrated`
   event (→ landed), a command row (→ planning/running). The DB is truth;
   Redis is transport. A workflow is therefore always in a state the log of
   events explains.
4. **Classification is synchronous at the last result.** `review` is
   transient: when the final task result is applied, outcome classification
   and the gates run in the same step, so a workflow rests in a terminal or
   `needs_landing` state, never parked in `review`.
5. **Green is not enough — landing must be proven.** The split
   `done` / `needs_landing` / `landed` encodes "is the work actually on the
   base branch?" in the status itself, so no consumer re-derives it from
   prose. `landed` always has a `landed` event carrying `merge_commit` and
   `base_ref`.
6. **Terminal means no automatic exit, not no exit.** Re-opening `failed` or
   `blocked` is an explicit operator act (`replan`/`recover`/`retry`),
   auditable as a command row. `done` and `landed` have no re-opening
   command at all.
7. **UI semantics derive from the same sets.** Active = everything except
   `{done, landed, failed, cancelled}`; the Integrate button shows for
   `{needs_landing}`; Replan for `{failed, blocked, review, running}` —
   `needs_landing` is deliberately active because its follow-up is pending.

Task-level state (`pending → ready → dispatched → running → {success |
failed | blocked | cancelled | waiting_input}`) feeds this machine but is
not part of it: a task-level `failed` alone does not fail the workflow —
the aggregate of terminal task outcomes at `review` decides, via replan or
`blocked`.
