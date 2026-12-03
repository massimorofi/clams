"""Unit tests for the memory data model + persistence layer.

Covers what ``todo/memory_management_specs.md`` defines for the storage layer:
the schema ``ensure_schema`` lands (tombstone + pin columns), storage access
(create / update / delete persistence) and the spec's validation rules
(pin-a-tombstone conflict, restore-collision conflict, idempotent
release/restore, pinned-delete refusal, learn-revives-tombstone, decay
skipping pinned/tombstoned rows). No HTTP here by design.
"""
from __future__ import annotations

import sqlite3
import time

import pytest

from clams.memory import decay, store
from clams.memory.decay import (MEMORY_DECAY_DAYS, MEMORY_DECAY_FACTOR,
                                MEMORY_DROP_BELOW)
from clams.memory.store import MemoryConflict, MemoryNotFound

DAY = 86400.0
ALL_COLUMNS = {"id", "project_key", "kind", "key", "value", "tokens",
               "workflow_id", "created_at", "updated_at", "confidence",
               "last_decay", "released_at", "released_by", "release_reason",
               "pinned", "pinned_at", "pinned_by"}


def ts(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))


def days_ago(n: float, *, now: float | None = None) -> str:
    return ts((now or time.time()) - n * DAY)


@pytest.fixture()
def mem(db):
    """A migrated DB with the full memory schema applied."""
    decay.ensure_schema(db)
    return db


def seed(conn, key, *, project="o/r", kind="convention", value="v",
         tokens=1, confidence=None, updated_at=None, pinned=0,
         released_at=None):
    cols = ["project_key", "kind", "key", "value", "tokens", "pinned"]
    vals: list = [project, kind, key, value, tokens, pinned]
    if confidence is not None:
        cols.append("confidence")
        vals.append(confidence)
    if updated_at is not None:
        cols.append("updated_at")
        vals.append(updated_at)
    if released_at is not None:
        cols.append("released_at")
        vals.append(released_at)
    conn.execute(f"INSERT INTO project_memories ({', '.join(cols)}) "
                 f"VALUES ({', '.join('?' * len(cols))})", vals)
    conn.commit()
    return conn.execute("SELECT * FROM project_memories WHERE key=?",
                        (key,)).fetchone()["id"]


# ------------------------------------------------------------------- schema
def test_memory_model_ensure_schema_adds_spec_columns(mem):
    cols = {r["name"] for r in mem.execute(
        "PRAGMA table_info(project_memories)").fetchall()}
    assert ALL_COLUMNS <= cols
    # idempotent: a second call must not raise or duplicate anything
    decay.ensure_schema(mem)
    cols2 = {r["name"] for r in mem.execute(
        "PRAGMA table_info(project_memories)").fetchall()}
    assert cols2 == cols


def test_memory_model_ensure_schema_creates_table_when_absent(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "bare.db"), isolation_level=None)
    conn.row_factory = sqlite3.Row
    decay.ensure_schema(conn)
    cols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(project_memories)").fetchall()}
    assert ALL_COLUMNS <= cols
    conn.close()


# ------------------------------------------------------------------- create
def test_memory_model_create_persists_and_upserts(mem):
    r = store.learn(mem, "o/r", "convention", "lint", "use ruff",
                    tokens=12, workflow_id="wf1")
    assert r["created"] is True and r["revived"] is False
    row = store.get(mem, r["id"])
    assert (row["project_key"], row["kind"], row["key"], row["value"],
            row["tokens"], row["confidence"]) == \
        ("o/r", "convention", "lint", "use ruff", 12, 1.0)

    r2 = store.learn(mem, "o/r", "convention", "lint", "use ruff + black",
                     tokens=20)
    assert r2["id"] == r["id"] and r2["updated"] is True
    assert mem.execute("SELECT COUNT(*) n FROM project_memories"
                       ).fetchone()["n"] == 1
    row = store.get(mem, r["id"])
    assert row["value"] == "use ruff + black" and row["tokens"] == 20


def test_memory_model_create_validation_rules(mem):
    with pytest.raises(ValueError):
        store.learn(mem, "", "convention", "k", "v")
    with pytest.raises(ValueError):
        store.learn(mem, "o/r", "  ", "k", "v")
    with pytest.raises(ValueError):
        store.learn(mem, "o/r", "convention", "", "v")
    with pytest.raises(ValueError):
        store.learn(mem, "o/r", "convention", "k", "   ")
    with pytest.raises(ValueError):
        store.learn(mem, "o/r", "convention", "k", "v", tokens=-1)
    assert mem.execute("SELECT COUNT(*) n FROM project_memories"
                       ).fetchone()["n"] == 0


