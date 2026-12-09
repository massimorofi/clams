"""block_reason on the improvement record: why a learning is blocked.

The workflow record already carries its block reason (``block_reason`` on
the workflow detail, persisted at the blocked transition). These tests pin
the same contract on the *improvement* record — a Claudio learning in
:mod:`clams.db.repo_learnings`:

* an improvement can transition to ``blocked``, and **every** transition
  into that state must carry a specific, non-empty ``block_reason`` — an
  empty one raises instead of blocking the learning silently;
* the reason is stored on the row and surfaced on every record
  serialization (:func:`get_learning`, :func:`list_learnings`,
  :func:`aggregate_improvements`);
* moving back out of ``blocked`` clears the reason — it belongs to the
  block, not to the learning;
* a table whose ``status`` CHECK predates ``blocked`` (migration 026 and
  every pre-blocked ``ensure_schema``) self-heals on the next helper call,
  preserving rows and ids.
"""
from __future__ import annotations

import sqlite3

import pytest

from clams.db import repo_learnings as rl

REASON = "rerun of the original failing command still exits 1"


@pytest.fixture()
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    rl.ensure_schema(conn)
    yield conn
    conn.close()


def _pending(conn, text="Always re-check the gate before claiming green"):
    return rl.insert_learning(conn, rl.SOURCE_EXECUTOR, text)


# ------------------------------------------------- the blocked transition

def test_blocked_transition_stores_a_specific_reason(db):
    learning_id = _pending(db)

    assert rl.block_learning(db, learning_id, REASON) is True

    row = rl.get_learning(db, learning_id)
    assert row["status"] == rl.STATUS_BLOCKED == "blocked"
    assert row["block_reason"] == REASON
    assert row["block_reason"].strip()


def test_block_requires_a_non_empty_reason(db):
    """No blocked row without a reason: empty/whitespace/None all raise and
    leave the learning untouched."""
    learning_id = _pending(db)

    for bad in ("", "   ", None):
        with pytest.raises(ValueError, match="block_reason"):
            rl.block_learning(db, learning_id, bad)

    row = rl.get_learning(db, learning_id)
    assert row["status"] == rl.STATUS_PENDING
    assert row["block_reason"] is None


def test_set_status_to_blocked_also_requires_the_reason(db):
    """The invariant is enforced at the status write itself, not only in the
    block_learning sugar — no path reaches blocked without a reason."""
    learning_id = _pending(db)

    with pytest.raises(ValueError, match="block_reason"):
        rl.set_status(db, learning_id, rl.STATUS_BLOCKED)
    with pytest.raises(ValueError, match="block_reason"):
        rl.set_status(db, learning_id, rl.STATUS_BLOCKED, block_reason="  ")

    assert rl.set_status(db, learning_id, rl.STATUS_BLOCKED,
                         block_reason=REASON) is True
    assert rl.get_learning(db, learning_id)["block_reason"] == REASON


def test_block_unknown_learning_is_false(db):
    with pytest.raises(ValueError, match="block_reason"):
        rl.block_learning(db, 999999, "")
    assert rl.block_learning(db, 999999, REASON) is False


def test_insert_blocked_requires_a_reason(db):
    with pytest.raises(ValueError, match="block_reason"):
        rl.insert_learning(db, rl.SOURCE_EXECUTOR, "born blocked",
                           status=rl.STATUS_BLOCKED)
    learning_id = rl.insert_learning(db, rl.SOURCE_EXECUTOR, "born blocked",
                                     status=rl.STATUS_BLOCKED,
                                     block_reason=REASON)
    row = rl.get_learning(db, learning_id)
    assert row["status"] == rl.STATUS_BLOCKED
    assert row["block_reason"] == REASON


# ------------------------------------------------ leaving the block

