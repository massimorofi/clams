# Telegram Bot API transport: running the gateway as a distinct bot identity

By default the gateway logs in as a **user account** over MTProto
(`CLAMS_TELEGRAM_TRANSPORT=telethon`, the default when unset): it reads and
writes inside your own account — typically the Saved Messages self-chat.
The alternative transport runs the gateway as a **separate bot identity**
over the HTTP Bot API: `CLAMS_TELEGRAM_TRANSPORT=botapi`.

Selection happens at gateway startup in `build_transport()`
(`src/clams/telegram/gateway.py`): `telethon` (or unset) builds the
Telethon user transport, `botapi` builds
`src/clams/telegram/botapi_transport.py`. The implementation lives behind
the same `TelegramTransport` interface, so routing, retry/backoff, DLQ and
supervisor behaviour are identical either way.

## Configuration (BotFather token)

Create the bot with **@BotFather** on Telegram (`/newbot`), copy the token
it issues, and set in `.env`:

```dotenv
CLAMS_TELEGRAM_ENABLED=true
CLAMS_TELEGRAM_TRANSPORT=botapi
CLAMS_TELEGRAM_BOT_TOKEN=123456789:AA...your-BotFather-token
CLAMS_TELEGRAM_ALLOWED_USER_IDS=111111111,222222222
```

The bot token is the **only** credential this transport needs: the MTProto
triple (`CLAMS_TELEGRAM_API_ID` / `CLAMS_TELEGRAM_API_HASH` /
`CLAMS_TELEGRAM_SESSION`) and the interactive login
(`scripts/telegram_login.py`) are not used. The boot guard enforces the
mirror rule — enabling the gateway with `botapi` and no token fails fast
at startup, and the token is never echoed to logs or status output.

In the Docker stack the `telegram-gateway` service passes
`CLAMS_TELEGRAM_TRANSPORT` and `CLAMS_TELEGRAM_BOT_TOKEN` through from
`.env` (see the note in `docker-compose.yml`); nothing is baked into the
image.

## Per-sender allowlist

`CLAMS_TELEGRAM_ALLOWED_USER_IDS` is a comma-separated list of numeric
Telegram **user ids** permitted to talk to the bot. Anyone may discover and
message the bot, so this is the admission gate:

- updates from a listed sender are routed to the core like any inbound
  message;
- updates from anyone else are still acknowledged — the `getUpdates`
  offset advances past them so they are never re-delivered — but they are
  never routed;
- an empty allowlist means "no per-sender restriction"; the chat-level
  policy (`CLAMS_TELEGRAM_ALLOWED_CHAT_IDS` / `CLAMS_TELEGRAM_DENY_UNLISTED`)
  still applies on top.

You can find a user's numeric id by messaging the bot once and reading the
`sender` field of the rejected/accepted inbound envelope, or via any
`@userinfobot`-style lookup.

## Why no Saved Messages echo workaround is needed

The user-session transport reads your own account's message stream, so
**the gateway's own replies appear as inbound messages** — in the Saved
Messages self-chat they even share the sender with the operator's
commands. That forced the Telethon transport to grow echo defenses: a
per-chat sent-message-id set plus a seed cursor so a restart never replays
old chats (see `src/clams/telegram/telethon_transport.py`).

The Bot API has no such problem by construction: `getUpdates` **never
delivers the bot's own messages**. Outbound `sendMessage` calls cannot loop
back as inbound traffic, so there is nothing to filter — no sent-id
tracking, no echo guard, no self-chat required. Inbound traffic is always
someone else talking to the bot.

## Trade-offs

| | telethon (user) | botapi (bot) |
|---|---|---|
| Identity | your own account | a distinct bot anyone can find |
| Credential | api_id / api_hash / session + interactive login | BotFather token only |
| Echo risk | own replies come back inbound — guarded by sent-id tracking | none — own messages are never delivered |
| Admission | chat allowlist | chat allowlist + per-sender user-id allowlist |
| History on restart | seed cursor skips pre-existing messages | offset starts at 0; Telegram keeps only recent unacknowledged updates |
