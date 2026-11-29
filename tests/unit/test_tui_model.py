"""Admin TUI read model: layering default < .env < override, masking, drift."""
from __future__ import annotations

from clams_admin.tui.model import build_model, env_key, parse_env_value


def _root(tmp_path, env_text):
    (tmp_path / ".env").write_text(env_text, encoding="utf-8")
    return tmp_path


def _rows(m):
    return {r.name: r for r in m.rows}


def test_env_key_mapping():
    assert env_key("max_turns") == "CLAMS_MAX_TURNS"


def test_parse_env_value_types():
    assert parse_env_value("true", bool) is True
    assert parse_env_value("False", bool) is False
    assert parse_env_value("42 ", int) == 42
    assert parse_env_value("1.5", float) == 1.5


def test_layering_override_beats_env_beats_default(tmp_path):
    root = _root(tmp_path, "CLAMS_MAX_ATTEMPTS=5\n")
    m = build_model(root,
                    api_config={"overrides": {"max_turns": 60}},
                    api_overview={"paused": False, "executors": [{}]},
                    api_url="http://x")
    rows = _rows(m)
    assert (rows["max_turns"].source, rows["max_turns"].value) == \
        ("override", 60)
    assert (rows["max_attempts"].source, rows["max_attempts"].value) == \
        (".env", 5)
    assert rows["max_replans"].source == "default"
    assert rows["max_attempts"].editable is True
    assert rows["max_turns"].editable is True
    assert m.status.api_ok and m.status.executors_live == 1


def test_secrets_are_masked(tmp_path):
    root = _root(tmp_path, "CLAMS_API_TOKEN=abc123secret\n")
    m = build_model(root)
    row = _rows(m)["api_token"]
    assert row.secret is True
    assert row.display == "••••••"
    assert "abc123secret" not in row.display


def test_drift_flags_unknown_clams_key_only(tmp_path):
    root = _root(tmp_path,
                 "CLAMS_MAX_WALL_S=100\nCLAUDIO_EXECUTOR_IMAGE=x\n")
    m = build_model(root)
    assert any("MAX_WALL_S" in d for d in m.drift)
    assert not any("CLAUDIO_EXECUTOR_IMAGE" in d for d in m.drift)


def test_api_offline_status(tmp_path):
    root = _root(tmp_path, "")
    m = build_model(root, api_error="connection refused")
    assert m.status.api_ok is False
    assert "unreachable" in m.status.summary()
    # env/default layers still render
    assert _rows(m)["max_attempts"].source == "default"


def test_groups_cover_every_field(tmp_path):
    from clams.config import SETTINGS_GROUPS, Settings
    assert set(SETTINGS_GROUPS) == set(Settings.model_fields)
