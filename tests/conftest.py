"""Shared fixtures for the Clams v2 test suite."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from clams.db import connect, migrate  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _hermetic_clams_env():
    """Run the whole pytest session against code defaults.

    Defaults are only "defaults" if nothing in the environment overrides them,
    and the evidence gate runs ``python -m pytest`` *inside* the Clams
    container, whose own wiring exports CLAMS_* (docker-compose.yml
    ``environment:`` -> CLAMS_DATA_DIR=/data, CLAMS_DB_PATH=/data/clams.db,
    CLAMS_WORK_ROOT=/work, CLAMS_CLAUDIO_WORKSPACE_ROOT=/work,
    CLAMS_REDIS_URL=..., CLAMS_API_HOST=0.0.0.0, CLAMS_CLAUDIO_*_URL=...).
    pydantic-settings reads the process environment regardless of
    ``_env_file=None``, so with those set every ``Settings(_env_file=None)``
    reports deployment values instead of code defaults: the defaults below
    would be untestable, and tests/unit/test_env_parity.py would compare
    .env.example against the container env rather than against the code
    (``assert './data' == '/data'``).

    This conftest is the durable home for the scrub: as a session-scoped
    autouse fixture here it applies to every test file, even when the gate
    runs pytest on a single file alone. The original environment is restored
    at session teardown, and tests that *want* an override still set it
    themselves with ``monkeypatch.setenv`` inside the test, which keeps
    working. Note that redis_available() below reads CLAMS_REDIS_URL at call
    time, so after the scrub it sees the default URL; that is acceptable --
    redis tests skip rather than misconnect.
    """
    saved = {k: v for k, v in os.environ.items() if k.startswith("CLAMS_")}
    for key in saved:
        del os.environ[key]
    yield
    os.environ.update(saved)


@pytest.fixture()
def db(tmp_path):
    """A migrated, empty v2 database."""
    path = tmp_path / "clams.db"
    conn = connect(str(path))
    migrate(conn)
    yield conn
    conn.close()


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "clams.db")


def redis_available() -> bool:
    url = os.environ.get("CLAMS_REDIS_URL", "redis://127.0.0.1:6379/0")
    try:
        import redis
        r = redis.Redis.from_url(url, socket_connect_timeout=1)
        r.ping()
        return True
    except Exception:
        return False
