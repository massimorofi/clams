# Workflow status lifecycle

The status vocabulary is enforced by `WF_STATUSES` in
[`src/clams/db/repo_workflows.py`](../src/clams/db/repo_workflows.py) (line 20)
and mirrored into the SQLite `workflows.status` CHECK constraint
(`ensure_landing_status_check`, same file). Every status write goes through
`set_status()` there.

## The state machine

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
    done --> landed: ⚠ operator integrate · legacy repair only
    done --> needs_landing: ⚠ operator integrate · conflict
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

The same graph is rendered in the UI: **Overview → "Active workflows" info
(ⓘ) → Status graph**. Solid arrows are automatic (planner/executor); dashed
arrows are operator commands.

### Is `done` really terminal?

Yes — **for the automatic pipeline**. Nothing the planner or executor does on
its own ever moves a workflow out of `done`. The two outgoing edges from
`done` in the diagram are dashed because they fire only when an operator
sends an `integrate` command to a workflow that is already `done`.

That path exists for one historical reason: workflows that finished **before
the landing states existed** were marked `done` even when their work was
actually merged. Re-running `integrate` on them proves the branch is on the
base branch and repairs the record to `landed` (this is exactly how 143
legacy workflows were backfilled on 2026-12-15). A workflow that reaches
`done` today genuinely produced no changes — there is nothing to land — so
`integrate` on it is a no-op repair at worst. Going forward, any green
workflow **with** changes ends in `needs_landing` or `landed`, never `done`.

The same logic applies to the other dashed edges: `failed`/`blocked` are
terminal for the automatic pipeline, but operator `replan`/`recover`/`retry`
can deliberately re-open them. Terminal means "the machine is done with it",
not "nothing can ever touch it again".

## Statuses

| status | class | meaning |
|---|---|---|
| `intake` | active | row created (`create_workflow` INSERTs `'intake'`), waiting for the planner |
| `planning` | active | planner is producing/revising the plan |
| `running` | active | tasks dispatched to executors |
| `review` | active | all tasks terminal; outcome classification + gate running |
| `needs_landing` | **active** | green, changes produced, **not proven on the base branch** — a landing follow-up task is pending |
| `done` | terminal | green, but nothing was produced (nothing to land); only an operator `integrate` can re-open it, and only to repair legacy records |
| `landed` | terminal | green **and proven on the base branch**; merge commit recorded, issue closed |
| `failed` | terminal | fix-verification gate rejected the evidence, or required tasks failed with no recovery; operator can replan/recover |
| `blocked` | terminal | stranded work (question expiry, replans exhausted); operator can retry/recover |
| `cancelled` | terminal | operator cancel, or every required task ended cancelled |

"Terminal" here means **no automatic exit** — the planner/executor never
moves a workflow out of it on its own. Operator commands (`replan`,
`recover`, `retry`, `integrate`) can deliberately re-open terminal states;
those are the dashed edges in the diagram.
| `paused` | vestigial | **no code path ever assigns it**; orchestrator pause is a runtime flag (`repo_runtime.KEY_PAUSED`). Kept in `WF_STATUSES` and the DB CHECK for schema compatibility; read only as a skip-guard in `review_workflow` (`review.py:377`) |

The three green outcomes (`done`, `landed`, `needs_landing`) are all
successes — only their landing state differs
([`contracts.py:40-45`](../src/clams/contracts.py)). `landed` is the
strongest terminal state.

## Transitions and where they happen

### Forward path

| from → to | trigger | code |
|---|---|---|
| (created) → `intake` | `create_workflow` INSERT | `db/repo_workflows.py:25-33` |
| `intake` → `planning` | planner loop step 2 | `planner/loop.py:157-162` |
| `planning` → `running` | validated plan applied via `set_plan(status='running')` | `db/repo_workflows.py:214-218`; callers `planner/plan.py:370,614` |
| `running` → `review` | a `task.result` arrives and every task of the workflow is terminal | `planner/review.py:377-383` |

### Outcomes of `review` (classification in `planner/review.py`)

