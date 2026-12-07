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
documents): [docs/index.md](docs/index.md).

| Doc | Contents |
|---|---|
| [Quickstart](docs/quickstart.md) | Install, `.env` configuration, ports & addresses, **token setup incl. the UI**, first run |
| [clamsctl reference](docs/clamsctl.md) | Every operator command and its parameters, the in-container `clams` CLI, control commands via the API |
| [System architecture](docs/system_architecture.md) | Current Compose topology, container roles, executor layers, communication paths, and persistent volumes |
| [Deployment & state machines](docs/deployment.md) | Docker topology, services, volumes, healthchecks, scaling, **workflow & task state machines**, leases, watchdog, worktree + merged task branch cleanup, operations |
| [GitHub setup](docs/github.md) | Token/credential scopes, Projects V2 kanban board setup, intake gestures, projection rules, pushed task branches and merged task branch deletion |
| [Workflow recovery runbook](docs/workflow-recovery.md) | Recovering a blocked/failed workflow with one `recover` command: orphan + stale-success sweeps, replan from the last successful step, idempotency & audit trail |
| [Workflow memory](docs/workflow-memory.md) | Two-tier workflow context, `per_task`/`per_workflow` sessions and workspaces, budget accounting and project memory |
| [Telegram gateway](docs/telegram-gateway.md) | Optional Telegram user gateway: `CLAMS_TELEGRAM_*` configuration keys, environment variables, boot guards, routing behavior, retry/backoff/DLQ policy |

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

Full walkthrough with token generation and verification: [docs/quickstart.md](docs/quickstart.md).

## Tutorial: connect your Telegram account

The optional [Telegram gateway](docs/telegram-gateway.md) bridges a Telegram
*user* account (MTProto-style credentials) with the Clams core: inbound
messages from allowed chats are routed into the core, and core replies are
delivered back to Telegram with chunking, retry/backoff and dead-lettering.
Every key below is read by `src/clams/telegram/config.py` from the process
environment or the repo-root `.env`, always with the `CLAMS_TELEGRAM_`
prefix.

1. **Get API credentials.** Open <https://my.telegram.org/apps>, sign in with
   your Telegram phone number, create an application and note the numeric
   `CLAMS_TELEGRAM_API_ID` and the hex `CLAMS_TELEGRAM_API_HASH` it gives
   you (the values go into the env vars of those names).
2. **Create a session.** Log in once with a MTProto client (e.g. Telethon)
   using your phone number — `CLAMS_TELEGRAM_PHONE` — and the credentials
   from step 1; the client writes a session file. Point
   `CLAMS_TELEGRAM_SESSION` at that file path (or paste the session string).
   The session is a secret: never commit it, and it is never logged.
3. **Turn the gateway on.** Set `CLAMS_TELEGRAM_ENABLED=true`. With the flag
   off (the default) nothing in Clams talks to Telegram.
4. **Lock down who may talk to Clams.** Put your own numeric chat id in
   `CLAMS_TELEGRAM_ALLOWED_CHAT_IDS` (comma-separated list) and keep
   `CLAMS_TELEGRAM_DENY_UNLISTED=true` — the secure default that rejects
   every chat absent from the allowlist.
5. **Tune the message limits (optional).** `CLAMS_TELEGRAM_MAX_MESSAGE_LENGTH`
   (1–4096, default 4096) is the chunk size long replies are split into,
   `CLAMS_TELEGRAM_POLL_LIMIT` (1–200, default 50) caps updates per poll,
   `CLAMS_TELEGRAM_MAX_SEND_ATTEMPTS` (≥ 1, default 3) and
   `CLAMS_TELEGRAM_BACKOFF_BASE_S` (≥ 0, default 2) drive retry and backoff
   of a failing outbound message, and `CLAMS_TELEGRAM_MAX_CONSECUTIVE_ERRORS`
   (≥ 1, default 5) is how many transport failures in a row degrade the
   gateway before it disconnects, and `CLAMS_TELEGRAM_POLL_INTERVAL_S`
   (≥ 1, default 5) is the pause in seconds between poll cycles.
6. **Point the gateway at the Clams bus (optional).** The defaults are
   usually right: `CLAMS_TELEGRAM_INBOUND_STREAM=clams:telegram:inbound`,
   `CLAMS_TELEGRAM_OUTBOUND_STREAM=clams:telegram:outbound`,
   `CLAMS_TELEGRAM_DLQ_STREAM=clams:dlq`,
   `CLAMS_TELEGRAM_STREAM_GROUP=telegram`,
   `CLAMS_TELEGRAM_CONSUMER=telegram-gateway`.
7. **Start and verify.** The gateway runs as the profile-gated
   `telegram-gateway` service: add `COMPOSE_PROFILES=telegram` to `.env` and
   restart the stack (`./clamsctl rebuild && ./clamsctl start`), or run
   `clams telegram` directly. It fails fast at boot if it is enabled but
   `CLAMS_TELEGRAM_API_ID`, `CLAMS_TELEGRAM_API_HASH` or
   `CLAMS_TELEGRAM_SESSION` is missing. Then send a message from an allowed
   chat and watch it reach the `clams:telegram:inbound` stream. The
   companion `telegram-consumer` service (same profile) answers slash
   commands from that stream — `/status`, `/workflows`, `/replan <id>`,
   `/pause`, `/resume` — and replies arrive back in the chat.

Minimal `.env` block:

```dotenv
CLAMS_TELEGRAM_ENABLED=true
CLAMS_TELEGRAM_API_ID=1234567
CLAMS_TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
CLAMS_TELEGRAM_SESSION=/data/telegram/clams.session
CLAMS_TELEGRAM_PHONE=+15550101234
CLAMS_TELEGRAM_ALLOWED_CHAT_IDS=111111111
CLAMS_TELEGRAM_DENY_UNLISTED=true
COMPOSE_PROFILES=telegram
```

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
migrations/                schema SQL 001_init … 023_commands_integrate_kind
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
scripts/     gen_env_example.py (.env.example parity)
docker/      claudio-exec/Dockerfile (executor agent image with pytest)
tests/       unit · contract · integration · chaos
docs/        index · quickstart · clamsctl · deployment · github ·
             system_architecture · workflow-recovery · workflow-memory ·
             clams-admin · executors-topology · feature docs · archive
```
