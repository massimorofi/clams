"""Transport for the admin TUI: API-first, direct-DB fallback.

Reads and runtime writes go to the API (``http://127.0.0.1:1075`` by default,
the published compose port) with the bearer token from the root ``.env``.
When the API is unreachable, runtime changes fall back to inserting a
``settings_patch`` command directly into the DB at ``CLAMS_ADMIN_DB_PATH``
(same write the API itself performs — the planner stays the sole state
writer). ``.env`` edits are always local file edits.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from ..envfile import EnvFile

__all__ = ["Client"]

DEFAULT_API_URL = "http://127.0.0.1:1075"
API_PREFIX = "/api/v1"
ISSUER = "clams-admin-tui"


class Client:
    def __init__(self, root: Path):
        self.root = Path(root)
        env = EnvFile.load(self.root / ".env") \
            if (self.root / ".env").is_file() else EnvFile()
        self.token = (env.get("CLAMS_API_TOKEN")
                      or os.environ.get("CLAMS_API_TOKEN") or "")
        self.base_url = (os.environ.get("CLAMS_ADMIN_API_URL")
                         or DEFAULT_API_URL).rstrip("/")
        self.db_path = os.environ.get("CLAMS_ADMIN_DB_PATH") or ""

    # ------------------------------------------------------------- reads
    def fetch(self) -> tuple[Optional[dict], Optional[dict], str]:
        """Return (config, overview, error). config/overview are None on
        API failure; error is a short human string."""
        try:
            cfg = self._get("/config")
            ovw = self._get("/overview")
            return cfg, ovw, ""
        except Exception as exc:  # noqa: BLE001 - any transport failure
            return None, None, str(exc) or exc.__class__.__name__

    def _get(self, path: str) -> dict:
        r = httpx.get(f"{self.base_url}{API_PREFIX}{path}",
                      headers=self._headers(), timeout=5)
        r.raise_for_status()
        return r.json()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    # ------------------------------------------------------- runtime write
    def settings_patch(self, settings: dict[str, Any]) -> int:
        """Submit a settings_patch command; returns the command id."""
        try:
            r = httpx.post(f"{self.base_url}{API_PREFIX}/commands",
                           headers=self._headers(), timeout=5,
                           json={"kind": "settings_patch",
                                 "payload": {"settings": settings},
                                 "issued_by": ISSUER})
            r.raise_for_status()
            return int(r.json()["command_id"])
        except Exception:  # noqa: BLE001 - fall back to direct DB insert
            return self._settings_patch_db(settings)

    def _settings_patch_db(self, settings: dict[str, Any]) -> int:
        if not self.db_path:
            raise RuntimeError(
                "API unreachable and CLAMS_ADMIN_DB_PATH not set — cannot "
                "submit the change")
        from clams.db import connect
        from clams.db.conn import immediate
        from clams.db.repo_commands import insert_command
        conn = connect(self.db_path)
        try:
            with immediate(conn):
                return insert_command(conn, "settings_patch",
                                      {"settings": settings}, ISSUER)
        finally:
            conn.close()

    def wait_command(self, command_id: int, timeout_s: float = 30.0) -> dict:
        """Poll the command row until it leaves 'new'. Returns the row dict
        (status: applied | rejected | new on timeout)."""
        deadline = time.time() + timeout_s
        row: dict = {"status": "new"}
        while time.time() < deadline:
            row = self._command_row(command_id)
            if row.get("status") != "new":
                return row
            time.sleep(0.5)
        return row

    def _command_row(self, command_id: int) -> dict:
        try:
            r = httpx.get(f"{self.base_url}{API_PREFIX}/commands/{command_id}",
                          headers=self._headers(), timeout=5)
            r.raise_for_status()
            return r.json()
        except Exception:  # noqa: BLE001
            return self._command_row_db(command_id)

    def _command_row_db(self, command_id: int) -> dict:
        if not self.db_path:
            return {"status": "new"}
        from clams.db import connect
        from clams.db.repo_commands import get as get_command
        conn = connect(self.db_path, read_only=True)
        try:
            row = get_command(conn, command_id)
            return dict(row) if row else {"status": "new"}
        finally:
            conn.close()

    # ---------------------------------------------------------- env write
    def apply_env(self, changes: dict[str, str]) -> None:
        """Edit the root .env in place (comments/order preserved)."""
        doc = EnvFile.load(self.root / ".env")
        for key, value in changes.items():
            doc.set(key, value)
        doc.save()
