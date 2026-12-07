"""Telegram gateway routing with a mocked transport (no network).

FALLBACK NOTE: written against the standard MTProto user-gateway contract
because clams_TELEGRAM_specs.md was unreachable (404).
"""
from __future__ import annotations

import json

import pytest

from clams.bus import InMemoryBus
from clams.telegram import (
    GatewayState,
    InboundMessage,
    InMemoryTransport,
    OutboundMessage,
    RoutingDecision,
    TelegramAuthError,
    TelegramError,
    TelegramGateway,
    TelegramSettings,
    TelegramTransportError,
    chunk_message,
)


class RecordingCore:
    def __init__(self):
        self.received: list[InboundMessage] = []

    def handle_inbound(self, msg: InboundMessage) -> None:
        self.received.append(msg)


def make_settings(**overrides) -> TelegramSettings:
    params = dict(enabled=True, api_id=1, api_hash="hash", session="s",
                  allowed_chat_ids="100,200", backoff_base_s=0)
    params.update(overrides)
    return TelegramSettings(_env_file=None, **params)


def make_gateway(transport=None, bus=None, core=None, **overrides):
    settings = make_settings(**overrides)
    return TelegramGateway(settings=settings,
                           transport=transport or InMemoryTransport(),
                           bus=bus, core=core if core is not None
                           else RecordingCore())


# --------------------------------------------------------------------- chunking
class TestChunking:
    def test_short_message_single_chunk(self):
        assert chunk_message("hello", 4096) == ["hello"]

    def test_empty_message_no_chunks(self):
        assert chunk_message("", 100) == []

    def test_long_message_split_at_limit(self):
        chunks = chunk_message("x" * 10, 4)
        assert [len(c) for c in chunks] == [4, 4, 2]
        assert "".join(chunks) == "x" * 10

    def test_prefers_newline_boundaries(self):
        chunks = chunk_message("aaa\nbbb\nccc", 8)
        assert all(len(c) <= 8 for c in chunks)
        assert "aaa" in chunks[0]


# -------------------------------------------------------------------- lifecycle
class TestConnection:
    def test_connect_sets_connected(self):
        g = make_gateway()
        g.connect()
        assert g.state == GatewayState.CONNECTED

    def test_auth_error_parks_unauthorized(self):
        t = InMemoryTransport(
            fail_connect=TelegramAuthError("session revoked"))
        g = make_gateway(transport=t)
        with pytest.raises(TelegramAuthError):
            g.connect()
        assert g.state == GatewayState.UNAUTHORIZED

    def test_routing_before_connect_raises(self):
        g = make_gateway()
        with pytest.raises(TelegramError, match="disconnected"):
            g.route_inbound(InboundMessage(chat_id=100, text="hi"))

    def test_disconnect_returns_to_disconnected(self):
        g = make_gateway()
        g.connect()
        g.disconnect()
        assert g.state == GatewayState.DISCONNECTED


# ---------------------------------------------------------------------- inbound
class TestInboundRouting:
    def test_allowed_message_routed_to_core(self):
        core = RecordingCore()
        g = make_gateway(core=core)
        g.connect()
        decision = g.route_inbound(
            InboundMessage(chat_id=100, text="plan a fix", message_id="1"))
        assert decision == RoutingDecision.DELIVERED
        assert core.received[0].text == "plan a fix"
        assert g.status()["inbound_delivered"] == 1

    def test_disallowed_chat_rejected_not_routed(self):
        core = RecordingCore()
        g = make_gateway(core=core)
        g.connect()
        decision = g.route_inbound(InboundMessage(chat_id=666, text="spy"))
        assert decision == RoutingDecision.REJECTED_NOT_ALLOWED
        assert core.received == []
        assert g.status()["inbound_rejected"] == 1

    def test_blank_message_ignored(self):
        core = RecordingCore()
        g = make_gateway(core=core)
        g.connect()
        decision = g.route_inbound(InboundMessage(chat_id=100, text="   "))
        assert decision == RoutingDecision.IGNORED_EMPTY
        assert core.received == []

    def test_poll_inbound_drains_transport(self):
        t = InMemoryTransport(incoming=[
            InboundMessage(chat_id=100, text="one"),
            InboundMessage(chat_id=200, text="two"),
            InboundMessage(chat_id=999, text="blocked"),
        ])
        core = RecordingCore()
        g = make_gateway(transport=t, core=core)
        g.connect()
        decisions = g.poll_inbound()
        assert decisions == [RoutingDecision.DELIVERED,
                             RoutingDecision.DELIVERED,
                             RoutingDecision.REJECTED_NOT_ALLOWED]
        assert [m.text for m in core.received] == ["one", "two"]
        assert t.incoming == []

    def test_inbound_published_to_bus_stream(self):
        bus = InMemoryBus()
        g = make_gateway(bus=bus)
        g.connect()
        g.route_inbound(InboundMessage(chat_id=100, text="hello core",
                                       message_id="m9"))
        delivered = bus.read("clams:telegram:inbound", "core", "c1")
        assert len(delivered) == 1
        envelope = json.loads(delivered[0].payload)
        assert envelope["type"] == "telegram.inbound"
        assert envelope["message"]["text"] == "hello core"
        assert envelope["message"]["chat_id"] == 100

    def test_transport_error_on_poll_degrades(self):
        class Broken(InMemoryTransport):
            def fetch_updates(self, *, limit: int = 50):
                raise TelegramTransportError("network down")

        g = make_gateway(transport=Broken(), max_consecutive_errors=2)
        g.connect()
        assert g.poll_inbound() == []
        assert g.state == GatewayState.CONNECTED
        assert g.poll_inbound() == []
        assert g.state == GatewayState.DEGRADED

    def test_degraded_gateway_recovers_on_reconnect(self):
        class Flaky(InMemoryTransport):
            def __init__(self):
                super().__init__()
                self.broken = True

            def fetch_updates(self, *, limit: int = 50):
                if self.broken:
                    raise TelegramTransportError("network down")
                return super().fetch_updates(limit=limit)

        t = Flaky()
        g = make_gateway(transport=t, max_consecutive_errors=1)
        g.connect()
        g.poll_inbound()
        assert g.state == GatewayState.DEGRADED
        t.broken = False
        g.connect()
        assert g.state == GatewayState.CONNECTED
        assert g.consecutive_errors == 0


