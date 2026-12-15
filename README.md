# Clams — Planner–Executor orchestrator for Claudio
![image](frontend/public/Clams_logo.jpeg) 

Clams turns GitHub Issues / Projects V2 boards into a durable work queue and
drives two Claudio agent backends — a **Planner** (plan generation) and an
**Executor** (headless task work in isolated git worktrees). Clams' Python
planner validates plans and makes workflow review decisions from task state and
evidence; its Python executor-runner coordinates agent execution. A web UI
provides supervision. One SQLite DB, two Redis work/event streams, and an
auxiliary dead-letter stream.

The authoritative design spec lives in
[massimorofi/clams#130](https://github.com/massimorofi/clams/issues/130)
(CLAMS v2 Super Plan); the backup of the pre-refactor code is tagged
`CLAMS_0_0_1_old`.

## Documentation

Full catalogue (one row per document, with the package or migration it
documents): [doc/index.md](doc/index.md).

| Doc | Contents |
|---|---|
| [Quickstart](doc/quickstart.md) | Install, `.env` configuration, ports & addresses, **token setup incl. the UI**, first run |
| [clamsctl reference](doc/clamsctl.md) | Every operator command and its parameters, the in-container `clams` CLI, control commands via the API |
| [System architecture](doc/system_architecture.md) | Current Compose topology, container roles, executor layers, communication paths, and persistent volumes |
| [Deployment & state machines](doc/deployment.md) | Docker topology, services, volumes, healthchecks, scaling, **workflow & task state machines**, leases, watchdog, worktree + merged task branch cleanup, operations |
| [Workflow status lifecycle](doc/workflow-statuses.md) | The workflow status vocabulary and state machine: `needs_landing`/`landed`/`done`, operator commands, and what "terminal" really means |
| [GitHub setup](doc/github.md) | Token/credential scopes, Projects V2 kanban board setup, intake gestures, projection rules, pushed task branches and merged task branch deletion |
| [Workflow recovery runbook](doc/workflow-recovery.md) | Recovering a blocked/failed workflow with one `recover` command: orphan + stale-success sweeps, replan from the last successful step, idempotency & audit trail |
| [Workflow memory](doc/workflow-memory.md) | Two-tier workflow context, `per_task`/`per_workflow` sessions and workspaces, budget accounting and project memory |
| [Environment variables](doc/environment-variables.md) | Complete `CLAMS_*` reference, precedence layers, runtime-editable settings and worked `.env` examples |
| [clams-admin](doc/clams-admin.md) | Terminal UI for live configuration, plus the greenfield deployment generator and its decisions |
| [Executor topology](doc/executors-topology.md) | `<agent>.<runner>` naming, how runners share an agent, and the sequential-workflow concurrency rule |
| [GitHub webhook intake](doc/github-webhook-intake.md) | Signed `POST /webhooks/github` deliveries: authentication, ledger row, command enqueue, replay semantics |
| [GitHub feedback route](doc/github-feedback-route.md) | How the planner consumes GitHub events, correlates PR heads and routes check/feedback outcomes |
| [Replan & supersede](doc/replan-supersede.md) | How a replan cancels superseded failed tasks so they stop poisoning the workflow outcome |
| [Skill lifecycle](doc/skill-lifecycle.md) | Propose → evaluate → approve → activate → rollback, and the `clams skills` CLI |
| [Worker progress & handoffs](doc/worker-progress-handoffs.md) | Append-only worker progress, stale-attempt fencing, operator handoffs and question/answer flow |
| [Self-improvement](doc/self-improvement.md) | Terminal-workflow analysis → improvement proposals → review/filing, plus learnings ingestion |
| [Post-mortem](doc/postmortem.md) | Read-only `clams postmortem` JSON evidence report for terminal workflows (schema 1.3.0) |
| [Issue #201 root cause](doc/issue-201-root-cause.md) | Why a workflow could close an issue without fix evidence, and the completion-time fix-verification gate |
| [Telegram guide](doc/telegram.md) | User-facing: enabling the claudio-gateway service with the `TELEGRAM_*` variables, the fast in-chat slash commands and what each one runs, answering questions from the chat |
| [Claudio Telegram channel](doc/claudio-telegram.md) | Operator chat via the claudio-gateway service: `CLAMS_CLAUDIO_TELEGRAM_*` configuration, monitoring, and the executor question/answer flow |

When a landing's conflict set mixes source files with the documentation that
describes them, conflict resolution flags the affected docs and surfaces a
**Docs re-verification** step - in the `clams-admin` preview and the configure
wizard's Review step - so merged docs match the resolved code. Source-only or
docs-only conflict sets emit no such step.

## Architecture at a glance

```mermaid
flowchart LR
    GH[GitHub Issues +<br/>Projects V2 board]
    subgraph CLAMS[Clams stack - docker compose]
        P[PLANNER<br/>singleton, only DB writer<br/>intake · plan · dispatch ·<br/>review · reaper · watchdog · outbox]
        E[EXECUTOR-RUNNER<br/>stateless 1..N<br/>worktree · evidence gate]
        A[API :8200<br/>REST + SSE + SPA]
        DB[(SQLite WAL<br/>clams-db volume)]
        R[(Redis 7 AOF<br/>clams:tasks · clams:events)]
        CP[ Claudio-P<br/>:8100 planning]
        CE[ Claudio-E<br/>:8100 execution]
    end
    B[Browser UI]
    GH <-->|poll + outbox relay| P
    P <--> DB
    P -->|XADD tasks| R
    R -->|XREADGROUP| E
    E -->|XADD events| R
    A -->|read-only SQL + command/webhook intake| DB
    B --> A
    P <-->|HTTP /api/v1/chat| CP
    E <-->|HTTP /api/v1/chat| CE
```

Five invariants (enforced and tested):

1. **Single writer** — only the planner mutates workflow/task domain state; the
   API reads state and queues commands (including validated webhook deliveries).
2. **DB is truth, queues are transport** — losing Redis loses no work.
3. **Every side-effect via outbox** — no GitHub call or XADD inside a business
   transaction.
4. **Evidence beats claims** — task success = deterministic gate pass
   (`run:` commands exit 0, ≥1 commit, scope respected, clean tree), never
   model text.
5. **Work is bounded** — attempts, agent turns, replans, plan size, outbox
   retries, and LLM calls per cycle have configured bounds.

## Quick start (short version)

```bash
git clone https://github.com/massimorofi/clams && cd clams
cp .env.example .env                 # then set the tokens (see Quickstart doc!)
cp .env.claudio.example .env.claudio-planner
cp .env.claudio.example .env.claudio-executor
./clamsctl rebuild && ./clamsctl status
# UI: http://localhost:1075  (paste the API token via the gear icon)
```

Full walkthrough with token generation and verification: [doc/quickstart.md](doc/quickstart.md).

## Tests

```bash
make test                    # unit + contract + integration + chaos (no network)
make test-redis              # same, with CLAMS_REDIS_URL at a local Redis — the
                             # two `redis`-marked tests need it (and the `redis` pkg)
make test-live               # contract tests against a live claudio/agent on :1072
cd frontend && npm run build # SPA typecheck + bundle
cd frontend && CLAMS_API_TOKEN=… npx playwright test   # live SPA smoke suite
```

## Layout

```
clamsctl · docker-compose.yml · Dockerfile · pyproject.toml · .env.example
config/
  clams.yaml               projects, limits, agent wiring
  agents/planner/          Claudio-P config dir (bind-mounted over its image config)
  agents/executor/         Claudio-E config dir (approval_mode off, /work root)
  clams-gitconfig          git config (credential helper) for task-branch pushes
migrations/                schema SQL 001_init … 029_improvement_content_hash
src/clams/
  config.py contracts.py commands.py bus.py outbox.py claudio_client.py prompts.py
  cli/       console entry point (parser + command bodies)
  db/        conn + repositories (single-writer SQLite)
  context/   workflow session/context layer (providers, capsule, events)
  github/    client · intake · projection · webhooks
  planner/   loop · plan · dispatch · review · reaper · commands · watchdog
  executor/  runner · worktree · evidence · scope
  api/       app · sse · auth · context_api
frontend/    Vite + React + TS + Tailwind + TanStack Query · e2e/ Playwright
scripts/     gen_env_example.py (.env.example parity) · docs_check.sh (doc link & index checker)
docker/      claudio-exec/Dockerfile (executor agent image with pytest)
tests/       unit · contract · integration · chaos
doc/        index · quickstart · clamsctl · deployment · github ·
             system_architecture · workflow-recovery · workflow-memory ·
             clams-admin · executors-topology · feature docs · archive
```
