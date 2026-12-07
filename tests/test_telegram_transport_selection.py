"""Config-driven Telegram transport selection at gateway startup.

Covers the three deliverables of the transport-selection wiring:

* ``clams.telegram.gateway.build_transport`` returns a
  :class:`BotApiTransport` when ``CLAMS_TELEGRAM_TRANSPORT=botapi`` (with
  the bot token and the per-sender allowlist travelling through the
  settings) and a :class:`TelethonTransport` when the value is
  ``telethon`` or unset;
* ``docker-compose.yml`` defines the gateway service with both
  ``CLAMS_TELEGRAM_TRANSPORT`` and ``CLAMS_TELEGRAM_BOT_TOKEN`` in that
  service's ``environment``;
* the docs carry the Bot API section (distinct bot identity, BotFather
  token, per-sender allowlist, no Saved Messages echo workaround).
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from clams.telegram.botapi_transport import BotApiTransport
from clams.telegram.config import TelegramConfigError, TelegramSettings
from clams.telegram.gateway import build_transport
from clams.telegram.telethon_transport import TelethonTransport

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yml"
BOTAPI_DOC = ROOT / "docs" / "telegram-botapi.md"

MTPROTO = {"enabled": True, "api_id": 12345, "api_hash": "deadbeef" * 4,
           "session": "/data/tg.session"}


def make(**overrides) -> TelegramSettings:
    params = dict(MTPROTO)
    params.update(overrides)
    return TelegramSettings(_env_file=None, **params)


@pytest.fixture(autouse=True)
def _clean_transport_env(monkeypatch):
    for var in ("CLAMS_TELEGRAM_TRANSPORT", "CLAMS_TELEGRAM_BOT_TOKEN",
                "CLAMS_TELEGRAM_ALLOWED_USER_IDS"):
        monkeypatch.delenv(var, raising=False)


# ------------------------------------------------------- transport selection
class TestTransportSelectionEntryPoint:
    def test_botapi_returns_bot_api_transport(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        transport = build_transport(make())
        assert isinstance(transport, BotApiTransport)

    def test_botapi_passes_token_and_allowed_user_ids(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "123:secret-token")
        monkeypatch.setenv("CLAMS_TELEGRAM_ALLOWED_USER_IDS", "11, 22")
        settings = make()
        transport = build_transport(settings)
        assert isinstance(transport, BotApiTransport)
        # the transports read both knobs off the settings they are given
        assert transport.settings is settings
        assert settings.bot_token == "123:secret-token"
        assert settings.allowed_user_ids == {11, 22}

    def test_telethon_returns_telethon_transport(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "telethon")
        assert isinstance(build_transport(make()), TelethonTransport)

    def test_unset_defaults_to_telethon_transport(self):
        assert isinstance(build_transport(make()), TelethonTransport)

    def test_unknown_transport_is_rejected(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "carrier-pigeon")
        with pytest.raises(TelegramConfigError, match="CLAMS_TELEGRAM_TRANSPORT"):
            build_transport(make())


# ------------------------------------------------------------------ compose
def _gateway_service_env() -> dict:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = compose["services"]
    # the gateway service is the one running the `telegram` supervisor
    gateways = [svc for svc in services.values()
                if svc.get("command") == ["telegram"]]
    assert len(gateways) == 1, "exactly one gateway service expected"
    return gateways[0]["environment"]


class TestComposeGatewayEnvironment:
    def test_gateway_service_lists_transport_vars(self):
        env = _gateway_service_env()
        assert "CLAMS_TELEGRAM_TRANSPORT" in env
        assert "CLAMS_TELEGRAM_BOT_TOKEN" in env

    def test_gateway_service_keeps_shared_clams_env(self):
        # the service-level environment must merge (not replace) the
        # shared clams environment, or the container loses its wiring.
        env = _gateway_service_env()
        assert "CLAMS_REDIS_URL" in env


# -------------------------------------------------------------------- docs
class TestBotApiDocs:
    def test_botapi_doc_exists_with_section_headings(self):
        assert BOTAPI_DOC.is_file(), "docs/telegram-botapi.md is missing"
        page = BOTAPI_DOC.read_text(encoding="utf-8")
        assert "distinct bot identity" in page
        assert "## Configuration (BotFather token)" in page
        assert "## Per-sender allowlist" in page
        assert "Saved Messages" in page

    def test_botapi_doc_explains_no_echo_workaround(self):
        page = BOTAPI_DOC.read_text(encoding="utf-8")
        assert "CLAMS_TELEGRAM_TRANSPORT=botapi" in page
        assert "CLAMS_TELEGRAM_BOT_TOKEN" in page
        assert "CLAMS_TELEGRAM_ALLOWED_USER_IDS" in page
        # the core claim: getUpdates never delivers the bot's own messages
        assert "never\ndelivers the bot's own messages" in page

    def test_gateway_doc_links_the_botapi_page(self):
        page = (ROOT / "docs" / "telegram-gateway.md").read_text(
            encoding="utf-8")
        assert "telegram-botapi.md" in page
