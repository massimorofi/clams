"""Bot API transport: the HTTP implementation of TelegramTransport.

Talks to the Telegram Bot API (``https://api.telegram.org/bot<token>/<method>``)
over plain HTTPS: long-poll ``getUpdates`` driven by a local offset cursor
(no webhook is ever registered) and ``sendMessage`` POSTs for outbound
traffic.

The HTTP client is injectable so unit tests run fully offline; the default
client is a lazily-imported ``httpx.Client`` (httpx is already a core
dependency). The surface used here is the small subset httpx offers:
``post(url, json=..., timeout=...)`` returning an object with ``status_code``
and ``json()``.

Echo model: unlike the MTProto user transport, the Bot API never delivers the
bot's own messages through ``getUpdates``, so no sent-message-id tracking is
required — inbound traffic is always someone else talking to the bot.

Access control: ``CLAMS_TELEGRAM_ALLOWED_USER_IDS`` is a per-sender allowlist
checked against ``update.message.from.id``. Updates from anyone else are
still acknowledged (the offset advances past them so they are never
re-delivered) but are never routed to the core.

Secrets: the bot token is part of every request URL and must never be logged
or echoed in an error message — failures name only the API method.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from .config import TelegramSettings
from .transport import (
    InboundMessage,
    TelegramAuthError,
    TelegramTransport,
    TelegramTransportError,
)

log = logging.getLogger("clams.telegram")

#: Bot API root; the token is appended per request as ``/bot<token>/<method>``.
DEFAULT_BASE_URL = "https://api.telegram.org"
#: seconds ``getUpdates`` blocks server-side waiting for new updates
#: (the Bot API caps this at 50).
DEFAULT_LONG_POLL_TIMEOUT_S = 25
#: per-request HTTP budget, kept above the long-poll window
REQUEST_TIMEOUT_S = 60.0
#: Bot API error codes meaning "the token is wrong or the bot was kicked"
AUTH_ERROR_CODES = (401, 403)


def _default_client_factory():
    import httpx  # lazy: keeps the module importable without the dependency
    return httpx.Client(timeout=REQUEST_TIMEOUT_S)


class BotApiTransport(TelegramTransport):
    """Poll-based Bot API transport driven by an injectable HTTP client."""

    def __init__(self, settings: TelegramSettings,
                 http_client: Optional[Any] = None, *,
                 base_url: str = DEFAULT_BASE_URL,
                 long_poll_timeout_s: int = DEFAULT_LONG_POLL_TIMEOUT_S) -> None:
        self.settings = settings
        self._client = http_client
        # an injected client is never closed here: tests may reuse it, and
        # ownership of the connection belongs to the caller.
        self._owns_client = http_client is None
        self._base_url = base_url.rstrip("/")
        self._long_poll_timeout_s = long_poll_timeout_s
        #: getUpdates cursor: next update_id to request (Telegram keeps
        #: unacknowledged updates server-side until the offset passes them).
        self._offset = 0
        self._token = ""
        self._connected = False

    # ----------------------------------------------------------------- lifecycle
    def connect(self) -> None:
        if self._connected:
            return
        token = self.settings.bot_token.strip()
        if not token:
            raise TelegramAuthError(
                "CLAMS_TELEGRAM_BOT_TOKEN is required for the botapi "
                "transport (token issued by @BotFather)")
        self._token = token
        if self._client is None:
            self._client = _default_client_factory()
        self._connected = True
        log.info("telegram botapi transport connected")

    def disconnect(self) -> None:
        self._connected = False
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception as exc:  # noqa: BLE001 - disconnect never raises
                log.debug("telegram botapi disconnect error (ignored): %s",
                          exc)
            self._client = None

    # ------------------------------------------------------------------- updates
    def fetch_updates(self, *, limit: int = 50) -> list[InboundMessage]:
        self._require_connected()
        result = self._post("getUpdates", {
            "offset": self._offset,
            "limit": limit,
            "timeout": self._long_poll_timeout_s,
        })
        allowed = self.settings.allowed_user_ids
        out: list[InboundMessage] = []
        updates = result or []
        # walk oldest-first so the offset advances monotonically
        for update in sorted(updates,
                             key=lambda u: int(u.get("update_id", 0) or 0)):
            update_id = int(update.get("update_id", 0) or 0)
            if update_id + 1 > self._offset:
                self._offset = update_id + 1
            message = update.get("message")
            if not isinstance(message, dict):
                continue  # edited_message, callback_query, ... — not inbound
            sender_id = _sender_id(message)
            if sender_id is None:
                continue
            if allowed and sender_id not in allowed:
                continue  # acknowledged by the offset, never routed
            text = str(message.get("text") or "")
            if not text.strip():
                continue
            chat = message.get("chat")
            chat_id = chat.get("id") if isinstance(chat, dict) else None
            if chat_id is None:
                continue
            out.append(InboundMessage(
                chat_id=int(chat_id),
                text=text,
                message_id=str(message.get("message_id", "")),
                sender=str(sender_id),
                date=float(message.get("date") or 0.0),
            ))
        return out

    # ---------------------------------------------------------------- outbound
    def send_message(self, chat_id: int, text: str) -> None:
        self._require_connected()
        # No sent-id echo tracking: getUpdates never delivers the bot's own
        # messages, so there is nothing to distinguish from inbound traffic.
        self._post("sendMessage", {"chat_id": int(chat_id), "text": text})

    # ------------------------------------------------------------------ plumbing
    def _post(self, method: str, payload: dict) -> Any:
        url = f"{self._base_url}/bot{self._token}/{method}"
        try:
            resp = self._client.post(url, json=payload,
                                     timeout=REQUEST_TIMEOUT_S)
        except Exception as exc:  # network/OS error from the client
            raise TelegramTransportError(
                f"telegram bot api request failed during {method}: "
                f"{exc}") from exc
        status = int(getattr(resp, "status_code", 0) or 0)
        try:
            data = resp.json()
        except Exception as exc:
            raise TelegramTransportError(
                f"telegram bot api returned invalid json during "
                f"{method}") from exc
        if not isinstance(data, dict):
            raise TelegramTransportError(
                f"telegram bot api returned an unexpected payload during "
                f"{method}")
        code = int(data.get("error_code") or 0)
        if status in AUTH_ERROR_CODES or code in AUTH_ERROR_CODES:
            raise TelegramAuthError(
                f"telegram bot api rejected the token during {method} "
                f"(error_code={code or status})")
        if status >= 400 or not data.get("ok"):
            desc = str(data.get("description") or "")[:200]
            raise TelegramTransportError(
                f"telegram bot api error during {method}: {status} {desc}".strip())
        return data.get("result")

    def _require_connected(self) -> None:
        if not self._connected or self._client is None:
            raise TelegramTransportError("transport not connected")


def _sender_id(message: dict) -> Optional[int]:
    """``update.message.from.id`` as an int, or None when absent/unusable."""
    frm = message.get("from")
    if not isinstance(frm, dict):
        return None
    try:
        return int(frm.get("id"))
    except (TypeError, ValueError):
        return None
