"""claudio-ui probe URL vs browser-facing URL.

The probe runs inside the api container (docker DNS name), the link served
to the browser must be the public address from .env. Compose used to
hardcode the internal address into CLAMS_CLAUDIO_UI_URL itself, which made
the panel green but every browser link unreachable.
"""
from __future__ import annotations

from pathlib import Path

from clams.api import service_probe


def test_probe_prefers_internal_override(monkeypatch):
    monkeypatch.setenv(service_probe.UI_PROBE_URL_ENV, "http://claudio-ui:8080")
    monkeypatch.setenv(service_probe.UI_URL_ENV, "http://192.168.1.172:1076")
    assert service_probe.ui_target_url() == "http://claudio-ui:8080"


def test_probe_falls_back_to_public_url(monkeypatch):
    monkeypatch.delenv(service_probe.UI_PROBE_URL_ENV, raising=False)
    monkeypatch.setenv(service_probe.UI_URL_ENV, "http://192.168.1.172:1076")
    assert service_probe.ui_target_url() == "http://192.168.1.172:1076"


def test_probe_unset_both_ways(monkeypatch):
    monkeypatch.delenv(service_probe.UI_PROBE_URL_ENV, raising=False)
    monkeypatch.delenv(service_probe.UI_URL_ENV, raising=False)
    assert service_probe.ui_target_url() == ""


def test_compose_does_not_hardcode_the_public_var():
    """The browser-facing var must come from .env only; compose may set the
    probe override but never CLAMS_CLAUDIO_UI_URL itself."""
    text = (Path(__file__).parents[2] / "docker-compose.yml").read_text()
    assert "CLAMS_CLAUDIO_UI_URL:" not in text
    assert "CLAMS_CLAUDIO_UI_PROBE_URL:" in text
