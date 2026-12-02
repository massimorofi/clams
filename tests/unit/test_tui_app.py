"""Headless smoke test of the Textual app (offline mode, no real API)."""
from __future__ import annotations

import pytest

pytest.importorskip("textual")  # the tui extra is optional; skip, don't error

from textual.widgets import DataTable  # noqa: E402

from clams_admin.tui.app import ConfigTui  # noqa: E402
from clams_admin.tui.client import Client  # noqa: E402


async def test_app_boots_offline_and_fills_table(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("CLAMS_MAX_ATTEMPTS=5\n", encoding="utf-8")
    monkeypatch.setattr(Client, "fetch", lambda self: (None, None, "offline"))
    app = ConfigTui(root=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause(1.0)
        assert app.model is not None
        assert app.model.status.api_ok is False
        table = app.query_one("#table", DataTable)
        # first group is "paths" — 4 fields
        assert table.row_count == 4


async def test_staged_marker_and_unstage(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("", encoding="utf-8")
    monkeypatch.setattr(Client, "fetch", lambda self: (None, None, "offline"))
    app = ConfigTui(root=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause(1.0)
        # stage a runtime field and confirm the table marks it
        app.staged["max_attempts"] = 5
        app._fill_table()
        table = app.query_one("#table", DataTable)
        # switch to the limits group where max_attempts lives
        from textual.widgets import OptionList
        ol = app.query_one("#groups", OptionList)
        ol.highlighted = app.model.groups.index("limits")
        app._fill_table()
        keys = [table.get_row_at(i)[0] for i in range(table.row_count)]
        assert "max_attempts" in keys
        row = table.get_row_at(keys.index("max_attempts"))
        assert "●" in row


async def test_validate_rejects_out_of_range(tmp_path):
    from clams_admin.tui.app import validate_input
    from clams_admin.tui.model import build_model
    rows = {r.name: r for r in build_model(tmp_path).rows}
    try:
        validate_input(rows["max_attempts"], "99")   # max is 10
        raise AssertionError("should have raised")
    except ValueError:
        pass