def test_leaving_blocked_clears_the_reason(db):
    learning_id = _pending(db)
    rl.block_learning(db, learning_id, REASON)

    assert rl.set_status(db, learning_id, rl.STATUS_PENDING) is True
    row = rl.get_learning(db, learning_id)
    assert row["status"] == rl.STATUS_PENDING
    assert row["block_reason"] is None


def test_verified_close_out_of_a_blocked_learning_clears_the_reason(db):
    """A blocked learning that is later closed out goes done with no stale
    reason left behind."""
    learning_id = _pending(db)
    rl.block_learning(db, learning_id, REASON)

    result = rl.mark_done_verified(db, learning_id, runner=lambda *_: 0)

    assert result["marked_done"] is True
    row = rl.get_learning(db, learning_id)
    assert row["status"] == rl.STATUS_DONE
    assert row["block_reason"] is None


# ------------------------------------------------------ serialization

def test_record_serializations_carry_block_reason(db):
    blocked = _pending(db, "blocked lesson")
    rl.block_learning(db, blocked, REASON)
    pending = _pending(db, "pending lesson")

    row = rl.get_learning(db, blocked)
    assert row["block_reason"] == REASON

    for items in (rl.list_learnings(db), rl.aggregate_improvements(db)):
        by_id = {item["id"]: item for item in items}
        assert by_id[blocked]["block_reason"] == REASON
        # the field is present on every record, None when not blocked
        assert "block_reason" in by_id[pending]
        assert by_id[pending]["block_reason"] is None


def test_list_and_aggregate_can_filter_blocked(db):
    blocked = _pending(db, "blocked lesson")
    rl.block_learning(db, blocked, REASON)
    _pending(db, "pending lesson")

    items = rl.list_learnings(db, status=rl.STATUS_BLOCKED)
    assert [item["id"] for item in items] == [blocked]
    assert items[0]["block_reason"] == REASON

    everything = rl.aggregate_improvements(db)
    assert {item["status"] for item in everything} == {"pending", "blocked"}
    assert rl.aggregate_improvements(db, status=rl.STATUS_BLOCKED) == items


# --------------------------------------------------- legacy self-heal

OLD_SHAPE = """
CREATE TABLE claudio_learnings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL CHECK (source IN ('executor', 'planner')),
    external_id TEXT,
    text        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'done')),
    created_at  TEXT NOT NULL,
    UNIQUE(source, external_id)
)
"""


def test_legacy_table_self_heals_so_blocked_can_be_stored(tmp_path):
    """A table as migration 026 left it rejects 'blocked' at the CHECK; the
    helpers rebuild it (rows and ids preserved) before the transition."""
    path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(OLD_SHAPE)
        conn.execute(
            "INSERT INTO claudio_learnings(source, text, status, created_at)"
            " VALUES('executor', 'old learning', 'pending',"
            " '2026-01-01T00:00:00.000Z')")
        # the old CHECK really rejects blocked before the heal
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE claudio_learnings SET status='blocked'"
                         " WHERE id=1")

        rl.ensure_schema(conn)
        assert rl.block_learning(conn, 1, REASON) is True

        row = rl.get_learning(conn, 1)
        assert row["status"] == rl.STATUS_BLOCKED
        assert row["block_reason"] == REASON
        assert row["text"] == "old learning"
        # the heal also grew the later columns on the old row
        assert row["invocation"] is None
    finally:
        conn.close()


def test_heal_runs_from_a_plain_helper_not_only_ensure_schema(tmp_path):
    """Every read/write helper self-heals: a blocked transition on a legacy
    table works without anyone calling ensure_schema first."""
    path = str(tmp_path / "legacy2.db")
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(OLD_SHAPE)
        learning_id = rl.insert_learning(conn, rl.SOURCE_EXECUTOR,
                                         "recorded on a legacy table")
        assert rl.block_learning(conn, learning_id, REASON) is True
        assert rl.get_learning(conn, learning_id)["block_reason"] == REASON
    finally:
        conn.close()
