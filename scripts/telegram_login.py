#!/usr/bin/env python3
"""One-shot interactive MTProto login that creates the Telegram gateway session.

Reads CLAMS_TELEGRAM_API_ID / CLAMS_TELEGRAM_API_HASH (and optionally
CLAMS_TELEGRAM_PHONE) from the repo .env, runs Telethon's interactive login
(phone number -> code sent to your Telegram app -> 2FA password if enabled),
and writes the session file the gateway expects in CLAMS_TELEGRAM_SESSION.

Usage:
    .venv-tglogin/bin/python scripts/telegram_login.py [session-path]

Default session path: data/telegram/clams-tg  (Telethon appends ".session").
The session file authenticates the whole user account — treat it like a
password; it is gitignored (*.session).
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _dotenv(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    env_file = REPO / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip()
    return default


def main() -> int:
    from telethon import TelegramClient

    api_id = int(_dotenv("CLAMS_TELEGRAM_API_ID", "0"))
    api_hash = _dotenv("CLAMS_TELEGRAM_API_HASH")
    if api_id <= 0 or not api_hash:
        print("CLAMS_TELEGRAM_API_ID / CLAMS_TELEGRAM_API_HASH missing from .env",
              file=sys.stderr)
        return 2

    session = sys.argv[1] if len(sys.argv) > 1 else "data/telegram/clams-tg"
    session_path = Path(session)
    if not session_path.is_absolute():
        session_path = REPO / session_path
    session_path.parent.mkdir(parents=True, exist_ok=True)
    phone = _dotenv("CLAMS_TELEGRAM_PHONE") or None

    client = TelegramClient(str(session_path), api_id, api_hash)

    async def run() -> None:
        await client.start(phone=lambda: phone or input("Phone number (international, e.g. +39...): "))
        me = await client.get_me()
        print(f"LOGIN_OK user_id={me.id} username={me.username} session={session_path}")

    try:
        asyncio.run(run())
    finally:
        if client.is_connected():
            client.disconnect()  # sync in Telethon
    return 0


if __name__ == "__main__":
    sys.exit(main())
