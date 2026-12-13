# Claudio Telegram channel

The operator's Telegram chat is served by the separate **claudio-gateway**
service — Claudio's maintained Telegram adapter. That service owns
Telegram polling, authorization, update receipts, conversation bindings
and outbound delivery. Clams never talks to Telegram itself.

Clams' side is a thin connector:
[`src/clams/channels/claudio_telegram.py`](../src/clams/channels/claudio_telegram.py),
registered in the channel registry
([`src/clams/channels/__init__.py`](../src/clams/channels/__init__.py))
under the name `claudio-telegram` and run by the `clams claudio-telegram`
subcommand. It replaces Clams' deleted bespoke channel: the flows that
used to run through the removed Clams-owned poller now route through the
Claudio channel instead.

```
authorized Telegram user
        |  Telegram Bot API
        v
claudio-gateway service  <--->  Claudio Planner
        ^                          |
        | question pushes          | read-only Clams API (operational answers)
        |                          v
`clams claudio-telegram`     Clams command intake  ->  planner (sole writer)
```

## Configuration

Every key maps to an env var with the prefix `CLAMS_CLAUDIO_TELEGRAM_`.
Like the deleted channel's keys, these are deliberately *not* part of the
core `Settings` / `.env.example` parity contract: the connector may run
in its own process. Defaults are safe — disabled, deny-by-default, no
secrets checked in.

| Variable | Default | Group | Meaning |
|---|---|---|---|
| `ENABLED` | `false` | credentials | master switch; off means the connector exits 0 touching nothing |
| `ADAPTER_URL` | `` | credentials | base URL of the claudio-gateway service |
| `ADAPTER_TOKEN` | `` | credentials | bearer token Clams uses to reach it (secret) |
| `CLAMS_API_URL` | `` | credentials | Clams API base the Planner grounds operational answers in |
| `CLAMS_API_TOKEN` | `` | credentials | least-privilege **read-only** Clams credential (secret) |
| `ALLOWED_CHAT_IDS` | `` | targets | comma-separated chat allowlist |
| `ALLOWED_USER_IDS` | `` | targets | per-sender allowlist; senders must be listed even inside a listed group |
| `DENY_UNLISTED` | `true` | targets | with an empty allowlist, admit nothing |
| `QUESTION_CHAT_ID` | `0` | targets | chat that receives executor-question pushes (`0` = off) |
| `MONITOR_ENABLED` | `true` | monitoring | run the health probe in the connector loop |
| `POLL_INTERVAL_S` | `5` | monitoring | seconds between poll+deliver cycles |
| `HEALTH_INTERVAL_S` | `30` | monitoring | seconds between health probes of the service |
| `MAX_CONSECUTIVE_ERRORS` | `5` | monitoring | consecutive faults after which the connector reports degraded |
| `QUESTION_PUSH_ENABLED` | `true` | question-answering | push open executor questions to `QUESTION_CHAT_ID` |
| `ANSWER_EXPIRY_S` | `86400` | question-answering | accept an answer only while the question is open and younger than this |
| `CONFIRM_REQUIRED` | `true` | question-answering | state-changing actions require an explicit in-chat confirmation first |
| `MAX_ANSWER_LENGTH` | `4096` | question-answering | answers longer than this are rejected, never truncated |

`boot_guard()` fails fast when the channel is enabled but unusable (no
`ADAPTER_URL`, no `ADAPTER_TOKEN`, question push on with no
`QUESTION_CHAT_ID`, malformed allowlists). Errors name the missing
variable only — never a secret value.

## Access control

Deny by default. A chat is admitted only if listed in `ALLOWED_CHAT_IDS`
(or the allowlist is empty and `DENY_UNLISTED=false`), and a sender is
admitted only if `ALLOWED_USER_IDS` is empty or lists them — even inside
an allowlisted group. Authorization happens in the claudio-gateway
service before anything reaches the Planner; unauthorized updates are
never forwarded and never reveal Clams data.

## Monitoring

`clams claudio-telegram` runs the connector loop: a health probe of the
claudio-gateway service plus a push of open executor questions, every
`POLL_INTERVAL_S`. `clams claudio-telegram --once` runs a single cycle and
exits — the shape a container healthcheck uses. After
`MAX_CONSECUTIVE_ERRORS` consecutive transport faults the connector
reports `degraded` (delivery is at-least-once; an ambiguous send may
duplicate).

## Question and answer flow

- Open executor questions are pushed to `QUESTION_CHAT_ID` with their
  options, so the operator sees what is waiting.
- An operator answer is queued as an `answer` command through the
  sanctioned command intake (`INSERT INTO commands`); the Clams planner —
  the sole domain-state writer — validates and applies it. The connector
  never writes domain tables.
- An answer for a question that is unknown, already answered/expired/
  cancelled, outside `ANSWER_EXPIRY_S`, or an out-of-range option number
  creates **no** command.
- A retried confirmation carrying the same idempotency key returns the
  original command instead of creating a duplicate.

## Security notes

- Secrets (`ADAPTER_TOKEN`, `CLAMS_API_TOKEN`) live only in the deployment
  environment. `redacted()` and `describe()` mask them; they never reach
  logs, status output or serialization.
- The read-only boundary on `CLAMS_API_TOKEN` must be enforced server-side
  (a dedicated least-privilege credential or read-only facade), not just
  by prompt instructions.
- Exactly one service may poll a given Telegram bot token: when the
  claudio-gateway service is enabled, no Clams-owned poller may run
  against the same token.

## Running the tests

```bash
bash scripts/test_claudio_telegram.sh
```

Runs `tests/unit/test_claudio_telegram_channel.py` under pytest: the
channel registers, its configuration parses, and the question flows route
through the command intake. The suite is offline — the HTTP client, clock
and sleeper are injectable seams.
