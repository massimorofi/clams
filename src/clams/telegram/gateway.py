"""Telegram <-> Clams core routing gateway.

FALLBACK NOTE: ``clams_TELEGRAM_specs.md`` was unreachable (404) when this
module was written; routing behaviour below implements the standard user
gateway contract from the task instructions: MTProto-style credentials,
inbound messages routed into the Clams core (bus stream and/or an injected
core sink), outbound messages routed from the core to Telegram with
chunking, retry/backoff and dead-lettering.

Routing contract
----------------
Inbound (Telegram -> core):
  transport.fetch_updates() -> allowlist check -> core sink and/or
  ``inbound_stream`` publish (JSON envelope ``{"type":
  "telegram.inbound", "message": {...}}``).

Outbound (core -> Telegram):
  ``outbound_stream`` (consumer group ``telegram``) or the internal queue ->
  chunk to ``max_message_length`` -> transport.send_message -> ack.
  A failing send is retried up to ``max_send_attempts`` with exponential
  backoff, then dead-lettered to the DLQ stream (same at-least-once + DLQ
  discipline as :mod:`clams.outbox`).

Error handling:
  * auth failure at connect -> state ``unauthorized`` (never retried blindly);
  * transient transport errors -> consecutive-error counter; past
    ``max_consecutive_errors`` the gateway degrades and disconnects, and a
    later :meth:`TelegramGateway.connect` can recover it;
  * poison payloads (bad JSON / missing fields) -> straight to the DLQ.
"""
from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from ..bus import Bus
from .config import (
    TRANSPORT_BOTAPI,
    TRANSPORT_TELETHON,
    TelegramConfigError,
    TelegramSettings,
)
from .transport import (
    InboundMessage,
    OutboundMessage,
    TelegramAuthError,
    TelegramError,
    TelegramTransport,
    TelegramTransportError,
)

log = logging.getLogger("clams.telegram")

__all__ = ["GatewayState", "RoutingDecision", "TelegramGateway",
           "build_transport", "chunk_message"]


def build_transport(settings: TelegramSettings) -> TelegramTransport:
    """Instantiate the transport selected by ``CLAMS_TELEGRAM_TRANSPORT``.

    Gateway startup uses this to pick the implementation from config:
    ``telethon`` (the default when unset) builds the MTProto user
    transport; ``botapi`` builds the Bot API transport under a distinct
    bot identity. The bot token (``CLAMS_TELEGRAM_BOT_TOKEN``) and the
    per-sender allowlist (``CLAMS_TELEGRAM_ALLOWED_USER_IDS``) travel
    inside ``settings`` as env-read properties, so the transports read
    them without extra arguments. Unknown values raise
    :class:`TelegramConfigError`, the same taxonomy as the boot guard.
    """
    transport = settings.transport
    if transport == TRANSPORT_BOTAPI:
        from .botapi_transport import BotApiTransport
        log.info("telegram transport selected: botapi (bot identity)")
        return BotApiTransport(settings)
    if transport == TRANSPORT_TELETHON:
        from .telethon_transport import TelethonTransport
        log.info("telegram transport selected: telethon (user session)")
        return TelethonTransport(settings)
    raise TelegramConfigError(
        "CLAMS_TELEGRAM_TRANSPORT must be one of "
        f"{TRANSPORT_TELETHON} or {TRANSPORT_BOTAPI}, got {transport!r}.")


class GatewayState:
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    UNAUTHORIZED = "unauthorized"
    DEGRADED = "degraded"


class RoutingDecision:
    DELIVERED = "delivered"
    REJECTED_NOT_ALLOWED = "rejected_not_allowed"
    IGNORED_EMPTY = "ignored_empty"