def test_memory_model_learn_revives_tombstone(mem):
    r = store.learn(mem, "o/r", "fact", "api", "v1")
    store.learn(mem, "o/r", "fact", "api", "v2")  # bump confidence down later
    mem.execute("UPDATE project_memories SET confidence=0.4 WHERE id=?",
                (r["id"],))
    store.release(mem, [r["id"]], reason="stale")

    r2 = store.learn(mem, "o/r", "fact", "api", "v3", tokens=9)
    assert r2["id"] == r["id"] and r2["revived"] is True
    row = store.get(mem, r["id"])
    # revival: released_* cleared, value/tokens refreshed, fresh confidence
    assert row["released_at"] is None and row["released_by"] is None
    assert row["release_reason"] is None
    assert row["value"] == "v3" and row["tokens"] == 9
    assert row["confidence"] == 1.0


# ------------------------------------------------------------------- update
def test_memory_model_pin_and_unpin_persistence(mem):
    mid = seed(mem, "k1")
    t = time.time()
    res = store.pin(mem, mid, actor="api:operator", now=t)
    assert res == {"id": mid, "pinned": True, "changed": True}
    row = store.get(mem, mid)
    assert row["pinned"] == 1 and row["pinned_at"] == ts(t)
    assert row["pinned_by"] == "api:operator"

    # idempotent: pinning a pinned row changes nothing
    assert store.pin(mem, mid)["changed"] is False

    t2 = time.time() + 60
    res = store.unpin(mem, mid, now=t2)
    assert res["changed"] is True and res["pinned"] is False
    row = store.get(mem, mid)
    assert row["pinned"] == 0 and row["pinned_at"] is None
    # the decay clock restarts from now on unpin
    assert row["last_decay"] == ts(t2)
    assert store.unpin(mem, mid)["changed"] is False

    with pytest.raises(MemoryNotFound):
        store.pin(mem, 424242)


def test_memory_model_pin_a_tombstone_is_a_conflict(mem):
    mid = seed(mem, "k1")
    store.release(mem, [mid])
    with pytest.raises(MemoryConflict):
        store.pin(mem, mid)
    assert store.get(mem, mid)["pinned"] == 0


def test_memory_model_release_is_soft_and_idempotent(mem):
    mid = seed(mem, "k1")
    t = time.time()
    res = store.release(mem, [mid], reason="obsolete", actor="api:me",
                        now=t)
    assert res == {"released": [mid], "already": [], "not_found": []}
    row = store.get(mem, mid)
    assert row["released_at"] == ts(t) and row["released_by"] == "api:me"
    assert row["release_reason"] == "obsolete"
    # soft delete: the row is still there
    assert mem.execute("SELECT COUNT(*) n FROM project_memories"
                       ).fetchone()["n"] == 1

    # re-release is an idempotent no-op; unknown ids are reported
    res2 = store.release(mem, [mid, 99999])
    assert res2["already"] == [mid] and res2["not_found"] == [99999]
    assert res2["released"] == []
    with pytest.raises(ValueError):
        store.release(mem, [])


def test_memory_model_restore_resets_the_decay_window(mem):
    mid = seed(mem, "k1", confidence=0.3)
    store.release(mem, [mid])
    t = time.time()
    res = store.restore(mem, mid, now=t)
    assert res == {"id": mid, "restored": True, "changed": True}
    row = store.get(mem, mid)
    assert row["released_at"] is None
    # a restored memory starts a fresh decay window at full confidence
    assert row["confidence"] == 1.0 and row["last_decay"] == ts(t)
    # restore of a live row is an idempotent no-op
    assert store.restore(mem, mid)["changed"] is False
    with pytest.raises(MemoryNotFound):
        store.restore(mem, 424242)