| from → to | trigger | code |
|---|---|---|
| → `done` | outcome green, no task produced changes | `review.py:452-454` + `_landing_transition` `:579-580`, `_workflow_produced_changes` `:537` |
| → `landed` | green + changes + planner-side merge clean (merge commit recorded) | `review.py:452-454`, `_landing_transition` `:584-592`, `landing.py` |
| → `needs_landing` | green + changes but merge conflicted or unprovable; `enqueue_integration` queues the landing follow-up | `review.py:452-461`, `:587-598`, `:753-779` |
| → `failed` | fix-verification gate (`fixgate.apply_gate`) rejects the evidence | `review.py:421-444` |
| → `failed` | outcome failed but every offender is a cancelled required task (#316) | `review.py:479-488`, `_fail_cancelled_required` `:639-674` |
| → `blocked` | outcome blocked (stranded work: question expiry, cancelled cascade) | `review.py:385-420` |
| → `blocked` | outcome failed and replan budget exhausted | `review.py:495-529` |
| → `cancelled` | every required task ended cancelled | `review.py:470-477` |
| → `planning` | outcome failed, replans < max: `bump_replans` + replan | `review.py:490-494` |

### Landing completion (`workflow.integrated` event)

| from → to | trigger | code |
|---|---|---|
| `needs_landing` → `landed` | executor's `WorkflowIntegrated(ok=True)`; `_mark_landed` flips status, writes `landed` event, closes issue | `review.py:82-89`, `_mark_landed` `:601-617`; executor `runner.py:446-451` |
| `done` → `landed` | same handler, legacy path: a `done` workflow re-triggered (operator `integrate`) whose branch is proven on main | `review.py:604,612-614` |
| `done` → `needs_landing` | integrate attempt merged with conflicts (`ok=False`) while sitting in `done` | `review.py:90-92`, `_handle_merge_conflict` `:826-832` |

The executor proves landing with `landing.branch_ancestry_status(repo_dir,
integration_branch, base_ref)` (`executor/runner.py:370`);
`BRANCH_ALREADY_LANDED` is a no-op that still reports `ok=True` — this is the
path used by the 2026-12-15 backfill of 143 legacy workflows.

### Operator commands (`planner/commands.py`, POST `/api/v1/commands`)

| command | accepted statuses | effect |
|---|---|---|
| `replan` | `failed`, `blocked`, `review`, `running` | `reset_replan_budget` + → `planning` (`commands.py:71-96`) |
| `recover` | `failed`, `blocked` | reconcile plan tail → `planning` |
| `retry` (task) | parent `blocked` | task re-queued, parent → `running` (`commands.py:110-124`) |
| `integrate` | `done`, `needs_landing` | enqueue `WorkflowIntegrate`; status changes only via the `workflow.integrated` event (`commands.py` `_integrate` ~:347) |
| `cancel` | any (no precondition) | non-terminal tasks reconciled/cancelled, workflow → `cancelled` |
| `apply_plan` | `failed`, `blocked`, `review`, `running` | installs an operator-approved plan and moves the workflow straight to `running` via `set_plan` (`commands.py:478-479,517`) |
| `pause` / `resume` | — | runtime-level flag only; **no workflow status change** |

### Automatic reopen

| from → to | trigger | code |
|---|---|---|
| `blocked` → `running` | `promote_ready` revives a workflow whose dependents got unblocked (`unblock_stranded`) | `planner/dispatch.py:414-426` |

## Task-level statuses (context)

Workflow status is derived from task outcomes (`TaskOutcome = success |
failed | needs_input`, `contracts.py:25`). Task rows are created `pending`
and walk `pending → ready → dispatched → running → {success | failed |
blocked | cancelled | waiting_input}`:

- `pending → ready` — `promote_ready` once every dependency is `success`
- `ready → dispatched` — `claim_for_dispatch` (mints the lease token)
- `dispatched → running` — `on_started` (fenced on attempt + lease token)
- `blocked → pending` — `unblock_stranded` revives cascade-blocked tasks
- replan supersede flips terminal task rows (`failed`/`blocked` →
  `cancelled`) by direct UPDATE, outside the normal transition table

Lease expiry, watchdog requeues, the needs_input/approval ladder and the
#417 cancel-rescue all act on **task** rows, and only their terminal
aggregate moves the workflow (via `review`). A task-level `failed` alone
does **not** fail the workflow — it triggers replan or `blocked`.

## UI semantics

- **Active** (Overview KPI, Projects list, WorkflowDetail live indicator):
  everything except `TERMINAL_WF = {done, landed, failed, cancelled}`.
  `needs_landing` is deliberately active — its landing follow-up is pending.
- **Integrate button**: shown for `INTEGRATABLE = {done, needs_landing}`.
- **Replan button**: `REPLANNABLE = {failed, blocked, review, running}`.
- **Retry workflow (recover)**: shown for `failed` / `blocked`.
- **Cancel**: offered whenever the workflow is not terminal.

## Invariants worth knowing

- A workflow is only ever in one status; every write goes through
  `set_status()` (single UPDATE point, `db/repo_workflows.py:54-58`).
- `landed` always has a `landed` event with `merge_commit` + `base_ref` in
  its data; cross-repo backfills additionally record `landing_repo`.
- `review` is transient: classification runs synchronously when the last
  task result is applied, so a workflow rests in a terminal or
  `needs_landing` state, not in `review`.
- The planner never re-opens terminal states automatically; only operator
  commands (`replan`, `recover`, `retry`, `integrate`) move a terminal
  workflow back into the pipeline.
