"""Telethon transport logic against a stub client (no telethon, no network).

The transport lazy-imports telethon only when no client_factory is given, so
these tests exercise connect/auth/seed/cursor/error-mapping offline.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from clams.telegram import (
    TelegramAuthError,
    TelegramSettings,
    TelegramTransportError,
)
from clams.telegram.telethon_transport import TelethonTransport


def make_settings(**overrides) -> TelegramSettings:
    params = dict(enabled=True, api_id=1, api_hash="hash", session="s",
                  allowed_chat_ids="100")
    params.update(overrides)
    return TelegramSettings(_env_file=None, **params)


class StubMsg:
    def __init__(self, id, chat_id, text, date=None, sender_id=7):
        self.id = id
        self.chat_id = chat_id
        self.message = text
        self.date = date or datetime.now(timezone.utc)
        self.sender_id = sender_id


class StubClient:
    """Mimics the Telethon client surface the transport touches."""

    def __init__(self, authorized=True, batches=None, fail=None):
        self.authorized = authorized
        self.batches = list(batches or [])
        self.fail = fail or {}
        self.sent: list[tuple[int, str]] = []
        self.disconnected = False

    async def connect(self):
        return self

    async def is_user_authorized(self):
        return self.authorized

    async def get_messages(self, entity, limit=50):
        if "poll" in self.fail:
            raise self.fail["poll"]
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id, text):
        if "send" in self.fail:
            raise self.fail["send"]
        self.sent.append((chat_id, text))
        # Telethon returns the sent Message; the transport records its id
        return SimpleNamespace(id=5000 + len(self.sent))

    async def disconnect(self):
        self.disconnected = True


def make_transport(client, **overrides) -> TelethonTransport:
    t = TelethonTransport(make_settings(**overrides),
                          client_factory=lambda: client)
    return t


class TestConnect:
    def test_authorized_session_connects(self):
        t = make_transport(StubClient())
        t.connect()
        assert t._client is not None
        t.disconnect()

    def test_unauthorized_session_raises_auth_and_cleans_up(self):
        client = StubClient(authorized=False)
        t = make_transport(client)
        with pytest.raises(TelegramAuthError):
            t.connect()
        assert t._client is None  # loop/thread torn down

    def test_double_connect_is_idempotent(self):
        t = make_transport(StubClient())
        t.connect()
        t.connect()
        t.disconnect()


class TestFetchUpdates:
    def test_first_poll_seeds_and_delivers_nothing(self):
        client = StubClient(batches=[[StubMsg(5, 100, "old history"),
                                      StubMsg(4, 100, "older")]])
        t = make_transport(client)
        t.connect()
        assert t.fetch_updates(limit=50) == []
        # second poll: nothing newer -> still empty
        assert t.fetch_updates(limit=50) == []
        t.disconnect()

    def test_new_messages_delivered_oldest_first(self):
        now = datetime.now(timezone.utc)
        # Telethon returns newest-first
        client = StubClient(batches=[[],
                                     [StubMsg(12, 100, "", date=now),
                                      StubMsg(11, 100, "second",
                                              date=now + timedelta(seconds=2)),
                                      StubMsg(10, 100, "first",
                                              date=now + timedelta(seconds=1))]])
        t = make_transport(client)
        t.connect()
        t.fetch_updates(limit=50)  # seed
        fresh = t.fetch_updates(limit=50)
        assert [m.text for m in fresh] == ["first", "second"]  # oldest first
        assert all(m.chat_id == 100 for m in fresh)
        t.disconnect()

    def test_own_replies_never_inbound_but_operator_commands_are(self):
        # regression (#346): in the self-chat (Saved Messages) the operator's
        # commands and the gateway's replies share one sender, so identity by
        # sender is impossible — only the ids we sent are ours to skip
        now = datetime.now(timezone.utc)
        client = StubClient()
        t = make_transport(client)
        t.connect()
        t.fetch_updates(limit=50)  # seed
        t.send_message(100, "I only take slash commands. See /help.")
        sent_id = 5001  # StubClient assigns 5000 + count
        client.batches.append([
            StubMsg(sent_id + 1, 100, "/status", date=now, sender_id=780173496),
            StubMsg(sent_id, 100, "I only take slash commands. See /help.",
                    date=now, sender_id=780173496),
        ])
        fresh = t.fetch_updates(limit=50)
        assert [m.text for m in fresh] == ["/status"]
        t.disconnect()

    def test_messages_older_than_seed_are_dropped(self):
        stale = StubMsg(99, 100, "stale",
                        date=datetime.now(timezone.utc) - timedelta(hours=1))
        client = StubClient(batches=[[], [stale]])
        t = make_transport(client)
        t.connect()
        t.fetch_updates(limit=50)  # seed
        assert t.fetch_updates(limit=50) == []
        t.disconnect()

    def test_poll_error_maps_to_transport_error(self):
        client = StubClient(fail={"poll": RuntimeError("connection reset")})
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramTransportError):
            t.fetch_updates(limit=50)
        t.disconnect()


class TestSend:
    def test_send_reaches_client(self):
        client = StubClient()
        t = make_transport(client)
        t.connect()
        t.send_message(100, "hello telegram")
        assert client.sent == [(100, "hello telegram")]
        t.disconnect()

    def test_send_error_maps_to_transport_error(self):
        client = StubClient(fail={"send": RuntimeError("flood wait")})
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramTransportError):
            t.send_message(100, "boom")
        t.disconnect()

    def test_send_without_connect_raises(self):
        t = make_transport(StubClient())
        with pytest.raises(TelegramTransportError):
            t.send_message(100, "nope")