def test_memory_model_restore_onto_a_live_key_conflicts(tmp_path):
    # A table without the UNIQUE constraint so a tombstone and a live row can
    # share (project_key, kind, key) — the state the spec's 409 guards.
    conn = sqlite3.connect(str(tmp_path / "collide.db"), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE project_memories ("
                 "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
                 "  project_key TEXT NOT NULL, kind TEXT NOT NULL,"
                 "  key TEXT NOT NULL, value TEXT NOT NULL,"
                 "  tokens INTEGER NOT NULL DEFAULT 0, workflow_id TEXT,"
                 "  created_at TEXT, updated_at TEXT)")
    decay.ensure_schema(conn)
    r = store.learn(conn, "o/r", "fact", "x", "old")
    store.release(conn, [r["id"]])
    conn.execute("INSERT INTO project_memories (project_key, kind, key,"
                 " value, updated_at, confidence) VALUES"
                 " ('o/r','fact','x','new','2026-01-01 00:00:00',1.0)")
    with pytest.raises(MemoryConflict):
        store.restore(conn, r["id"])
    # the refused restore left the tombstone untouched
    assert store.get(conn, r["id"])["released_at"] is not None
    conn.close()


# ------------------------------------------------------------------- delete
def test_memory_model_hard_delete_and_pin_refusal(mem):
    mid = seed(mem, "k1", tokens=42)
    res = store.hard_delete(mem, mid, reason="cleanup")
    assert res["deleted"] is True and res["tokens_freed"] == 42
    assert mem.execute("SELECT COUNT(*) n FROM project_memories"
                       ).fetchone()["n"] == 0
    with pytest.raises(MemoryNotFound):
        store.hard_delete(mem, mid)

    pinned = seed(mem, "k2", tokens=7)
    store.pin(mem, pinned)
    with pytest.raises(MemoryConflict):
        store.hard_delete(mem, pinned)
    assert store.get(mem, pinned)["id"] == pinned
    # force overrides the pin refusal
    assert store.hard_delete(mem, pinned, force=True)["tokens_freed"] == 7


# -------------------------------------------------------------------- read
def test_memory_model_list_filters_released_kind_and_query(mem):
    keep = seed(mem, "keep", kind="convention", value="use ruff")
    gone = seed(mem, "gone", kind="fact", value="old deploy")
    store.release(mem, [gone])

    keys = [m["key"] for m in store.list_memories(mem, "o/r")]
    assert keys == ["keep"]  # released hidden by default
    both = store.list_memories(mem, "o/r", include_released=True)
    assert {m["key"] for m in both} == {"keep", "gone"}

    assert [m["key"] for m in store.list_memories(mem, "o/r",
                                                  kind="fact",
                                                  include_released=True)] \
        == ["gone"]
    assert [m["key"] for m in store.list_memories(mem, "o/r", q="ruff")] \
        == ["keep"]
    assert [m["key"] for m in store.list_memories(mem, "o/r", q="deploy",
                                                  include_released=True)] \
        == ["gone"]
    seed(mem, "other", project="other/repo")
    assert len(store.list_memories(mem, "*")) == 2
    assert len(store.list_memories(mem, "nope/repo")) == 0

    with pytest.raises(ValueError):
        store.list_memories(mem, "o/r", limit=0)
    with pytest.raises(ValueError):
        store.list_memories(mem, "o/r", offset=-1)
    # limit is clamped to the spec max, never errors
    assert len(store.list_memories(mem, "*", limit=10_000)) <= store.MAX_LIST_LIMIT


def test_memory_model_get_missing_raises(mem):
    with pytest.raises(MemoryNotFound):
        store.get(mem, 12345)


def test_memory_model_project_stats_rollup(mem):
    a = seed(mem, "a", tokens=10)
    seed(mem, "b", tokens=5)
    seed(mem, "c", tokens=1)
    store.pin(mem, a)
    store.release(mem, [seed(mem, "d", project="p2", tokens=100)])
    stats = store.project_stats(mem)
    by = {p["project_key"]: p for p in stats["projects"]}
    assert (by["o/r"]["live"], by["o/r"]["tombstoned"], by["o/r"]["pinned"],
            by["o/r"]["tokens"]) == (3, 0, 1, 16)
    assert by["p2"]["live"] == 0 and by["p2"]["tombstoned"] == 1
    assert stats["total"] == {"live": 3, "tombstoned": 1, "pinned": 1,
                              "tokens": 16}


# ------------------------------------------------------------------- decay
def test_memory_model_decay_math_matches_the_rule(mem):
    now = time.time()
    seed(mem, "keep", updated_at=days_ago(65, now=now))
    seed(mem, "stale", confidence=0.20, updated_at=days_ago(65, now=now))
    seed(mem, "fresh", updated_at=days_ago(1, now=now))
    rows = {m["key"]: m for m in store.list_memories(mem, "o/r", now=now)}
    # 65 days = two whole 30d windows: 1.0 * 0.9**2 = 0.81 (kept)
    assert rows["keep"]["periods_applied"] == 2
    assert abs(rows["keep"]["decayed_confidence"] - 0.81) < 1e-6
    assert rows["keep"]["would_drop"] is False
    # 0.20 * 0.81 = 0.162 < 0.2 -> would drop
    assert rows["stale"]["would_drop"] is True
    assert rows["fresh"]["periods_applied"] == 0


def test_memory_model_decay_skips_pinned_and_tombstoned(mem):
    now = time.time()
    pinned = seed(mem, "pinned", confidence=0.25, pinned=1,
                  updated_at=days_ago(100, now=now))
    tomb = seed(mem, "tomb", confidence=0.25,
                updated_at=days_ago(100, now=now))
    store.release(mem, [tomb])

    rows = mem.execute("SELECT * FROM project_memories ORDER BY key"
                       ).fetchall()
    evals = decay.evaluate(rows, now)
    by_key = {r["key"]: e for r, e in zip(rows, evals)}
    assert by_key["pinned"].is_pinned and not by_key["pinned"].would_drop
    assert by_key["pinned"].periods == 0
    assert by_key["tomb"].is_tombstoned and not by_key["tomb"].would_drop

    report = decay.apply_prune(mem, "o/r", now=now, tombstone=False)
    assert report["dropped"] == [] and report["kept"] == []
    assert [e["key"] for e in report["skipped"]] == ["pinned", "tomb"]
    # a pinned row's decay clock is not advanced while pinned
    assert store.get(mem, pinned)["confidence"] == 0.25
    assert store.get(mem, pinned)["last_decay"] is None


def test_memory_model_apply_prune_delete_mode_and_clock(mem):
    now = time.time()
    seed(mem, "keep", updated_at=days_ago(65, now=now))
    seed(mem, "stale", confidence=0.20, updated_at=days_ago(65, now=now))
    report = decay.apply_prune(mem, "o/r", now=now, tombstone=False)
    assert [e["key"] for e in report["dropped"]] == ["stale"]
    assert sorted(e["key"] for e in report["kept"]) == ["keep"]
    rows = {r["key"]: r for r in mem.execute(
        "SELECT * FROM project_memories")}
    assert "stale" not in rows  # CLI mode hard-deletes
    assert abs(rows["keep"]["confidence"] - 0.81) < 1e-6

    # the clock advanced by exactly the windows consumed: re-run is a no-op
    again = decay.apply_prune(mem, "o/r", tombstone=False)
    assert again["dropped"] == []
    kept = {r["key"]: r["confidence"] for r in mem.execute(
        "SELECT * FROM project_memories")}
    assert abs(kept["keep"] - 0.81) < 1e-6


def test_memory_model_apply_prune_tombstone_and_dry_run(mem):
    now = time.time()
    seed(mem, "keep", updated_at=days_ago(65, now=now))
    seed(mem, "stale", confidence=0.20, updated_at=days_ago(65, now=now))

    preview = decay.apply_prune(mem, "o/r", now=now, dry_run=True)
    assert [e["key"] for e in preview["dropped"]] == []
    assert [e["key"] for e in preview["entries"] if e["dropped"]] == ["stale"]
    # dry run wrote nothing
    rows = {r["key"]: r for r in mem.execute(
        "SELECT * FROM project_memories")}
    assert rows["keep"]["confidence"] == 1.0 and rows["keep"]["last_decay"] \
        is None

    # tombstone mode releases instead of deleting (the API compact op)
    report = decay.apply_prune(mem, "o/r", now=now, tombstone=True,
                               actor="compact:decay_prune")
    assert [e["key"] for e in report["dropped"]] == ["stale"]
    rows = {r["key"]: r for r in mem.execute(
        "SELECT * FROM project_memories")}
    assert "stale" in rows and rows["stale"]["released_at"] == ts(now)
    assert rows["stale"]["released_by"] == "compact:decay_prune"
    assert abs(rows["keep"]["confidence"] - 0.81) < 1e-6


def test_memory_model_cli_shares_the_decay_rule():
    # the CLI must not re-implement the rule: same constants, same math
    from clams.cli import MEMORY_DECAY_DAYS as CD, MEMORY_DECAY_FACTOR as CF
    from clams.cli import MEMORY_DROP_BELOW as CB
    from clams.cli._cli import _memory_decay
    assert (CF, CD, CB) == (MEMORY_DECAY_FACTOR, MEMORY_DECAY_DAYS,
                            MEMORY_DROP_BELOW)
    now = time.time()
    old = days_ago(65, now=now)
    assert _memory_decay(1.0, old, now) == decay.decay(1.0, old, now)
