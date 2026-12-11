"""Spill-before-prune ordering: oversized output reaches its artifact file
before the transcript's trim ladder ever runs — and survives it.

The guarantee (871aa4f): when a gate command produces output over
``OUTPUT_TAIL_LIMIT``, the full text is spilled to a durable artifact at
evidence-collection time — not at emit time — so the later payload-cap
pruning of the transcript can never be the first thing that touches it.
Pruning may shrink the in-entry excerpt, but the complete output must
remain recoverable, byte for byte, from the artifact after the transcript
was pruned.

The halves are pinned separately elsewhere (spill success:
``test_output_spill_failure.py``; artifact-path survival through the ladder:
``test_result_cap.py``). This file pins the order that joins them:
collect-and-spill -> prune -> recover.
"""
from __future__ import annotations

import json
from pathlib import Path

from clams import contracts
from clams.config import Settings
from clams.contracts import Brief, TaskDispatch
from clams.executor.evidence import OUTPUT_TAIL_LIMIT, EvidenceGate
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager

#: distinct-line output clearly over the spill limit, so a truncated or
#: reordered copy can never compare equal to the original
BIG = "".join(f"output line {i}\n" for i in range(400))


def _gate(tmp_path) -> EvidenceGate:
    wt = WorktreeManager(str(tmp_path / "workroot"))
    return EvidenceGate(wt, scratch_dir=tmp_path / "spill")


class RecBus:
    def __init__(self):
        self.published = []

    def publish(self, stream, payload):
        contracts.parse_message(payload)  # enforces the cap like real bus
        self.published.append((stream, payload))

    def ack(self, stream, group, id):
        pass


def _runner() -> ExecutorRunner:
    r = ExecutorRunner.__new__(ExecutorRunner)
    r.s = Settings(_env_file=None)
    r.bus = RecBus()
    r.executor_id = "e"
    return r


def _dispatch() -> TaskDispatch:
    return TaskDispatch(
        task_id="t1", workflow_id="w1", attempt=1, lease_token="l" * 12,
        brief=Brief(objective="o", acceptance="a", run=["x"],
                    writable=["*.py"], repo="o/r"))


def test_oversized_output_is_spilled_at_collection_time(tmp_path):
    """The artifact exists the moment the entry is recorded — no emit, no
    trim, nothing else had to run first. This is the "before" of
    spill-before-prune: the full text is on disk before any pruning exists."""
    gate = _gate(tmp_path)
    entry: dict = {}

    gate._record_output(entry, BIG, cmd_index=0)

    assert len(BIG) > OUTPUT_TAIL_LIMIT
    artifact = Path(entry["output_artifact"])
    assert artifact.is_file()
    assert artifact.read_text(encoding="utf-8") == BIG
    assert entry["output_chars"] == len(BIG)
    assert entry["output_tail"] == BIG[-OUTPUT_TAIL_LIMIT:]
    assert "spill_error" not in entry


def test_full_output_recoverable_after_the_transcript_is_pruned(tmp_path):
    """Chain the halves: spill at collection, then force the payload-cap
    ladder to prune the transcript; the complete output must still read
    back byte for byte from every artifact the pruned entries name."""
    gate = _gate(tmp_path)
    checks = []
    for i in range(10):  # 10 bounded excerpts: together over the 16 KB cap
        entry: dict = {"check": "run", "cmd": f"pytest t{i}.py", "exit": 1,
                       "ok": i == 0}
        gate._record_output(entry, BIG, cmd_index=i)
        checks.append(entry)
    ev = {"passed": False, "reason": "run: exit 1", "checks": checks}
    # untrimmed, the transcript could not fit the payload cap at all
    assert len(json.dumps(ev).encode()) > contracts.MAX_PAYLOAD_BYTES

    r = _runner()
    r._emit_result(_dispatch(), "failed", session_ref="s", branch="b",
                   evidence=ev, log_tail="z" * 50_000)

    stream, payload = r.bus.published[0]
    assert len(payload.encode()) <= contracts.MAX_PAYLOAD_BYTES
    msg = json.loads(payload)
    assert msg["evidence"].get("trimmed")
    pruned = msg["evidence"]["checks"]
    assert pruned, "the shrinking stages keep the check entries"
    for c in pruned:
        # the in-entry excerpt was pruned...
        assert len(c.get("output_tail", "")) < len(BIG)
        # ...but the full text survived in the artifact written before it
        assert Path(c["output_artifact"]).read_text(encoding="utf-8") == BIG