def chunk_message(text: str, max_length: int) -> list[str]:
    """Split one message into Telegram-sized chunks.

    Prefers newline boundaries; a single oversized line is hard-split. Empty
    input yields no chunks.
    """
    if max_length < 1:
        raise ValueError("max_length must be >= 1")
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > max_length:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:max_length])
            line = line[max_length:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= max_length:
            current = candidate
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


@dataclass
class _QueuedOutbound:
    message: OutboundMessage
    attempts: int = 0
    next_attempt_at: float = 0.0


@dataclass
class TelegramGateway:
    """Routes messages between a :class:`TelegramTransport` and the Clams core.

    ``core`` is any object exposing ``handle_inbound(InboundMessage)`` (or a
    plain callable). ``bus`` (optional) wires the gateway to the Clams Redis
    streams; without it outbound messages arrive via :meth:`enqueue_outbound`.
    """
    settings: TelegramSettings
    transport: TelegramTransport
    bus: Optional[Bus] = None
    core: object = None
    clock: Callable[[], float] = field(default=time.monotonic)

    state: str = GatewayState.DISCONNECTED
    inbound_delivered: int = 0
    inbound_rejected: int = 0
    inbound_ignored: int = 0
    outbound_sent: int = 0
    outbound_failed: int = 0
    consecutive_errors: int = 0
    dead_letters: list[OutboundMessage] = field(default_factory=list)
    _queue: deque[_QueuedOutbound] = field(default_factory=deque)
    _backoff: dict[str, float] = field(default_factory=dict)
    _attempts: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.settings.boot_guard()
        if self.bus is not None:
            ensure = getattr(self.bus, "ensure_group", None)
            if callable(ensure):
                ensure(self.settings.outbound_stream, self.settings.stream_group)

    # ------------------------------------------------------------- lifecycle
    def connect(self) -> None:
        """Open the transport. Auth errors park the gateway (no blind retry)."""
        try:
            self.transport.connect()
        except TelegramAuthError as exc:
            self.state = GatewayState.UNAUTHORIZED
            log.error("telegram gateway unauthorized: %s", exc)
            raise
        self.state = GatewayState.CONNECTED
        self.consecutive_errors = 0
        log.info("telegram gateway connected")

    def disconnect(self) -> None:
        try:
            self.transport.disconnect()
        finally:
            if self.state != GatewayState.UNAUTHORIZED:
                self.state = GatewayState.DISCONNECTED

    # --------------------------------------------------------------- inbound
    def route_inbound(self, msg: InboundMessage) -> str:
        """Apply admission control and deliver one inbound message."""
        if self.state != GatewayState.CONNECTED:
            raise TelegramError(
                f"gateway is {self.state}; connect() before routing")
        if not self.settings.is_allowed(msg.chat_id):
            self.inbound_rejected += 1
            log.warning("telegram inbound rejected: chat %s not allowed",
                        msg.chat_id)
            return RoutingDecision.REJECTED_NOT_ALLOWED
        if not msg.text.strip():
            self.inbound_ignored += 1
            return RoutingDecision.IGNORED_EMPTY
        self._deliver_inbound(msg)
        self.inbound_delivered += 1
        self.consecutive_errors = 0
        return RoutingDecision.DELIVERED

    def _deliver_inbound(self, msg: InboundMessage) -> None:
        handler = getattr(self.core, "handle_inbound", None)
        if handler is None and callable(self.core):
            handler = self.core
        if handler is not None:
            handler(msg)
        if self.bus is not None:
            envelope = json.dumps({"type": "telegram.inbound",
                                   "message": msg.to_dict()})
            self.bus.publish(self.settings.inbound_stream, envelope)

    def poll_inbound(self) -> list[str]:
        """Fetch and route pending updates. Transport errors degrade, never
        propagate: the caller keeps its loop alive."""
        try:
            updates = self.transport.fetch_updates(
                limit=self.settings.poll_limit)
        except TelegramTransportError as exc:
            self._note_transport_error(exc)
            return []
        return [self.route_inbound(m) for m in updates]

    # -------------------------------------------------------------- outbound
    def enqueue_outbound(self, message: OutboundMessage) -> None:
        """Queue one core->Telegram message (no-bus deployments)."""
        self._queue.append(_QueuedOutbound(message=message))

    def deliver_outbound(self) -> int:
        """Attempt delivery of everything due. Returns messages sent."""
        if self.bus is not None:
            return self._deliver_from_bus()
        return self._deliver_from_queue()

    def _deliver_from_queue(self) -> int:
        sent = 0
        due: list[_QueuedOutbound] = []
        deferred: list[_QueuedOutbound] = []
        now = self.clock()
        while self._queue:
            item = self._queue.popleft()
            (due if now >= item.next_attempt_at else deferred).append(item)
        for item in due:
            if self._send_chunks(item.message):
                self.outbound_sent += 1
                sent += 1
            else:
                item.attempts += 1
                self.outbound_failed += 1
                if item.attempts >= self.settings.max_send_attempts:
                    self.dead_letters.append(item.message)
                    log.error("telegram outbound dead-lettered after %d "
                              "attempts (chat %s)", item.attempts,
                              item.message.chat_id)
                else:
                    item.next_attempt_at = (
                        now + self.settings.backoff_base_s * item.attempts)
                    deferred.append(item)
        self._queue.extend(deferred)
        return sent

    def _deliver_from_bus(self) -> int:
        s = self.settings
        stream, group = s.outbound_stream, s.stream_group
        delivered = list(self.bus.replay_pending(stream, group, s.consumer))
        delivered += self.bus.read(stream, group, s.consumer,
                                   count=s.poll_limit)
        sent = 0
        now = self.clock()
        for d in delivered:
            if d.id in self._backoff and now < self._backoff[d.id]:
                continue
            try:
                payload = json.loads(d.payload)
                message = OutboundMessage.from_dict(payload)
            except (ValueError, TypeError, KeyError) as exc:
                log.error("telegram outbound poison payload %s: %s", d.id, exc)
                self.bus.push_dlq(s.dlq_stream, d.payload, "telegram_poison")
                self.bus.ack(stream, group, d.id)
                continue
            ok = self._send_chunks(message)
            if ok:
                self.bus.ack(stream, group, d.id)
                self._backoff.pop(d.id, None)
                self._attempts.pop(d.id, None)
                self.outbound_sent += 1
                sent += 1
            else:
                self.outbound_failed += 1
                attempts = self._attempts.get(d.id, 0) + 1
                self._attempts[d.id] = attempts
                if attempts >= s.max_send_attempts:
                    self.bus.push_dlq(s.dlq_stream, d.payload,
                                      "telegram_send_failed")
                    self.bus.ack(stream, group, d.id)
                    self._attempts.pop(d.id, None)
                    self._backoff.pop(d.id, None)
                    self.dead_letters.append(message)
                    log.error("telegram outbound dead-lettered: %s", d.id)
                else:
                    self._backoff[d.id] = (
                        now + s.backoff_base_s * attempts)
        return sent

    def _send_chunks(self, message: OutboundMessage) -> bool:
        """Send every chunk; False on the first transport failure."""
        try:
            for chunk in chunk_message(message.text,
                                       self.settings.max_message_length):
                self.transport.send_message(message.chat_id, chunk)
        except TelegramTransportError as exc:
            self._note_transport_error(exc)
            return False
        return True

    def _note_transport_error(self, exc: Exception) -> None:
        self.consecutive_errors += 1
        log.warning("telegram transport error (%d consecutive): %s",
                    self.consecutive_errors, exc)
        if self.consecutive_errors >= self.settings.max_consecutive_errors:
            self.state = GatewayState.DEGRADED
            log.error("telegram gateway degraded after %d consecutive errors",
                      self.consecutive_errors)
            try:
                self.transport.disconnect()
            except Exception:  # noqa: BLE001 - degrade must not explode
                pass

    # ------------------------------------------------------------------ misc
    def run_once(self) -> dict:
        """One poll + deliver cycle (what a supervisor loop would call)."""
        decisions = self.poll_inbound()
        sent = self.deliver_outbound()
        return {"decisions": decisions, "sent": sent, "state": self.state}

    def status(self) -> dict:
        return {
            "state": self.state,
            "inbound_delivered": self.inbound_delivered,
            "inbound_rejected": self.inbound_rejected,
            "inbound_ignored": self.inbound_ignored,
            "outbound_sent": self.outbound_sent,
            "outbound_failed": self.outbound_failed,
            "outbound_queued": len(self._queue),
            "consecutive_errors": self.consecutive_errors,
            "dead_letters": len(self.dead_letters),
        }
