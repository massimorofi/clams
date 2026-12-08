# Telegram gateway

The Telegram gateway (`src/clams/telegram/`) is an **optional** adapter that
bridges a Telegram *user* account (MTProto-style credentials: `api_id`,
`api_hash`, `session`) with the Clams core. Inbound messages from allowed
chats are routed into the core (an injected sink and/or a Redis stream);
outbound messages from the core are chunked, sent to Telegram with
retry/backoff, and dead-lettered on persistent failure. The gateway is
transport-agnostic: a real MTProto client (e.g. Telethon) implements the
abstract `TelegramTransport`, while tests use the offline
`InMemoryTransport`.

Configuration lives in `clams.telegram.config.TelegramSettings`, a
pydantic-settings surface deliberately **separate** from the core
`clams.config.Settings`: the gateway may run in its own process, and keeping
its keys out of `Settings` preserves the `.env.example` parity contract
(`tests/unit/test_env_parity.py`). Every field maps to an environment
variable named `CLAMS_TELEGRAM_<FIELD_UPPER>`, read from the process
environment or the repo-root `.env` (same file rules as
[environment-variables.md](environment-variables.md)).

A step-by-step setup walkthrough lives in the README:
[Tutorial: connect your Telegram account](../README.md#tutorial-connect-your-telegram-account).

## 1. Configuration keys

| Key (field) | Environment variable | Type | Default | Meaning |
|---|---|---|---|---|
| `enabled` | `CLAMS_TELEGRAM_ENABLED` | bool | `false` | Master switch. Off (default) means nothing in Clams talks to Telegram. |
| `api_id` | `CLAMS_TELEGRAM_API_ID` | int | `0` | Numeric MTProto app id from <https://my.telegram.org/apps>. Must be positive when enabled. |
| `api_hash` | `CLAMS_TELEGRAM_API_HASH` | str | `""` | Hex MTProto app hash. **Secret** — required when enabled, never logged. |
| `session` | `CLAMS_TELEGRAM_SESSION` | str | `""` | Path to the MTProto session file (or an opaque session string). **Secret** — required when enabled. |
| `phone` | `CLAMS_TELEGRAM_PHONE` | str | `""` | Phone number of the user account, for interactive login flows. |
| `allowed_chat_ids` | `CLAMS_TELEGRAM_ALLOWED_CHAT_IDS` | str | `""` | Comma-separated numeric chat ids allowed to talk to Clams. Empty defers to `deny_unlisted`. |
| `deny_unlisted` | `CLAMS_TELEGRAM_DENY_UNLISTED` | bool | `true` | Secure default: with an empty allowlist nothing is admitted. Set `false` only for open/dev deployments. |
| `max_message_length` | `CLAMS_TELEGRAM_MAX_MESSAGE_LENGTH` | int | `4096` | Outbound chunk size; validated to `1..4096` (Telegram's hard per-message limit). |
| `poll_limit` | `CLAMS_TELEGRAM_POLL_LIMIT` | int | `50` | Maximum updates fetched per poll; validated to `1..200`. |
| `poll_interval_s` | `CLAMS_TELEGRAM_POLL_INTERVAL_S` | int | `5` | Seconds the supervisor sleeps between poll+deliver cycles; must be ≥ 1. |
| `max_send_attempts` | `CLAMS_TELEGRAM_MAX_SEND_ATTEMPTS` | int | `3` | Outbound delivery attempts before the message is dead-lettered; must be ≥ 1. |
| `backoff_base_s` | `CLAMS_TELEGRAM_BACKOFF_BASE_S` | int | `2` | Backoff base (seconds) between retries of a failing outbound message; must be ≥ 0. |
| `max_consecutive_errors` | `CLAMS_TELEGRAM_MAX_CONSECUTIVE_ERRORS` | int | `5` | Consecutive transport failures after which the gateway degrades and disconnects; must be ≥ 1. |
| `inbound_stream` | `CLAMS_TELEGRAM_INBOUND_STREAM` | str | `clams:telegram:inbound` | Redis stream inbound messages are published to (JSON envelope `{"type": "telegram.inbound", "message": {...}}`). |
| `outbound_stream` | `CLAMS_TELEGRAM_OUTBOUND_STREAM` | str | `clams:telegram:outbound` | Redis stream the gateway consumes core→Telegram messages from. |
| `dlq_stream` | `CLAMS_TELEGRAM_DLQ_STREAM` | str | `clams:dlq` | Dead-letter stream for poison payloads and exhausted outbound sends. |
| `stream_group` | `CLAMS_TELEGRAM_STREAM_GROUP` | str | `telegram` | Consumer group on the outbound stream, created at gateway construction. |
| `consumer` | `CLAMS_TELEGRAM_CONSUMER` | str | `telegram-gateway` | Consumer name used when reading the outbound stream. |

The authoritative field list is `TelegramSettings.model_fields` in
`src/clams/telegram/config.py`; `tests/unit/test_telegram_docs_consistency.py`
fails if the README tutorial or this page drifts from it.

## 2. Boot guard

`TelegramSettings.boot_guard()` runs when a `TelegramGateway` is constructed
and fails fast when the gateway is enabled but unusable:

- `CLAMS_TELEGRAM_API_ID` must be a positive int;
- `CLAMS_TELEGRAM_API_HASH` must be non-empty;
- `CLAMS_TELEGRAM_SESSION` must be non-empty;
- `CLAMS_TELEGRAM_ALLOWED_CHAT_IDS` must parse as a comma-separated list of
  numeric chat ids.

Violations raise `TelegramConfigError`. Error messages name only the missing
variable — never its value. When `enabled` is false the guard is a no-op.

## 3. Secrets

`api_hash` and `session` are listed in `SECRET_FIELDS` and must never appear
in logs or serialized state. Use `TelegramSettings.redacted()` for anything
printable: secret values are replaced with `***`. `is_secret_field(name)`
exposes the classification.

## 4. Behavior

### Inbound (Telegram → core)

`route_inbound()` applies admission control before delivery:

1. the gateway must be in the `connected` state (otherwise `TelegramError`);
2. `is_allowed(chat_id)` — a non-empty allowlist admits only listed chats;
   an empty allowlist admits everything only when `deny_unlisted` is false;
   rejected messages increment `inbound_rejected`;
3. whitespace-only text is ignored (`inbound_ignored`);
4. accepted messages go to the core sink (`core.handle_inbound(msg)` or a
   callable core) and, when a bus is wired, are published to
   `inbound_stream`.

`poll_inbound()` fetches up to `poll_limit` updates and routes each;
transport errors degrade the gateway instead of propagating, so the caller's
loop stays alive.

### Outbound (core → Telegram)

With a bus, messages are read from `outbound_stream` under consumer group
`stream_group` (pending entries are replayed first); without one, they come
from the internal queue filled by `enqueue_outbound()`. Each message is
split by `chunk_message()` into chunks of at most `max_message_length`
(newline boundaries preferred, oversized lines hard-split) and sent via the
transport.

Delivery follows the same at-least-once + DLQ discipline as the core outbox:

- success → the stream entry is acked;
- transient failure → retried up to `max_send_attempts` times with linear
  backoff of `backoff_base_s × attempts` seconds;
- attempts exhausted, or a poison payload (bad JSON / missing fields) → the
  payload is pushed to `dlq_stream` and acked, so the stream never stalls.

### States and error handling

Gateway states: `disconnected`, `connected`, `unauthorized`, `degraded`.

- Auth failure at `connect()` → `unauthorized`; never retried blindly.
- Transient transport errors increment a consecutive-error counter; past
  `max_consecutive_errors` the gateway becomes `degraded` and disconnects.
  A later `connect()` recovers it and resets the counter.
- `run_once()` performs one poll + deliver cycle (what a supervisor loop
  calls); `status()` returns counters (delivered/rejected/ignored inbound,
  sent/failed/queued outbound, consecutive errors, dead letters).

## 5. Running the gateway

The supervisor process is `clams telegram` (same entrypoint as `planner` /
`executor` / `api`). It builds the production wiring — settings, Redis bus,
the Telethon transport (`src/clams/telegram/telethon_transport.py`) and the
routing gateway — then loops `run_once()` every `poll_interval_s` seconds.
Exit codes: `0` disabled or clean stop (SIGTERM/SIGINT), `2` boot-guard
failure, `3` parked on auth failure (the session must be re-created with an
interactive login — `scripts/telegram_login.py`; the transport itself never
prompts).

In the Docker stack the gateway is the `telegram-gateway` service,
profile-gated so a stack without Telegram never starts it:

```dotenv
COMPOSE_PROFILES=telegram   # in .env — starts the telegram-gateway service
```

It mounts `./data/telegram` at the container WORKDIR so a repo-relative
`CLAMS_TELEGRAM_SESSION` resolves inside the container unchanged.

The transport is selected from config at gateway startup: the default is
the Telethon user session described above; a distinct bot identity over
the HTTP Bot API is configured in
[telegram-botapi.md](telegram-botapi.md).

### Inbound consumer (`clams telegram-consumer`)

The companion process (`src/clams/telegram/consumer.py`) closes the loop on
the core side: it consumes `clams:telegram:inbound` (group `telegram-core`),
interprets slash commands, and publishes replies to
`clams:telegram:outbound` for the gateway to deliver back to Telegram.

| Command | Effect |
|---|---|
| `/help` | list the commands |
| `/status` | planner heartbeat age, scheduling flag, workflow counts |
| `/workflows` | active workflows (id, status, goal) |
| `/replan <workflow_id>` | queue a replan — same `INSERT INTO commands` path as the UI; planner applies it |
| `/cancel <workflow_id>` | queue a cancel of a non-terminal workflow (stops its unfinished tasks) |
| `/logs <workflow_id>` | last 15 timeline events of the workflow and its tasks |
| `/questions` | open executor questions awaiting an answer (id, task, question, numbered options) |
| `/answer <question_id> <n\|free text>` | answer an open question by option number or free text — queues an `answer` command the planner applies to resume the task |
| `/pause` / `/resume` | queue scheduling pause/resume |

`/answer` is race-safe: before queueing anything it re-checks the question's
status, so a question that is no longer `open` (already answered, expired or
cancelled — e.g. in the UI between `/questions` and `/answer`) gets a clear
error reply naming its current status and **no state change**: no command is
queued and no answer is recorded. An option number outside `1..len(options)`
is likewise rejected with the valid range, leaving the question open.

The consumer's only database write is `INSERT INTO commands` (the sanctioned
API write path); everything else is read-only. Poison payloads are
dead-lettered to `dlq_stream`. In the Docker stack it is the
`telegram-consumer` service, under the same `telegram` profile, sharing the
rw `clams-db` volume with the API.

## 6. Minimal example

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

With these settings the gateway admits only chat `111111111`, publishes its
inbound messages to `clams:telegram:inbound`, consumes replies from
`clams:telegram:outbound` as consumer `telegram-gateway` in group
`telegram`, and dead-letters to `clams:dlq`.
