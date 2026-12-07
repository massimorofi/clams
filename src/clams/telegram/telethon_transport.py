"""Real MTProto transport: the Telethon implementation of TelegramTransport.

Telethon is asyncio-native while the gateway supervisor loop is synchronous,
so the client lives on a dedicated event-loop thread and every call is
marshalled through :func:`asyncio.run_coroutine_threadsafe`.

Auth model: this transport is **non-interactive**. ``CLAMS_TELEGRAM_SESSION``
must point at a session file already authorized by an interactive login
(``scripts/telegram_login.py``); a session Telegram does not recognize raises
:class:`TelegramAuthError` and the supervisor parks instead of retrying.

History model: the first poll after ``connect()`` seeds the per-chat message
cursor and delivers nothing — a gateway restart must not replay old chats.
Only messages newer than the seed point are routed.

``telethon`` is imported lazily so the module can be imported (and unit
tested with an injected client factory) without the dependency installed.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from .config import TelegramSettings
from .transport import (
    InboundMessage,
    TelegramAuthError,
    TelegramTransport,
    TelegramTransportError,
)

log = logging.getLogger("clams.telegram")

#: per-call timeout for coroutines marshalled onto the client loop
CALL_TIMEOUT_S = 30


def _map_error(exc: BaseException, ctx: str) -> Exception:
    """Map a telethon/OS failure onto the transport error taxonomy."""
    module = type(exc).__module__ or ""
    name = type(exc).__name__
    if module.startswith("telethon.errors"):
        if "Session" in name or "Auth" in name:
            return TelegramAuthError(f"telegram auth failure: {name}")
        return TelegramTransportError(f"telegram rpc error during {ctx}: {name}")
    return TelegramTransportError(f"telegram transport failure during {ctx}: {exc}")


def _default_client_factory(settings: TelegramSettings):
    from telethon import TelegramClient  # lazy: keeps core installs light
    # `session` is a file path (Telethon appends .session if missing); an
    # interactive login must have authorized it beforehand.
    return TelegramClient(settings.session, settings.api_id, settings.api_hash)


class TelethonTransport(TelegramTransport):
    """Poll-based MTProto user transport backed by a Telethon client."""

    def __init__(self, settings: TelegramSettings,
                 client_factory: Optional[Callable[[], object]] = None) -> None:
        self.settings = settings
        self._client_factory = client_factory
        self._client = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        # chat_id -> highest message id already seen (or seeded past)
        self._cursor: dict[int, int] = {}
        self._seeded = False
        self._min_date: float = 0.0
        # chat_id -> ids this transport itself sent (bounded); used to skip
        # our own replies when polling — in the self-chat (Saved Messages)
        # they share the sender with the operator's commands, so identity by
        # sender is impossible; only exact sent-message ids are ours.
        self._sent_ids: dict[int, set[int]] = {}

    # ------------------------------------------------------------------ plumbing
    def _submit(self, coro, ctx: str = "call"):
        if self._loop is None:
            raise TelegramTransportError("transport not connected")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(CALL_TIMEOUT_S)
        except concurrent.futures.TimeoutError as exc:
            raise TelegramTransportError(
                f"telegram {ctx} timed out after {CALL_TIMEOUT_S}s") from exc
        except TelegramTransportError:
            raise
        except Exception as exc:  # telethon/OS error from the coroutine
            raise _map_error(exc, ctx) from exc

    # ----------------------------------------------------------------- lifecycle
    def connect(self) -> None:
        if self._client is not None:
            return
        factory = self._client_factory or (
            lambda: _default_client_factory(self.settings))
        client = factory()
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever,
                                  name="telegram-transport", daemon=True)
        thread.start()
        self._client, self._loop, self._thread = client, loop, thread
        self._cursor.clear()
        self._sent_ids.clear()
        self._seeded = False
        try:
            self._submit(client.connect(), "connect")
            if not self._submit(client.is_user_authorized(), "auth check"):
                raise TelegramAuthError(
                    "session is not authorized — run "
                    "scripts/telegram_login.py to create an interactive session")
        except BaseException:
            self.disconnect()
            raise
        log.info("telegram transport connected")

    def disconnect(self) -> None:
        client, loop, thread = self._client, self._loop, self._thread
        self._client = self._loop = self._thread = None
        try:
            if client is not None and loop is not None:
                asyncio.run_coroutine_threadsafe(
                    client.disconnect(), loop).result(10)
        except Exception as exc:  # noqa: BLE001 - disconnect never raises
            log.debug("telegram disconnect error (ignored): %s", exc)
        finally:
            if loop is not None:
                loop.call_soon_threadsafe(loop.stop)
            if thread is not None:
                thread.join(timeout=5)

    # ------------------------------------------------------------------- updates
    def fetch_updates(self, *, limit: int = 50) -> list[InboundMessage]:
        self._require_connected()
        messages = self._submit(
            self._client.get_messages(None, limit=limit), "poll")
        fresh: list[InboundMessage] = []
        # Telethon returns newest-first; walk oldest-first so the per-chat
        # cursor advances monotonically even within one batch.
        batch_top: dict[int, int] = {}
        for msg in reversed(list(messages or [])):
            chat_id = getattr(msg, "chat_id", None)
            if chat_id is None:
                continue
            chat_id = int(chat_id)
            msg_id = int(getattr(msg, "id", 0) or 0)
            if msg_id in self._sent_ids.get(chat_id, ()):
                continue  # our own reply — never inbound (echo-loop guard)
            top = max(self._cursor.get(chat_id, 0),
                      batch_top.get(chat_id, 0))
            batch_top[chat_id] = max(top, msg_id)
            if not self._seeded or msg_id <= top:
                continue
            text = getattr(msg, "message", None) or ""
            if not text.strip():
                continue
            fresh.append(InboundMessage(
                chat_id=chat_id,
                text=text,
                message_id=str(msg_id),
                sender=str(getattr(msg, "sender_id", "") or ""),
                date=_epoch(getattr(msg, "date", None)),
            ))
        for chat_id, top in batch_top.items():
            self._cursor[chat_id] = max(self._cursor.get(chat_id, 0), top)
        if not self._seeded:
            self._seeded = True
            self._min_date = time.time()
            return []
        # drop anything older than the seed point (clock skew: 1s tolerance);
        # messages without a usable date pass rather than being silently lost
        return [m for m in fresh
                if m.date <= 0.0 or m.date >= self._min_date - 1.0]

    # ---------------------------------------------------------------- outbound
    def send_message(self, chat_id: int, text: str) -> None:
        self._require_connected()
        sent = self._submit(self._client.send_message(chat_id, text), "send")
        # Remember what we sent so the poll loop can tell our replies apart
        # from the operator's commands in the self-chat (same sender).
        msg_id = int(getattr(sent, "id", 0) or 0)
        if msg_id:
            ours = self._sent_ids.setdefault(int(chat_id), set())
            if len(ours) >= 500:  # bounded; oldest eviction is good enough
                ours.clear()
            ours.add(msg_id)

    def _require_connected(self) -> None:
        if self._client is None or self._loop is None:
            raise TelegramTransportError("transport not connected")


def _epoch(value) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return 0.0
