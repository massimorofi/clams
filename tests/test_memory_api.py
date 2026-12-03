"""HTTP API for durable project memory: /api/v1/memory/*.

Same harness as tests/integration/test_context_api.py: a migrated temp SQLite
database behind FastAPI's TestClient, bearer-gated. Covers the spec's P1+P2:
list filters/sort/decay preview, stats shape incl. the space block, get,
release/restore/pin/unpin/hard delete, compact (dry-run + apply) with the two
new ops (dedupe, purge_tombstones), the 404/409/400 mappings, the dry-run
audit rules and provider-mirror failure handling.
Spec: todo/memory_management_specs.md.
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate
from clams.memory import decay, store

TOKEN = "test-token"
DAY = 86400.0


def ts(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))


def days_ago(n: float, *, now: float | None = None) -> str:
    return ts((now or time.time()) - n * DAY)


@pytest.fixture()
def app_db(tmp_path):
    path = str(tmp_path / "mem.db")
    conn = connect(path)
    migrate(conn)
    decay.ensure_schema(conn)
    conn.commit()
    yield conn, path
    conn.close()


@pytest.fixture()
def client(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(s)
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        yield c, conn, path


def seed(conn, key, *, project="o/r", kind="convention", value="v",
         tokens=10, confidence=None, updated_at=None, created_at=None,
         pinned=0, released_at=None, workflow_id=None):
    cols = ["project_key", "kind", "key", "value", "tokens", "pinned"]
    vals: list = [project, kind, key, value, tokens, pinned]
    for col_name, val in (("confidence", confidence),
                          ("updated_at", updated_at),
                          ("created_at", created_at),
                          ("released_at", released_at),
                          ("workflow_id", workflow_id)):
        if val is not None:
            cols.append(col_name)
            vals.append(val)
    conn.execute(f"INSERT INTO project_memories ({', '.join(cols)}) "
                 f"VALUES ({', '.join('?' * len(cols))})", vals)
    conn.commit()
    return conn.execute("SELECT id FROM project_memories WHERE key=?",
                        (key,)).fetchone()["id"]


def memory_events(conn):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM events WHERE scope='memory' ORDER BY event_id")]


def event_data(row):
    return json.loads(row["data"]) if row["data"] else {}


# --------------------------------------------------------------------- smoke
def test_memory_api_app_boots(client):
    c, _, _ = client
    assert c.get("/healthz").status_code == 200


def test_memory_endpoints_require_auth(app_db):
    _, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as anon:
        assert anon.get("/api/v1/memory/list").status_code == 401
        assert anon.get("/api/v1/memory/stats").status_code == 401


# ---------------------------------------------------------------------- list
def test_list_filters_project_kind_query_and_released(client):
    c, conn, _ = client
    keep = seed(conn, "keep", kind="convention", value="use ruff")
    gone = seed(conn, "gone", kind="fact", value="old deploy")
    store.release(conn, [gone])
    conn.commit()
    seed(conn, "elsewhere", project="other/repo")

    r = c.get("/api/v1/memory/list?project=o/r")
    assert r.status_code == 200
    body = r.json()
    assert [m["key"] for m in body["memories"]] == ["keep"]  # released hidden

    both = c.get("/api/v1/memory/list?project=o/r&include_released=true"
                 ).json()["memories"]
    assert {m["key"] for m in both} == {"keep", "gone"}

    facts = c.get("/api/v1/memory/list?project=*&kind=fact"
                  "&include_released=true").json()["memories"]
    assert [m["key"] for m in facts] == ["gone"]
    assert c.get("/api/v1/memory/list?project=other/repo"
                 ).json()["count"] == 1
    assert c.get("/api/v1/memory/list?project=nope/nope").json()["count"] == 0

    hits = c.get("/api/v1/memory/list?project=*&q=ruff").json()["memories"]
    assert [m["key"] for m in hits] == ["keep"]
    assert keep != gone


def test_list_decay_preview_fields_and_toggle(client):
    c, conn, _ = client
    now = time.time()
    seed(conn, "keep", updated_at=days_ago(65, now=now))
    seed(conn, "stale", confidence=0.20, updated_at=days_ago(65, now=now))

    rows = {m["key"]: m for m in c.get("/api/v1/memory/list").json()["memories"]}
    assert rows["keep"]["periods_applied"] == 2
    assert abs(rows["keep"]["decayed_confidence"] - 0.81) < 1e-6
    assert rows["keep"]["would_drop"] is False
    assert rows["stale"]["would_drop"] is True
    assert rows["stale"]["decayed_confidence"] < 0.2

    off = c.get("/api/v1/memory/list?include_decay_preview=false"
                ).json()["memories"][0]
    assert "decayed_confidence" not in off
    assert "would_drop" not in off


def test_list_sort_confidence_size_age(client):
    c, conn, _ = client
    now = time.time()
    seed(conn, "old", confidence=0.25, tokens=5,
         updated_at=days_ago(100, now=now))     # decayed 0.25*0.9**3
    seed(conn, "big", tokens=500, updated_at=days_ago(2, now=now))
    seed(conn, "mid", confidence=0.9, tokens=50, updated_at=days_ago(1, now=now))

    conf = [m["key"] for m in
            c.get("/api/v1/memory/list?sort=confidence").json()["memories"]]
    assert conf == ["big", "mid", "old"]        # decayed value desc

    size = [m["key"] for m in
            c.get("/api/v1/memory/list?sort=size").json()["memories"]]
    assert size == ["big", "mid", "old"]        # tokens desc

    age = [m["key"] for m in
           c.get("/api/v1/memory/list?sort=age").json()["memories"]]
    assert age == ["old", "big", "mid"]         # oldest updated_at first

    paged = c.get("/api/v1/memory/list?sort=size&limit=1&offset=1").json()
    assert [m["key"] for m in paged["memories"]] == ["mid"]
    assert paged["sort"] == "size"


def test_list_bad_params_are_400(client):
    c, _, _ = client
    assert c.get("/api/v1/memory/list?sort=bogus").status_code == 400
    assert c.get("/api/v1/memory/list?limit=0").status_code == 400
    assert c.get("/api/v1/memory/list?offset=-1").status_code == 400
    assert c.get("/api/v1/memory/list?sort=confidence&limit=0").status_code \
        == 400


# ----------------------------------------------------------------- projects
def test_projects_rollup(client):
    c, conn, _ = client
    a = seed(conn, "a", tokens=10)
    seed(conn, "b", tokens=5)
    store.pin(conn, a)
    store.release(conn, [seed(conn, "d", project="p2", tokens=100)])
    conn.commit()

    body = c.get("/api/v1/memory/projects").json()
    by = {p["project_key"]: p for p in body["projects"]}
    assert (by["o/r"]["live"], by["o/r"]["tombstoned"], by["o/r"]["pinned"],
            by["o/r"]["tokens"]) == (2, 0, 1, 15)
    assert by["p2"]["tombstoned"] == 1
    assert body["total"]["live"] == 2


# -------------------------------------------------------------------- stats
def test_stats_shape_includes_space_block(client):
    c, conn, _ = client
    seed(conn, "a", value="alpha", tokens=10)
    seed(conn, "b", value="bravo", tokens=5, kind="fact")
    t = seed(conn, "t", value="tomb", tokens=1)
    store.release(conn, [t])
    conn.commit()

    r = c.get("/api/v1/memory/stats")
    assert r.status_code == 200
    body = r.json()
    assert {"totals", "by_project", "by_kind", "space", "decay_rule",
            "mirror"} <= set(body)

    totals = body["totals"]
    assert (totals["rows"], totals["live"], totals["tombstoned"],
            totals["pinned"]) == (3, 2, 1, 0)
    assert totals["tokens_live"] == 15
    assert totals["tokens_tombstoned"] == 1
    assert totals["bytes"] == len("alpha") + len("bravo") + len("tomb")

    assert body["decay_rule"] == {"factor": 0.9, "every_days": 30,
                                  "drop_below": 0.2}
    kinds = {k["kind"]: k for k in body["by_kind"]}
    assert kinds["convention"]["rows"] == 2 and kinds["fact"]["rows"] == 1

    space = body["space"]
    assert space["rows"] == 3
    assert space["value_bytes"] == 14
    assert space["memory_bytes"] == 14 + 3 * space["row_overhead_bytes"]
    assert space["db_bytes"] > 0
    assert 0 < space["share"] < 1

    growth = space["growth"]
    assert len(growth) == 12
    assert sum(g["count"] for g in growth) == 3

    # default provider (claudio) -> mirror block reports null
    assert body["mirror"] == {"provider": None}


def test_stats_mirror_block_names_configured_provider(app_db):
    conn, path = app_db
    seed(conn, "a")
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN,
                 context_provider="mem0")
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        assert c.get("/api/v1/memory/stats").json()["mirror"] == \
            {"provider": "mem0"}


# --------------------------------------------------------------------- get
def test_get_detail_and_404(client):
    c, conn, _ = client
    mid = seed(conn, "k1", value="use ruff", tokens=33)
    r = c.get(f"/api/v1/memory/{mid}")
    assert r.status_code == 200
    body = r.json()
    assert body["key"] == "k1" and body["value"] == "use ruff"
    assert body["tokens"] == 33 and body["decayed_confidence"] == 1.0
    assert c.get("/api/v1/memory/424242").status_code == 404


# ----------------------------------------------------------------- release
def test_release_dry_run_writes_nothing_and_appends_no_event(client):
    c, conn, _ = client
    mid = seed(conn, "k1")
    r = c.post("/api/v1/memory/release", json={"ids": [mid],
                                               "reason": "stale"})
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True
    assert body["released"] == [mid] and body["count"] == 1
    # dry_run defaults to true even when omitted
    assert c.post("/api/v1/memory/release",
                  json={"ids": [mid]}).json()["dry_run"] is True
    # nothing written, no audit event
    assert store.get(conn, mid)["released_at"] is None
    assert memory_events(conn) == []


def test_release_applied_idempotency_and_single_audit_event(client):
    c, conn, _ = client
    a = seed(conn, "a", tokens=7)
    b = seed(conn, "b", tokens=3)

    r = c.post("/api/v1/memory/release",
               json={"ids": [a, b, 999999], "reason": "cleanup",
                     "dry_run": False})
    assert r.status_code == 200
    body = r.json()
    assert body["released"] == [a, b]
    assert body["not_found"] == [999999] and body["already"] == []
    assert store.get(conn, a)["released_at"] is not None

    events = memory_events(conn)
    assert len(events) == 1                       # exactly one audit row
    ev = events[0]
    assert (ev["scope"], ev["ref"], ev["level"], ev["message"]) == \
        ("memory", "o/r", "info", "memory_released")
    data = event_data(ev)
    assert data["ids"] == [a, b] and data["count"] == 2
    assert data["reason"] == "cleanup" and data["tokens_freed"] == 10
    assert ev["event_id"] == body["audit_event_id"]

    # re-release: idempotent no-op, released/already split, no new event
    again = c.post("/api/v1/memory/release",
                   json={"ids": [a, b], "dry_run": False}).json()
    assert again["released"] == [] and again["already"] == [a, b]
    assert again["audit_event_id"] is None
    assert len(memory_events(conn)) == 1


def test_release_empty_ids_is_400(client):
    c, _, _ = client
    assert c.post("/api/v1/memory/release", json={"ids": []}).status_code \
        == 400


# ------------------------------------------------------------- pin / unpin
def test_pin_unpin_flow_with_audit(client):
    c, conn, _ = client
    mid = seed(conn, "k1")
    r = c.post(f"/api/v1/memory/{mid}/pin")
    assert r.status_code == 200 and r.json()["pinned"] is True
    assert store.get(conn, mid)["pinned"] == 1
    events = memory_events(conn)
    assert [e["message"] for e in events] == ["memory_pinned"]
    assert event_data(events[0])["key"] == "k1"

    # pinning a pinned row is an idempotent no-op: no second event
    assert c.post(f"/api/v1/memory/{mid}/pin").json()["changed"] is False
    assert len(memory_events(conn)) == 1

    r = c.post(f"/api/v1/memory/{mid}/unpin")
    assert r.status_code == 200 and r.json()["pinned"] is False
    assert [e["message"] for e in memory_events(conn)] == \
        ["memory_pinned", "memory_unpinned"]


def test_pin_on_tombstone_is_409_and_unknown_is_404(client):
    c, conn, _ = client
    mid = seed(conn, "k1")
    c.post("/api/v1/memory/release", json={"ids": [mid], "dry_run": False})
    assert c.post(f"/api/v1/memory/{mid}/pin").status_code == 409
    assert c.post("/api/v1/memory/424242/pin").status_code == 404
    assert c.post("/api/v1/memory/424242/unpin").status_code == 404
    assert c.get("/api/v1/memory/424242").status_code == 404


# ----------------------------------------------------------------- restore
def test_restore_flow_with_audit(client):
    c, conn, _ = client
    mid = seed(conn, "k1", confidence=0.3)
    c.post("/api/v1/memory/release", json={"ids": [mid], "dry_run": False})

    r = c.post(f"/api/v1/memory/{mid}/restore")
    assert r.status_code == 200 and r.json()["restored"] is True
    row = store.get(conn, mid)
    assert row["released_at"] is None and row["confidence"] == 1.0

    events = memory_events(conn)
    released = [e for e in events if e["message"] == "memory_released"]
    restored = [e for e in events if e["message"] == "memory_restored"]
    assert len(released) == 1 and len(restored) == 1
    assert event_data(restored[0])["id"] == mid

    # restore of a live row is an idempotent no-op: no new event
    again = c.post(f"/api/v1/memory/{mid}/restore").json()
    assert again["changed"] is False
    assert len([e for e in memory_events(conn)
                if e["message"] == "memory_restored"]) == 1
    assert c.post("/api/v1/memory/424242/restore").status_code == 404


def test_restore_collision_is_409(tmp_path):
    """A tombstone whose (project_key, kind, key) is held by a live row.

    Needs a table without the UNIQUE constraint (the state the spec's 409
    guards), so this test rebuilds project_memories on its own DB.
    """
    path = str(tmp_path / "collide.db")
    conn = connect(path)
    migrate(conn)
    conn.execute("DROP TABLE project_memories")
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
    conn.commit()

    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        resp = c.post(f"/api/v1/memory/{r['id']}/restore")
        assert resp.status_code == 409
        assert "already holds" in resp.json()["error"]
    conn.close()


# ------------------------------------------------------------- hard delete
def test_hard_delete_pinned_refusal_and_force(client):
    c, conn, _ = client
    mid = seed(conn, "k1", tokens=42)
    r = c.request("DELETE", f"/api/v1/memory/{mid}",
                  json={"reason": "gone"})
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] is True and body["tokens_freed"] == 42
    assert conn.execute("SELECT COUNT(*) n FROM project_memories"
                        ).fetchone()["n"] == 0
    events = memory_events(conn)
    assert len(events) == 1
    assert (events[0]["level"], events[0]["message"]) == ("warn",
                                                           "memory_deleted")
    assert event_data(events[0])["tokens"] == 42

    assert c.request("DELETE", "/api/v1/memory/424242").status_code == 404

    pinned = seed(conn, "k2", tokens=7)
    c.post(f"/api/v1/memory/{pinned}/pin")
    assert c.request("DELETE", f"/api/v1/memory/{pinned}").status_code == 409
    forced = c.request("DELETE", f"/api/v1/memory/{pinned}",
                       json={"force": True})
    assert forced.status_code == 200
    assert forced.json()["tokens_freed"] == 7


# ----------------------------------------------------------------- compact
def test_compact_defaults_to_dry_run_and_validates_ops(client):
    c, conn, _ = client
    seed(conn, "k1")
    r = c.post("/api/v1/memory/compact", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True
    assert body["ops"] == ["decay_prune", "dedupe", "purge_tombstones"]
    assert body["audit_event_id"] is None
    assert memory_events(conn) == []

    assert c.post("/api/v1/memory/compact",
                  json={"ops": ["consolidate"]}).status_code == 400
    assert c.post("/api/v1/memory/compact", json={"ops": []}).status_code \
        == 400


def test_compact_determinism_dry_ids_equal_applied_ids(client):
    c, conn, _ = client
    now = time.time()
    dup_old = seed(conn, "dup_old", value="Use  RUFF formatting",
                   updated_at=days_ago(10, now=now))
    dup_new = seed(conn, "dup_new", value="use ruff formatting",
                   updated_at=days_ago(5, now=now))
    seed(conn, "solo", value="unique fact", updated_at=days_ago(1, now=now))
    old_tomb = seed(conn, "old_tomb", value="gone", tokens=50,
                    updated_at=days_ago(60, now=now),
                    released_at=days_ago(40, now=now))
    recent_tomb = seed(conn, "recent_tomb", value="recent gone",
                       updated_at=days_ago(20, now=now),
                       released_at=days_ago(10, now=now))
    assert dup_new > dup_old

    plan = c.post("/api/v1/memory/compact", json={}).json()
    assert plan["dry_run"] is True
    assert plan["ids"] == {"decay_prune": [], "dedupe": [dup_old],
                           "purge_tombstones": [old_tomb]}
    assert plan["reports"]["purge_tombstones"]["tokens_freed"] == 50
    assert memory_events(conn) == []

    applied = c.post("/api/v1/memory/compact", json={"dry_run": False}).json()
    # the applied run yields the identical ids (the UI's Undo needs them)
    assert applied["ids"] == plan["ids"]
    assert applied["audit_event_id"] is not None

    rows = {r["key"]: r for r in conn.execute(
        "SELECT * FROM project_memories")}
    assert "old_tomb" not in rows                       # hard-deleted
    assert rows["recent_tomb"]["released_at"] is not None  # kept
    assert rows["dup_old"]["released_at"] is not None   # deduped
    assert rows["dup_new"]["released_at"] is None       # kept newest


def test_compact_applied_appends_exactly_one_event(client):
    c, conn, _ = client
    mid = seed(conn, "k1")
    c.post("/api/v1/memory/release", json={"ids": [mid], "dry_run": False})
    before = len(memory_events(conn))

    r = c.post("/api/v1/memory/compact",
               json={"ops": ["dedupe"], "dry_run": False})
    assert r.status_code == 200
    events = memory_events(conn)
    assert len(events) == before + 1                   # exactly one
    ev = events[-1]
    assert (ev["scope"], ev["ref"], ev["level"], ev["message"]) == \
        ("memory", "global", "warn", "memory_compacted")
    data = event_data(ev)
    assert data["ops"] == ["dedupe"] and data["per_op"] == {"dedupe": 0}
    assert "ids" in data and "freed" in data
    assert ev["event_id"] == r.json()["audit_event_id"]


def test_compact_scoped_to_project(client):
    c, conn, _ = client
    now = time.time()
    mine = seed(conn, "mine", value="dup", updated_at=days_ago(1, now=now),
                released_at=days_ago(40, now=now))
    theirs = seed(conn, "theirs", project="p2", value="dup",
                  updated_at=days_ago(1, now=now),
                  released_at=days_ago(40, now=now))
    r = c.post("/api/v1/memory/compact",
               json={"ops": ["purge_tombstones"], "project": "o/r",
                     "dry_run": False})
    assert r.json()["ids"]["purge_tombstones"] == [mine]
    assert conn.execute("SELECT COUNT(*) n FROM project_memories WHERE id=?",
                        (theirs,)).fetchone()["n"] == 1
    assert memory_events(conn)[0]["ref"] == "o/r"


# ------------------------------------------------------- new store-level ops
def test_dedupe_releases_collisions_keeping_newest(client):
    c, conn, _ = client
    now = time.time()
    a = seed(conn, "a", value="Use  RUFF\nformatting",
             updated_at=days_ago(10, now=now))
    b = seed(conn, "b", value="use ruff formatting",
             updated_at=days_ago(5, now=now))
    other_kind = seed(conn, "c", kind="fact", value="use ruff formatting",
                      updated_at=days_ago(1, now=now))

    r = c.post("/api/v1/memory/compact",
               json={"ops": ["dedupe"], "dry_run": False})
    body = r.json()
    assert body["ids"]["dedupe"] == [a]
    assert body["reports"]["dedupe"]["kept"] == [b]

    row_a = store.get(conn, a)
    assert row_a["released_at"] is not None
    assert row_a["release_reason"] == f"dedupe:{b}"
    assert row_a["released_by"] == "compact:dedupe"
    # different kind -> no collision; newest of the colliding pair survives
    assert store.get(conn, b)["released_at"] is None
    assert store.get(conn, other_kind)["released_at"] is None


def test_purge_tombstones_deletes_only_old_tombstones(client):
    c, conn, _ = client
    now = time.time()
    old = seed(conn, "old", value="x" * 100, tokens=60,
               released_at=days_ago(45, now=now))
    edge = seed(conn, "edge", value="y", tokens=1,
                released_at=days_ago(29, now=now))
    r = c.post("/api/v1/memory/compact",
               json={"ops": ["purge_tombstones"], "dry_run": False,
                     "params": {"older_than_days": 30}})
    body = r.json()
    assert body["ids"]["purge_tombstones"] == [old]
    rep = body["reports"]["purge_tombstones"]
    assert rep["rows_deleted"] == 1
    assert rep["tokens_freed"] == 60
    assert rep["bytes_freed"] == 100
    assert conn.execute("SELECT COUNT(*) n FROM project_memories WHERE id=?",
                        (old,)).fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM project_memories WHERE id=?",
                        (edge,)).fetchone()["n"] == 1


# ------------------------------------------------------------------ mirror
def test_mirror_failure_still_200_and_records_mirror_ok_false(app_db):
    conn, path = app_db
    mid = seed(conn, "k1")
    # mem0 is the shipped stub: every call raises -> mirror.ok=false
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN,
                 context_provider="mem0")
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        r = c.post("/api/v1/memory/release",
                   json={"ids": [mid], "dry_run": False})
        assert r.status_code == 200
        assert store.get(conn, mid)["released_at"] is not None

    events = memory_events(conn)
    assert len(events) == 1
    mirror = event_data(events[0])["mirror"]
    assert mirror["provider"] == "mem0" and mirror["ok"] is False
    assert mirror.get("error")


def test_mirror_learn_on_restore_records_failure(app_db):
    conn, path = app_db
    mid = seed(conn, "k1")
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN,
                 context_provider="mem0")
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        c.post("/api/v1/memory/release", json={"ids": [mid], "dry_run": False})
        r = c.post(f"/api/v1/memory/{mid}/restore")
        assert r.status_code == 200
    restored = [e for e in memory_events(conn)
                if e["message"] == "memory_restored"]
    assert len(restored) == 1
    assert event_data(restored[0])["mirror"]["ok"] is False
