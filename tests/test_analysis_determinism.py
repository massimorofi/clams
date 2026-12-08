"""Determinism of the improvement analysis pass: byte-identical repeated runs.

The analysis pass behind the Analysis button
(:mod:`clams.improvements.analysis`, ``POST /api/improvements/analyze``) must
be deterministic and idempotent: running it twice over identical fixture
inputs — two identically seeded stores, or a second pass over an unchanged
store — must produce **byte-identical serialized proposals** and **stable
lineage/hash values**. Anything the pass derives from an *unordered*
collection (a lineage is a set of member ids; a proposal key is a hash over
the members' content hashes) is normalized — deduped and sorted by a stable
key — before it is hashed or emitted, so no output depends on incidental
ordering.

The tests pin that contract from several angles:

* two runs over identical fixtures (separate stores) serialize byte-identically
  and agree on every proposal key, lineage and recorded content hash;
* a re-run over an unchanged store changes nothing (idempotence);
* the same records handed to the pass in a different order produce the same
  bytes (candidate order is normalized by id);
* the proposal key is invariant under member permutation (the unordered
  collection is hashed only after normalization) and emitted lineages are in
  normalized (sorted, deduped) order whatever order the members arrive in;
* the lineage unioned when a changed source updates a stored proposal is
  normalized too;
* a cross-process check runs the whole pass under different
  ``PYTHONHASHSEED`` values: if any unordered collection (a Python ``set``)
  were emitted or hashed without normalization, its iteration order would
  vary with the seed and the serialized bytes would differ — so this test
  fails on exactly that regression.

Everything runs on temp SQLite databases; no network, no Claudio.
"""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from clams.db import connect, migrate, repo_improvements as repo
from clams.improvements import analysis

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

#: Fixed pass stamps: timestamps are inputs, never a source of run-to-run drift.
STAMP = "2026-12-08T12:00:00.000Z"
STAMP_B = "2026-12-08T12:05:00.000Z"

# The fixture backlog. REC_A/REC_B share one normalized title (a duplicate
# pair); REC_C is related to REC_A (body similarity 0.75: at or above the
# related threshold, below the duplicate one), so union-find folds all three
# into one related group whose lineage names three members. REC_D is a
# different target and never groups.
REC_A = {"target": "clams", "kind": "bugfix",
         "title": "Renew the lease while heartbeats show progress",
         "detail": "t1 died on a lease timeout although its session kept "
                   "growing."}
REC_B = {"target": "clams", "kind": "bugfix",
         "title": "renew the lease while heartbeats show progress!",
         "detail": "Same defect from the relay side: the lease expired "
                   "mid-run."}
REC_C = {"target": "clams", "kind": "bugfix",
         "title": "Extend the lease deadline while heartbeats show progress",
         "detail": "t1 died on a lease timeout although its session kept "
                   "growing; the deadline should be extended."}
REC_D = {"target": "claudio", "kind": "enhancement",
         "title": "Surface lease timeouts in the CLI",
         "detail": "The runner screen should name the lease, not just the "
                   "task."}
BACKLOG = [REC_A, REC_B, REC_C, REC_D]


