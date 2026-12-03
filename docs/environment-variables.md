# Environment variables

Every variable Clams reads, where each one belongs, how to set it, and worked
examples. The machine-readable source of truth for the `CLAMS_*` keys and their
defaults is [`.env.example`](../.env.example), generated from the `Settings`
class in [`src/clams/config.py`](../src/clams/config.py) by
`scripts/gen_env_example.py`; parity between the two is enforced by
`tests/unit/test_env_parity.py`. If this page and `.env.example` ever disagree,
`.env.example` is right.

- [1. How to set variables](#1-how-to-set-variables)
- [2. Layers and precedence](#2-layers-and-precedence)
- [3. Full `CLAMS_*` reference](#3-full-clams_-reference)
- [4. Variables outside `Settings`](#4-variables-outside-settings)
- [5. Runtime-editable settings (no restart)](#5-runtime-editable-settings-no-restart)
- [6. Worked examples](#6-worked-examples)

---

## 1. How to set variables

Clams reads its configuration from a plain `.env` file at the repo root
(pydantic-settings, prefix `CLAMS_`). The rules:

- One `KEY=value` per line. **No `export`, no surrounding quotes** for plain
  values. Quote only values containing spaces or `#`
  (`CLAMS_MODEL_SERVER_URL="http://host:8731/v1 # note"` style comments after
  an unquoted value are swallowed into the value).
- Booleans accept `True/False`, `true/false`, `1/0`, `yes/no`, `on/off`
  (case-insensitive). Floats are written as-is (`CLAMS_PLANNER_CYCLE_S=7.5`).
- An empty value means "unset behaviour" (`CLAMS_GITHUB_TOKEN=` → no GitHub
  access). Tokens default to empty and must be filled in — see
  [quickstart §4](quickstart.md#4-tokens).
- `.env` is gitignored and holds secrets — **never commit it**. `.env.example`
  is the committed template; regenerate it after adding a `Settings` field with
  `python scripts/gen_env_example.py`.
- After editing `.env`, restart the stack so the containers re-read it:
  `./clamsctl restart` (or `docker compose -p clams up -d --force-recreate`).
  A one-off `export CLAMS_X=...` in your shell only affects the process you
  launch from that shell (native dev mode, CLI tools, tests).

## 2. Layers and precedence

For Clams' own `CLAMS_*` settings, highest wins:

| # | Layer | Where | Notes |
|---|---|---|---|
| 1 | **Runtime overrides** | Configuration UI / `settings_patch` command | only the keys in [`EDITABLE_SETTINGS`](#5-runtime-editable-settings-no-restart); stored in `runtime_state.settings_overrides`, re-applied by the planner every cycle, survive restarts |
| 2 | **Process environment** | `export …`, CI, or the compose `environment:` block | inside containers compose pins the in-network wiring (table below) — `.env` values for those keys are ignored there |
| 3 | **`.env`** | repo root | the normal place to configure |

The compose `environment:` block (`x-clams-env` in
[`docker-compose.yml`](../docker-compose.yml)) pins these inside every clams
container, overriding `.env`:

| Variable | Pinned to | Why |
|---|---|---|
| `CLAMS_DATA_DIR` / `CLAMS_DB_PATH` | `/data`, `/data/clams.db` | the `clams-db` volume |
| `CLAMS_WORK_ROOT` / `CLAMS_CLAUDIO_WORKSPACE_ROOT` | `/work` | the shared `worktrees` volume |
| `CLAMS_REDIS_URL` | `redis://redis:6379/0` | container DNS, not published |
| `CLAMS_API_HOST` | `0.0.0.0` | docker port-forward must reach it |
| `CLAMS_CLAUDIO_PLANNER_URL` / `CLAMS_CLAUDIO_EXECUTOR_URL` | `http://claudio-planner:8100` / `http://claudio-executor:8100` | container DNS |
| `CLAMS_CLAUDIO_UI_PROBE_URL` | `http://claudio-ui:8080` | server-side health probe target |
| `GIT_CONFIG_GLOBAL` | `/etc/clams-gitconfig` | git credential helper for task-branch pushes |

So `.env` keeps host-dev defaults and secrets; the containers get the network
wiring from compose. In **native dev mode** the `.env` defaults
(`127.0.0.1:1072/1073`, `./data`, `./work`) apply as written.

For the **Claudio agent containers** the layers are different
(`config/agents/<agent>/config.yaml` wins over `CLAUDIO__*` vars from
`.env.claudio-<agent>`, which win over the image's own config) — full
explanation in [quickstart §2](quickstart.md#2-install--configure).

## 3. Full `CLAMS_*` reference

Defaults are the values in `.env.example`. ✎ marks keys that are *also*
editable at runtime (§5); everything else needs a `.env` edit + restart.

### Paths

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_DATA_DIR` | `./data` | base directory for persistent state |
| `CLAMS_DB_PATH` | `./data/clams.db` | SQLite database file |
| `CLAMS_WORK_ROOT` | `./work` | where Clams provisions git worktrees |
| `CLAMS_CONFIG_FILE` | `./config/clams.yaml` | project registry + limits YAML |

### Bus / Redis

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis Streams connection |
| `CLAMS_STREAM_TASKS` | `clams:tasks` | task dispatch stream |
| `CLAMS_STREAM_EVENTS` | `clams:events` | domain event stream (SSE source) |
| `CLAMS_STREAM_DLQ` | `clams:dlq` | dead-letter stream |
| `CLAMS_GROUP_EXECUTORS` | `executors` | consumer group for runners |
| `CLAMS_GROUP_PLANNER` | `planner` | consumer group for the planner |
| `CLAMS_PAUSE_FLAG_KEY` | `clams:pause` | bus key the planner mirrors the operator pause onto, so a stateless runner refuses queued dispatches while paused |
| `CLAMS_MSG_MAX_BYTES` | `16384` | hard cap on a message payload (16 KB) |
| `CLAMS_DLQ_MAX_DELIVERIES` | `5` | redeliveries before a message dead-letters |

### Claudio agents

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_CLAUDIO_PLANNER_URL` | `http://127.0.0.1:1072` | Claudio-P API address |
| `CLAMS_CLAUDIO_PLANNER_TOKEN` | *(empty)* | bearer token; must equal `server.auth_token` in `config/agents/planner/config.yaml` |
| `CLAMS_CLAUDIO_EXECUTOR_URL` | `http://127.0.0.1:1073` | Claudio-E API address |
| `CLAMS_CLAUDIO_EXECUTOR_TOKEN` | *(empty)* | same rule, executor YAML |
| `CLAMS_CLAUDIO_WORKSPACE_ROOT` | `./work` | root inside which Claudio-E may bind workspaces |
| `CLAMS_WORKTREE_UID` / `CLAMS_WORKTREE_GID` | `1000` | owner of provisioned worktrees (the unprivileged agent uid); `0` disables the chown (native dev mode) |

### GitHub

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_GITHUB_TOKEN` | *(empty)* | PAT with `repo` + `project` scopes ([github.md](github.md)) |
| `CLAMS_GITHUB_API_BASE` | `https://api.github.com` | REST base (GitHub Enterprise) |
| `CLAMS_GITHUB_GRAPHQL_BASE` | `https://api.github.com/graphql` | GraphQL base (Projects V2) |

### API / UI

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_API_HOST` | `127.0.0.1` | bind address (compose pins `0.0.0.0`) |
| `CLAMS_API_PORT` | `8200` | listen port (host mapping is `:1075`) |
| `CLAMS_API_TOKEN` | *(empty)* | **required for the api role** — bearer token protecting every route except `/healthz` |
| `CLAMS_SPA_DIR` | `./frontend/dist` | built SPA served at `/` |
| `CLAMS_CLAUDIO_UI_URL` | *(empty)* | public display URL of the Claudio web UI (deep links out of Clams); never used to reach a service, never carries a token |

### Executor

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_EXECUTOR_ID` | `1.1` | runner identity, `<agent>.<runner>` ([executors-topology.md](executors-topology.md)) |
| `CLAMS_EXECUTOR_CAPACITY` | `1` | concurrent tasks this runner takes |
| `CLAMS_HEARTBEAT_INTERVAL_S` | `60` | runner beat period |
| `CLAMS_EXECUTOR_ALIVE_INTERVAL_S` | `30` | liveness window; `clamsctl status` calls a runner offline after 3× |
| `CLAMS_KEEP_FAILED_WORKTREE_HOURS` | `24` | how long a failed workflow's worktree is kept for forensics |
| `CLAMS_MERGE_TO_BASE_ON_DONE` | `True` | merge a done workflow into the project base branch and push; `False` keeps Clams read-only on the base branch |
| `CLAMS_CLEANUP_MERGED_BRANCHES` | `True` | after a successful merge, delete the workflow's fully-merged task branches (unmerged branches are never touched) |
| `CLAMS_MERGE_CONFLICT_POLICY` | `question` | on a conflicting auto-merge: `question` (alert + ask on the issue), `auto` (an agent resolves it), `alert` (alert only) |
| `CLAMS_RETRY_KEEP_DIRTY` | `True` | on retry, reuse the dirty worktree + session instead of starting clean |
| `CLAMS_WORKSPACE_LOCK_TIMEOUT_S` | `120` | how long a task waits for its workflow's workspace lock |

### Workflow context

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_WORKFLOW_SESSION_MODE` | `per_task` | `per_task` (fresh session per task) or `per_workflow` (one session per workflow; needs shared storage if capacity > 1 — the boot guard refuses otherwise) |
| `CLAMS_CONTEXT_PROVIDER` | `claudio` | planner context backend: `claudio` \| `mem0` \| `graphiti` \| `off` |
| `CLAMS_CONTEXT_BUDGET_TOKENS` | `24000` | workflow context kept warm for the next task |
| `CLAMS_CONTEXT_MAX_WIRE_BYTES` | `262144` | never ship a request whose serialized context is bigger |
| `CLAMS_CONTEXT_RETENTION_DAYS` | `30` | age after which `context_events` are pruned |
| `CLAMS_SESSION_SOFT_MSGS` / `CLAMS_SESSION_SOFT_TOKENS` | `60` / `40000` | at either mark the planner compacts the session |
| `CLAMS_SESSION_MAX_TOKENS` | `120000` | hard ceiling; above it the session is rebuilt from the checkpoint |
| `CLAMS_MEMORY_PROMOTE` | `True` | **gated write-side promotion**: on a workflow's terminal transition `promote_workflow_memory` (`src/clams/context/promote.py`) promotes its durable facts into `project_memories`; the same flag gates durable recall — off means nothing is promoted and recall returns nothing. See [workflow-memory.md](workflow-memory.md) |
| `CLAMS_MEM0_URL` / `CLAMS_GRAPHITI_URL` | *(empty)* | external memory providers; empty = disabled |

### Planner loop

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_PLANNER_CYCLE_S` ✎ | `5.0` | planner cycle period |
| `CLAMS_INTAKE_EVERY_N_CYCLES` ✎ | `12` | GitHub board intake runs every N cycles |
| `CLAMS_PLANNER_HEARTBEAT_MAX_AGE_S` | `60` | age after which the planner heartbeat counts as dead |
| `CLAMS_EVENTS_BATCH` | `100` | events read per stream block |
| `CLAMS_EVENTS_BLOCK_MS` | `1000` | stream block timeout |
| `CLAMS_STALL_ALERT_MINUTES` ✎ | `15` | alert (never kill) when a running task's session evidence shows no progress |
| `CLAMS_STALL_ESCALATE_MINUTES` ✎ | `60` | frozen past this long the stall alert escalates warn → error |
| `CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED` | `False` | **self-improvement postmortem switch**: when on, every workflow reaching a terminal state gets one consolidated Claudio postmortem whose answer is stored as improvement proposals (costs an agent run per workflow; every proposal needs triage). Env-only — not runtime-editable. See [self-improvement.md](self-improvement.md) |

### Limits (bounded everything)

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_MAX_ATTEMPTS` ✎ | `3` | task attempts before failure |
| `CLAMS_MAX_TURNS` ✎ | `40` | agent turns per task (the real work bound) |
| `CLAMS_MAX_REPLANS` ✎ | `3` | workflow replans before blocked |
| `CLAMS_MAX_PLAN_TASKS` ✎ | `5` | max tasks per plan (1–5) |
| `CLAMS_PLANNING_LLM_BUDGET_PER_CYCLE` ✎ | `3` | planning LLM calls per cycle |
| `CLAMS_LEASE_DISPATCH_S` | `600` | lease TTL at dispatch (≥ 10) |
| `CLAMS_LEASE_RUNNING_EXTEND_S` ✎ | `600` | lease TTL while running; the watchdog renews from session evidence (≥ 30) |
| `CLAMS_QUESTION_EXPIRY_H` ✎ | `24` | question expiry before the task blocks |
| `CLAMS_OUTBOX_MAX_ATTEMPTS` ✎ | `5` | outbox delivery attempts |
| `CLAMS_OUTBOX_BACKOFF_BASE_S` | `2` | outbox retry backoff base |

### Retention

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_RETENTION_EVENTS_DAYS` | `14` | prune `events` older than |
| `CLAMS_RETENTION_PROCESSED_DAYS` | `7` | prune processed outbox rows older than |
| `CLAMS_RETENTION_SENT_OUTBOX_DAYS` | `14` | prune sent outbox rows older than |
| `CLAMS_RETENTION_EXECUTORS_IDLE_DAYS` | `7` | drop registry rows for runners gone for good |

### Watchdog

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_WATCHDOG_PROBE_INTERVAL_S` | `30` | probe period |
| `CLAMS_WATCHDOG_HEALTHY_PROBES_TO_RESUME` | `3` | consecutive healthy probes before auto-resume |
| `CLAMS_OLDEST_READY_ALERT_S` ✎ | `300` | alert when the oldest ready task is older |
| `CLAMS_MIN_FREE_DISK_MB` ✎ | `500` | alert below this free disk |
| `CLAMS_MODEL_SERVER_URL` ✎ | `http://192.168.1.172:8731/v1` | OpenAI-compatible reachability probe; **environment-specific — set it to your model server or `''` to disable** |
| `CLAMS_MAX_DB_SIZE_MB` ✎ | `500` | alert when DB+WAL exceed |
| `CLAMS_EVIDENCE_TAIL_LIMIT` | `200` | session messages fetched per running task for liveness evidence |
| `CLAMS_ORPHAN_SILENCE_S` ✎ | `180` | executor beat silence past which a frozen session marks the task orphaned |

### Misc

| Variable | Default | What it does |
|---|---|---|
| `CLAMS_ROLE` | `planner` | process role for this instance: `planner` \| `executor` \| `api` (compose sets it per service) |

## 4. Variables outside `Settings`

Read directly from the environment, not part of `.env.example` parity:

| Variable | Where | What it does |
|---|---|---|
| `CLAMS_GITHUB_WEBHOOK_SECRET` | api process | HMAC secret for `POST /webhooks/github`. Deployment-env only: never serialized into settings dumps, never logged ([github-webhook-intake.md](github-webhook-intake.md)) |
| `CLAMS_GITHUB_ALLOWED_REPOS` | api process | comma-separated `owner/repo` (or `owner/*`) allowlist for webhook intake, e.g. `massimorofi/clams,massimorofi/claudio` |
| `CLAMS_CLAUDIO_UI_PROBE_URL` | api container (compose) | server-side target of the Agents & Health panel's claudio-ui probe; distinct from `CLAMS_CLAUDIO_UI_URL`, which is the browser-facing link |
| `CLAMS_MIGRATIONS_DIR` | any process | override the directory migrations are loaded from |
| `CLAMS_ADMIN_API_URL` / `CLAMS_ADMIN_DB_PATH` | `clams-admin` TUI | how the admin UI reaches a live deployment — API URL, or direct DB path when the API is unreachable ([clams-admin.md](clams-admin.md)) |
| `CLAUDIO_IMAGE` | compose interpolation | Claudio agent image (`claudio/agent:latest`) |
| `CLAUDIO_EXECUTOR_IMAGE` | compose interpolation | executor agent image (`claudio/agent-exec:latest`) |
| `CLAUDIO_WEB_IMAGE` | compose interpolation | Claudio web UI image (`claudio/web:latest`) |
| `CLAUDIO__*` | `.env.claudio-planner` / `.env.claudio-executor` | nested Claudio agent config (double underscore = YAML path, e.g. `CLAUDIO__LLM__BASE_URL` → `llm.base_url`); only effective for keys the bind-mounted `config/agents/<agent>/config.yaml` leaves unset |

## 5. Runtime-editable settings (no restart)

The keys marked ✎ above (plus `model_server_url`) are the `EDITABLE_SETTINGS`
set: the planner applies them from `runtime_state.settings_overrides` at the
start of every cycle, so changes take effect within one cycle and survive
restarts. Three equivalent ways to change one:

1. **Configuration UI** — web UI → gear → Configuration (the form is generated
   from the same catalog; `GET /api/v1/config` shows effective vs override).
2. **`settings_patch` command** over the API:

   ```bash
   curl -s -X POST http://localhost:1075/api/v1/commands \
     -H "Authorization: Bearer $CLAMS_API_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"kind":"settings_patch","issued_by":"operator",
          "payload":{"settings":{"max_turns":60,"planner_cycle_s":10}}}'
   ```

3. **`clams-admin` TUI** ([clams-admin.md](clams-admin.md)).

Anything not in this set — paths, URLs, tokens, the merge policies,
`CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED` — is env-only: edit `.env` and restart.

## 6. Worked examples

### A. Fresh compose deployment — the minimum `.env`

```bash
cp .env.example .env
# required secrets
printf 'CLAMS_API_TOKEN=%s\n' "$(openssl rand -hex 32)" >> .env
printf 'CLAMS_GITHUB_TOKEN=ghp_...\n' >> .env
# Claudio tokens must mirror config/agents/*/config.yaml server.auth_token
printf 'CLAMS_CLAUDIO_PLANNER_TOKEN=dev-token-change-me\nCLAMS_CLAUDIO_EXECUTOR_TOKEN=dev-token-change-me\n' >> .env
# point the health probe at your model server (or disable it)
printf 'CLAMS_MODEL_SERVER_URL=http://192.168.1.50:8731/v1\n' >> .env
./clamsctl rebuild && ./clamsctl status
```

### B. Turn on the self-improvement postmortem

```bash
# .env — env-only switch, needs a restart
CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED=True
```
```bash
./clamsctl restart
```
From now on every workflow that reaches a terminal state produces proposals on
the Improvements page (existing terminal workflows are not analysed
retroactively). See [self-improvement.md](self-improvement.md).

### C. Native dev mode on non-default ports

```bash
# .env — the defaults already target dockerized Claudio on the host ports
CLAMS_DB_PATH=./data/clams.db
CLAMS_CLAUDIO_PLANNER_URL=http://127.0.0.1:1072
CLAMS_CLAUDIO_EXECUTOR_URL=http://127.0.0.1:1073
CLAMS_WORKTREE_UID=0   # no chown needed when everything runs as you
CLAMS_WORKTREE_GID=0
```
```bash
clams migrate && clams planner & clams executor & clams api
```

### D. One-off override without touching `.env`

```bash
# shell env beats .env for the process you launch
CLAMS_PLANNER_CYCLE_S=2.0 python -m clams planner
```

### E. Per-service override inside compose

```yaml
# docker-compose.yml — service environment beats both .env and x-clams-env
services:
  planner:
    environment:
      CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED: "True"
```

### F. GitHub Enterprise + webhook intake

```bash
CLAMS_GITHUB_API_BASE=https://gh.internal.example.com/api/v3
CLAMS_GITHUB_GRAPHQL_BASE=https://gh.internal.example.com/api/graphql
# deployment env for the api container only — never in .env, never logged
CLAMS_GITHUB_WEBHOOK_SECRET=whsec_...
CLAMS_GITHUB_ALLOWED_REPOS=massimorofi/*
```

### G. Runtime tuning without a restart

```bash
# raise the per-task turn budget now, keep .env as the baseline
curl -s -X POST http://localhost:1075/api/v1/commands \
  -H "Authorization: Bearer $CLAMS_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"settings_patch","issued_by":"operator",
       "payload":{"settings":{"max_turns":80}}}'
```

## See also

- [quickstart.md](quickstart.md) — install flow, addresses & ports, token setup
- [deployment.md](deployment.md) — operational procedures around these limits
- [self-improvement.md](self-improvement.md) — the postmortem switch in detail
- [executors-topology.md](executors-topology.md) — `CLAMS_EXECUTOR_ID` naming
