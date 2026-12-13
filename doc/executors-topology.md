# Executor topology: naming convention & concurrency

Implements [massimorofi/clams#175](https://github.com/massimorofi/clams/issues/175).

## Concepts

- **Planner** — the single DB writer. It plans workflows into tasks and
  publishes `task.dispatch` messages onto the `clams:tasks` Redis stream.
- **Queue** — `clams:tasks` (planner → runners, consumer group `executors`)
  and `clams:events` (runners → planner, group `planner`). A runner XACKs a
  dispatch only after the task's result/question has been emitted.
- **Agent** — a `claudio-executor` container: the LLM harness that actually
  executes one task session. Agents are numbered **1, 2, 3, …**
  (agent 1 = the `claudio-executor` service; agent 2 would be a
  `claudio-executor-2` service).
- **Runner** — a `clams executor` container (`executor-runner-*`). It reads
  the queue and drives **exactly one agent** over HTTP. Runners are named
  after the agent they feed: **`<agent>.<runner>`** — `1.1`, `1.2`, `2.1`, …
  Many runners may share one agent; a runner never feeds two agents.

Set a runner's identity with `CLAMS_EXECUTOR_ID` and point it at its agent
with `CLAMS_CLAUDIO_EXECUTOR_URL` (default: agent 1).

## Example: two agents, two runners each

```mermaid
flowchart LR
    P[Planner] -- "task.dispatch" --> Q[("clams:tasks<br/>queue<br/>(group: executors)")]
    R11["Runner 1.1"] --> A1["Agent 1<br/>claudio-executor"]
    R12["Runner 1.2"] --> A1
    R21["Runner 2.1"] --> A2["Agent 2<br/>claudio-executor-2"]
    R22["Runner 2.2"] --> A2
    Q --> R11
    Q --> R12
    Q --> R21
    Q --> R22
    R11 & R12 & R21 & R22 -- "task.started / heartbeat / result" --> E[("clams:events")]
    E --> P
```

The current deployment is the single-agent, single-runner corner of this
diagram: one `executor-runner` container named **1.1** feeding agent 1.

## Concurrency rule: a workflow is sequential

**Two runners must never execute tasks of the same workflow in parallel.**
Parallel executors are only for working on *different* workflows at the same
time; concurrent tasks inside one workflow would break the plan's dependency
ladder and the per-workflow integration-ref chain.

This is enforced in `dispatch_ready` (planner): a workflow with a task in
`dispatched`, `running` or `waiting_input` state receives no further dispatch
until that task reaches a terminal state. So even a plan with parallel
branches executes one task at a time per workflow.

Note `CLAMS_EXECUTOR_CAPACITY` is a Redis *prefetch* count, not concurrency —
a runner still executes one task at a time. Real parallelism = more runner
containers (1.2, 1.3, …), each a distinct row in the `executors` table and
separately probed by the watchdog.

## Cancellation and the queue

Cancelling a task or workflow (planner `cancel` command):

1. non-terminal task rows go to `cancelled` (leases cleared, so late results
   fence off);
2. a task that was **running** gets a best-effort courtesy stop of its
   Claudio run (`_stop_agent_run`), so the agent actually halts instead of
   burning turns;
3. each cancelled task's queued `task.dispatch` message is **purged** from
   `clams:tasks` (XACK + XDEL via a `bus_purge` outbox row — the outbox stays
   the only path to Redis). The stream id of the current dispatch is kept on
   the task row (`tasks.dispatch_msg_id`, migration 017) for exactly this.

Without (3) a dispatch message outlives its task and a runner later executes
work for a cancelled workflow — the DB fence rejects the result, but the
session already burned LLM (live finding 2026-11-28). The relay additionally
skips publishing a dispatch whose task left `dispatched` before delivery,
closing the enqueue-vs-cancel race.
