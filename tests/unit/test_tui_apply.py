"""Admin TUI apply paths: validation, .env in-place edit, command transport."""
from __future__ import annotations

import json
import pytest

pytest.importorskip("textual")  # the tui extra is optional; skip, don't error

from clams.db import connect, migrate  # noqa: E402
from clams_admin.tui.app import validate_input  # noqa: E402
from clams_admin.tui.client import Client  # noqa: E402
from clams_admin.tui.model import build_model  # noqa: E402


@pytest.fixture()
def rows(tmp_path):
    return {r.name: r for r in build_model(tmp_path).rows}


# ------------------------------------------------------------ validation
def test_validate_editable_uses_coerce(rows):
    assert validate_input(rows["max_turns"], "60") == 60
    with pytest.raises(ValueError):
        validate_input(rows["max_turns"], "9999")   # outside 1..500


def test_validate_env_only_types(rows):
    assert validate_input(rows["lease_dispatch_s"], "700") == 700
    assert validate_input(rows["merge_to_base_on_done"], "false") is False
    assert validate_input(rows["claudio_ui_url"], "http://h:1") == "http://h:1"
    with pytest.raises(ValueError):
        validate_input(rows["lease_dispatch_s"], "soon")


# ----------------------------------------------------------------- .env
def test_apply_env_preserves_comments_and_appends(tmp_path):
    (tmp_path / ".env").write_text(
        "# keep me\nCLAMS_API_TOKEN=tok\n", encoding="utf-8")
    Client(tmp_path).apply_env({"CLAMS_API_TOKEN": "new",
                                "CLAMS_MAX_ATTEMPTS": "5"})
    text = (tmp_path / ".env").read_text()
    assert "# keep me" in text
    assert "CLAMS_API_TOKEN=new" in text
    assert "CLAMS_MAX_ATTEMPTS=5" in text


# ------------------------------------------------------------- transport
def test_settings_patch_prefers_api(tmp_path, monkeypatch):
    posted = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"command_id": 7, "status": "new"}

    def fake_post(url, headers=None, timeout=None, json=None):
        posted.update(url=url, body=json)
        return Resp()

    monkeypatch.setattr("httpx.post", fake_post)
    cid = Client(tmp_path).settings_patch({"max_turns": 60})
    assert cid == 7
    assert posted["body"]["kind"] == "settings_patch"
    assert posted["body"]["payload"] == {"settings": {"max_turns": 60}}
    assert posted["body"]["issued_by"] == "clams-admin-tui"


def test_settings_patch_db_fallback(tmp_path, monkeypatch):
    db = tmp_path / "clams.db"
    conn = connect(str(db))
    migrate(conn)
    conn.close()
    monkeypatch.setenv("CLAMS_ADMIN_DB_PATH", str(db))
    monkeypatch.setenv("CLAMS_ADMIN_API_URL", "http://127.0.0.1:1")  # dead
    cid = Client(tmp_path).settings_patch({"max_turns": 61})
    conn = connect(str(db), read_only=True)
    row = conn.execute("SELECT * FROM commands WHERE command_id=?",
                       (cid,)).fetchone()
    conn.close()
    assert row["kind"] == "settings_patch"
    assert json.loads(row["payload"]) == {"settings": {"max_turns": 61}}
    assert row["issued_by"] == "clams-admin-tui"


def test_wait_command_polls_until_terminal(tmp_path, monkeypatch):
    seq = iter([{"status": "new"}, {"status": "applied", "result": {}}])
    c = Client(tmp_path)
    monkeypatch.setattr(c, "_command_row", lambda cid: next(seq))
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert c.wait_command(1)["status"] == "applied"
