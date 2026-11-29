"""BuiltinContextProvider: append-only durability, per-workflow seq, recall gate.

Also covers the guard rails: an opt-in provider that raises (or hangs) on
append() must leave the SQLite row durable and must not propagate.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from clams.context import build_context_provider
from clams.context.events import BODY_MAX_CHARS, ContextEvent, ContextEventError
from clams.context.providers import (BuiltinContextProvider,
                                     MirroredProvider, PROVIDER_TIMEOUT_S,
                                     ResilientProvider)
from clams.context.providers import graphiti as graphiti_mod
from clams.context.providers import mem0 as mem0_mod
from clams.context.providers.base import ContextProvider, call_with_timeout
from clams.context.providers.builtin import EVENT_TABLE
from clams.db import repo_projects, repo_workflows


def settings(**kw):
    base = dict(memory_promote=False, context_provider="claudio")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture()
def wf(db):
    pid = repo_projects.upsert_project(db, "o/r")
    return repo_workflows.create_workflow(db, pid, "adhoc", "ship context",
                                           workflow_id="wf-1")


@pytest.fixture()
def wf2(db, wf):
    pid = db.execute("SELECT project_id FROM workflows WHERE workflow_id=?",
                     (wf,)).fetchone()["project_id"]
    return repo_workflows.create_workflow(db, pid, "adhoc", "second",
                                           workflow_id="wf-2")


@pytest.fixture()
def provider(db, wf):
    return BuiltinContextProvider(db, settings())


def ev(kind="decision", title="t", body="body", **kw):
    kw.setdefault("workflow_id", kw.pop("wf", "wf-1"))
    return ContextEvent(kind=kind, title=title, body=body, **kw)


def raw_rows(db, workflow_id=None):
    sql = f"SELECT * FROM {EVENT_TABLE}"
    params: tuple = ()
    if workflow_id:
        sql += " WHERE workflow_id=?"
        params = (workflow_id,)
    return db.execute(sql + " ORDER BY seq", params).fetchall()


# ------------------------------------------------------------------- append
def test_append_returns_the_event_with_seq_and_timestamp(provider, wf):
    stored = provider.append(ev())
    assert stored.seq == 1
    assert stored.created_at and stored.workflow_id == wf
    assert provider.count(wf) == 1


def test_seq_is_strictly_monotonic_per_workflow(provider, db, wf, wf2):
    seqs = [provider.append(ev(title=f"d{i}")).seq for i in range(5)]
    assert seqs == [1, 2, 3, 4, 5]
    assert all(b > a for a, b in zip(seqs, seqs[1:]))
    # a second workflow has its own sequence, starting from the beginning
    other = [provider.append(ev(title=f"e{i}", workflow_id=wf2)).seq
             for i in range(3)]
    assert other == [1, 2, 3]
    assert provider.last_seq(wf) == 5 and provider.last_seq(wf2) == 3
    # and the DB agrees, with no duplicate (workflow_id, seq)
    rows = raw_rows(db, wf)
    assert [r["seq"] for r in rows] == [1, 2, 3, 4, 5]
    assert len({(r["workflow_id"], r["seq"]) for r in raw_rows(db)}) == 8


def test_append_requires_a_workflow_id(provider):
    with pytest.raises(ValueError):
        provider.append(ContextEvent(kind="plan", title="orphan"))


def test_append_validates_like_the_dataclass(provider):
    with pytest.raises(ContextEventError):
        provider.append(ContextEvent(kind="nope", title="t",
                                     workflow_id="wf-1"))
    with pytest.raises(ContextEventError):
        provider.append(ContextEvent(kind="plan", title="x" * 201,
                                     workflow_id="wf-1"))


def test_over_length_body_is_truncated_to_the_cap_in_storage(provider, db, wf):
    provider.append(ev(body="z" * (BODY_MAX_CHARS + 900)))
    assert len(raw_rows(db, wf)[0]["body"]) == BODY_MAX_CHARS


def test_secret_looking_body_is_scrubbed_before_it_is_stored(provider, db, wf):
    provider.append(ev(body="git push failed with ghp_"
                            "ABCDEFGHIJKLMNOPQRSTUVWX for o/r"))
    row = raw_rows(db, wf)[0]
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWX" not in row["body"]
    assert "***" in row["body"]
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWX" not in (row["title"] + row["body"])


def test_payload_extras_roundtrip_through_payload_json(provider, db, wf):
    provider.append(ev(payload={"pr": 7, "files": ["a.py"]}))
    row = raw_rows(db, wf)[0]
    assert provider.recent(wf)[0].payload == {"pr": 7, "files": ["a.py"]}
    assert '"pr": 7' in row["payload_json"]


def test_append_is_append_only_no_update_or_delete_api(provider):
    for name in ("update", "edit", "amend", "set_body", "delete", "remove",
                 "replace", "truncate"):
        assert not hasattr(provider, name), f"{name}() must not exist"


# ------------------------------------------------------------------- recent
def test_recent_returns_newest_first_ordered_oldest_to_newest(provider, wf):
    for i in range(25):
        provider.append(ev(kind="change", title=f"c{i}"))
    got = provider.recent(wf, limit=5)
    assert [e.title for e in got] == [f"c{i}" for i in range(20, 25)]
    assert [e.seq for e in got] == [21, 22, 23, 24, 25]


def test_recent_filters_on_kinds(provider, wf, wf2):
    provider.append(ev(kind="objective", title="goal"))
    provider.append(ev(kind="decision", title="d1"))
    provider.append(ev(kind="failure", title="f1"))
    provider.append(ev(kind="decision", title="d2"))
    provider.append(ev(kind="checkpoint", title="cp", workflow_id=wf2))
    assert [e.title for e in provider.recent(wf, kinds=["decision"])] == \
        ["d1", "d2"]
    assert [e.kind for e in provider.recent(wf, kinds=["decision", "failure"],
                                            limit=10)] == \
        ["decision", "failure", "decision"]
    assert provider.recent(wf, kinds=["objective"], limit=1)[0].title == "goal"
    assert provider.recent(wf2, kinds=["decision"]) == []
    assert provider.recent(wf, limit=0) == []


# ------------------------------------------------------------------- recall
def test_recall_returns_empty_when_memory_promote_is_off(db, wf):
    provider = BuiltinContextProvider(db, settings(memory_promote=False))
    provider.learn("o/r", ev(kind="convention", title="use uv",
                             body="uv run pytest"))
    assert provider.recall(wf, "uv") == []
    assert provider.recall(wf) == []
    # and with no settings object at all the default is still off
    assert BuiltinContextProvider(db, None).recall(wf, "uv") == []


def test_recall_returns_promoted_memory_when_memory_promote_is_on(db, wf):
    provider = BuiltinContextProvider(db, settings(memory_promote=True))
    assert provider.recall(wf, "uv") == []
    provider.learn("o/r", ev(kind="convention", title="use uv",
                             body="uv run pytest -q"))
    got = provider.recall(wf, "uv")
    assert len(got) == 1
    assert got[0].kind == "convention"
    assert got[0].title == "use uv"
    assert got[0].payload["promoted"] is True


# -------------------------------------------------------------------- learn
def test_learn_upserts_project_memories(provider, db, wf):
    provider.learn("o/r", ev(kind="convention", title="commit style",
                             body="imperative mood"))
    assert db.execute("SELECT COUNT(*) n FROM project_memories").fetchone()["n"] \
        == 1
    provider.learn("o/r", ev(kind="convention", title="commit style",
                             body="imperative mood, no emoji"))
    rows = db.execute("SELECT * FROM project_memories").fetchall()
    assert len(rows) == 1                      # updated, not duplicated
    assert rows[0]["value"] == "imperative mood, no emoji"
    assert rows[0]["project_key"] == "o/r"


def test_learn_derives_the_project_key_from_the_workflow(provider, db, wf):
    provider.learn("", ev(kind="decision", title="sqlite", body="one writer"))
    row = db.execute("SELECT * FROM project_memories").fetchone()
    assert row["project_key"] == "o/r"
    assert row["workflow_id"] == wf


def test_learn_scrubs_secrets_too(provider, db):
    provider.learn("o/r", ev(kind="failure", title="auth",
                             body="ghp_ABCDEFGHIJKLMNOPQRSTUVWX rejected"))
    value = db.execute("SELECT value FROM project_memories").fetchone()["value"]
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWX" not in value


# -------------------------------------------------------------------- purge
def test_purge_drops_only_that_workflow(provider, db, wf, wf2):
    provider.append(ev())
    provider.append(ev(title="other", workflow_id=wf2))
    assert provider.purge(wf) == 1
    assert provider.count(wf) == 0
    assert provider.count(wf2) == 1
    assert provider.purge(wf) == 0             # idempotent


# --------------------------------------------------------------- opt-in stubs
def test_mem0_and_graphiti_are_never_selected_by_default(db, wf):
    assert mem0_mod.DEFAULT_SELECTED is False
    assert graphiti_mod.DEFAULT_SELECTED is False
    prov = build_context_provider(db, settings(context_provider="claudio"))
    assert isinstance(prov, MirroredProvider)
    assert prov.mirror is None
    assert build_context_provider(db, settings(context_provider="off")).mirror \
        is None
    assert build_context_provider(db, None).mirror is None
    assert isinstance(prov.recent(wf), list)


def test_a_provider_that_raises_on_append_leaves_the_row_durable(db, wf):
    calls = {"n": 0}

    class Boom:
        name = "boom"

        def append(self, event):
            calls["n"] += 1
            raise RuntimeError("provider exploded")

        def recent(self, workflow_id, kinds=None, limit=20):
            return []

        def recall(self, workflow_id, query="", *, limit=5):
            return []

        def learn(self, project_key, event, *, key=None):
            raise RuntimeError("provider exploded")

        def purge(self, workflow_id):
            return 0

    mirrored = MirroredProvider(BuiltinContextProvider(db, settings()),
                                Boom(), timeout=PROVIDER_TIMEOUT_S)
    stored = mirrored.append(ev(title="still durable"))   # must not raise
    assert stored.seq == 1
    rows = raw_rows(db, wf)
    assert len(rows) == 1 and rows[0]["title"] == "still durable"
    assert calls["n"] == 1
    assert mirrored.healthy is True
    # repeated failures trip the breaker, and the row keeps landing
    for _ in range(3):
        mirrored.append(ev(title="again"))
    assert mirrored.mirror.breaker.open is True
    assert mirrored.healthy is False
    mirrored.append(ev(title="after open"))
    assert len(raw_rows(db, wf)) == 5
    # learn()/purge() through a broken mirror are swallowed too
    mirrored.learn("o/r", ev(kind="convention", title="k", body="v"))
    assert db.execute("SELECT COUNT(*) n FROM project_memories").fetchone()["n"] \
        == 1


def test_an_unconfigured_opt_in_provider_cannot_fail_a_task(db, wf):
    """mem0/graphiti raise on every call; the task must not notice."""
    expected_rows = 0
    for cls in (mem0_mod.Mem0ContextProvider,
                graphiti_mod.GraphitiContextProvider):
        expected_rows += 1
        mirrored = build_context_provider(
            db, settings(context_provider=cls.name))
        assert mirrored.mirror is not None
        # none of these may raise, even though the provider always does
        stored = mirrored.append(ev(title=f"via {cls.name}"))
        assert stored.seq >= 1
        assert mirrored.recent(wf)[-1].title == f"via {cls.name}"
        assert mirrored.recall(wf, "anything") == []
        mirrored.learn("o/r", ev(kind="convention", title="k", body="v"))
        # append + recall + learn all failed -> the breaker is now open, which
        # is the point: the provider stops being called at all.
        assert mirrored.mirror.breaker.open is True
        assert mirrored.healthy is False
        # ...and the durable log kept every event regardless
        assert len(raw_rows(db, wf)) == expected_rows
    assert mirrored.purge(wf) >= 1


def test_a_hanging_provider_is_abandoned_within_the_timeout(db, wf):
    class Slow:
        name = "slow"

        def append(self, event):
            time.sleep(5)
            return event

    mirrored = MirroredProvider(BuiltinContextProvider(db, settings()),
                                Slow(), timeout=0.2)
    started = time.monotonic()
    stored = mirrored.append(ev(title="slow mirror"))
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert stored.seq == 1
    assert len(raw_rows(db, wf)) == 1


def test_resilient_provider_swallows_and_times_out():
    def boom():
        raise ValueError("nope")

    ok, value, err = call_with_timeout(boom)
    assert ok is False and isinstance(err, ValueError)

    ok, value, err = call_with_timeout(time.sleep, 3, timeout=0.1)
    assert ok is False and isinstance(err, TimeoutError)

    rp = ResilientProvider(SimpleNamespace(
        name="x", append=lambda e: (_ for _ in ()).throw(KeyError("k"))))
    assert rp._call("append", "e", default="fallback") == "fallback"
    assert rp.breaker.failures == 1


def test_builtin_satisfies_the_context_provider_protocol(provider):
    assert isinstance(provider, ContextProvider)
    assert provider.name == "builtin"
