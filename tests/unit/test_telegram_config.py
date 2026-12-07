"""Telegram gateway configuration: env handling, boot guards, secrets.

FALLBACK NOTE: written against the standard MTProto user-gateway config shape
because clams_TELEGRAM_specs.md was unreachable (404).
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from clams.telegram.config import (
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TelegramConfigError,
    TelegramSettings,
    is_secret_field,
    telegram_enabled,
)

GOOD = {"enabled": True, "api_id": 12345, "api_hash": "deadbeef" * 4,
        "session": "/data/tg.session"}


def make(**overrides) -> TelegramSettings:
    params = dict(GOOD)
    params.update(overrides)
    return TelegramSettings(_env_file=None, **params)


class TestDefaults:
    def test_gateway_off_by_default(self):
        s = TelegramSettings(_env_file=None)
        assert s.enabled is False
        assert telegram_enabled(s) is False

    def test_chunk_limit_matches_telegram_hard_cap(self):
        s = TelegramSettings(_env_file=None)
        assert s.max_message_length == TELEGRAM_MAX_MESSAGE_LENGTH == 4096

    def test_secure_default_denies_unlisted(self):
        s = TelegramSettings(_env_file=None)
        assert s.deny_unlisted is True
        assert s.is_allowed(42) is False

    def test_env_prefix_is_clams_telegram(self, monkeypatch):
        monkeypatch.setenv("CLAMS_TELEGRAM_API_ID", "777")
        monkeypatch.setenv("CLAMS_TELEGRAM_API_HASH", "abc")
        monkeypatch.setenv("CLAMS_TELEGRAM_SESSION", "s")
        monkeypatch.setenv("CLAMS_TELEGRAM_ENABLED", "true")
        s = TelegramSettings(_env_file=None)
        assert s.api_id == 777
        assert s.api_hash == "abc"
        assert telegram_enabled(s) is True


class TestBootGuard:
    def test_disabled_skips_guard(self):
        TelegramSettings(_env_file=None, enabled=False).boot_guard()

    def test_requires_api_id(self):
        with pytest.raises(TelegramConfigError, match="API_ID"):
            make(api_id=0).boot_guard()

    def test_requires_api_hash(self):
        with pytest.raises(TelegramConfigError, match="API_HASH"):
            make(api_hash="").boot_guard()

    def test_requires_session(self):
        with pytest.raises(TelegramConfigError, match="SESSION"):
            make(session="").boot_guard()

    def test_valid_credentials_pass(self):
        make().boot_guard()

    def test_guard_message_never_leaks_secrets(self):
        s = make(api_hash="s3cr3t-hash", session="s3cr3t-session")
        with pytest.raises(TelegramConfigError) as exc:
            make(api_hash="s3cr3t-hash", session="").boot_guard()
        assert "s3cr3t-hash" not in str(exc.value)
        assert "s3cr3t-session" not in str(exc.value)
        assert s.enabled

    def test_bad_allowlist_rejected_at_guard(self):
        with pytest.raises(TelegramConfigError, match="ALLOWED_CHAT_IDS"):
            make(allowed_chat_ids="1,not-a-number").boot_guard()


class TestValidation:
    def test_max_message_length_above_telegram_cap_rejected(self):
        with pytest.raises(ValidationError):
            TelegramSettings(_env_file=None, max_message_length=4097)

    def test_max_message_length_zero_rejected(self):
        with pytest.raises(ValidationError):
            TelegramSettings(_env_file=None, max_message_length=0)

    def test_max_send_attempts_must_be_positive(self):
        with pytest.raises(ValidationError):
            TelegramSettings(_env_file=None, max_send_attempts=0)

    def test_backoff_must_not_be_negative(self):
        with pytest.raises(ValidationError):
            TelegramSettings(_env_file=None, backoff_base_s=-1)


class TestAllowlist:
    def test_parsing_comma_separated(self):
        s = make(allowed_chat_ids=" 1, 2,3,")
        assert s.allowed_chats() == {1, 2, 3}
        assert s.is_allowed(2) is True
        assert s.is_allowed(99) is False

    def test_empty_allowlist_denies_by_default(self):
        assert make(allowed_chat_ids="").is_allowed(7) is False

    def test_empty_allowlist_allows_when_open(self):
        assert make(allowed_chat_ids="", deny_unlisted=False).is_allowed(7)


class TestSecrets:
    def test_redacted_hides_hash_and_session(self):
        s = make()
        red = s.redacted()
        assert red["api_hash"] == "***"
        assert red["session"] == "***"
        assert GOOD["api_hash"] not in str(red)

    def test_secret_field_classification(self):
        assert is_secret_field("api_hash")
        assert is_secret_field("session")
        assert not is_secret_field("api_id")
        assert not is_secret_field("allowed_chat_ids")
