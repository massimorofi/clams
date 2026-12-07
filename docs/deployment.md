# Deployment & state machines

> **Topology:** see [System architecture](system_architecture.md) for the Compose
> service inventory, networks, mounts, and communication paths. This page covers
> healthchecks, scaling, state machines, leases, the watchdog and operations.

- [1. Topology](#1-topology)
- [2. Services and healthchecks](#2-services-and-healthchecks)
- [3. Scaling](#3-scaling)
- [4. Task state machine](#4-task-state-machine)
- [5. Workflow state machine](#5-workflow-state-machine)
- [6. Leases, fencing and bounds](#6-leases-fencing-and-bounds)
- [7. Watchdog](#7-watchdog)
- [8. Operational procedures](#8-operational-procedures)
- [9. clams-admin (generated deployment files)](#9-clams-admin-generated-deployment-files)
- [10. Verification gates](#10-verification-gates)

---

## 1. Topology

The Compose topology — services, images, networks, mounts and communication
paths — is documented in [System architecture](system_architecture.md), which is
authoritative for the current stack. This page covers healthchecks, scaling,
state machines, leases, the watchdog and operator procedures. The planner is the
only process that writes domain tables; the API writes only the `commands` inbox;
executors are stateless and DB-less.

Streams: `clams:tasks` (planner → executors, group `executors`),
`clams:events` (executors → planner, group `planner`), plus an auxiliary
`clams:dlq` dead-letter stream. Losing Redis loses no work: on planner restart
`rebuild_dispatch()` re-enqueues everything from the DB.

## 2. Services and healthchecks

| Service | Image | Healthcheck | Depends on |
|---|---|---|---|
| `redis` | redis:7-alpine | `redis-cli ping` | — |
| `claudio-planner` | `${CLAUDIO_IMAGE}` (`claudio/agent:latest`) | `GET :8100/healthz` | — |
| `claudio-executor` | `${CLAUDIO_EXECUTOR_IMAGE}` (`claudio/agent-exec:latest`, built from `docker/claudio-exec/Dockerfile`) | `GET :8100/healthz` | — |
| `claudio-ui` | `${CLAUDIO_WEB_IMAGE}` (`claudio/web:latest`) | — | claudio-planner healthy |
| `planner` | clams:local (built) | `clams healthcheck planner` (heartbeat < 60 s) | redis + claudio-planner healthy |
| `executor-runner` | clams:local | `clams healthcheck executor` (redis ping + claudio-E health) | redis + claudio-executor healthy |
| `api` | clams:local | — (compose `depends_on` planner healthy) | planner healthy |
| `gortex` | `claudio/gortex:latest` (built from `docker/gortex/Dockerfile`) | `curl :7411/mcp` | — |

Volumes and bind mounts are listed in
[System architecture §5](system_architecture.md#5-storage-mounts-and-durable-state).
Healthchecks and `depends_on` are deployment concerns and stay in the table
above.

## 3. Scaling

Each executor-runner handles one task at a time. The current deployment has one
runner (`executor-runner`, consumer identity `1.1`) sharing the Claudio-E
backend and worktree volume. Add runner consumers with unique IDs to increase
runner concurrency (see [Executor topology](executors-topology.md)), and ensure
the shared agent/model endpoint can serve the additional requests. The planner
is a singleton by design (single writer). The API is stateless; run more
replicas behind a proxy if needed.

## 4. Task state machine

Every transition is enforced by the table in `src/clams/db/repo_tasks.py`;
events are fenced on `(task_id, attempt, lease_token)` so a dead executor can
never corrupt state.

**No task-duration timeouts.** A running task is never killed for taking long:
the watchdog renews its lease from session liveness evidence without an upper
bound, and death is detected when that evidence disappears, not by elapsed time.
Heartbeats are metrics only — they do not extend the lease. Work is bounded by
the agent's own turn budget (`agent.max_turns` in the Claudio config).
A dispatched-but-unclaimed task simply waits in Redis (PEL + XAUTOCLAIM
redeliver it when an executor returns) — a backlog or a dead executor never
burns its attempts. An *alive but stuck* agent (heartbeats, no turn progress)
is detected by the stall probe → **alert + UI badge, never a kill**; a human
cancels or retries. Most of these knobs are editable at runtime from the UI
**Config → Execution flow settings** (planner-side settings only).

```mermaid
stateDiagram-v2
    [*] --> pending : plan created (task inserted)
    pending --> ready : all depends_on are success (promote_ready)
    pending --> blocked : a dependency is failed/blocked/cancelled (block_dependents)
    pending --> cancelled : cancel command
    ready --> dispatched : claim + outbox bus_publish (lease CLAMS_LEASE_DISPATCH_S)
    ready --> blocked : dependency stranded
    ready --> cancelled : cancel command
    dispatched --> running : task.started (fenced)
    dispatched --> dispatched : never expires — waits in Redis PEL for an executor
    dispatched --> cancelled : cancel command
    running --> success : task.result success + evidence gate PASS
    running --> ready : result failed / gate FAIL (retryable), attempt < max
    running --> failed : attempts exhausted, OR config-class error_code (auth etc. — fail fast, retries skipped)
    running --> waiting_input : task.question / needs_input
    running --> cancelled : cancel command
    waiting_input --> ready : answer command (brief carries answer + session_ref)
    waiting_input --> blocked : question expired (CLAMS_QUESTION_EXPIRY_H, 24 h)
    blocked --> ready : retry command (operator)
    success --> [*]
    failed --> [*]
    cancelled --> [*]
    note right of blocked
        blocked is workflow-terminal:
        a workflow whose tasks are all
        success/failed/cancelled/blocked
        goes to review
    end note
```

The **evidence gate** (executor-side, deterministic — never model text): every
`run:` command exits 0 (empty output is allowed); ≥1 commit on the branch; changed
files ⊆ writable globs and ∉ forbidden (a catch-all `*` in forbidden yields to
explicit writable globs); `git status --porcelain` clean. Any missing or
unparseable check ⇒ FAIL.

### Retry work reuse

Retries are **additive**, never destructive. The task contract is unchanged
across attempts, and `src/clams/executor/runner.py` seeds attempt N from attempt
N-1's branch (`_retry_base()` → `ref_exists()`), so committed work from a partial
attempt is kept and the agent fixes only what failed. Each attempt is also
appended to `task_attempts` (migration `011_task_attempts.sql`,
`src/clams/db/repo_attempts.py`), and the retry brief's `prior_failure` block
carries the bounded **cumulative** retry summary rather than only the latest
result. Scope is then measured from the **seed ref**, not the workflow base: on
retry work reuse the branch already carries the previous attempt's files, and
charging them to this attempt would make the gate unsatisfiable. Proved by
`tests/unit/test_retry_reuse.py` and `tests/unit/test_attempt_history.py`.

### Worktree and merged task branch cleanup

In the default `per_task` mode, one worktree per attempt:
`<work_root>/<project_slug>/<task_id>-a<attempt>`, on branch
`clams/<task_id>-a<attempt>`, cut from the base clone at
`<work_root>/<project_slug>/repo` (`src/clams/executor/worktree.py`). In
`per_workflow` mode (`CLAMS_WORKFLOW_SESSION_MODE=per_workflow`) the workflow
shares one workspace and one session instead; that workspace is not removed on
task success. See [Workflow memory](workflow-memory.md).

* **Success** (gate PASS → branch pushed → result emitted): the runner removes
  the worktree immediately.
* **needs_input**: the worktree is removed as soon as the question is emitted.
* **Failure**: the worktree is kept for `keep_failed_worktree_hours` (24) so an
  operator can inspect it, then removed by the runner-side `reap_old_failures()`
  sweep.
* **Merged task branches are deleted after workflow integration.** When a
  workflow reaches `done`, the planner enqueues a `WorkflowIntegrate` request
  and the runner merges the workflow integration ref into `origin/<base_ref>`
  (`merge_to_base`). After a successful merge the runner calls
  `cleanup_merged_branches`, which deletes the pushed `origin` task branches
  (`clams/<task_id>-a<attempt>`) whose tips are ancestors of the merged SHA.
  This is independent of any PR: Clams does not open PRs. The task worktree was
  already removed on success (above); the periodic `git fetch --all --prune`
  drops the stale remote-tracking ref. Deleting a merged task branch is
  best-effort: a failure is logged as a warning and never fails the task. A
  branch that is **not** fully merged is never touched.
* `wt.add()` also force-deletes any stale local branch of the same name before
  creating the worktree, so a crashed attempt cannot poison the next one.

## 5. Workflow state machine

```mermaid
stateDiagram-v2
    [*] --> intake : GitHub card moved to Ready (or status:Ready label, or adhoc command)
    intake --> planning : planner loop step 4
    planning --> running : Claudio-P returned a valid plan (1–7 tasks, DAG)
    planning --> blocked : plan invalid after ONE repair retry (+alert)
    running --> review : all tasks terminal (success/failed/cancelled/blocked)
    review --> done : all tasks success
    review --> planning : any failed → replan if replans < CLAMS_MAX_REPLANS (reconcile by plan_key)
    review --> blocked : replans exhausted (+alert, board → In review)
    review --> cancelled : all tasks cancelled
    intake --> cancelled : cancel command / card moved to Backlog
    planning --> cancelled : cancel command
    running --> cancelled : cancel command / card → Backlog
    done --> [*]
    blocked --> planning : operator replan command
    blocked --> cancelled : cancel command
    cancelled --> [*]
    note right of blocked
        paused / failed exist in the schema
        CHECK but are unused in v2: pause is
        global (runtime_state.paused, set by
        operator or watchdog), not per-workflow
    end note
```

Global pause (`clamsctl pause` or `POST /commands {kind:pause}`): the planner
keeps draining commands, consuming events, reaping and relaying, but does no
intake/planning/dispatch. `paused_by` records `operator` vs `watchdog`; only a
watchdog pause is auto-cleared (after 3 consecutive healthy probes).

The pause also reaches the executors: the planner projects `runtime_state.paused`
onto the bus key `clams:pause` (re-mirrored every cycle, so it self-heals a
flushed Redis or a pause predating the deploy), and a runner that reads a
`task.dispatch` while the flag is set defers it — the message stays unacked and
the session is never started. On resume the deferred dispatches run in arrival
order; one whose message was purged meanwhile (its task was cancelled) is
dropped instead of burning a session the DB fence would reject. A runner
restart while paused is safe: unacked messages replay from the PEL through the
same gate.

## 6. Leases, fencing and bounds

| Bound | Setting | Default |
|---|---|---|
| Dispatch lease | `CLAMS_LEASE_DISPATCH_S` — informational only: an unclaimed task waits in Redis, it is **not** expired | 600 s |
| Running lease (liveness grace) | extended by liveness evidence to now+`CLAMS_LEASE_RUNNING_EXTEND_S`; silence ⇒ executor declared dead ⇒ requeue/fail | 600 s |
| ~~Wall cap~~ | **removed everywhere** — no duration kill in Clams or Claudio | — |
| Stall alert (no kill) | no turn progress for `CLAMS_STALL_ALERT_MINUTES` → alert + badge | 15 min |
| Task attempts | `CLAMS_MAX_ATTEMPTS` | 3 |
| Workflow replans | `CLAMS_MAX_REPLANS` | 3 |
| Plan size | `CLAMS_MAX_PLAN_TASKS` | 7 |
| Question expiry → blocked | `CLAMS_QUESTION_EXPIRY_H` | 24 h |
| Outbox retries → dead | `CLAMS_OUTBOX_MAX_ATTEMPTS` | 5 (exp. backoff base 2 s) |
| Bus deliveries → DLQ | `CLAMS_DLQ_MAX_DELIVERIES` | 5 |
| Planning LLM calls / cycle | `CLAMS_PLANNING_LLM_BUDGET_PER_CYCLE` | 3 |
| Claudio run deadline | `llm.timeout_seconds` × 2 in `config/agents/planner/config.yaml` / `config/agents/executor/config.yaml` — set to 86400×2 (effectively none; Claudio cannot disable it) | 2 days |

New attempt ⇒ new `lease_token` ⇒ stale executors are fenced on every event.
The reaper returns expired-lease tasks to `ready` (or `failed` when attempts
are exhausted) and cascade-blocks their dependents.

## 7. Watchdog

Runs inside the planner process every `CLAMS_WATCHDOG_PROBE_INTERVAL_S` (30 s),
zero LLM. Probes: Redis ping, Claudio-P/E `/health`, executor liveness
(`executor.alive` events), oldest-`ready` age (`CLAMS_OLDEST_READY_ALERT_S`),
outbox dead count, DLQ length, free disk (`CLAMS_MIN_FREE_DISK_MB`), daily
SQLite integrity check. Remediation ladder: raise alert → pause dispatch
(`paused_by=watchdog`) → auto-resume after 3 healthy probes. An operator pause
is never auto-cleared.

## 8. Operational procedures

- **Backup / restore**: `./clamsctl backup` → `backups/clams-*.db`; restore by
  copying the file back into the `clams-db` volume (stack stopped).
- **Migrations**: automatic at planner boot; `./clamsctl migrate` to run
  manually. `clams status` reports `schema_version`.
- **Stuck workflow triage**: `clams status` → find `running` workflows with no
  progress; check `events` table (UI timeline); use `retry` (task),
  `replan` (workflow), or `cancel`. The loop's sweep self-heals stranded
  dependents and missed reviews every cycle.
- **Poison messages**: land in `clams:dlq` with the reason; inspect via
  `docker exec clams-redis-1 redis-cli XRANGE clams:dlq - +`.
- **Retention**: events + sent outbox pruned after 14 days, `processed_events`
  after 7 (daily, automatic).

## 9. clams-admin (generated deployment files)

The topology above is **generated**, not hand-maintained, when you use
`clams-admin`. It renders `.env`, one `.env.claudio-*` file per agent, the
per-role `config/agents/generated/*/config.yaml`, and the effective
`docker-compose.yml` from one deployment document
(`<root>/.clams-admin/config.json`), and it refuses to overwrite a Compose file
that somebody edited by hand.

```bash
clams-admin configure            # wizard; --non-interactive --yes to run unattended
clams-admin validate            # check only; writes nothing
clams-admin preview             # redacted settings + planned files + compose diff
clams-admin apply --yes         # write everything; never runs docker
```

See **[clams-admin.md](clams-admin.md)** for entry points, the wizard sections,
every generated file and its Git-ignore status, the single-UI backend registry
(default Planner alias and how to point the UI at an Executor), the port
allocation scheme, security notes, the base-drift / `--rebase-base` /
`--reset-to-default` recovery workflow, and `clamsctl` compatibility. Scaling to
N executors is a config change plus `clams-admin apply --yes`, not a compose
edit: set `admin.executor_count` and let the generator emit the pairs.

## 10. Verification gates

The suites listed in `pyproject.toml` (`testpaths`: `tests/unit`,
`tests/contract`, `tests/integration`, `tests/chaos`) are the gate. Run them
from the repo root; `-o addopts=''` on a single-file run keeps the project's
default `-q` from hiding per-test output.

| Gate | Command |
|---|---|
| Full offline suite | `make test` (the two `redis`-marked tests need `make test-redis`; the `live`-marked contract tests need `make test-live`) |
| Executor retry work reuse | `PYTHONPATH=src python3 -m pytest tests/unit/test_retry_reuse.py -o addopts=''` |
| Attempt history | `PYTHONPATH=src python3 -m pytest tests/unit/test_attempt_history.py -o addopts=''` |
| Evidence gate + scope | `PYTHONPATH=src python3 -m pytest tests/unit/test_scope_evidence.py -o addopts=''` |
| Schema + repositories | `PYTHONPATH=src python3 -m pytest tests/unit/test_db_repos.py -o addopts=''` (migrations `001_init.sql` … `023_commands_integrate_kind.sql` applied in order) |
| Docs integrity | `PYTHONPATH=src python3 -m pytest tests/unit/test_docs_integrity.py -o addopts=''` |
| Frontend | `cd frontend && npm run build` |

Recorded counts are deliberately omitted here: they drift with every change.
Run the commands to get the current result.

Deferred criteria that no gate covers yet are recorded where they belong:
intake policy modes in
[github.md section 9](github.md#9-deferred-configurable-intake-policy-modes).