# ------------------------------------------------------------------- helpers
def _serialize(payload) -> bytes:
    """Canonical JSON bytes of a result payload: key order and separators
    fixed, so a comparison is a byte-for-byte comparison of the content."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("utf-8")


def _fresh_conn(tmp_path, name: str):
    conn = connect(str(tmp_path / name))
    migrate(conn)
    repo.ensure_schema(conn)
    analysis.ensure_schema(conn)
    return conn


def _seed(conn, records):
    """Queue the fixture through the canonical repository; returns the ids."""
    ids = []
    for record in records:
        proposal_id = repo.insert_proposal(
            conn, title=record["title"], kind=record["kind"],
            target=record["target"], source="test-seed",
            detail=record["detail"])
        assert proposal_id is not None
        ids.append(proposal_id)
    return ids


def _key_lineage(rows):
    """The (proposal_key, lineage) pairs of stored rows, in stored order."""
    return [(r["proposal_key"], tuple(r["source_ids"])) for r in rows]


# ------------------------------- two runs over identical fixtures: same bytes
def test_two_runs_over_identical_fixtures_are_byte_identical(tmp_path):
    conn_a = _fresh_conn(tmp_path, "run-a.db")
    conn_b = _fresh_conn(tmp_path, "run-b.db")
    try:
        _seed(conn_a, BACKLOG)
        _seed(conn_b, BACKLOG)

        first = analysis.analyze_backlog(conn_a, now=STAMP)
        second = analysis.analyze_backlog(conn_b, now=STAMP)

        # the fixture really exercises lineage: one 3-member related group
        # and one singleton, and the run proposed both
        assert len(first.proposals) == 2
        merged = next(p for p in first.proposals if len(p["source_ids"]) == 3)
        assert merged["source_ids"] == ["1", "2", "3"]
        assert first.merges == 2 and first.duplicates == 0

        # exact serialized output: byte-identical across the two runs
        assert (_serialize(first.as_response())
                == _serialize(second.as_response()))
        assert (_serialize(analysis.list_results(conn_a))
                == _serialize(analysis.list_results(conn_b)))

        # hash and lineage values are stable across runs
        assert ([p["proposal_key"] for p in first.proposals]
                == [p["proposal_key"] for p in second.proposals])
        assert ([p["source_ids"] for p in first.proposals]
                == [p["source_ids"] for p in second.proposals])
        assert (_key_lineage(analysis.list_results(conn_a))
                == _key_lineage(analysis.list_results(conn_b)))

        # the recorded per-improvement content hashes agree exactly
        assert analysis.load_state(conn_a) == analysis.load_state(conn_b)
        assert _serialize(analysis.load_state(conn_a)) \
            == _serialize(analysis.load_state(conn_b))
    finally:
        conn_a.close()
        conn_b.close()


# --------------------------------- re-run over an unchanged store: no drift
def test_second_run_over_unchanged_store_is_idempotent(tmp_path):
    conn = _fresh_conn(tmp_path, "idem.db")
    try:
        _seed(conn, BACKLOG)
        first = analysis.analyze_backlog(conn, now=STAMP)
        rows_before = analysis.list_results(conn)
        state_before = analysis.load_state(conn)
        bytes_before = _serialize(rows_before)
        assert first.proposals

        second = analysis.analyze_backlog(conn, now=STAMP)

        # unchanged inputs: nothing selected, nothing proposed, nothing skipped
        assert second.selected == []
        assert second.proposals == []
        assert second.deduped == []

        # the stored results are byte-identical and the hashes untouched
        assert _serialize(analysis.list_results(conn)) == bytes_before
        assert second.improvements == rows_before
        assert analysis.load_state(conn) == state_before
        assert _key_lineage(analysis.list_results(conn)) \
            == _key_lineage(rows_before)
    finally:
        conn.close()


# ------------------------------------- record order carries no meaning (queue)
def test_record_order_does_not_change_the_output(tmp_path):
    """The same records handed to the pass in a different order produce the
    same bytes: candidate order is normalized by id before grouping, so an
    unordered arrival of the same set cannot reorder anything emitted."""
    records = [dict(rec, id=str(i)) for i, rec in enumerate(BACKLOG, start=1)]
    conn_a = _fresh_conn(tmp_path, "order-a.db")
    conn_b = _fresh_conn(tmp_path, "order-b.db")
    try:
        first = analysis.analyze_backlog(conn_a, records, now=STAMP)
        second = analysis.analyze_backlog(conn_b, list(reversed(records)),
                                          now=STAMP)
        assert (_serialize(first.as_response())
                == _serialize(second.as_response()))
    finally:
        conn_a.close()
        conn_b.close()


# ------------------------------------------- hashing an unordered collection
def test_proposal_key_is_invariant_under_member_permutation():
    """The proposal key hashes the members' content hashes only after
    sorting them: any permutation of one group's members derives the same
    key. Drop the sort in ``proposal_key_of`` and this fails."""
    members = [dict(rec, id=str(i))
               for i, rec in enumerate([REC_A, REC_B, REC_C], start=1)]
    key = analysis.proposal_key_of(members)
    assert key
    for permutation in itertools.permutations(members):
        assert analysis.proposal_key_of(list(permutation)) == key


# ------------------------------------------------ emitting an unordered collection
def test_emitted_lineage_is_normalized_regardless_of_input_order():
    """Lineage is a set of member ids: it is emitted deduped and sorted by a
    stable key, never in the order the members happened to arrive. Members
    listed as 7, 3, 12 must come back as the sorted normalized form."""
    group = [dict(REC_A, id="7"), dict(REC_B, id="3"), dict(REC_C, id="12")]

    out = analysis.compact_records(group)
    assert len(out["improvements"]) == 1
    lineage = out["improvements"][0]["source_ids"]
    assert lineage == ["12", "3", "7"]        # sorted by the stable key
    assert lineage == sorted(set(lineage))    # normalized: sorted + deduped

    # and stable across runs over the identical input
    assert _serialize(analysis.compact_records(group)) == _serialize(out)


def test_compact_records_two_runs_are_byte_identical_and_lineages_normalized():
    """The posted-records mode run twice over identical inputs serializes to
    the same bytes, and every lineage it emits is in normalized order."""
    records = [dict(rec, id=str(i)) for i, rec in enumerate(BACKLOG, start=1)]

    first = analysis.compact_records(records)
    second = analysis.compact_records(records)

    assert _serialize(first) == _serialize(second)
    assert first["improvements"]
    for improvement in first["improvements"]:
        assert improvement["source_ids"] == sorted(improvement["source_ids"])
        assert len(set(improvement["source_ids"])) \
            == len(improvement["source_ids"])


# --------------------------------------- the unioned lineage stays normalized
#: The posted-record ids of the union scenario. Deliberately not single
#: digits: a Python ``set`` of {"10", "3", "7"} iterates in a seed-dependent
#: order, so an unnormalized union cannot hide behind a lucky ordering.
UNION_IDS = {"10": REC_A, "3": REC_B, "7": REC_C}


def test_unioned_lineage_after_a_content_change_is_normalized(tmp_path):
    """When a changed source updates a stored proposal, the lineage written
    is the union of the new and stored ids — normalized (sorted, deduped),
    not whatever order the union happened to fold them in."""
    conn = _fresh_conn(tmp_path, "union.db")
    try:
        records = [dict(rec, id=rid) for rid, rec in UNION_IDS.items()]
        analysis.analyze_backlog(conn, records, now=STAMP)

        # one source's content changes (still related, so the same group
        # re-proposes under a new key) and the row it supersedes keeps the
        # union of both lineages
        changed = [dict(rec, id=rid) for rid, rec in UNION_IDS.items()]
        changed[2]["detail"] = ("t1 died on a lease timeout although its "
                                "session kept growing; extend the deadline "
                                "window.")
        result = analysis.analyze_backlog(conn, changed, now=STAMP_B)

        assert len(result.proposals) == 1
        lineage = result.proposals[0]["source_ids"]
        assert set(lineage) == set(UNION_IDS)
        assert lineage == ["10", "3", "7"]     # the normalized union
        assert lineage == sorted(lineage)
        # and the stored row agrees, byte for byte, with what was returned
        stored = analysis.list_results(conn)
        updated = next(r for r in stored
                       if set(r["source_ids"]) == set(UNION_IDS))
        assert updated["source_ids"] == lineage
        assert _serialize(result.proposals[0]) == _serialize(updated)
    finally:
        conn.close()


# ------------------------------ cross-process: unordered emission must vary
# The one check a single process cannot make: within a process, ``set``
# iteration order is stable, so an unordered collection emitted without
# normalization can look deterministic. Across processes with different
# ``PYTHONHASHSEED`` values its order varies — so if any set were ever
# emitted or hashed unnormalized, these bytes would differ and this test
# would fail.
_RUNNER = """
import json, os, sys, tempfile
sys.path.insert(0, %(src)r)
from clams.db import connect, migrate, repo_improvements as repo
from clams.improvements import analysis

