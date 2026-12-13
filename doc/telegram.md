# Telegram for operators

A short, user-facing guide to the Telegram channel: how to enable it, the
fast slash commands you can type in the chat and exactly what each one
runs, and how to answer a pending executor question from Telegram. The
internals — Clams' connector, its `CLAMS_CLAUDIO_TELEGRAM_*` settings and
the security model — are in [claudio-telegram.md](claudio-telegram.md).

Telegram polling, authorization and delivery live in the separate
**claudio-gateway** service (Claudio's Telegram adapter) that ships in
`docker-compose.yml`. Clams never talks to Telegram itself.

## Enabling the gateway

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its
   token.
2. Give the gateway its TOML config file (allowlists, retry, store —
   see the claudio repo's `claudio-gateway/` docs) and set the two
   secrets in the host `.env` next to `docker-compose.yml`. The
   commented `CLAUDIO_GATEWAY_*` block in `.env.example` lists every
   variable with its default:

   | Variable | Default | Meaning |
   |---|---|---|
   | `CLAUDIO_GATEWAY_TELEGRAM_TOKEN` | empty | bot token from @BotFather; never committed |
   | `CLAUDIO_GATEWAY_CLAUDIO_TOKEN` | empty | bearer token the gateway uses against the Claudio Planner |
   | `CLAUDIO_GATEWAY_CONFIG` | `/etc/claudio-gateway/gateway.toml` | in-container path of the TOML config |
   | `CLAUDIO_GATEWAY_DATA_DIR` | `/var/lib/claudio-gateway` | in-container store and Telegram-offset dir |
   | `CLAUDIO_GATEWAY_CONFIG_FILE` | `./config/claudio-gateway.toml` | host path of the TOML, mounted read-only |
   | `CLAUDIO_GATEWAY_IMAGE` | `claudio-gateway:local` | locally built gateway image |
   | `CLAUDIO_GATEWAY_SRC` | `../claudio` | claudio repo used to build that image |

   The environment overrides the TOML for the two tokens; the chat and
   sender allowlists live in the TOML's `[access]` table.

3. Start the service — or let `clamsctl rebuild` build the image from
   `CLAUDIO_GATEWAY_SRC` and bring the whole stack up:

   ```bash
   docker compose up -d claudio-gateway
   ```

   Every value is interpolated from the host `.env` at compose time. The
   adapter is internal-only — it publishes no port; the operator faces
   Telegram, not the host.

4. On the Clams side, the connector that answers the slash commands and
   pushes questions runs as `clams claudio-telegram`; its own settings and
   boot guards are documented in [claudio-telegram.md](claudio-telegram.md).

Access is deny-by-default: a chat must be listed in the gateway TOML's
`[access]` allowlist, and inside an allowlisted group each sender must
also be listed. Anything not allowlisted is dropped before it reaches
Clams.

## Fast slash commands

These commands are intercepted *before* the planner agent and run a fixed
`clamsctl` command directly — no LLM is involved, so the answers are exact
and immediate. These are all the commands that exist:

| Command | Runs | What you get back |
|---|---|---|
| `/status` | `clamsctl status` | container health plus the planner snapshot (workflow and task counts by status) |
| `/tasks` | `clamsctl monitor` | ready backlog, running/dispatched tasks, recent errors/warnings and a dead-letter sample |
| `/workflows` | `clamsctl status` | the planner snapshot with workflow counts by status |
| `/logs` | `clamsctl logs` | the last 200 log lines of the Compose stack |
| `/help` | nothing — returns the command list | the list above |

Note there is no `clamsctl tasks` or `clamsctl workflows`: `/tasks` and
`/workflows` map to the two read-only reports that do exist (`monitor` and
`status`). `/help` and any unknown slash command (e.g. `/foo`) are answered
with the command list; free text — anything not starting with `/` — goes to
the planner as a normal message. Each command's output is capped,
secret-redacted, and killed if it runs longer than 30 seconds.

## Answering a question from the chat

When a workflow's executor asks a question, the connector pushes it to the
chat configured by `CLAMS_CLAUDIO_TELEGRAM_QUESTION_CHAT_ID`: the question text with its options
rendered as numbered choices, plus matching inline buttons:

```
Question (#12, task a1b2c3, attempt 1)

Which migration should the task apply?

1. migrate_users
2. migrate_orders

Reply with the number (1-2) or the exact option text.
```

To answer, reply in that chat with the option's **number** or its **exact
text** (case-insensitive), or tap the option's button. The reply is matched
against the most recent open question; a match is recorded as an answer
through Clams' sanctioned command intake, the planner applies it, and the
workflow resumes. The chat confirms: *"Answer recorded for question #12:
migrate_users. The workflow will resume."*

A reply that matches no option is rejected with the valid options listed,
and the question stays open. An answer for a question that is unknown,
already answered, expired or cancelled creates nothing, and an answer
longer than 4096 characters is rejected rather than truncated.

## The existing UI keeps working

Telegram is an additional surface, not a replacement: every question can
still be opened and answered from the Clams UI exactly as before, and the
slash commands are read-only shortcuts, not a new way to change state.
Whoever answers a question first — in the chat or in the UI — resolves it
for both; a late answer from the other surface is rejected as already
answered, never applied twice.
