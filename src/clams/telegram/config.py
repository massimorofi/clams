"""Telegram gateway configuration — pydantic Settings with boot guards.

Every field maps to an env var ``CLAMS_TELEGRAM_<FIELD_UPPER>``. This is a
deliberately *separate* settings surface from ``clams.config.Settings``: the
gateway is an optional adapter that may run in its own process, and keeping
its keys out of the core ``Settings`` preserves the ``.env.example`` parity
contract (tests/unit/test_env_parity.py) which this change may not touch.

FALLBACK NOTE: ``clams_TELEGRAM_specs.md`` was unreachable (404) when this
module was written, so the field set follows the standard MTProto user-gateway
shape (api_id / api_hash / session) described in the task instructions.

Secrets: ``api_hash`` and ``session`` must never be echoed to logs or
serialization — use :meth:`TelegramSettings.redacted` for anything printable.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: Telegram hard limit for a single message, in characters.
TELEGRAM_MAX_MESSAGE_LENGTH = 4096

#: fields whose values must never appear in logs / dumps
SECRET_FIELDS = ("api_hash", "session")


class TelegramConfigError(Exception):
    pass


class TelegramSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CLAMS_TELEGRAM_", env_file=".env",
        env_file_encoding="utf-8", extra="ignore",
    )

    # --- credentials (MTProto user session) ----------------------------------
    enabled: bool = False
    api_id: int = 0
    api_hash: str = ""
    #: path to the MTProto session file (or an opaque session string). Empty
    #: means "not configured"; a real transport may fall back to in-memory.
    session: str = ""
    #: optional phone number of the user account, for interactive login flows
    phone: str = ""

    # --- access control --------------------------------------------------------
    #: comma-separated numeric chat ids allowed to talk to Clams. Empty means
    #: the ``deny_unlisted`` policy decides.
    allowed_chat_ids: str = ""
    #: secure default: with an empty allowlist nothing is admitted. Set False
    #: only for open/dev deployments.
    deny_unlisted: bool = True

    # --- routing / limits --------------------------------------------------------
    max_message_length: int = TELEGRAM_MAX_MESSAGE_LENGTH
    poll_limit: int = 50
    #: seconds the supervisor sleeps between poll+deliver cycles
    poll_interval_s: int = 5
    #: outbound delivery attempts before the message is dead-lettered
    max_send_attempts: int = 3
    #: exponential backoff base between retries of a failing outbound message
    backoff_base_s: int = 2
    #: consecutive transport failures after which the gateway degrades
    max_consecutive_errors: int = 5

    # --- bus wiring (Clams core streams) ------------------------------------------
    inbound_stream: str = "clams:telegram:inbound"
    outbound_stream: str = "clams:telegram:outbound"
    dlq_stream: str = "clams:dlq"
    stream_group: str = "telegram"
    consumer: str = "telegram-gateway"

    @field_validator("max_message_length", mode="before")
    @classmethod
    def _check_max_len(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if not (1 <= v <= TELEGRAM_MAX_MESSAGE_LENGTH):
            raise ValueError(
                f"max_message_length must be between 1 and "
                f"{TELEGRAM_MAX_MESSAGE_LENGTH}, got {v}")
        return v

    @field_validator("max_send_attempts", mode="before")
    @classmethod
    def _check_attempts(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 1:
            raise ValueError(f"max_send_attempts must be >= 1, got {v}")
        return v

    @field_validator("poll_limit", mode="before")
    @classmethod
    def _check_poll_limit(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if not (1 <= v <= 200):
            raise ValueError(f"poll_limit must be between 1 and 200, got {v}")
        return v

    @field_validator("poll_interval_s", mode="before")
    @classmethod
    def _check_poll_interval(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 1:
            raise ValueError(f"poll_interval_s must be >= 1, got {v}")
        return v

    @field_validator("backoff_base_s", mode="before")
    @classmethod
    def _check_backoff(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 0:
            raise ValueError(f"backoff_base_s must be >= 0, got {v}")
        return v

    @field_validator("max_consecutive_errors", mode="before")
    @classmethod
    def _check_consec(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 1:
            raise ValueError(f"max_consecutive_errors must be >= 1, got {v}")
        return v

    # ------------------------------------------------------------------ helpers
    def allowed_chats(self) -> set[int]:
        """Parsed allowlist from ``allowed_chat_ids``."""
        out: set[int] = set()
        for item in self.allowed_chat_ids.split(","):
            item = item.strip()
            if item:
                out.add(int(item))
        return out

    def is_allowed(self, chat_id: int) -> bool:
        """Admission policy for one inbound chat id."""
        allowed = self.allowed_chats()
        if allowed:
            return chat_id in allowed
        return not self.deny_unlisted

    def redacted(self) -> dict[str, Any]:
        """Printable view: secrets replaced by a fixed marker, never echoed."""
        data = self.model_dump()
        for name in SECRET_FIELDS:
            if data.get(name):
                data[name] = "***"
        return data

    # ------------------------------------------------------------------ guards
    def boot_guard(self) -> None:
        """Fail fast when the gateway is enabled but unusable.

        Error messages must never contain secret material (the hash value or
        the session string), only the name of the missing variable.
        """
        if not self.enabled:
            return
        if self.api_id <= 0:
            raise TelegramConfigError(
                "CLAMS_TELEGRAM_API_ID is required when the Telegram gateway "
                "is enabled (positive MTProto api_id).")
        if not self.api_hash.strip():
            raise TelegramConfigError(
                "CLAMS_TELEGRAM_API_HASH is required when the Telegram "
                "gateway is enabled.")
        if not self.session.strip():
            raise TelegramConfigError(
                "CLAMS_TELEGRAM_SESSION is required when the Telegram gateway "
                "is enabled (session file path or session string).")
        try:
            self.allowed_chats()
        except ValueError as exc:
            raise TelegramConfigError(
                "CLAMS_TELEGRAM_ALLOWED_CHAT_IDS must be a comma-separated "
                f"list of numeric chat ids: {exc}") from None


@lru_cache(maxsize=1)
def get_telegram_settings() -> TelegramSettings:
    return TelegramSettings()


def reset_telegram_settings_cache() -> None:
    get_telegram_settings.cache_clear()


def is_secret_field(name: str) -> bool:
    """True for gateway settings whose value must never be logged."""
    return name in SECRET_FIELDS


def telegram_enabled(settings: Optional[TelegramSettings] = None) -> bool:
    settings = settings or get_telegram_settings()
    return bool(settings.enabled)
