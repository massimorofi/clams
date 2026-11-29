"""UI v2 outbox routing + read model (migration 019).

Three things are pinned here:

* **Routing is declared, never guessed.** ``sender``/``recipient`` are written at
  enqueue time from the explicit ``repo_outbox.KIND_ROUTING`` map keyed by
  outbox kind. A kind the map does not cover gets the literal ``'unknown'`` —
  nothing reads payload text to invent a recipient.
* **``sent_at`` is the delivery instant.** NULL while pending/inflight, stamped
  by ``mark_sent``, cleared again if a row is re-queued.
* **The read helpers are safe to hand to a UI.** ``list_recent`` is bounded and
  newest-first with only a short payload preview; ``detail`` redacts
  secret-looking values, caps payload size, and exposes status/error fields
  explicitly for pending / inflight / sent / dead.

``outbox_view`` must stay importable with the standard library alone.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from clams.db import outbox_view, repo_outbox
from clams.db.conn import MIGRATIONS_DIR, schema_version

MIGRATIONS = Path(MIGRATIONS_DIR)
PKG = Path(outbox_view.__file__).resolve().parent

#: payload bodies used to prove routing ignores payload text
BUS_PAYLOAD = {"stream": "clams:tasks", "msg": {"hello": 1}}
GH_COMMENT = {"repo": "o/r", "issue": 5, "body": "done"}


# ------------------------------------------------------------------ schema
def test_migration_019_exists_and_adds_the_columns(db):
    sql = MIGRATIONS / "019_outbox_routing.sql"
    assert sql.is_file()
    text = sql.read_text()
    for column in ("sender", "recipient", "sent_at"):
        assert column in text


def test_schema_version_is_the_highest_migration_number(db):
    numbers = sorted(int(p.name.split("_", 1)[0])
                     for p in MIGRATIONS.glob("*.sql"))
    assert 19 in numbers
    assert schema_version(db) == max(numbers)


def test_outbox_has_the_new_nullable_columns(db):
    info = {r["name"]: r for r in db.execute("PRAGMA table_info(outbox)")}
    for column in ("sender", "recipient", "sent_at"):
        assert column in info
        assert info[column]["notnull"] == 0, f"{column} must be nullable"


# ------------------------------------------------- (a) routing from the map
def test_kind_routing_map_covers_every_outbox_kind():
    assert set(repo_outbox.KIND_ROUTING) == set(repo_outbox.OUTBOX_KINDS)
    for route in repo_outbox.KIND_ROUTING.values():
        assert route["sender"] and route["recipient"]


def test_enqueue_fills_sender_and_recipient_from_the_map(db):
    for kind, expected in repo_outbox.KIND_ROUTING.items():
        oid = repo_outbox.enqueue(db, kind, GH_COMMENT, f"k-{kind}")
        row = db.execute("SELECT * FROM outbox WHERE outbox_id=?",
                         (oid,)).fetchone()
        assert row["sender"] == expected["sender"]
        assert row["recipient"] == expected["recipient"]


def test_routing_is_not_derived_from_payload_text(db):
    """A payload naming some other destination must not move the recipient."""
    oid = repo_outbox.enqueue(
        db, "bus_publish",
        {"stream": "attacker:stream", "recipient": "someone:else",
         "msg": {"to": "admin"}}, "k-evil")
    row = db.execute("SELECT sender, recipient FROM outbox WHERE outbox_id=?",
                     (oid,)).fetchone()
    assert row["recipient"] == repo_outbox.KIND_ROUTING["bus_publish"]["recipient"]
    assert row["recipient"] != "someone:else"


def test_unmapped_kind_gets_the_literal_unknown(db, monkeypatch):
    """No map entry -> 'unknown' on both sides, never a guess."""
    monkeypatch.delitem(repo_outbox.KIND_ROUTING, "gh_label")
    oid = repo_outbox.enqueue(db, "gh_label", {"repo": "o/r", "issue": 1,
                                               "labels": ["x"]}, "k-unmapped")
    row = db.execute("SELECT sender, recipient FROM outbox WHERE outbox_id=?",
                     (oid,)).fetchone()
    assert row["sender"] == "unknown"
    assert row["recipient"] == "unknown"
    assert repo_outbox.UNKNOWN == "unknown"


def test_routing_for_unknown_kind_is_unknown():
    assert repo_outbox.routing_for("no_such_kind") == {
        "sender": "unknown", "recipient": "unknown"}


# ------------------------------------------------------- (b) sent_at lifecycle
def test_sent_at_null_while_pending_and_set_after_mark_sent(db):
    oid = repo_outbox.enqueue(db, "bus_publish", BUS_PAYLOAD, "k-time")
    row = db.execute("SELECT * FROM outbox WHERE outbox_id=?", (oid,)).fetchone()
    assert row["status"] == "pending"
    assert row["sent_at"] is None, "a pending row has not been sent"

    claimed = repo_outbox.claim_due(db, batch=5)
    assert [r["outbox_id"] for r in claimed] == [oid]
    row = db.execute("SELECT * FROM outbox WHERE outbox_id=?", (oid,)).fetchone()
    assert row["status"] == "inflight"
    assert row["sent_at"] is None, "an inflight row has not been sent yet"

    repo_outbox.mark_sent(db, oid)
    row = db.execute("SELECT * FROM outbox WHERE outbox_id=?", (oid,)).fetchone()
    assert row["status"] == "sent"
    assert row["sent_at"] is not None
    assert row["sent_at"] >= row["created_at"]


def test_sent_at_cleared_when_a_row_is_requeued(db):
    """A row that goes back to pending must not keep a stale send time."""
    oid = repo_outbox.enqueue(db, "bus_publish", BUS_PAYLOAD, "k-requeue")
    repo_outbox.claim_due(db, batch=5)
    repo_outbox.mark_sent(db, oid)
    # a stuck 'sent' row is never re-queued by the repo; simulate the mirror
    # case instead: failed attempt after an earlier stamp
    db.execute("UPDATE outbox SET status='inflight', sent_at=? "
               "WHERE outbox_id=?", ("2026-01-01 00:00:00", oid))
    repo_outbox.mark_failed(db, oid, "boom", backoff_base_s=1, max_attempts=5)
    row = db.execute("SELECT * FROM outbox WHERE outbox_id=?", (oid,)).fetchone()
    assert row["status"] == "pending"
    assert row["sent_at"] is None


# ------------------------------------------------------ (c) list_recent
def _fill(db, n):
    ids = []
    for i in range(n):
        ids.append(repo_outbox.enqueue(db, "bus_publish",
                                       {"stream": "s", "msg": {"i": i}},
                                       f"k-{i}"))
    return ids


def test_list_recent_is_bounded_and_newest_first(db):
    ids = _fill(db, 25)
    rows = outbox_view.list_recent(db)
    assert len(rows) <= 20
    assert len(rows) == 20
    got = [r["outbox_id"] for r in rows]
    assert got == sorted(got, reverse=True), "must be newest-first"
    assert got == sorted(ids, reverse=True)[:20]


def test_list_recent_clamps_an_oversized_limit(db):
    _fill(db, 25)
    assert len(outbox_view.list_recent(db, limit=1000)) == outbox_view.MAX_LIST_ROWS
    assert len(outbox_view.list_recent(db, limit=3)) == 3


def test_list_recent_rows_carry_preview_not_full_payload(db):
    repo_outbox.enqueue(db, "gh_comment",
                        {"repo": "o/r", "issue": 1, "body": "y" * 5000}, "k-big")
    row = outbox_view.list_recent(db)[0]
    assert len(row["preview"]) <= outbox_view.PREVIEW_CHARS + 1
    assert "payload" not in row
    assert row["payload_chars"] > outbox_view.PREVIEW_CHARS
    assert row["payload_truncated"] is True
    assert row["sender"] == repo_outbox.KIND_ROUTING["gh_comment"]["sender"]


def test_list_recent_empty_db(db):
    assert outbox_view.list_recent(db) == []


# ------------------------------------------------------------- (d) detail
def test_detail_redacts_secret_looking_keys(db):
    secrets = {
        "token": "ghp_supersecret",
        "access_token": "nested-1",
        "client_secret": "shhh",
        "password": "hunter2",
        "api_key": "AKIA123",
        "keep": "visible",
        "nested": {"gh_api_key": "deep", "list": [{"Authorization token": "x"}]},
    }
    oid = repo_outbox.enqueue(db, "gh_comment",
                              {"repo": "o/r", "issue": 1, **secrets}, "k-secret")
    det = outbox_view.detail(db, oid)
    blob = json.dumps(det)
    for needle in ("ghp_supersecret", "nested-1", "shhh", "hunter2",
                   "AKIA123", "\"deep\""):
        assert needle not in blob, f"{needle!r} leaked"
    payload = det["payload"]
    for key in ("token", "access_token", "client_secret", "password", "api_key"):
        assert payload[key] == outbox_view.REDACTED
    assert payload["nested"]["gh_api_key"] == outbox_view.REDACTED
    assert payload["nested"]["list"][0]["Authorization token"] == outbox_view.REDACTED
    assert payload["keep"] == "visible", "non-secret values must survive"
    assert det["redacted_values"] >= 6


def test_detail_truncates_oversized_payloads(db):
    oid = repo_outbox.enqueue(db, "gh_comment",
                              {"repo": "o/r", "issue": 2,
                               "body": "long body " * 4000}, "k-huge")
    det = outbox_view.detail(db, oid)
    assert det["payload_chars"] > outbox_view.MAX_PAYLOAD_CHARS
    assert det["payload_truncated"] is True
    assert len(det["payload_text"]) <= outbox_view.MAX_PAYLOAD_CHARS
    assert det["payload"] is None, "an oversized payload is not returned parsed"


def test_detail_keeps_payloads_under_the_cap(db):
    oid = repo_outbox.enqueue(db, "gh_comment", GH_COMMENT, "k-small")
    det = outbox_view.detail(db, oid)
    assert det["payload_truncated"] is False
    assert det["payload"] == GH_COMMENT
    assert det["payload_valid"] is True


def test_detail_missing_id_returns_none(db):
    assert outbox_view.detail(db, 4242) is None


# ------------------------------------- (e) explicit status/error per state
def test_detail_status_and_error_fields_per_state(db):
    inflight = repo_outbox.enqueue(db, "bus_publish", BUS_PAYLOAD, "s-inflight")
    repo_outbox.claim_due(db, batch=1)          # only this row is due+claimed

    pending = repo_outbox.enqueue(db, "bus_publish", BUS_PAYLOAD, "s-pending")

    sent = repo_outbox.enqueue(db, "bus_publish", BUS_PAYLOAD, "s-sent")
    repo_outbox.mark_sent(db, sent)

    dead = repo_outbox.enqueue(db, "bus_publish", BUS_PAYLOAD, "s-dead")
    assert repo_outbox.mark_failed(db, dead, "redis down: 503",
                                   backoff_base_s=1, max_attempts=1) == "dead"

    d = outbox_view.detail(db, pending)
    assert d["status"] == "pending" and d["is_pending"] is True
    assert not (d["is_inflight"] or d["is_sent"] or d["is_dead"])
    assert d["last_error"] is None and d["has_error"] is False
    assert d["sent_at"] is None

    d = outbox_view.detail(db, inflight)
    assert d["status"] == "inflight" and d["is_inflight"] is True
    assert d["sent_at"] is None

    d = outbox_view.detail(db, sent)
    assert d["status"] == "sent" and d["is_sent"] is True
    assert d["sent_at"] is not None
    assert d["last_error"] is None

    d = outbox_view.detail(db, dead)
    assert d["status"] == "dead" and d["is_dead"] is True
    assert d["last_error"] == "redis down: 503", "dead rows expose last_error"
    assert d["error"] == "redis down: 503"
    assert d["has_error"] is True
    assert d["attempts"] == 1
    assert d["sent_at"] is None


def test_list_recent_exposes_error_on_dead_rows(db):
    oid = repo_outbox.enqueue(db, "gh_comment", GH_COMMENT, "s-list-dead")
    repo_outbox.mark_failed(db, oid, "404 Not Found", 1, max_attempts=1)
    row = outbox_view.list_recent(db)[0]
    assert row["outbox_id"] == oid
    assert row["status"] == "dead" and row["is_dead"] is True
    assert row["last_error"] == "404 Not Found"


# ------------------------------------------------- (f) stdlib-only imports
def test_outbox_view_imports_only_the_standard_library():
    tree = ast.parse(Path(outbox_view.__file__).read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:      # relative import inside clams.db
                continue
            imported.add(node.module.split(".")[0])
    third_party = imported - set(sys.stdlib_module_names)
    assert third_party == set(), f"non-stdlib imports: {sorted(third_party)}"
    assert imported <= {"json", "re", "sqlite3", "typing", "__future__"}


def test_outbox_view_is_importable_via_the_package():
    import clams.db
    assert clams.db.outbox_view is outbox_view
    assert callable(outbox_view.list_recent)
    assert callable(outbox_view.detail)
