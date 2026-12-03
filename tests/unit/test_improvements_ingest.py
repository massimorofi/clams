"""Unit tests for :mod:`clams.improvements.ingest`.

``sync_learnings`` pulls both Claudio agents' learning feeds into
``claudio_learnings``. Every test drives the module through its stubbed
``client_factory`` injection point — no network, no httpx — and asserts the
contract: both sources land, re-sync is idempotent, a raising agent is
skipped without blocking the other, and a ``done`` row is never resurrected
(Claudio's learning API is read-only, so ``done`` lives only in this table).
"""
from __future__ import annotations

import sqlite3

import pytest

from clams.claudio_client import ClaudioUnavailable
from clams.db import repo_learnings as rl
from clams.improvements import ingest


class StubClient:
    """Stands in for a ClaudioClient: returns fixed learnings or raises."""

    def __init__(self, items=None, error=None):
        self.items = list(items or [])
        self.error = error
        self.calls = 0

    def learning(self, limit=200):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return list(self.items)


def _items(prefix: str, n: int) -> list[dict]:
    """n upstream learnings shaped like GET /api/v1/learning items."""
    return [
        {"id": f"{prefix}-{i}", "title": f"{prefix} learning {i}",
         "created_at": f"2026-11-{i:02d}T10:00:00.000Z",
         "root_cause": "", "fix_applied": ""}
        for i in range(1, n + 1)
    ]


@pytest.fixture()
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    rl.ensure_schema(conn)
    yield conn
    conn.close()


def _count(conn: sqlite3.Connection, source: str | None = None) -> int:
    sql = f"SELECT COUNT(*) FROM {rl.TABLE}"
    params: tuple = ()
    if source:
        sql += " WHERE source=?"
        params = (source,)
    return int(conn.execute(sql, params).fetchone()[0])


def _row(conn: sqlite3.Connection, source: str, external_id: str) -> dict:
    row = conn.execute(
        f"SELECT * FROM {rl.TABLE} WHERE source=? AND external_id=?",
        (source, external_id)).fetchone()
    return dict(row) if row else {}


def _stub_clients(monkeypatch, executor, planner) -> dict:
    """Install the stub pair behind the module-level client_factory."""
    monkeypatch.setattr(ingest, "client_factory",
                        lambda settings: {"executor": executor,
                                          "planner": planner})
    return ingest.build_clients(None)


def test_sync_creates_rows_for_both_sources(db, monkeypatch):
    executor = StubClient(_items("exec", 6))
    planner = StubClient(_items("plan", 4))
    clients = _stub_clients(monkeypatch, executor, planner)

    result = ingest.sync_learnings(db, clients)

    assert _count(db, "executor") == 6
    assert _count(db, "planner") == 4
    assert _count(db) == 10
    assert result["created"] == 10
    assert result["duplicates"] == 0
    assert result["errors"] == {}
    assert executor.calls == 1 and planner.calls == 1

    row = _row(db, "executor", "exec-1")
    assert row["status"] == rl.STATUS_PENDING
    assert row["text"] == "exec learning 1"
    assert row["created_at"] == "2026-11-01T10:00:00.000Z"
    assert _row(db, "planner", "plan-4")["source"] == "planner"


def test_text_appends_root_cause_and_fix_applied(db, monkeypatch):
    items = [{"id": "exec-1", "title": "Retries stalled",
              "created_at": "2026-11-01T10:00:00.000Z",
              "root_cause": "no backoff", "fix_applied": "added backoff"}]
    clients = _stub_clients(monkeypatch, StubClient(items), StubClient())

    ingest.sync_learnings(db, clients)

    text = _row(db, "executor", "exec-1")["text"]
    assert text.startswith("Retries stalled")
    assert "Root cause: no backoff" in text
    assert "Fix applied: added backoff" in text


def test_resync_is_idempotent(db, monkeypatch):
    executor = StubClient(_items("exec", 6))
    planner = StubClient(_items("plan", 4))
    clients = _stub_clients(monkeypatch, executor, planner)

    first = ingest.sync_learnings(db, clients)
    second = ingest.sync_learnings(db, clients)

    assert _count(db, "executor") == 6
    assert _count(db, "planner") == 4
    assert first["created"] == 10
    assert second["created"] == 0
    assert second["duplicates"] == 10
    assert second["errors"] == {}


def test_raising_client_does_not_block_other_source(db, monkeypatch):
    executor = StubClient(error=ClaudioUnavailable("claudio learning unreachable"))
    planner = StubClient(_items("plan", 4))
    clients = _stub_clients(monkeypatch, executor, planner)

    result = ingest.sync_learnings(db, clients)  # must not raise

    assert _count(db, "executor") == 0
    assert _count(db, "planner") == 4
    assert result["created"] == 4
    assert "executor" in result["errors"]
    assert "unreachable" in result["errors"]["executor"]
    assert "planner" not in result["errors"]


def test_done_row_survives_resync(db, monkeypatch):
    clients = _stub_clients(monkeypatch, StubClient(_items("exec", 6)),
                            StubClient(_items("plan", 4)))
    ingest.sync_learnings(db, clients)

    row = _row(db, "executor", "exec-3")
    assert rl.set_status(db, row["id"], rl.STATUS_DONE)

    result = ingest.sync_learnings(db, clients)

    assert _count(db) == 10
    assert _row(db, "executor", "exec-3")["status"] == rl.STATUS_DONE
    assert result["created"] == 0
    assert result["duplicates"] == 10


def test_missing_client_is_recorded_not_raised(db, monkeypatch):
    monkeypatch.setattr(ingest, "client_factory",
                        lambda settings: {"planner": StubClient(_items("plan", 4))})
    clients = ingest.build_clients(None)

    result = ingest.sync_learnings(db, clients)

    assert _count(db, "planner") == 4
    assert result["errors"].get("executor") == "no client configured"
