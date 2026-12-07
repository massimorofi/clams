"""Telegram transport boundary — the only place that may touch the network.

FALLBACK NOTE: ``clams_TELEGRAM_specs.md`` was unreachable (404) when this
module was written; the interface below follows the standard MTProto user
gateway shape (api_id / api_hash / session) from the task instructions.

The gateway routes messages against this abstract transport, never against a
concrete client, so:

* a real MTProto client (e.g. Telethon) implements :class:`TelegramTransport`
  and owns connect/auth (code + 2FA prompts live there, not here);
* tests use :class:`InMemoryTransport`, a fully offline double — no sockets.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


class TelegramError(Exception):
    """Base class for every gateway/transport failure."""


class TelegramAuthError(TelegramError):
    """Credentials rejected by Telegram (bad api_id/api_hash, session invalid,
    interactive login required and impossible). The gateway must not retry
    blindly: it parks in the ``unauthorized`` state."""


class TelegramTransportError(TelegramError):
    """Transient network/protocol failure. Retryable with backoff."""


@dataclass(frozen=True)
class InboundMessage:
    """One message arriving from Telegram."""
    chat_id: int
    text: str
    message_id: str = ""
    sender: str = ""
    date: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id, "text": self.text,
            "message_id": self.message_id, "sender": self.sender,
            "date": self.date,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InboundMessage":
        return cls(
            chat_id=int(data["chat_id"]),
            text=str(data.get("text", "")),
            message_id=str(data.get("message_id", "")),
            sender=str(data.get("sender", "")),
            date=float(data.get("date", 0.0)),
        )


@dataclass(frozen=True)
class OutboundMessage:
    """One message the Clams core asks the gateway to deliver to Telegram."""
    chat_id: int
    text: str
    idempotency_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"chat_id": self.chat_id, "text": self.text,
                "idempotency_key": self.idempotency_key}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OutboundMessage":
        return cls(
            chat_id=int(data["chat_id"]),
            text=str(data.get("text", "")),
            idempotency_key=str(data.get("idempotency_key", "")),
        )


class TelegramTransport(ABC):
    """Abstract network boundary for a Telegram user account."""

    @abstractmethod
    def connect(self) -> None:
        """Authenticate and open the connection.

        Raises :class:`TelegramAuthError` for credential problems and
        :class:`TelegramTransportError` for transient failures.
        """

    @abstractmethod
    def disconnect(self) -> None:
        """Close the connection. Idempotent; never raises."""

    @abstractmethod
    def fetch_updates(self, *, limit: int = 50) -> list[InboundMessage]:
        """Return pending inbound messages (oldest first), at most ``limit``."""

    @abstractmethod
    def send_message(self, chat_id: int, text: str) -> None:
        """Send one already-chunked message. Raises TelegramTransportError."""


@dataclass
class InMemoryTransport(TelegramTransport):
    """Offline double for tests and dry runs — no network, ever.

    ``incoming`` is the scripted update queue; ``sent`` records every send.
    ``fail_connect`` / ``fail_send`` inject failures (an exception instance,
    or an int N meaning "fail the next N calls").
    """
    incoming: list[InboundMessage] = field(default_factory=list)
    sent: list[tuple[int, str]] = field(default_factory=list)
    fail_connect: Optional[Exception] = None
    fail_send: Any = None
    connected: bool = False
    disconnects: int = 0

    def connect(self) -> None:
        if self.fail_connect is not None:
            raise self.fail_connect
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False
        self.disconnects += 1

    def fetch_updates(self, *, limit: int = 50) -> list[InboundMessage]:
        if not self.connected:
            raise TelegramTransportError("transport not connected")
        out = self.incoming[:limit]
        del self.incoming[:limit]
        return out

    def send_message(self, chat_id: int, text: str) -> None:
        if not self.connected:
            raise TelegramTransportError("transport not connected")
        if isinstance(self.fail_send, int):
            if self.fail_send > 0:
                self.fail_send -= 1
                raise TelegramTransportError("injected send failure")
        elif self.fail_send is not None:
            raise self.fail_send
        self.sent.append((chat_id, text))
