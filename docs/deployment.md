# Deployment & state machines

- [1. Topology](#1-topology)
- [2. Services, volumes, healthchecks](#2-services-volumes-healthchecks)
- [3. Scaling](#3-scaling)
- [4. Task state machine](#4-task-state-machine)
- [5. Workflow state machine](#5-workflow-state-machine)
- [6. Leases, fencing and bounds](#6-leases-fencing-and-bounds)
- [7. Watchdog](#7-watchdog)
- [8. Operational procedures](#8-operational-procedures)
- [9. Verification gates](#9-verification-gates)

---

## 1. Topology

Six containers on one docker network (`clams`), four named volumes. The
**planner is the only process that writes domain tables**; the API writes only
the `commands` inbox; executors are stateless and DB-less.

```mermaid
flowchart TB
    subgraph HOST["Docker host"]
        subgraph NET["docker network: clams"]
            REDIS[("redis:6379<br/>redis:7-alpine<br/>AOF everysec")]
            CP["claudio-planner:8100<br/>claudio/agent:latest<br/>approval_mode on_request"]
            CE["claudio-executor:8100<br/>claudio/agent:latest<br/>approval_mode off"]
            PL["planner<br/>clams:local · clams planner"]
            EX["executor-runner<br/>clams:local · clams executor"]
            API["api<br/>clams:local · clams api"]
        end
        DB[("volume clams-db<br/>/data/clams.db WAL")]
        WT[("volume worktrees<br/>/work/&lt;project&gt;/…")]
        SS[("volume claudio-sessions<br/>/sessions")]
        RD[("volume redis-data<br/>/data")]
        CFG[("bind config/claudio-*.yaml<br/>over image config.yaml")]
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
    PL <--> REDIS
    EX <--> REDIS
    PL <--> CP
    EX <--> CE
    PL <--> GH
    API --- BR
    CP --- LLM
    CE --- LLM

    BR ---|"http://127.0.0.1:1075"| API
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
| `claudio-planner` | `${CLAUDIO_IMAGE}` | `GET :8100/healthz` | — |
| `claudio-executor` | `${CLAUDIO_IMAGE}` | `GET :8100/healthz` | — |
| `planner` | clams:local (built) | `clams healthcheck planner` (heartbeat < 60 s) | redis + claudio-planner healthy |
| `executor-runner` | clams:local | `clams healthcheck executor` (redis ping + claudio-E health) | redis + claudio-executor healthy |
| `api` | clams:local | — (compose `depends_on` planner healthy) | planner healthy |

Volumes: `clams-db` (SQLite, planner-owned; API mounts rw for the commands
insert only), `worktrees` (shared between executor-runner and claudio-executor
— this is how the agent sees the worktrees), `claudio-sessions` (agent session
state), `redis-data` (AOF), `claudio-planner-data` / `claudio-executor-data`
(session transcripts + agent state — without these a rebuild wipes every
session). Bind mounts: the directories `config/agents/planner` and
`config/agents/executor` over each container's image config dir (the YAML
wins over `CLAUDIO__*` env vars; directory, not file, so UI config edits can
`rename()` over `config.yaml` — a file bind mount fails EBUSY).

## 3. Scaling

One Claudio-E serves one task at a time (session isolation), so scale in
**pairs**: add `claudio-executor-N` + `executor-runner-N` to the compose file
(each runner gets its own `worktrees` mount and points at its Claudio-E via
`CLAMS_CLAUDIO_EXECUTOR_URL`). The planner is a singleton by design (single
writer). The API is stateless; run more replicas behind a proxy if needed.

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
`run:` command exits 0 with non-empty output; ≥1 commit on the branch; changed
files ⊆ writable globs and ∉ forbidden (a catch-all `*` in forbidden yields to
explicit writable globs); `git status --porcelain` clean. Any missing or
unparseable check ⇒ FAIL.

### Attempt history and cumulative retry context (issue #147)

Retries are **additive**, never destructive: `migrations/011_task_attempts.sql`
adds append-only `task_attempts` with `UNIQUE(task_id, attempt_no)` and
UPDATE/DELETE rejection triggers, and `src/clams/db/repo_attempts.py`
(stdlib `sqlite3`/`json` only — no `pydantic`/`fastapi` import) exposes
`record_attempt()`, `get_attempts()`, `get_attempt()`, `latest_attempt_no()`
and `cumulative_retry_summary(task_id, max_chars)`.

* `repo_tasks.on_result` and `planner/dispatch.py` append one **idempotent**
  row per attempt; a replayed result neither duplicates nor overwrites rows.
* The retry brief's `prior_failure` block carries the **bounded cumulative
  summary** instead of only the latest result, so attempt N sees every earlier
  failure — attempt-1 evidence is still readable at attempt 3.
* The task contract is unchanged across retries, and `executor/runner.py` seeds
  attempt N from attempt N-1's branch.
* Gate:
  `PYTHONPATH=src python3 -m pytest tests/unit/test_attempt_history.py -o addopts='' && echo ATTEMPT_HISTORY_OK`
  (7 tests; the `#2` improvement number is referenced in the migration header).

The read-only post-mortem job (**issue #148**, `src/clams/postmortem/` +
`clams postmortem`) is documented in [postmortem.md](postmortem.md). It never
writes: there are zero `INSERT`/`UPDATE` statements under
`src/clams/postmortem/`, so `src/clams/db` and `src/clams/planner` are untouched
by the analysis. Its gate is listed in [section 9](#9-verification-gates).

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

## 6. Leases, fencing and bounds

| Bound | Setting | Default |
|---|---|---|
| Dispatch lease | informational only — an unclaimed task waits in Redis, it is **not** expired | `CLAMS_LEASE_DISPATCH_S` |
| Running lease (heartbeat grace) | extended by each heartbeat to now+`CLAMS_LEASE_RUNNING_EXTEND_S`; silence ⇒ executor declared dead ⇒ requeue/fail | 180 s |
| ~~Wall cap~~ | **removed everywhere** — no duration kill in Clams or Claudio | — |
| Stall alert (no kill) | no turn progress for `CLAMS_STALL_ALERT_MINUTES` → alert + badge | 15 min |
| Task attempts | `CLAMS_MAX_ATTEMPTS` | 3 |
| Workflow replans | `CLAMS_MAX_REPLANS` | 3 |
| Plan size | `CLAMS_MAX_PLAN_TASKS` | 7 |
| Question expiry → blocked | `CLAMS_QUESTION_EXPIRY_H` | 24 h |
| Outbox retries → dead | `CLAMS_OUTBOX_MAX_ATTEMPTS` | 5 (exp. backoff base 2 s) |
| Bus deliveries → DLQ | `CLAMS_DLQ_MAX_DELIVERIES` | 5 |
| Planning LLM calls / cycle | `CLAMS_PLANNING_LLM_BUDGET_PER_CYCLE` | 3 |
| Claudio run deadline | `llm.timeout_seconds` × 2 in `config/claudio-*.yaml` — set to 86400×2 (effectively none; Claudio cannot disable it) | 2 days |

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

## 9. Verification gates

Each SuperAgent-inspired improvement is tracked by a GitHub issue under the
parent plan
[massimorofi/clams#138](https://github.com/massimorofi/clams/issues/138) and is
proved by one deterministic gate command. Run them from the repo root (the
`-o addopts=''` keeps the container's default pytest options from interfering).

| Improvement | Issue | Gate command | Recorded result |
|---|---|---|---|
| 2 — append-only task attempt history + cumulative retry context | [#147](https://github.com/massimorofi/clams/issues/147) | `PYTHONPATH=src python3 -m pytest tests/unit/test_attempt_history.py -o addopts='' && echo ATTEMPT_HISTORY_OK` | 7 passed |
| 7 — read-only workflow post-mortem analysis job | [#148](https://github.com/massimorofi/clams/issues/148) | `PYTHONPATH=src python3 -m pytest tests/unit/test_postmortem.py -o addopts='' && echo POSTMORTEM_OK` | 31 passed |
| 3 — structured worker progress + Planner/operator handoffs | [#149](https://github.com/massimorofi/clams/issues/149) | `PYTHONPATH=src python3 -m pytest tests/unit/test_worker_progress.py tests/unit/test_handoffs.py -o addopts='' && echo HANDOFFS_OK` | 20 + 30 passed |
| 1 — GitHub PR/CI feedback loop, Phase 5a intake | [#150](https://github.com/massimorofi/clams/issues/150) | `PYTHONPATH=src python3 -m pytest tests/unit/test_gh_webhooks.py -o addopts='' && echo GH_WEBHOOK_INTAKE_OK` | 59 passed |
| 1 — GitHub PR/CI feedback loop, Phase 5b correlation | [#151](https://github.com/massimorofi/clams/issues/151) | `PYTHONPATH=src python3 -m pytest tests/unit/test_gh_feedback_correlation.py -o addopts='' && echo GH_FEEDBACK_ROUTE_OK` | 16 passed |
| 5 — governed Claudio skill lifecycle | [#152](https://github.com/massimorofi/clams/issues/152) | `PYTHONPATH=src python3 -m pytest tests/unit/test_skill_lifecycle.py -o addopts='' && echo SKILL_LIFECYCLE_OK` | 55 passed |
| 4 — configurable intake policy modes (shadow / enforce) | no issue opened — not in scope | n/a | n/a |
| 6 — controlled subagent delegation with scoped capabilities | no issue opened — not in scope | n/a | n/a |

**Cross-feature regression gate.** All seven suites in a **single** pytest
invocation, to prove the features coexist without regressions — no shared
fixture, migration or module import collides when the suites run in one process:

```bash
PYTHONPATH=src python3 -m pytest tests/unit/test_attempt_history.py tests/unit/test_postmortem.py \
  tests/unit/test_worker_progress.py tests/unit/test_handoffs.py tests/unit/test_gh_webhooks.py \
  tests/unit/test_gh_feedback_correlation.py tests/unit/test_skill_lifecycle.py -o addopts=''
```

Recorded result: **218 passed, 0 failed** (~3-6 s). Improvement 1 was delivered
as two issues (Phase 5a and 5b), which is why five improvements are covered by
seven test files.

Deferred criteria that no gate covers yet are recorded where they belong:
intake policy modes in [github.md section 8](github.md#8-deferred-configurable-intake-policy-modes)
and subagent delegation in
[skill-lifecycle.md](skill-lifecycle.md).
