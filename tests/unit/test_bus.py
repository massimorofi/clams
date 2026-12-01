"""WP2: bus ack discipline, PEL, XAUTOCLAIM, DLQ — InMemoryBus."""
from __future__ import annotations

import time

import pytest

from clams.bus import InMemoryBus


def test_publish_read_ack():
    b = InMemoryBus()
    b.ensure_group("s", "g")
    b.publish("s", "m1")
    b.publish("s", "m2")
    got = b.read("s", "g", "c1", count=10)
    assert [d.payload for d in got] == ["m1", "m2"]
    assert b.pending_count("s", "g") == 2
    b.ack("s", "g", got[0].id)
    assert b.pending_count("s", "g") == 1
    # already-delivered messages are not re-read with ">"
    assert b.read("s", "g", "c1", count=10) == []


def test_replay_pending():
    b = InMemoryBus()
    b.ensure_group("s", "g")
    b.publish("s", "m1")
    first = b.read("s", "g", "c1")
    replay = b.replay_pending("s", "g", "c1")
    assert [d.id for d in replay] == [d.id for d in first]
    # another consumer's pending is not replayed to c2
    assert b.replay_pending("s", "g", "c2") == []


def test_autoclaim_after_idle():
    b = InMemoryBus()
    b.ensure_group("s", "g")
    b.publish("s", "m1")
    first = b.read("s", "g", "dead-executor")
    # not idle yet
    assert b.autoclaim("s", "g", "c2", min_idle_ms=50) == []
    time.sleep(0.06)
    claimed = b.autoclaim("s", "g", "c2", min_idle_ms=50)
    assert [d.payload for d in claimed] == ["m1"]
    assert claimed[0].deliveries == 2
    # c2 now owns it; c1's ack of a foreign id does nothing
    assert b.ack("s", "g", first[0].id) == 1


def test_dlq_push():
    b = InMemoryBus()
    b.push_dlq("clams:dlq", "poison", "undecodable")
    assert b.xlen("clams:dlq") == 1


def test_deliveries_counter():
    b = InMemoryBus()
    b.ensure_group("s", "g")
    b.publish("s", "x")
    assert b.read("s", "g", "c1")[0].deliveries == 1
    time.sleep(0.02)
    assert b.autoclaim("s", "g", "c2", min_idle_ms=10)[0].deliveries == 2


# ------------------------------------------------------------- real Redis
@pytest.mark.redis
def test_redis_bus_roundtrip():
    import os
    from clams.bus import RedisBus
    url = os.environ.get("CLAMS_REDIS_URL", "redis://127.0.0.1:6379/0")
    b = RedisBus(url)
    if not b.ping():
        pytest.skip("no redis")
    stream, group = "clams:test:tasks", "tgrp"
    # clean slate
    b._r.delete(stream)
    b.ensure_group(stream, group)
    b.publish(stream, "hello")
    got = b.read(stream, group, "c1", count=10, block_ms=100)
    assert [d.payload for d in got] == ["hello"]
    assert b.pending_count(stream, group) == 1
    # unacked -> autoclaim to another consumer after idle
    claimed = b.autoclaim(stream, group, "c2", min_idle_ms=0)
    assert [d.payload for d in claimed] == ["hello"]
    b.ack(stream, group, got[0].id)
    assert b.pending_count(stream, group) == 0
    b._r.delete(stream)


def test_purge_removes_from_stream_and_pel():
    """Queue purge (issue #175 / cancel fix): XACK+XDEL semantics — a purged
    id is gone from the PEL and the stream, so no consumer can redeliver it."""
    b = InMemoryBus()
    b.ensure_group("s", "g")
    mid = b.publish("s", "dispatch-me")
    b.publish("s", "keep-me")
    got = b.read("s", "g", "c1", count=10)
    assert b.pending_count("s", "g") == 2
    assert b.purge("s", "g", mid) == 1
    assert b.xlen("s") == 1
    assert b.pending_count("s", "g") == 1
    # unknown id: no-op
    assert b.purge("s", "g", "99-0") == 0
    # a purged message can never be replayed or autoclaimed
    assert [d.id for d in b.replay_pending("s", "g", "c1")] != [mid]


def test_purge_unread_message():
    b = InMemoryBus()
    b.ensure_group("s", "g")
    mid = b.publish("s", "queued")
    assert b.purge("s", "g", mid) == 1
    assert b.read("s", "g", "c1", count=10) == []


# ------------------------------------------------------------------- flags
def test_flags_roundtrip():
    """Out-of-band flags (the operator-pause mirror) are plain key/value, not
    stream entries: they never show up in a read or a PEL."""
    b = InMemoryBus()
    assert b.get_flag("clams:pause") is None
    b.set_flag("clams:pause", "operator")
    assert b.get_flag("clams:pause") == "operator"
    assert b.del_flag("clams:pause") == 1
    assert b.get_flag("clams:pause") is None
    # deleting an absent flag reports 0 and does not raise
    assert b.del_flag("clams:pause") == 0
    assert b.xlen("clams:tasks") == 0


def test_contains_tracks_the_stream():
    """contains() answers "is this id still deliverable from the stream", so a
    runner holding a deferred dispatch can tell whether a cancel purged it."""
    b = InMemoryBus()
    b.ensure_group("s", "g")
    mid = b.publish("s", "dispatch-me")
    other = b.publish("s", "other")
    assert b.contains("s", mid) is True
    assert b.contains("s", "99-0") is False
    assert b.contains("empty-stream", mid) is False
    # acking leaves the entry in the stream: still contained
    got = b.read("s", "g", "c1", count=10)
    b.ack("s", "g", got[0].id)
    assert b.contains("s", mid) is True
    # purging removes it from the stream, so it is no longer contained
    b.purge("s", "g", mid)
    assert b.contains("s", mid) is False
    assert b.contains("s", other) is True
