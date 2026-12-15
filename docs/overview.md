# Clams — functional overview

Clams is a **planner–executor orchestrator for autonomous agentic software
development**. It turns GitHub Issues and a GitHub Projects V2 board into a
durable work queue and drives two Claudio agent backends end to end: a
**Planner** that produces and validates plans, and an **Executor** that does
the actual headless task work in isolated git worktrees. A web UI provides
supervision; operator commands provide control. The state persists in one
SQLite database, with two Redis streams (work and events) and an auxiliary
dead-letter stream as transport.

The authoritative design spec is
[massimorofi/clams#130](https://github.com/massimorofi/clams/issues/130)
(the CLAMS v2 Super Plan). This page is the functional map: what Clams is
for and what it does. For how the pieces fit together see
[../doc/system_architecture.md](../doc/system_architecture.md); for the
lifecycle of a workflow see [workflow-state-machine.md](workflow-state-machine.md);
for the *why* behind the design see
[design-rationale.md](design-rationale.md).

## What Clams is for

Ordinary agent usage leaves a human in the loop for every step: prompt,
review, run the tests, merge, close the issue. Clams moves that loop off the
human. A GitHub issue enters the system, and Clams autonomously plans the
work, executes it with real code edits and real test runs, verifies the
result with deterministic evidence gates, lands the change on the base
branch, and closes the issue — or fails loudly with structured, actionable
evidence about why. Humans supervise through the UI and intervene only at
exceptions: approvals, questions, replans, recovery.

## Core functionalities

### GitHub intake
GitHub issues and Projects V2 cards become workflows. Intake runs as a
poll-based loop (`src/clams/github/intake.py`); signed webhook deliveries
reach `POST /webhooks/github` (`src/clams/github/webhooks.py`) and become
ledger rows plus ordinary commands — never domain state. Delivery details:
[../doc/github.md](../doc/github.md),
[../doc/github-webhook-intake.md](../doc/github-webhook-intake.md).

### Planning
The planner loop (`src/clams/planner/loop.py`) runs a bounded cycle: drain
operator commands, intake, plan workflows in `intake`/`planning` (bounded
LLM budget), promote ready tasks and dispatch them, consume executor events
idempotently, run the watchdog and reaper, and relay the outbox. Plans are
validated before they are applied (`src/clams/planner/plan.py`), and a
replan supersedes failed tasks so stale failures stop poisoning the outcome
([../doc/replan-supersede.md](../doc/replan-supersede.md)).

### Execution
Task work happens in **isolated git worktrees** on stateless executor
runners (`src/clams/executor/`). Each task gets a branch, a scope contract
(writable/forbidden paths), attempt bounds, and a lease with a fencing
token. Executors push branches and report results as events; they never
write workflow domain state. Topology and naming:
[../doc/executors-topology.md](../doc/executors-topology.md).

### Evidence gates
Success is never model text. The deterministic evidence gate
(`src/clams/executor/evidence.py`) requires every `run:` verification
command to exit 0, at least one commit on the task branch, changed files
inside the writable scope and disjoint from forbidden paths, and a clean
tree. The workflow-level fix-verification gate (`src/clams/fixgate.py`)
additionally requires concrete fix evidence before a workflow may reach a
green state (issue #201,
[../doc/issue-201-root-cause.md](../doc/issue-201-root-cause.md)). Verdicts
are parsed only from structured pass/fail fields and fail closed
(`src/clams/gate_verdict.py`).

### Review, landing and recovery
When every task of a workflow is terminal, the planner classifies the
outcome (`src/clams/planner/review.py`) and moves the workflow through the
state machine described in [workflow-state-machine.md](workflow-state-machine.md).
Green work that produced changes must be **proven on the base branch** to
become `landed` (`src/clams/landing.py`); otherwise it rests in
`needs_landing` with an automatic landing follow-up. Failed or blocked
workflows are recoverable with operator `replan` / `recover` / `retry`
([../doc/workflow-recovery.md](../doc/workflow-recovery.md)).

### Supervision and control
A REST + SSE API (`src/clams/api/`, port 8200) and a single-page UI
(`frontend/`) expose live state read-only; every mutation enters as a
validated command (`POST /api/v1/commands`): `replan`, `recover`, `retry`,
`integrate`, `cancel`, `apply_plan`. The `clamsctl` script and the
in-container `clams` CLI wrap operations
([../doc/clamsctl.md](../doc/clamsctl.md)); `clams-admin` is a terminal UI
for live configuration ([../doc/clams-admin.md](../doc/clams-admin.md)).

### Context, memory and learning
Workflows carry a two-tier context — an append-only event log plus a
rolling capsule — with per-task and per-workflow session modes
([../doc/workflow-memory.md](../doc/workflow-memory.md)). Terminal
workflows can be analysed into improvement proposals that become backlog
issues ([../doc/self-improvement.md](../doc/self-improvement.md)), and
`clams postmortem` produces a read-only JSON evidence report for any
terminal workflow ([../doc/postmortem.md](../doc/postmortem.md)). A skill
ladder (propose → evaluate → approve → activate → rollback) governs reusable
agent skills ([../doc/skill-lifecycle.md](../doc/skill-lifecycle.md)).

### Channels
A Telegram channel (via the claudio-gateway service) lets operators monitor
workflows and answer pending executor questions from chat
([../doc/telegram.md](../doc/telegram.md),
[../doc/claudio-telegram.md](../doc/claudio-telegram.md)).

## The five invariants

Enforced and tested (see the
[README](../README.md) "Architecture at a glance"):

1. **Single writer** — only the planner mutates workflow/task domain state;
   the API reads state and queues commands.
2. **DB is truth, queues are transport** — losing Redis loses no work.
3. **Every side-effect via outbox** — no GitHub call or stream publish
   inside a business transaction.
4. **Evidence beats claims** — success is a deterministic gate pass, never
   model text.
5. **Work is bounded** — attempts, agent turns, replans, plan size, outbox
   retries and LLM calls per cycle all have configured bounds.

## Where to go next

- [workflow-state-machine.md](workflow-state-machine.md) — every workflow
  state, every transition, its trigger, and the implementation strategy.
- [design-rationale.md](design-rationale.md) — why the system is built this
  way: autonomy, reliability, and recovery from failure.
- [../doc/index.md](../doc/index.md) — the full documentation catalogue
  (one row per document, with the package or migration it documents).