BACKLOG = %(backlog)r
UNION = %(union)r
STAMP = %(stamp)r
STAMP_B = %(stamp_b)r

path = os.path.join(tempfile.mkdtemp(), "determinism.db")
conn = connect(path)
migrate(conn)
repo.ensure_schema(conn)
analysis.ensure_schema(conn)
for rec in BACKLOG:
    repo.insert_proposal(conn, title=rec["title"], kind=rec["kind"],
                         target=rec["target"], source="test-seed",
                         detail=rec["detail"])
result = analysis.analyze_backlog(conn, now=STAMP)

# the union path too: a changed source re-proposes and the superseded row
# keeps the union of both lineages
records = [dict(rec, id=rid) for rid, rec in UNION]
analysis.analyze_backlog(conn, records, now=STAMP)
changed = [dict(rec, id=rid) for rid, rec in UNION]
changed[2]["detail"] = ("t1 died on a lease timeout although its session "
                        "kept growing; extend the deadline window.")
analysis.analyze_backlog(conn, changed, now=STAMP_B)

payload = {
    "response": result.as_response(),
    "improvements": analysis.list_results(conn),
    "state": analysis.load_state(conn),
}
sys.stdout.write(json.dumps(payload, sort_keys=True, separators=(",", ":")))
""" % {"src": str(SRC), "backlog": BACKLOG, "union": list(UNION_IDS.items()),
       "stamp": STAMP, "stamp_b": STAMP_B}


def _analysis_bytes(hash_seed: str) -> bytes:
    """One full analysis pass in a fresh interpreter under ``hash_seed``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAMS_")}
    env["PYTHONHASHSEED"] = hash_seed
    env["PYTHONPATH"] = str(SRC)
    proc = subprocess.run([sys.executable, "-c", _RUNNER],
                          capture_output=True, text=True, env=env,
                          timeout=120)
    assert proc.returncode == 0, (
        f"analysis runner failed under PYTHONHASHSEED={hash_seed}: "
        f"{proc.stderr}")
    assert proc.stdout, "analysis runner produced no output"
    return proc.stdout.encode("utf-8")


def test_output_is_invariant_across_hash_seeds():
    outputs = {seed: _analysis_bytes(seed)
               for seed in ("0", "1", "98765")}
    baseline = outputs["0"]
    for seed, output in outputs.items():
        assert output == baseline, (
            f"analysis output differs under PYTHONHASHSEED={seed}: an "
            "unordered collection is being emitted or hashed without "
            "normalization")