# --------------------------------------------------------------------- outbound
class TestOutboundRouting:
    def test_queued_message_sent_via_transport(self):
        t = InMemoryTransport()
        g = make_gateway(transport=t)
        g.connect()
        g.enqueue_outbound(OutboundMessage(chat_id=100, text="done!"))
        assert g.deliver_outbound() == 1
        assert t.sent == [(100, "done!")]

    def test_long_message_chunked_on_send(self):
        t = InMemoryTransport()
        g = make_gateway(transport=t, max_message_length=10)
        g.connect()
        g.enqueue_outbound(OutboundMessage(chat_id=100, text="y" * 25))
        g.deliver_outbound()
        assert [len(text) for _chat, text in t.sent] == [10, 10, 5]

    def test_send_failure_retries_then_dead_letters(self):
        t = InMemoryTransport()
        g = make_gateway(transport=t, max_send_attempts=2)
        g.connect()
        g.enqueue_outbound(OutboundMessage(chat_id=100, text="flaky"))
        t.fail_send = TelegramTransportError("telegram 500")
        assert g.deliver_outbound() == 0
        assert g.status()["outbound_queued"] == 1
        assert g.deliver_outbound() == 0
        assert g.dead_letters and g.dead_letters[0].text == "flaky"
        assert g.status()["outbound_queued"] == 0

    def test_send_recovers_after_transient_failure(self):
        t = InMemoryTransport()
        g = make_gateway(transport=t, max_send_attempts=3)
        g.connect()
        g.enqueue_outbound(OutboundMessage(chat_id=100, text="resilient"))
        t.fail_send = TelegramTransportError("blip")  # fails once only
        assert g.deliver_outbound() == 0
        t.fail_send = None
        assert g.deliver_outbound() == 1
        assert t.sent == [(100, "resilient")]

    def test_outbound_from_bus_stream(self):
        bus = InMemoryBus()
        t = InMemoryTransport()
        g = make_gateway(transport=t, bus=bus)
        g.connect()
        bus.publish("clams:telegram:outbound",
                    json.dumps({"chat_id": 200, "text": "from core",
                                "idempotency_key": "wf-1"}))
        assert g.deliver_outbound() == 1
        assert t.sent == [(200, "from core")]
        assert bus.pending_count("clams:telegram:outbound", "telegram") == 0

    def test_bus_send_failure_dead_letters_to_dlq(self):
        bus = InMemoryBus()
        t = InMemoryTransport()
        g = make_gateway(transport=t, bus=bus, max_send_attempts=2)
        g.connect()
        bus.publish("clams:telegram:outbound",
                    json.dumps({"chat_id": 200, "text": "doomed"}))
        t.fail_send = TelegramTransportError("down")
        assert g.deliver_outbound() == 0
        assert g.deliver_outbound() == 0
        assert bus.xlen("clams:dlq") == 1
        assert bus.pending_count("clams:telegram:outbound", "telegram") == 0
        assert len(g.dead_letters) == 1

    def test_poison_payload_goes_straight_to_dlq(self):
        bus = InMemoryBus()
        g = make_gateway(bus=bus)
        g.connect()
        bus.publish("clams:telegram:outbound", "{not json")
        assert g.deliver_outbound() == 0
        assert bus.xlen("clams:dlq") == 1
        assert bus.pending_count("clams:telegram:outbound", "telegram") == 0


# --------------------------------------------------------------------- run_once
class TestRunOnce:
    def test_round_trip_inbound_and_outbound(self):
        bus = InMemoryBus()
        t = InMemoryTransport(incoming=[InboundMessage(chat_id=100,
                                                       text="start")])
        core = RecordingCore()
        g = make_gateway(transport=t, bus=bus, core=core)
        g.connect()
        bus.publish("clams:telegram:outbound",
                    json.dumps({"chat_id": 100, "text": "queued"}))
        result = g.run_once()
        assert result["state"] == GatewayState.CONNECTED
        assert result["sent"] == 1
        assert [m.text for m in core.received] == ["start"]
        assert t.sent == [(100, "queued")]
        inbound = bus.read("clams:telegram:inbound", "core", "c1")
        assert json.loads(inbound[0].payload)["message"]["text"] == "start"

    def test_status_shape(self):
        g = make_gateway()
        g.connect()
        status = g.status()
        for key in ("state", "inbound_delivered", "inbound_rejected",
                    "outbound_sent", "outbound_failed", "consecutive_errors"):
            assert key in status
