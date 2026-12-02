"""GET /api/v1/services — the compose liveness panel.

Fully hermetic: Redis, both Claudio agents and the claudio-ui container are
monkeypatched inside ``src/clams/api/service_probe``, so this file opens zero
sockets. Every test is a plain ``def`` (no asyncio anywhere).
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app, service_probe
from clams.config import Settings
from clams.db import connect, migrate, repo_executors, repo_runtime

TOKEN = "test-token"

#: exactly the seven services the UI lists
EXPECTED_NAMES = ["api", "planner", "executor-runner", "redis",
                  "claudio-planner", "claudio-executor", "claudio-ui"]
ROW_FIELDS = {"name", "status", "probe", "age_s", "detail"}
ALLOWED_STATUS = {"up", "stale", "down", "unconfigured"}


@pytest.fixture()
def app_db(tmp_path):
    path = str(tmp_path / "services.db")
    conn = connect(path)
    migrate(conn)
    yield conn, path
    conn.close()


@pytest.fixture()
def settings(app_db):
    """Default Settings (so executor_offline_after_s is the shipped 90) with
    the tmp DB and stub-friendly agent URLs. No new Settings fields."""
    _, path = app_db
    return Settings(_env_file=None, db_path=path, api_token=TOKEN,
                    claudio_planner_url="http://claudio-planner.stub:1072",
                    claudio_executor_url="http://claudio-executor.stub:1073")


@pytest.fixture()
def client(settings, app_db):
    _, path = app_db
    with TestClient(create_app(settings)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        yield c


@pytest.fixture()
def seeded(app_db):
    """Fresh planner heartbeat + fresh executor heartbeat, as the live loop
    would have written them seconds ago."""
    conn, _ = app_db
    repo_runtime.heartbeat(conn)
    repo_executors.upsert_alive(conn, "executor-1", "2.0.0", 1)
    conn.commit()
    return conn


class _Behaviour:
    """Knobs for the four stubbed upstreams."""

    def __init__(self):
        self.redis = True
        self.planner = True
        self.executor = True
        self.ui = 200
        self.boom: set[str] = set()

    def break_(self, *names):
        """Make a probe raise instead of returning a negative answer."""
        self.boom.update(names)


@pytest.fixture()
def stubs(monkeypatch):
    """Stub every network primitive the probe module touches."""
    beh = _Behaviour()
    beh.calls = {"bus": 0, "claudio": 0, "http": 0}

    class StubBus:
        def __init__(self, url):
            self.url = url

        def ping(self):
            beh.calls["bus"] += 1
            if "redis" in beh.boom:
                raise RuntimeError("bus exploded")
            return beh.redis

    class StubClaudioClient:
        def __init__(self, base_url, auth_token="", **kwargs):
            self.base_url = base_url
            self.key = "planner" if "planner" in base_url else "executor"

        def health(self):
            beh.calls["claudio"] += 1
            if self.key in beh.boom:
                raise RuntimeError(f"{self.key} exploded")
            return getattr(beh, self.key)

    def stub_http_status(url, timeout):
        beh.calls["http"] += 1
        if "ui" in beh.boom:
            raise RuntimeError("ui exploded")
        assert timeout <= 2.0, "each probe must fit in a 2s budget"
        return beh.ui

    monkeypatch.setattr(service_probe, "make_bus", StubBus)
    monkeypatch.setattr(service_probe, "ClaudioClient", StubClaudioClient)
    monkeypatch.setattr(service_probe, "_http_status", stub_http_status)
    monkeypatch.setenv(service_probe.UI_URL_ENV, "http://claudio-ui.stub:1075")
    return beh


def _by_name(payload):
    return {s["name"]: s for s in payload["services"]}


# ------------------------------------------------------------------ shape
def test_services_lists_exactly_the_seven_ui_services(client, stubs, seeded):
    r = client.get("/api/v1/services")
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body.get("probed_at"), str) and body["probed_at"]
    names = [s["name"] for s in body["services"]]
    assert sorted(names) == sorted(EXPECTED_NAMES)
    assert len(names) == 7
    for row in body["services"]:
        assert set(row) == ROW_FIELDS
        assert isinstance(row["probe"], str) and row["probe"].strip()
        assert row["status"] in ALLOWED_STATUS
        assert isinstance(row["detail"], str)
        assert row["age_s"] is None or isinstance(row["age_s"], (int, float))


def test_service_names_are_stable_and_ordered(client, stubs, seeded):
    body = client.get("/api/v1/services").json()
    assert [s["name"] for s in body["services"]] == EXPECTED_NAMES


# ------------------------------------------------------------------- happy
def test_all_seven_report_up_when_upstreams_are_healthy(client, stubs, seeded):
    body = client.get("/api/v1/services").json()
    rows = _by_name(body)
    assert {s["status"] for s in body["services"]} == {"up"}, rows
    # the DB-backed rows carry a real measured age, not a placeholder
    assert rows["planner"]["age_s"] is not None and rows["planner"]["age_s"] < 60
    assert rows["executor-runner"]["age_s"] is not None
    assert rows["executor-runner"]["age_s"] <= 90
    # proof the panel went through the stubs and opened nothing real
    assert stubs.calls == {"bus": 1, "claudio": 2, "http": 1}


def test_probe_targets_are_human_readable(client, stubs, seeded):
    rows = _by_name(client.get("/api/v1/services").json())
    assert "heartbeat" in rows["planner"]["probe"]
    assert "heartbeat" in rows["executor-runner"]["probe"]
    assert rows["redis"]["probe"].startswith("redis PING")
    assert rows["claudio-planner"]["probe"].endswith("/healthz")
    assert rows["claudio-executor"]["probe"].endswith("/healthz")
    assert rows["claudio-ui"]["probe"] == "http://claudio-ui.stub:1075"


# --------------------------------------------------------------- negatives
def test_single_failing_agent_only_downs_its_own_row(client, stubs, seeded):
    stubs.planner = False
    body = client.get("/api/v1/services").json()
    rows = _by_name(body)
    assert rows["claudio-planner"]["status"] == "down"
    others = [n for n in EXPECTED_NAMES if n != "claudio-planner"]
    assert [rows[n]["status"] for n in others] == ["up"] * 6


def test_stale_heartbeats_report_stale_not_up(client, stubs, seeded):
    conn = seeded
    conn.execute("UPDATE runtime_state SET value='2000-01-01 00:00:00' "
                 "WHERE key='heartbeat'")
    conn.execute("UPDATE executors SET last_seen='2000-01-01 00:00:00'")
    conn.commit()
    rows = _by_name(client.get("/api/v1/services").json())
    assert rows["planner"]["status"] == "stale"
    assert rows["executor-runner"]["status"] == "stale"
    assert rows["planner"]["age_s"] > 60


def test_missing_heartbeats_report_down(client, stubs, seeded):
    conn = seeded
    conn.execute("DELETE FROM runtime_state WHERE key='heartbeat'")
    conn.execute("DELETE FROM executors")
    conn.commit()
    rows = _by_name(client.get("/api/v1/services").json())
    assert rows["planner"]["status"] == "down"
    assert rows["executor-runner"]["status"] == "down"
    assert "no" in rows["executor-runner"]["detail"].lower()


def test_ui_unconfigured_when_env_var_unset(client, stubs, seeded, monkeypatch):
    monkeypatch.delenv(service_probe.UI_URL_ENV, raising=False)
    r = client.get("/api/v1/services")
    assert r.status_code == 200
    rows = _by_name(r.json())
    assert rows["claudio-ui"]["status"] == "unconfigured"
    assert service_probe.UI_URL_ENV in rows["claudio-ui"]["detail"]
    assert rows["claudio-ui"]["probe"].strip()
    others = [n for n in EXPECTED_NAMES if n != "claudio-ui"]
    assert [rows[n]["status"] for n in others] == ["up"] * 6


def test_ui_empty_env_var_is_unconfigured_too(client, stubs, seeded, monkeypatch):
    monkeypatch.setenv(service_probe.UI_URL_ENV, "   ")
    rows = _by_name(client.get("/api/v1/services").json())
    assert rows["claudio-ui"]["status"] == "unconfigured"


def test_ui_non_2xx_is_down(client, stubs, seeded):
    stubs.ui = 503
    rows = _by_name(client.get("/api/v1/services").json())
    assert rows["claudio-ui"]["status"] == "down"
    assert "503" in rows["claudio-ui"]["detail"]


def test_ui_redirect_counts_as_up(client, stubs, seeded):
    stubs.ui = 302
    rows = _by_name(client.get("/api/v1/services").json())
    assert rows["claudio-ui"]["status"] == "up"


@pytest.mark.parametrize("broken,expected", [
    ("redis", "redis"),
    ("planner", "claudio-planner"),
    ("executor", "claudio-executor"),
    ("ui", "claudio-ui"),
])
def test_a_raising_probe_degrades_to_down_never_a_500(client, stubs, seeded,
                                                      broken, expected):
    stubs.break_(broken)
    r = client.get("/api/v1/services")
    assert r.status_code == 200
    rows = _by_name(r.json())
    assert rows[expected]["status"] == "down"
    assert rows[expected]["probe"].strip()
    others = [n for n in EXPECTED_NAMES if n != expected]
    assert [rows[n]["status"] for n in others] == ["up"] * 6


def test_a_wedged_upstream_degrades_to_down_without_hanging(stubs, settings,
                                                           seeded, monkeypatch):
    """A probe that never returns must cost the panel <=2s, not the request."""
    import time as _time

    def wedged(url, timeout):
        _time.sleep(3.0)
        return 200

    monkeypatch.setattr(service_probe, "_http_status", wedged)
    started = _time.monotonic()
    rows = service_probe.probe_all(settings, connect(settings.db_path,
                                                     read_only=True))
    elapsed = _time.monotonic() - started
    row = [r for r in rows if r["name"] == "claudio-ui"][0]
    assert row["status"] == "down"
    assert elapsed < 2.6, f"the probe budget was not enforced: {elapsed:.2f}s"


def test_probe_all_never_raises_on_a_dead_connection(stubs, settings, seeded):
    """The contract lives in probe_all: a closed connection cannot escape."""
    ro = connect(settings.db_path, read_only=True)
    ro.close()
    rows = service_probe.probe_all(settings, ro)
    assert [r["name"] for r in rows] == EXPECTED_NAMES
    assert rows[0]["status"] == "down"          # api: quick_check blew up
    assert all(r["probe"].strip() for r in rows)
    assert all(r["status"] in ALLOWED_STATUS for r in rows)


# ------------------------------------------------------------------- auth
def test_services_requires_token(app_db, stubs, seeded):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        assert c.get("/api/v1/services").status_code != 200
        assert c.get("/api/v1/services").status_code == 401
        c.headers["Authorization"] = "Bearer wrong"
        assert c.get("/api/v1/services").status_code != 200


# -------------------------------------------------------------- overview
def test_overview_publishes_executor_offline_after_s(client, seeded):
    body = client.get("/api/v1/overview").json()
    assert body["executor_offline_after_s"] == 90


def test_overview_offline_threshold_tracks_settings(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN,
                 executor_alive_interval_s=10)
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        assert c.get("/api/v1/overview").json()["executor_offline_after_s"] == 30
