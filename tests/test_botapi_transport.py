"""Bot API transport logic against a stub HTTP client (no httpx, no network).

The transport only ever touches the injected client, so every request and
response is scripted here: the getUpdates offset cursor, sender mapping,
the per-sender allowlist and the sendMessage payload. An autouse fixture
blocks ``socket.socket`` so any accidental real network use fails the test
instead of silently reaching Telegram.
"""
from __future__ import annotations

import socket

import pytest

from clams.telegram import (
    TelegramAuthError,
    TelegramSettings,
    TelegramTransportError,
)
from clams.telegram import botapi_transport
from clams.telegram.botapi_transport import BotApiTransport


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """Hard guarantee: no socket is ever created by these tests."""
    def _blocked(*args, **kwargs):
        raise AssertionError("network access attempted in a unit test")
    monkeypatch.setattr(socket, "socket", _blocked)


@pytest.fixture()
def token(monkeypatch):
    monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "123456:SECRETTOKEN")


def make_settings(**overrides) -> TelegramSettings:
    params = dict(enabled=True, allowed_chat_ids="100")
    params.update(overrides)
    return TelegramSettings(_env_file=None, **params)


def make_transport(client, *, long_poll_timeout_s=None,
                   **overrides) -> BotApiTransport:
    kwargs = {} if long_poll_timeout_s is None else {
        "long_poll_timeout_s": long_poll_timeout_s}
    return BotApiTransport(make_settings(**overrides), http_client=client,
                           **kwargs)


