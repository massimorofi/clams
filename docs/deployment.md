# Deployment & state machines

> **Current deployment topology:** see [System architecture](system_architecture.md)
> for the current Compose service inventory, networks, mounts, and
> communication paths. Some topology details in this page describe an earlier
> deployment revision; use the architecture guide and `docker-compose.yml` as
> authoritative for the current stack.

- [1. Topology](#1-topology)
- [2. Services, volumes, healthchecks](#2-services-volumes-healthchecks)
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

Eight containers on two docker networks (`clams`, plus `ui-planner` for the
Claudio web UI), seven named volumes. The
**planner is the only process that writes domain tables**; the API writes only
the `commands` inbox; executors are stateless and DB-less.

```mermaid
flowchart TB
    subgraph HOST["Docker host"]
        subgraph NET["docker network: clams"]
            REDIS[("redis:6379<br/>redis:7-alpine<br/>AOF everysec")]
            CP["claudio-planner:8100<br/>claudio/agent:latest<br/>approval_mode on_request"]
            CE["claudio-executor:8100<br/>claudio/agent-exec:latest<br/>approval_mode off"]
            PL["planner<br/>clams:local · clams planner"]
            EX["executor-runner<br/>clams:local · clams executor"]
            API["api<br/>clams:local · clams api"]
            GX["gortex:7411<br/>claudio/gortex:latest<br/>code-intelligence MCP"]
        end
        subgraph NET2["docker network: ui-planner"]
            UI["claudio-ui:8080<br/>claudio/web:latest<br/>(alias claudio-agent → planner)"]
        end
        DB[("volume clams-db<br/>/data/clams.db WAL")]
        WT[("volume worktrees<br/>/work/&lt;project&gt;/…")]
        SS[("volume claudio-sessions<br/>/sessions")]
        RD[("volume redis-data<br/>/data")]
        CFG[("bind config/agents/planner +<br/>config/agents/executor<br/>over image config dir")]
        WS[("bind clams checkout<br/>/workspace")]
        GDX[("volume gortex-data<br/>/home/gortex/.gortex")]
        BR["Browser"]
    end
    GH["GitHub API<br/>(REST + GraphQL)"]
    LLM["LLM endpoint<br/>(OpenAI-compatible)"]

    DB --- PL
    DB -. "ro" .- API
    WT --- EX
    WT --- CE
    SS --- CP
    SS --- CE
    SS -.- API
    RD --- REDIS
    CFG --- CP
    CFG --- CE
    WS --- GX
    GDX --- GX
    WT --- GX
    CE -->|"MCP :7411"| GX
    PL <--> REDIS
    EX <--> REDIS
    PL <--> CP
    EX <--> CE
    PL <--> GH
    API --- BR
    CP --- LLM
    CE --- LLM

    BR ---|"http://127.0.0.1:1075"| API
    BR ---|"http://127.0.0.1:1076"| UI
    UI --- CP
    DBG1["debug Claudio-P<br/>127.0.0.1:1072"] --- CP
    DBG2["debug Claudio-E<br/>127.0.0.1:1073"] --- CE
```

Streams: `clams:tasks` (planner → executors, group `executors`),
`clams:events` (executors → planner, group `planner`), plus an auxiliary
`clams:dlq` dead-letter stream. Losing Redis loses no work: on planner restart
`rebuild_dispatch()` re-enqueues everything from the DB.

## 2. Services, volumes, healthchecks

| Service | Image | Healthcheck | Depends on |
|---|---|---|---|
| `redis` | redis:7-alpine | `redis-cli ping` | — |
| `claudio-planner` | `${CLAUDIO_IMAGE}` (`claudio/agent:latest`) | `GET :8100/healthz` | — |
| `claudio-executor` | `${CLAUDIO_EXECUTOR_IMAGE}` (`claudio/agent-exec:latest`, built from `docker/claudio-exec/Dockerfile`) | `GET :8100/healthz` | — |
| `claudio-ui` | `${CLAUDIO_WEB_IMAGE}` (`claudio/web:latest`) | — | claudio-planner healthy |
| `planner` | clams:local (built) | `clams healthcheck planner` (heartbeat < 60 s) | redis + claudio-planner healthy |
| `executor-runner` | clams:local | `clams healthcheck executor` (redis ping + claudio-E health) | redis + claudio-executor healthy |
| `api` | clams:local | — (compose `depends_on` planner healthy) | planner healthy |
| `gortex` | `claudio/gortex:latest` | `curl :7411/mcp` | — |

Volumes: `clams-db` (SQLite, planner-owned; API mounts rw for command and
webhook intake), `worktrees` (shared between executor-runners and claudio-executor
— this is how the agent sees the worktrees), `claudio-sessions` (agent session
state), `redis-data` (AOF), `claudio-planner-data` / `claudio-executor-data`
(session transcripts + agent state — without these a rebuild wipes every
session), `gortex-data` (gortex index store). Bind mounts: the directories `config/agents/planner` and
`config/agents/executor` over each container's image config dir (the YAML
wins over `CLAUDIO__*` env vars; directory, not file, so UI config edits can
`rename()` over `config.yaml` — a file bind mount fails EBUSY).

## 3. Scaling

Each executor-runner handles one task at a time; the current deployment has
two runner containers with distinct executor IDs sharing the same Claudio-E
backend and worktree volume. Add runner consumers with unique IDs to increase
runner concurrency, and ensure the shared agent/model endpoint can serve the
additional requests. The planner is a singleton by design (single writer).
The API is stateless; run more replicas behind a proxy if needed.

## 4. Task state machine

Every transition is enforced by the table in `src/clams/db/repo_tasks.py`;
events are fenced on `(task_id, attempt, lease_token)` so a dead executor can
never corrupt state.

**No task-duration timeouts.** A running task is never killed for taking long:
heartbeats extend the lease without an upper bound, and death is detected by
*heartbeat silence* (the runner's heartbeat thread dies with the process), not
by elapsed time. Work is bounded by the agent's own turn budget
(`agent.max_turns` in the Claudio config).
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
attempt is kept and the agent fixes only what failed. The retry brief carries a
single `prior_failure` block (the previous attempt's gate-failure summary) —
this schema has no separate attempt-history table. Scope is then measured from
the **seed ref**, not the workflow base: on retry work reuse the branch already
carries the previous attempt's files, and charging them to this attempt would
make the gate unsatisfiable. Proved by `tests/unit/test_retry_reuse.py`.

### Worktree and merged task branch cleanup

One worktree per attempt: `<work_root>/<project_slug>/<task_id>-a<attempt>`, on
branch `clams/<task_id>-a<attempt>`, cut from the base clone at
`<work_root>/<project_slug>/repo` (`src/clams/executor/worktree.py`).

* **Success** (gate PASS → branch pushed → result emitted): the runner removes
  the worktree immediately.
* **needs_input**: the worktree is removed as soon as the question is emitted.
* **Failure**: the worktree is kept for `keep_failed_worktree_hours` (24) so an
  operator can inspect it, then removed by the runner-side `reap_old_failures()`
  sweep.
* **Merged task branches are deleted after integration.** Once a task branch has
  been integrated — its PR merged, i.e. the workflow reached a terminal state —
  the merged task branch is deleted from the base clone together with its
  worktree (`git worktree remove --force`, then `git branch -D
  clams/<task_id>-a<attempt>`), and the periodic `git fetch --all --prune` drops
  the stale remote-tracking ref. Without this the base clone accumulates one
  branch per attempt forever and a later retry can be seeded from a branch that
  is already merged. Deleting a merged task branch is best-effort: a failure is
  logged as a warning and never fails the task. A branch that is **not** merged
  is never touched — a task whose PR is still under review keeps its branch.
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
    review --> planning : any failed → replan if replans < CLAMS_MAX_REPLANS (fresh plan replaces old tasks)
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

| Gate | Command | Recorded result |
|---|---|---|
| Full offline suite | `make test` | **249 passed, 6 skipped, 2 failed** in ~10 s. The two failures are the `redis`-marked tests (`tests/unit/test_bus.py::test_redis_bus_roundtrip`, `tests/chaos/test_chaos.py::test_real_redis_roundtrip`): they need a local Redis and the `redis` package, so run them with `make test-redis`. The 6 skips are the `live`-marked contract tests (`make test-live`). |
| Executor retry work reuse | `PYTHONPATH=src python3 -m pytest tests/unit/test_retry_reuse.py -o addopts=''` | passed — attempt N seeds from attempt N-1's branch |
| Evidence gate + scope | `PYTHONPATH=src python3 -m pytest tests/unit/test_scope_evidence.py -o addopts=''` | passed — ≥1 commit, writable/forbidden globs, clean tree |
| Schema + repositories | `PYTHONPATH=src python3 -m pytest tests/unit/test_db_repos.py -o addopts=''` | passed — migrations `001_init.sql` … `019_outbox_routing.sql` applied in order, single-writer repositories |
| The three above in one run | `PYTHONPATH=src python3 -m pytest tests/unit/test_retry_reuse.py tests/unit/test_scope_evidence.py tests/unit/test_db_repos.py -o addopts=''` | **62 passed** in ~3 s |
| Frontend | `cd frontend && npm run build` | SPA typecheck + bundle |

Deferred criteria that no gate covers yet are recorded where they belong:
intake policy modes in
[github.md section 9](github.md#9-deferred-configurable-intake-policy-modes).
