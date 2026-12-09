"""The blocked improvement record over HTTP: ``block_reason`` in the listing.

``GET /api/improvements`` is the improvements data source: queued proposals
plus every Claudio learning. When a learning transitions to ``blocked`` the
listing must surface the record **with its non-empty block_reason** — the
same contract the workflow detail already honours. These tests drive the
real listing over a migrated DB (whose learnings table starts with the
pre-blocked ``status`` CHECK and self-heals on boot), so the field is
proven present in the API output, not just in the row.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate, repo_learnings as rl

TOKEN = "test-token"

REASON = "rerun of the original failing command still exits 1"


@pytest.fixture()
def env(tmp_path):
    """Migrated DB + authenticated API client over the same file."""
    path = str(tmp_path / "block-reason.db")
    conn = connect(path)
    migrate(conn)
    rl.ensure_schema(conn)
    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(settings)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield client, conn
    conn.close()


def _listing(client, query=""):
    r = client.get(f"/api/improvements{query}")
    assert r.status_code == 200
    return {item["id"]: item for item in r.json()}


def test_blocked_improvement_carries_block_reason_in_the_api(env):
    """The surfaced record of a blocked improvement contains a non-empty
    block_reason; the field is present on every learning record."""
    client, conn = env
    blocked = rl.insert_learning(conn, rl.SOURCE_EXECUTOR,
                                 "blocked lesson")
    pending = rl.insert_learning(conn, rl.SOURCE_PLANNER, "pending lesson")
    assert rl.block_learning(conn, blocked, REASON) is True

    everything = _listing(client, "?status=all")
    assert everything[blocked]["status"] == "blocked"
    assert everything[blocked]["block_reason"] == REASON
    assert everything[blocked]["block_reason"].strip()
    # present on the record even when the improvement is not blocked
    assert "block_reason" in everything[pending]
    assert everything[pending]["block_reason"] is None


def test_blocked_improvement_filterable_via_api(env):
    """``status=blocked`` returns exactly the blocked record, reason and all;
    the default pending listing leaves it out."""
    client, conn = env
    blocked = rl.insert_learning(conn, rl.SOURCE_EXECUTOR, "blocked lesson")
    kept = rl.insert_learning(conn, rl.SOURCE_EXECUTOR, "pending lesson")
    assert rl.block_learning(conn, blocked, REASON) is True

    only_blocked = _listing(client, "?status=blocked")
    assert list(only_blocked) == [blocked]
    assert only_blocked[blocked]["block_reason"] == REASON

    pending_only = _listing(client)
    assert list(pending_only) == [kept]
    assert pending_only[kept]["block_reason"] is None


def test_blocked_transition_roundtrip_through_the_api(env):
    """Block after the listing was already read once: the next read shows the
    new status and the reason, proving the listing reads the live row."""
    client, conn = env
    learning_id = rl.insert_learning(conn, rl.SOURCE_EXECUTOR,
                                     "will be blocked")
    assert _listing(client, "?status=all")[learning_id]["status"] == "pending"

    rl.block_learning(conn, learning_id, REASON)

    record = _listing(client, "?status=all")[learning_id]
    assert record["status"] == "blocked"
    assert record["block_reason"] == REASON
