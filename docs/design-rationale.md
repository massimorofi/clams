# Design rationale — autonomous, reliable, recoverable

Clams exists to make **autonomous end-to-end agentic development** safe
enough to run unattended. The goal is not "an agent that can code" — that
is table stakes. The goal is a system that takes a real issue, plans it,
executes it, verifies it, lands it, and closes it **without a human in the
loop**, and that, when it cannot, fails in a way a human can diagnose in
seconds and recover in one command.

This page explains the design choices that make that autonomy trustworthy.
Functional map: [overview.md](overview.md). Lifecycle detail:
[workflow-state-machine.md](workflow-state-machine.md).

## How Clams fosters autonomy

Autonomy here means the full loop runs on its own:

1. **Work arrives by itself.** GitHub intake (poll + webhooks) turns issues
   and board cards into workflows; no human has to file a task.
2. **Plans are produced and validated by the system.** The planner loop
   asks the planning agent for a plan, validates it (`planner/plan.py`) —
   bounded size, bounded LLM budget, deliverable scope, acceptance criteria
   — and only then applies it. A bad plan is rejected before any worktree
   is created.
3. **Execution is isolated and self-contained.** Each task runs headless in
   its own git worktree with a scope contract (writable/forbidden paths) and
   attempt bounds. The executor cannot touch domain state; it can only
   produce a branch and evidence.
4. **Verification is mechanical, not conversational.** "Evidence beats
   claims": the deterministic evidence gate (`executor/evidence.py`)
   requires every `run:` command to exit 0, at least one commit, scope
   respected, clean tree. The workflow-level fix gate (`fixgate.py`)
   refuses a green outcome unless concrete fix evidence exists — a
   tree-wide `grep` or a `command -v` guard is flagged `vacuous` and cannot
   close an issue (issue #201).
5. **Landing is part of success.** A green workflow whose changes are not
   proven on the base branch is not `done`; it is `needs_landing`, and the
   system enqueues its own landing follow-up. Autonomy ends only when the
   work is actually on main (`landed`).
6. **The human is the supervisor, not the pipeline.** The UI and command API
   exist for exceptions: answering an executor question, approving a plan,
   triggering a replan. Routine work never waits for them.

## Design choices that make it reliable

- **Single writer.** Only the planner mutates workflow/task state. Every
  mutation is a small, ordered step in one process loop, so there is no
  distributed-state race to reason about. The API and executors can only
  append commands and events.
- **DB is truth, queues are transport.** All durable state lives in SQLite
  (WAL). Redis streams carry messages; losing Redis loses no work. Every
  side-effect (GitHub calls, stream publishes) goes through an outbox
  relayed after the transaction that authorises it commits — no phantom
  side-effects from a rolled-back transaction.
- **Fenced, idempotent event application.** Every event carries a msg_id;
  `apply_event` skips already-processed ids and fences task updates on
  attempt + lease token. A late or replayed message from a dead attempt
  cannot corrupt state — it is dropped as `dup` or `fenced`.
- **Leases, watchdog, reaper.** Dispatch mints a lease token; the watchdog
  renews leases from session evidence and requeues stalled work with the
  attempt preserved; the reaper is the last-resort net for expired leases.
  A crashed executor is a non-event: its lease expires and the task is
  re-dispatched elsewhere.
- **Everything is bounded.** Attempts, agent turns, replans, plan size,
  payload size (16 KB), outbox retries and LLM calls per cycle all have
  configured limits. Runaway autonomy is structurally impossible; a stuck
  workflow exhausts a bound and lands in `blocked`/`failed` with a reason.
- **Fail-closed gates.** A missing or unparseable verdict is a FAIL, never
  a pass. Gate verdicts are derived exclusively from structured pass/fail
  fields (`gate_verdict.py`), never from prose — a truncated log or an
  optimistic summary cannot flip a verdict.
- **Structured failure taxonomy.** Every rejection falls into exactly one
  class — `environment`, `inconclusive`, `code`, or `pre_existing` — and
  carries a rejection record (criterion, expected, observed, evaluated
  commit). The API and UI surface these verbatim, so a failure is
  self-describing instead of a mystery stack trace.

## Design choices that make it recoverable

Recovery is a first-class property, not an afterthought:

- **State machine with explicit reopen edges.** `failed` and `blocked` are
  terminal only for the *automatic* pipeline; operator `replan`, `recover`
  and `retry` re-open them deliberately and auditably (see
  [workflow-state-machine.md](workflow-state-machine.md)). `done`/`landed`
  are final, so recovery can never silently resurrect finished work.
- **One-command recovery.** `recover` reconciles the plan tail, sweeps
  orphans and stale successes, and replans from the last successful step —
  idempotent, with an audit trail
  ([../doc/workflow-recovery.md](../doc/workflow-recovery.md)). A conflicted
  landing is recoverable the same way: `needs_landing` + `integrate`, with
  the conflicting paths recorded for the resolution brief.
- **Replan with supersede.** A failed task that is replanned is marked
  superseded so it stops poisoning the workflow outcome
  ([../doc/replan-supersede.md](../doc/replan-supersede.md)); the replan
  budget bounds how often this may happen before the workflow rests in
  `blocked` for a human.
- **Retry semantics that don't lie.** On a retry whose branch head is
  unchanged, the gate re-runs the commands against the current state and
  accepts the already-committed fix when they pass (#405); when the prior
  failure was summary-only, only the summary requirement is re-checked
  (#607). Recovery never demands a fake new commit just to satisfy a rule.
- **Environment failures short-circuit.** If a prerequisite binary is
  missing, the ladder is aborted and the task is blocked with an actionable
  root cause instead of burning retries on an identical failure.
- **Checkpointed attempts.** Each attempt starts from a recorded seed ref;
  scope is measured from it, and a retry can be re-created from main's tip
  without dragging the prior attempt's noise along.
- **Postmortems and self-improvement.** Any terminal workflow can be
  snapshotted into a bounded JSON evidence report (`clams postmortem`), and
  terminal workflows can be analysed into improvement proposals that become
  backlog issues — the system recovers *lessons*, not just runs.

## The trade-off, stated plainly

All of this costs throughput: gates re-run commands, bounds stop promising
runs early, and fail-closed verdicts reject work that "probably" passed.
The design accepts that cost deliberately. An autonomous system is only
allowed to be autonomous to the exact extent that its "done" means
"verified, landed, and — when it is not — recoverable with a reason."