def update(update_id, *, chat_id=100, sender_id=7, text="hi",
           message_id=None, date=1700000000):
    """One getUpdates update in the shape Telegram returns."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id if message_id is None else message_id,
            "date": date,
            "chat": {"id": chat_id},
            "from": {"id": sender_id, "first_name": "User"},
            "text": text,
        },
    }


class StubResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class BadJsonResponse:
    status_code = 200

    def json(self):
        raise ValueError("not json")


class StubHttpClient:
    """Mimics the httpx.Client surface the transport touches."""

    def __init__(self, responses=None, fail=None):
        self.responses = list(responses or [])
        self.fail = fail
        self.requests: list[dict] = []
        self.closed = False

    def post(self, url, json=None, timeout=None):
        if self.fail is not None:
            raise self.fail
        self.requests.append({"url": url, "json": json, "timeout": timeout})
        if self.responses:
            return self.responses.pop(0)
        return StubResponse({"ok": True, "result": []})

    def close(self):
        self.closed = True


class TestConnect:
    def test_connect_with_token(self, token):
        t = make_transport(StubHttpClient())
        t.connect()
        assert t._connected is True
        t.disconnect()

    def test_missing_token_raises_auth_error(self):
        t = make_transport(StubHttpClient())
        with pytest.raises(TelegramAuthError):
            t.connect()

    def test_double_connect_is_idempotent(self, token):
        t = make_transport(StubHttpClient())
        t.connect()
        t.connect()
        t.disconnect()

    def test_disconnect_is_idempotent_and_never_raises(self, token):
        t = make_transport(StubHttpClient())
        t.connect()
        t.disconnect()
        t.disconnect()

    def test_fetch_without_connect_raises(self):
        t = make_transport(StubHttpClient())
        with pytest.raises(TelegramTransportError):
            t.fetch_updates()

    def test_send_without_connect_raises(self):
        t = make_transport(StubHttpClient())
        with pytest.raises(TelegramTransportError):
            t.send_message(100, "nope")


class TestFetchUpdates:
    def test_offset_advances_across_fetches(self, token):
        client = StubHttpClient(responses=[
            StubResponse({"ok": True, "result": [update(1), update(2)]}),
            StubResponse({"ok": True, "result": [update(5)]}),
        ])
        t = make_transport(client)
        t.connect()
        first = t.fetch_updates(limit=50)
        assert [m.text for m in first] == ["hi", "hi"]
        second = t.fetch_updates(limit=50)
        assert [m.message_id for m in second] == ["5"]
        # each request asks for offset = last seen update_id + 1
        assert client.requests[0]["json"]["offset"] == 0
        assert client.requests[1]["json"]["offset"] == 3
        t.fetch_updates(limit=50)
        assert client.requests[2]["json"]["offset"] == 6
        t.disconnect()

    def test_getupdates_payload_is_long_poll_no_webhook(self, token):
        client = StubHttpClient()
        t = make_transport(client, long_poll_timeout_s=10)
        t.connect()
        t.fetch_updates(limit=25)
        req = client.requests[0]
        assert req["url"].endswith("/getUpdates")
        assert req["json"] == {"offset": 0, "limit": 25, "timeout": 10}
        assert req["timeout"] >= 10  # HTTP budget covers the poll window
        # only getUpdates/sendMessage are ever called — no webhook registration
        assert all("/getUpdates" in r["url"] or "/sendMessage" in r["url"]
                   for r in client.requests)
        t.disconnect()

    def test_sender_maps_to_from_id(self, token):
        client = StubHttpClient(responses=[StubResponse({"ok": True, "result": [
            update(1, chat_id=100, sender_id=780173496, text="/status",
                   message_id=42, date=1700000123),
        ]})])
        t = make_transport(client)
        t.connect()
        fresh = t.fetch_updates(limit=50)
        assert len(fresh) == 1
        msg = fresh[0]
        assert msg.sender == "780173496"  # InboundMessage.sender == from.id
        assert msg.chat_id == 100
        assert msg.text == "/status"
        assert msg.message_id == "42"
        assert msg.date == 1700000123.0
        t.disconnect()

    def test_non_allowed_senders_are_filtered_out(self, token, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_ALLOWED_USER_IDS", "7,8")
        client = StubHttpClient(responses=[StubResponse({"ok": True, "result": [
            update(1, sender_id=7, text="allowed"),
            update(2, sender_id=99, text="stranger"),
            update(3, sender_id=8, text="also allowed"),
        ]})])
        t = make_transport(client)
        t.connect()
        fresh = t.fetch_updates(limit=50)
        assert [m.text for m in fresh] == ["allowed", "also allowed"]
        assert [m.sender for m in fresh] == ["7", "8"]
        # the dropped update is still acknowledged: the offset passed it
        assert t._offset == 4
        t.disconnect()

    def test_empty_allowlist_admits_everyone(self, token):
        client = StubHttpClient(responses=[StubResponse({"ok": True, "result": [
            update(1, sender_id=99),
        ]})])
        t = make_transport(client)
        t.connect()
        assert [m.sender for m in t.fetch_updates(limit=50)] == ["99"]
        t.disconnect()

    def test_updates_without_message_advance_offset_but_deliver_nothing(
            self, token):
        client = StubHttpClient(responses=[StubResponse({"ok": True, "result": [
            {"update_id": 1, "callback_query": {"id": "x"}},
            update(2),
        ]})])
        t = make_transport(client)
        t.connect()
        fresh = t.fetch_updates(limit=50)
        assert [m.message_id for m in fresh] == ["2"]
        assert t._offset == 3
        t.disconnect()

    def test_unauthorized_maps_to_auth_error(self, token):
        client = StubHttpClient(responses=[
            StubResponse({"ok": False, "error_code": 401,
                          "description": "Unauthorized"})])
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramAuthError):
            t.fetch_updates()
        t.disconnect()

    def test_api_error_maps_to_transport_error(self, token):
        client = StubHttpClient(responses=[
            StubResponse({"ok": False, "error_code": 429,
                          "description": "Too Many Requests"})])
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramTransportError):
            t.fetch_updates()
        t.disconnect()

    def test_network_error_maps_to_transport_error(self, token):
        client = StubHttpClient(fail=ConnectionError("connection reset"))
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramTransportError):
            t.fetch_updates()
        t.disconnect()

    def test_invalid_json_maps_to_transport_error(self, token):
        client = StubHttpClient(responses=[BadJsonResponse()])
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramTransportError):
            t.fetch_updates()
        t.disconnect()


class TestSend:
    def test_send_message_request_payload(self, token):
        client = StubHttpClient()
        t = make_transport(client)
        t.connect()
        t.send_message(100, "hello telegram")
        req = client.requests[0]
        assert req["url"] == "https://api.telegram.org/bot123456:SECRETTOKEN/sendMessage"
        assert req["json"] == {"chat_id": 100, "text": "hello telegram"}
        t.disconnect()

    def test_send_error_maps_to_transport_error(self, token):
        client = StubHttpClient(responses=[
            StubResponse({"ok": False, "error_code": 400,
                          "description": "chat not found"})])
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramTransportError):
            t.send_message(100, "boom")
        t.disconnect()

    def test_errors_never_leak_the_token(self, token):
        client = StubHttpClient(responses=[
            StubResponse({"ok": False, "error_code": 429,
                          "description": "Too Many Requests"})])
        t = make_transport(client)
        t.connect()
        with pytest.raises(TelegramTransportError) as excinfo:
            t.send_message(100, "hi")
        assert "SECRETTOKEN" not in str(excinfo.value)
        t.disconnect()


class TestNoNetwork:
    def test_injected_client_means_default_factory_is_never_used(
            self, token, monkeypatch):
        def _boom():
            raise AssertionError("default httpx client must not be built")
        monkeypatch.setattr(botapi_transport, "_default_client_factory",
                            _boom)
        client = StubHttpClient(responses=[StubResponse({"ok": True, "result": [
            update(1)]})])
        t = make_transport(client)
        t.connect()
        assert len(t.fetch_updates(limit=50)) == 1
        t.send_message(100, "hi")
        t.disconnect()
        # an injected client is not closed by the transport
        assert client.closed is False
