"""Verify-before-done on recorded executor learnings.

Proves the contract added to :mod:`clams.db.repo_learnings`:

* a recorded learning retains the **original failing invocation** and the
  **learned settings** it was earned with (insert-time and attach-time);
* :func:`mark_done_verified` reruns that saved invocation *before* marking
  the learning action done — the learning reaches ``done`` only when the
  rerun succeeds;
* a failed rerun leaves the learning ``pending`` (not done) and records the
  verification outcome on the row;
* the rerun goes through the injectable ``invocation_runner`` (subprocess
  default), so nothing here needs a network or a real failing command.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from clams.db import repo_learnings as rl


@pytest.fixture()
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    rl.ensure_schema(conn)
    yield conn
    conn.close()


class Recorder:
    """Stub rerunner: records every (invocation, settings) call, answers fixed."""

    def __init__(self, outcome=0):
        self.calls: list[tuple[str, object]] = []
        self.outcome = outcome

    def __call__(self, invocation, settings):
        self.calls.append((invocation, settings))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _executor_learning(conn, invocation="pytest tests/unit", settings=None):
    settings = {"LEARNED_SETTING": "learned-value"} if settings is None \
        else settings
    return rl.insert_learning(
        conn, rl.SOURCE_EXECUTOR,
        "the test command failed until the learned setting was applied",
        invocation=invocation, settings=settings)


# ------------------------------------------------------------- retention

def test_insert_retains_invocation_and_settings(db):
    learning_id = _executor_learning(db, invocation="make test",
                                     settings={"MAKEFLAGS": "-j4"})
    row = rl.get_learning(db, learning_id)
    assert row["source"] == rl.SOURCE_EXECUTOR
    assert row["invocation"] == "make test"
    assert json.loads(row["settings"]) == {"MAKEFLAGS": "-j4"}
    assert row["status"] == rl.STATUS_PENDING


def test_deduped_insert_retains_invocation_and_settings(db):
    learning_id = rl.insert_learning_once(
        db, rl.SOURCE_EXECUTOR, "executor lesson", external_id="ext-1",
        invocation="npm test", settings={"NODE_ENV": "test"})
    row = rl.get_learning(db, learning_id)
    assert row["invocation"] == "npm test"
    assert json.loads(row["settings"]) == {"NODE_ENV": "test"}


def test_learning_without_invocation_stays_null(db):
    learning_id = rl.insert_learning(db, rl.SOURCE_EXECUTOR, "no provenance")
    row = rl.get_learning(db, learning_id)
    assert row["invocation"] is None
    assert row["settings"] is None


def test_record_invocation_attaches_provenance_afterwards(db):
    learning_id = rl.insert_learning(db, rl.SOURCE_EXECUTOR, "recorded first")
    assert rl.record_invocation(db, learning_id, "python -m pytest",
                                {"PYTHONDONTWRITEBYTECODE": "1"}) is True
    row = rl.get_learning(db, learning_id)
    assert row["invocation"] == "python -m pytest"
    assert json.loads(row["settings"]) == {"PYTHONDONTWRITEBYTECODE": "1"}


def test_record_invocation_clears_and_preserves(db):
    learning_id = _executor_learning(db)
    # clearing the invocation leaves the stored settings untouched
    assert rl.record_invocation(db, learning_id, None) is True
    row = rl.get_learning(db, learning_id)
    assert row["invocation"] is None
    assert json.loads(row["settings"]) == {"LEARNED_SETTING": "learned-value"}
    assert rl.record_invocation(db, 999999, "anything") is False


def test_list_and_get_expose_the_new_columns(db):
    _executor_learning(db)
    items = rl.list_learnings(db, source=rl.SOURCE_EXECUTOR)
    assert len(items) == 1
    assert {"invocation", "settings", "verification"} <= set(items[0])
    assert all({"invocation", "settings", "verification"} <= set(i)
               for i in rl.aggregate_improvements(db))


# ------------------------------------------------- rerun-before-done: pass

def test_done_only_after_the_saved_invocation_reruns_clean(db):
    learning_id = _executor_learning(db, invocation="pytest tests/unit")
    runner = Recorder(outcome=0)

    result = rl.mark_done_verified(db, learning_id, runner=runner)

    # the rerun was the *saved* invocation with the *saved* settings
    assert runner.calls == [("pytest tests/unit",
                             {"LEARNED_SETTING": "learned-value"})]
    assert result["marked_done"] is True
    assert result["status"] == rl.STATUS_DONE
    assert result["verification"]["status"] == rl.VERIFICATION_PASSED
    assert rl.get_learning(db, learning_id)["status"] == rl.STATUS_DONE


def test_passed_rerun_records_verification_on_the_row(db):
    learning_id = _executor_learning(db)
    rl.mark_done_verified(db, learning_id, runner=Recorder(True))
    verification = json.loads(rl.get_learning(db, learning_id)["verification"])
    assert verification["status"] == rl.VERIFICATION_PASSED
    assert verification["invocation"] == "pytest tests/unit"
    assert verification["verified_at"]


# ----------------------------------------------- rerun-before-done: fail

def test_failed_rerun_leaves_action_not_done_and_records_outcome(db):
    learning_id = _executor_learning(db)
    runner = Recorder(outcome=1)

    result = rl.mark_done_verified(db, learning_id, runner=runner)

    assert runner.calls, "the saved invocation must be rerun"
    assert result["marked_done"] is False
    assert result["status"] == rl.STATUS_PENDING
    assert result["verification"]["status"] == rl.VERIFICATION_FAILED
    assert result["verification"]["exit_code"] == 1
    # the learning itself was NOT marked done...
    assert rl.get_learning(db, learning_id)["status"] == rl.STATUS_PENDING
    # ...and the failed verification outcome was recorded on the row
    stored = json.loads(rl.get_learning(db, learning_id)["verification"])
    assert stored["status"] == rl.VERIFICATION_FAILED
    assert stored["exit_code"] == 1


def test_raising_rerun_counts_as_failed_verification(db):
    learning_id = _executor_learning(db)
    result = rl.mark_done_verified(db, learning_id,
                                   runner=Recorder(RuntimeError("boom")))
    assert result["marked_done"] is False
    assert result["verification"]["status"] == rl.VERIFICATION_FAILED
    assert "RuntimeError" in result["verification"]["detail"]
    assert rl.get_learning(db, learning_id)["status"] == rl.STATUS_PENDING


def test_failed_rerun_can_be_retried_and_then_closes(db):
    learning_id = _executor_learning(db)
    assert rl.mark_done_verified(db, learning_id,
                                 runner=Recorder(False))["marked_done"] is False
    result = rl.mark_done_verified(db, learning_id, runner=Recorder(True))
    assert result["marked_done"] is True
    assert rl.get_learning(db, learning_id)["status"] == rl.STATUS_DONE


# ----------------------------------------------------------- edge paths

def test_learning_without_invocation_closes_without_a_rerun(db):
    learning_id = rl.insert_learning(db, rl.SOURCE_EXECUTOR, "nothing to rerun")
    runner = Recorder(1)  # would fail if called — it must not be

    result = rl.mark_done_verified(db, learning_id, runner=runner)

    assert runner.calls == []
    assert result["marked_done"] is True
    assert result["verification"]["status"] == rl.VERIFICATION_NO_INVOCATION
    assert rl.get_learning(db, learning_id)["status"] == rl.STATUS_DONE


def test_already_done_learning_is_not_rerun_or_rewritten(db):
    learning_id = _executor_learning(db)
    rl.set_status(db, learning_id, rl.STATUS_DONE)
    runner = Recorder(0)
    result = rl.mark_done_verified(db, learning_id, runner=runner)
    assert runner.calls == []
    assert result["marked_done"] is False
    assert result["status"] == rl.STATUS_DONE


def test_unknown_learning_raises(db):
    with pytest.raises(ValueError):
        rl.mark_done_verified(db, 12345, runner=Recorder(0))


def test_module_runner_injection_point_is_used(db):
    learning_id = _executor_learning(db)
    runner = Recorder(0)
    original = rl.invocation_runner
    rl.invocation_runner = runner
    try:
        result = rl.mark_done_verified(db, learning_id)
    finally:
        rl.invocation_runner = original
    assert result["marked_done"] is True
    assert len(runner.calls) == 1


def test_default_runner_uses_subprocess_and_settings_env(db):
    # exit code 0 -> passed; the learned setting reaches the child env
    learning_id = _executor_learning(
        db, invocation='test "$LEARNED_SETTING" = "learned-value"',
        settings={"LEARNED_SETTING": "learned-value"})
    result = rl.mark_done_verified(db, learning_id)
    assert result["marked_done"] is True
    assert result["verification"]["exit_code"] == 0

    failing = _executor_learning(db, invocation="exit 3", settings={})
    result = rl.mark_done_verified(db, failing)
    assert result["marked_done"] is False
    assert result["verification"]["exit_code"] == 3


# ------------------------------------------------- schema self-healing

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


def test_helpers_self_heal_a_table_without_the_new_columns(tmp_path):
    """A table as migration 026 left it grows the verification columns on use."""
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(OLD_SHAPE)
        conn.execute(
            "INSERT INTO claudio_learnings(source, text, status, created_at)"
            " VALUES('executor', 'old learning', 'pending',"
            " '2026-01-01T00:00:00.000Z')")

        learning_id = rl.insert_learning(conn, rl.SOURCE_EXECUTOR, "new one",
                                         invocation="make test")
        assert learning_id == 2
        row = rl.get_learning(conn, 1)
        assert row["invocation"] is None  # old row readable, column added
        assert "invocation" in rl.get_learning(conn, learning_id)

        result = rl.mark_done_verified(conn, learning_id, runner=Recorder(0))
        assert result["marked_done"] is True
    finally:
        conn.close()
