"""Telegram transport selection: telethon (default) vs botapi.

Covers ``CLAMS_TELEGRAM_TRANSPORT`` (values telethon|botapi, default
telethon), ``CLAMS_TELEGRAM_BOT_TOKEN`` and the per-sender allowlist
``CLAMS_TELEGRAM_ALLOWED_USER_IDS``, plus the boot_guard rules: botapi
without a token fails fast, unknown transport values are rejected, and
the existing telethon path is unaffected.
"""
from __future__ import annotations

import pytest

from clams.telegram.config import (
    DEFAULT_TRANSPORT,
    TRANSPORT_BOTAPI,
    TRANSPORT_TELETHON,
    VALID_TRANSPORTS,
    TelegramConfigError,
    TelegramSettings,
)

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


class TestTransportSelection:
    def test_default_transport_is_telethon(self):
        assert make().transport == TRANSPORT_TELETHON
        assert DEFAULT_TRANSPORT == TRANSPORT_TELETHON

    def test_valid_transport_values(self):
        assert set(VALID_TRANSPORTS) == {"telethon", "botapi"}
        assert TRANSPORT_BOTAPI == "botapi"

    def test_transport_read_from_env(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        assert make().transport == "botapi"

    def test_blank_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "")
        assert make().transport == "telethon"

    def test_transport_normalized_case_and_whitespace(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "  BotAPI ")
        assert make().transport == "botapi"

    def test_transport_knobs_are_not_model_fields(self):
        # The docs-consistency guard (test_telegram_docs_consistency.py)
        # requires model_fields to match README/docs exactly; the transport
        # knobs must stay env-read properties so that contract holds.
        for name in ("transport", "bot_token", "allowed_user_ids"):
            assert name not in TelegramSettings.model_fields


class TestDefaultTelethonPathUnaffected:
    def test_default_transport_passes_guard_with_mtproto_creds(self):
        make().boot_guard()

    def test_telethon_still_requires_api_id(self):
        with pytest.raises(TelegramConfigError, match="API_ID"):
            make(api_id=0).boot_guard()

    def test_telethon_still_requires_api_hash(self):
        with pytest.raises(TelegramConfigError, match="API_HASH"):
            make(api_hash="").boot_guard()

    def test_telethon_still_requires_session(self):
        with pytest.raises(TelegramConfigError, match="SESSION"):
            make(session="").boot_guard()

    def test_disabled_skips_guard(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        TelegramSettings(_env_file=None, enabled=False).boot_guard()


class TestBotApiToken:
    def test_bot_token_read_from_env(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "123456:secret")
        assert make().bot_token == "123456:secret"

    def test_bot_token_empty_by_default(self):
        assert make().bot_token == ""

    def test_botapi_without_token_fails_guard(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        with pytest.raises(TelegramConfigError,
                           match="CLAMS_TELEGRAM_BOT_TOKEN"):
            make().boot_guard()

    def test_botapi_whitespace_token_fails_guard(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "   ")
        with pytest.raises(TelegramConfigError,
                           match="CLAMS_TELEGRAM_BOT_TOKEN"):
            make().boot_guard()

    def test_botapi_with_token_passes_guard(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "123456:secret")
        # botapi needs no MTProto credentials at all.
        make(api_id=0, api_hash="", session="").boot_guard()

    def test_guard_error_does_not_leak_token(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "  ")
        with pytest.raises(TelegramConfigError) as exc:
            make().boot_guard()
        assert "123456" not in str(exc.value)


class TestUnknownTransport:
    def test_unknown_transport_rejected(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "matrix")
        with pytest.raises(TelegramConfigError,
                           match="CLAMS_TELEGRAM_TRANSPORT"):
            make().boot_guard()

    def test_unknown_transport_rejected_even_with_full_credentials(
            self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "carrier-pigeon")
        monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "123456:secret")
        with pytest.raises(TelegramConfigError,
                           match="CLAMS_TELEGRAM_TRANSPORT"):
            make().boot_guard()

    def test_unknown_transport_error_names_valid_values(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "bot")
        with pytest.raises(TelegramConfigError) as exc:
            make().boot_guard()
        message = str(exc.value)
        assert "telethon" in message and "botapi" in message


class TestAllowedUserIds:
    def test_empty_by_default(self):
        assert make().allowed_user_ids == set()

    def test_parsing_comma_separated(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_ALLOWED_USER_IDS", " 1, 2,3,")
        assert make().allowed_user_ids == {1, 2, 3}

    def test_single_id(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_ALLOWED_USER_IDS", "42")
        assert make().allowed_user_ids == {42}

    def test_valid_list_passes_guard(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_ALLOWED_USER_IDS", "7,8")
        make().boot_guard()

    def test_bad_list_rejected_at_guard(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_ALLOWED_USER_IDS",
                           "1,not-a-number")
        with pytest.raises(TelegramConfigError,
                           match="CLAMS_TELEGRAM_ALLOWED_USER_IDS"):
            make().boot_guard()

    def test_bad_list_rejected_on_botapi_too(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_TRANSPORT", "botapi")
        monkeypatch.setenv("CLAMS_TELEGRAM_BOT_TOKEN", "123456:secret")
        monkeypatch.setenv("CLAMS_TELEGRAM_ALLOWED_USER_IDS", "oops")
        with pytest.raises(TelegramConfigError,
                           match="CLAMS_TELEGRAM_ALLOWED_USER_IDS"):
            make().boot_guard()
