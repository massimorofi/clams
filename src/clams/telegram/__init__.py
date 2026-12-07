"""Clams Telegram gateway — MTProto-style user-account bridge to the core.

NOTE (fallback implementation): the task spec ``clams_TELEGRAM_specs.md``
could not be fetched (HTTP 404 on every candidate URL, checked
2026-12-07). Per the task instructions this package implements the standard
Telegram *user* gateway instead: MTProto-style credentials (``api_id``,
``api_hash``, ``session``), inbound/outbound message routing between
Telegram and the Clams core, configuration handling with boot guards and
error handling with retry/backoff/DLQ — all transport-agnostic so a real
MTProto client (e.g. Telethon) can be plugged in without touching routing.

Public surface:

* :class:`TelegramSettings` — env-driven configuration (``CLAMS_TELEGRAM_*``).
* :class:`TelegramTransport` — the pluggable network boundary (abstract);
  :class:`InMemoryTransport` is the offline double used by tests.
* :class:`TelegramGateway` — routing engine between the transport and the
  Clams core (bus streams and/or an injected core sink).
"""
from __future__ import annotations

from .config import (
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TelegramConfigError,
    TelegramSettings,
)
from .gateway import (
    GatewayState,
    RoutingDecision,
    TelegramGateway,
    chunk_message,
)
from .transport import (
    InMemoryTransport,
    InboundMessage,
    OutboundMessage,
    TelegramAuthError,
    TelegramError,
    TelegramTransport,
    TelegramTransportError,
)
from .telethon_transport import TelethonTransport

__all__ = [
    "GatewayState",
    "InMemoryTransport",
    "InboundMessage",
    "OutboundMessage",
    "RoutingDecision",
    "TELEGRAM_MAX_MESSAGE_LENGTH",
    "TelegramAuthError",
    "TelegramConfigError",
    "TelegramError",
    "TelegramGateway",
    "TelegramSettings",
    "TelegramTransport",
    "TelegramTransportError",
    "TelethonTransport",
    "chunk_message",
]
