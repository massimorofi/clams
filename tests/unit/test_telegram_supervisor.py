"""Supervisor loop with injected offline seams (no network, no Redis)."""
from __future__ import annotations

import json

from clams.bus import InMemoryBus
from clams.telegram import (
    InboundMessage,
    InMemoryTransport,
    OutboundMessage,
    TelegramAuthError,
    TelegramSettings,
)
from clams.telegram.supervisor import EXIT_AUTH, EXIT_CONFIG, EXIT_OK, run


def make_settings(**overrides) -> TelegramSettings:
    params = dict(enabled=True, api_id=1, api_hash="hash", session="s",
                  allowed_chat_ids="100", backoff_base_s=0,
                  poll_interval_s=1)
    params.update(overrides)
    return TelegramSettings(_env_file=None, **params)


def test_disabled_exits_ok_without_touching_transport():
    transport = InMemoryTransport(incoming=[InboundMessage(chat_id=100,
                                                           text="hi")])
    rc = run(settings=make_settings(enabled=False), transport=transport,
             bus=InMemoryBus(), sleep=lambda s: None, max_iterations=1)
    assert rc == EXIT_OK
    assert not transport.connected


def test_boot_guard_failure_exits_config():
    rc = run(settings=make_settings(session=""), transport=InMemoryTransport(),
             bus=InMemoryBus(), sleep=lambda s: None)
    assert rc == EXIT_CONFIG


def test_auth_failure_parks_with_exit_auth():
    transport = InMemoryTransport(
        fail_connect=TelegramAuthError("session revoked"))
    rc = run(settings=make_settings(), transport=transport,
             bus=InMemoryBus(), sleep=lambda s: None, max_iterations=1)
    assert rc == EXIT_AUTH


def test_inbound_routed_to_bus_and_outbound_delivered():
    bus = InMemoryBus()
    transport = InMemoryTransport(
        incoming=[InboundMessage(chat_id=100, text="status?")])
    # one core->Telegram reply waiting on the outbound stream
    bus.publish("clams:telegram:outbound",
                json.dumps(OutboundMessage(chat_id=100, text="all green")
                           .to_dict()))
    rc = run(settings=make_settings(), transport=transport, bus=bus,
             sleep=lambda s: None, max_iterations=1)
    assert rc == EXIT_OK

    # inbound envelope reached the inbound stream
    delivered = bus.read("clams:telegram:inbound", "g", "c", count=10)
    payloads = [json.loads(d.payload) for d in delivered]
    assert any(p["type"] == "telegram.inbound"
               and p["message"]["text"] == "status?" for p in payloads)

    # outbound reply was sent to Telegram and acked
    assert (100, "all green") in transport.sent
    assert bus.pending_count("clams:telegram:outbound", "telegram") == 0


def test_unreachable_bus_retries_instead_of_crashing():
    class FlakyBus(InMemoryBus):
        def __init__(self):
            super().__init__()
            self.ensure_calls = 0

        def ensure_group(self, stream, group):
            self.ensure_calls += 1
            if self.ensure_calls == 1:
                raise ConnectionError("redis down")
            return super().ensure_group(stream, group)

    bus = FlakyBus()
    rc = run(settings=make_settings(), transport=InMemoryTransport(), bus=bus,
             sleep=lambda s: None, max_iterations=1)
    assert rc == EXIT_OK
    assert bus.ensure_calls == 2  # failed once, succeeded on retry


def test_clean_stop_disconnects_transport():
    transport = InMemoryTransport()
    rc = run(settings=make_settings(), transport=transport,
             bus=InMemoryBus(), sleep=lambda s: None, max_iterations=2)
    assert rc == EXIT_OK
    assert transport.connected is False
    assert transport.disconnects >= 1
