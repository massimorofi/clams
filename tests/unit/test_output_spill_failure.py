"""Spill-write failures are surfaced, never silent.

Oversized ``run:`` command output spills to a durable artifact file and the
evidence entry keeps a bounded excerpt. When the spill write itself fails
(read-only volume, disk full, path blocked), the artifact — the only
complete copy of the output — never materializes. The gate must then:

  * surface an explicit error: record the failure on the entry as
    ``spill_error`` (it rides back with the verdict to the executor and
    planner, naming the path that failed and stating that the full text is
    not recoverable) and log it at error level,
  * keep the honest degraded record: the bounded excerpt, flagged
    ``output_tail_truncated``, with the true ``output_chars``,
  * and still not fail an otherwise-green check.

Silence is the failure mode: a bounded excerpt that reads like the whole
story, or a trim stage that cuts the last copy without saying so. These
tests drive ``EvidenceGate._record_output`` directly with an unwritable
spill path (a directory under a regular file: ``mkdir`` raises
``NotADirectoryError``, an ``OSError``, even for root — permission bits
would not, since the gate runs as root and root bypasses them), and the
runner's payload-cap trim ladder (``ExecutorRunner._shrink_evidence`` /
``_emit_result``), which must record every further cut of a spill-failure
entry's excerpt and keep the failure report alive even in the stages that
discard every check entry.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from clams import contracts
from clams.config import Settings
from clams.contracts import Brief, TaskDispatch
from clams.executor.evidence import OUTPUT_TAIL_LIMIT, EvidenceGate
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager

#: clearly over the limit, cheap to build
BIG = "x" * (OUTPUT_TAIL_LIMIT * 3)


def _gate(tmp_path, blocked: bool) -> EvidenceGate:
    wt = WorktreeManager(str(tmp_path / "workroot"))
    if blocked:
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        scratch = blocker / "spill"   # mkdir under a file -> OSError
    else:
        scratch = tmp_path / "spill"
    return EvidenceGate(wt, scratch_dir=scratch)


# --------------------------------------------------------------------------
# _record_output: the spill failure is explicit on the entry and in the log
# --------------------------------------------------------------------------


def test_spill_failure_surfaces_explicit_error_on_entry(tmp_path):
    """A failed spill records ``spill_error`` on the entry: the executor
    reads the failure, not just a bounded excerpt that looks complete."""
    gate = _gate(tmp_path, blocked=True)
    entry: dict = {}

    gate._record_output(entry, BIG, cmd_index=0)

    assert "output_artifact" not in entry, "no artifact exists after a failure"
    spill_error = str(entry.get("spill_error") or "")
    assert spill_error, (
        "the spill failure must be recorded on the evidence entry, not "
        "discarded in silence")
    assert str(gate.scratch_dir) in spill_error, (
        "the record must name the spill path that failed")
    assert str(len(BIG)) in spill_error, (
        "the record must say how much output was lost")
    assert "not recoverable" in spill_error, (
        "the record must state plainly that the full text is gone")
    # the degraded record stays honest: bounded excerpt flagged as a cut,
    # true full size kept for budget accounting
    assert entry["output_tail"] == BIG[-OUTPUT_TAIL_LIMIT:]
    assert entry["output_tail_truncated"] is True
    assert entry["output_chars"] == len(BIG)


def test_spill_failure_is_logged_at_error_level(tmp_path, caplog):
    """The failure reaches the logs at error level, naming the spill path."""
    gate = _gate(tmp_path, blocked=True)
    entry: dict = {}

    with caplog.at_level(logging.WARNING, logger="clams.executor.evidence"):
        gate._record_output(entry, BIG, cmd_index=0)

    errors = [r for r in caplog.records
              if r.levelno >= logging.ERROR and "output spill" in r.getMessage()]
    assert errors, "a failed spill must be logged at error level"
    assert str(gate.scratch_dir) in errors[0].getMessage()


def test_spill_success_path_is_unchanged(tmp_path):
    """The green path still spills: bounded excerpt flagged as a cut, artifact
    recorded with the full text, no spill error."""
    gate = _gate(tmp_path, blocked=False)
    entry: dict = {}

    gate._record_output(entry, BIG, cmd_index=1)

    assert entry["output_tail"] == BIG[-OUTPUT_TAIL_LIMIT:]
    assert entry["output_tail_truncated"] is True
    assert "spill_error" not in entry
    assert entry["output_artifact"]
    assert Path(entry["output_artifact"]).read_text(encoding="utf-8") == BIG


def test_small_output_never_touches_the_spill_path(tmp_path):
    """Output within the limit passes through verbatim: no artifact, no
    spill error, no truncation flag — even when the spill path is unwritable."""
    gate = _gate(tmp_path, blocked=True)
    entry: dict = {}
    small = "all the output there is\n"

    gate._record_output(entry, small, cmd_index=0)

    assert entry == {"output_tail": small}


# --------------------------------------------------------------------------
# The payload-cap trim ladder must not silently re-cut a spill-failure entry.
#
# With no artifact, the entry's excerpt is the only copy of the output left
# anywhere. The runner trims oversized task.result payloads by cutting
# output_tail (stage 1: last 300 chars; stage 2: drop it). Without a record,
# that trim would discard the last copy in silence on top of the spill
# failure — so every cut of a spill-failure entry is recorded on the entry.
# --------------------------------------------------------------------------


def _shrink(entry: dict, tail: int) -> dict:
    ev = {"passed": True, "checks": [dict(entry)]}
    return ExecutorRunner._shrink_evidence(ev, tail)["checks"][0]


def test_payload_cap_cut_of_a_spill_failure_excerpt_is_recorded(tmp_path):
    """Stage-1 trim (tail=300) and stage-2 drop (tail=0) of a spill-failure
    entry record the cut instead of discarding the last copy in silence."""
    gate = _gate(tmp_path, blocked=True)
    entry: dict = {}
    gate._record_output(entry, BIG, cmd_index=0)
    excerpt = BIG[-OUTPUT_TAIL_LIMIT:]
    assert entry["output_tail"] == excerpt

    cut = _shrink(entry, 300)
    assert cut["output_tail"] == "..." + excerpt[-300:]
    assert cut.get("output_tail_shrunk"), (
        "cutting the last copy of the output must be recorded on the entry, "
        "not performed silently")
    assert str(OUTPUT_TAIL_LIMIT) in cut["output_tail_shrunk"]
    assert "no spill artifact" in cut["output_tail_shrunk"]

    dropped = _shrink(entry, 0)
    assert "output_tail" not in dropped
    assert dropped.get("output_tail_shrunk"), (
        "discarding the last copy of the output must be recorded on the "
        "entry, not performed silently")
    assert "discarded" in dropped["output_tail_shrunk"]


def test_payload_cap_trim_of_a_spilled_entry_stays_silent(tmp_path):
    """A successful spill keeps the complete copy in the artifact file, so
    trimming the transcript excerpt loses nothing and needs no shrink flag."""
    gate = _gate(tmp_path, blocked=False)
    entry: dict = {}
    gate._record_output(entry, BIG, cmd_index=0)

    cut = _shrink(entry, 300)
    assert cut["output_tail"] == "..." + BIG[-OUTPUT_TAIL_LIMIT:][-300:]
    assert "output_tail_shrunk" not in cut, (
        "the artifact holds the complete output; trimming the excerpt is "
        "lossless and must not be flagged as discarding the only copy")


class _RecBus:
    """Bus double that enforces the payload cap on publish, like the real one."""

    def __init__(self):
        self.published = []

    def publish(self, stream, payload):
        contracts.parse_message(payload)  # raises ContractError over the cap
        self.published.append((stream, payload))

    def ack(self, stream, group, id):
        pass


def _runner() -> ExecutorRunner:
    r = ExecutorRunner.__new__(ExecutorRunner)
    r.s = Settings(_env_file=None)
    r.bus = _RecBus()
    r.executor_id = "e"
    return r


def _dispatch() -> TaskDispatch:
    return TaskDispatch(
        task_id="t1", workflow_id="w1", attempt=1, lease_token="l" * 12,
        brief=Brief(objective="o", acceptance="a", run=["pytest -q"],
                    writable=["*.py"], repo="o/r"))


def _passed_ev(checks) -> dict:
    return {"passed": True, "outcome": "passed", "checks": checks,
            "reason": "", "rejections": [], "root_cause": "",
            "changed_files": [], "evaluated_commit": "c", "base_ref": "b",
            "changed_files_vs_base": [], "failure_class": ""}


def test_oversized_spill_failure_result_reaches_planner_with_both_reports(
        tmp_path):
    """End to end: a green gate whose spill failed, with evidence too big for
    the 16 KiB payload cap, still emits a task.result — trimmed to fit, but
    carrying BOTH the spill failure and the record that the trim cut the
    last copy. Nothing about the output's fate is silent."""
    gate = _gate(tmp_path, blocked=True)
    entry: dict = {"check": "run", "cmd": "pytest -q", "exit": 0, "ok": True}
    gate._record_output(entry, BIG, cmd_index=0)
    # filler checks with long tails: stage 0 is over the cap, stage 1 (tails
    # cut to 303 chars) fits, so the published payload keeps its checks
    fillers = [{"check": "run", "cmd": f"pytest t{i}.py", "exit": 0,
                "ok": True, "output_tail": "y" * 600}
               for i in range(30)]
    ev = _passed_ev([entry] + fillers)

    r = _runner()
    r._emit_result(_dispatch(), "success", session_ref="s", branch="b",
                   evidence=ev)

    assert len(r.bus.published) == 1
    _stream, payload = r.bus.published[0]
    assert len(payload.encode()) <= contracts.MAX_PAYLOAD_BYTES
    sent = json.loads(payload)
    assert sent["evidence"].get("trimmed") is True
    run = [c for c in sent["evidence"]["checks"] if c.get("check") == "run"
           and c.get("cmd") == "pytest -q"][0]
    # the spill failure is still reported to the executor...
    assert run.get("spill_error"), "the spill failure must survive the trim"
    # ...and the trim's own cut of the last copy is explicit, not silent
    assert run.get("output_tail_shrunk"), (
        "the payload-cap cut of the last copy must be recorded on the entry")
    # budget accounting keeps the true size even though the text was cut
    assert run["output_chars"] == len(BIG)


# --------------------------------------------------------------------------
# The last-resort stages discard every check entry — the spill failure must
# still be reported. Stages 3-4 of the ladder keep no checks at all, so the
# per-entry spill_error / output_tail_shrunk records vanish there; without a
# compact summary the executor would learn nothing of the missing artifact
# at the final stage, one level above the hole _shrink_evidence closes.
# --------------------------------------------------------------------------


def test_spill_reports_empty_without_spill_failure():
    """No spill failure on the evidence => no reports, and nothing chokes on
    a missing/empty checks list."""
    assert ExecutorRunner._spill_reports(
        {"checks": [{"check": "run", "cmd": "pytest -q", "ok": True}]}) == []
    assert ExecutorRunner._spill_reports({}) == []
    assert ExecutorRunner._spill_reports(None) == []


def test_spill_reports_name_the_command_and_the_failed_path(tmp_path):
    """Each report identifies the command whose spill failed and names the
    path that could not be written."""
    gate = _gate(tmp_path, blocked=True)
    entry: dict = {"check": "run", "cmd": "pytest -q", "exit": 0, "ok": True}
    gate._record_output(entry, BIG, cmd_index=0)

    reports = ExecutorRunner._spill_reports({"checks": [entry]})

    assert len(reports) == 1
    assert "pytest -q" in reports[0]
    assert str(gate.scratch_dir) in reports[0]


def test_spill_reports_overflow_is_counted_not_dropped():
    """The report list is bounded so the last-resort stage stays guaranteed to
    fit — but the bound must not swallow failures in silence: past the cap the
    first four are named and the rest are counted in an explicit omission
    note, so every spill failure is accounted for."""
    checks = [{"check": "run", "cmd": f"cmd{i}", "ok": True,
               "spill_error": f"output spill to /p{i} failed: boom"}
              for i in range(7)]

    reports = ExecutorRunner._spill_reports({"checks": checks})

    named = [r for r in reports if not r.startswith("(+")]
    assert len(named) == 4, "per-command reports stay bounded"
    omission = [r for r in reports if r.startswith("(+")]
    assert len(omission) == 1, (
        "failures past the cap must be counted, not silently dropped")
    assert "+3" in omission[0]
    # every failed command is accounted for: named individually or in the count
    assert len(named) + 3 == len(checks)


def test_spill_reports_at_the_cap_add_no_omission_note():
    """Exactly at the cap there is nothing omitted: four failures give four
    reports and no note."""
    checks = [{"check": "run", "cmd": f"cmd{i}", "ok": True,
               "spill_error": "boom"} for i in range(4)]

    reports = ExecutorRunner._spill_reports({"checks": checks})

    assert len(reports) == 4
    assert not [r for r in reports if r.startswith("(+")]


def test_last_resort_trim_still_reports_the_spill_failure(tmp_path):
    """End to end: the spill fails AND the evidence is so oversized that even
    the stage-2 trim (every output_tail dropped) stays over the cap. The
    published task.result is a last-resort payload with no checks at all —
    and it still reports the spill failure: which command, why the artifact
    is missing, and that the entry's excerpt did not make it into the
    payload."""
    gate = _gate(tmp_path, blocked=True)
    entry: dict = {"check": "run", "cmd": "pytest -q", "exit": 0, "ok": True}
    gate._record_output(entry, BIG, cmd_index=0)

    # filler checks keep the payload over the cap even after stage 2 drops
    # every output_tail, forcing the stages that discard all check entries
    fillers = [{"check": "run", "cmd": "filler " + "f" * 300, "exit": 0,
                "ok": True, "output_tail": "y" * 200, "output_chars": 200}
               for _ in range(60)]
    ev = _passed_ev([entry] + fillers)

    r = _runner()
    r._emit_result(_dispatch(), "success", session_ref="s", branch="b",
                   evidence=ev)

    assert len(r.bus.published) == 1
    _stream, payload = r.bus.published[0]
    assert len(payload.encode()) <= contracts.MAX_PAYLOAD_BYTES
    sent = json.loads(payload)
    assert sent["evidence"].get("trimmed") is True
    assert "checks" not in sent["evidence"], (
        "the filler checks must have forced a last-resort stage")
    reports = sent["evidence"].get("spill_errors")
    assert reports, (
        "the spill failure must survive the stages that discard every check")
    assert len(reports) == 1
    assert "pytest -q" in reports[0]
    assert str(gate.scratch_dir) in reports[0]
    assert "not in this payload" in reports[0], (
        "the report must be honest that the excerpt itself was cut")


def test_many_spill_failures_still_fit_the_last_resort_payload(tmp_path):
    """The bound on the report list is what keeps stage 4 guaranteed-to-fit,
    so it must hold with MANY spill failures, not just one: a whole suite of
    commands whose spills all failed still yields a check-less payload within
    the 16 KiB cap, with every failure accounted for — four named and the
    rest counted in the omission note, none dropped in silence."""
    gate = _gate(tmp_path, blocked=True)
    checks = []
    for i in range(50):
        entry = {"check": "run", "cmd": f"pytest -q -k case{i}", "exit": 0,
                 "ok": True}
        gate._record_output(entry, BIG, cmd_index=i)
        checks.append(entry)
    # filler checks keep even the stage-2 trim over the cap, forcing the
    # stages that discard all check entries
    fillers = [{"check": "run", "cmd": "filler " + "f" * 300, "exit": 0,
                "ok": True, "output_tail": "y" * 200, "output_chars": 200}
               for _ in range(60)]
    ev = _passed_ev(checks + fillers)

    r = _runner()
    r._emit_result(_dispatch(), "success", session_ref="s", branch="b",
                   evidence=ev)

    assert len(r.bus.published) == 1
    _stream, payload = r.bus.published[0]
    assert len(payload.encode()) <= contracts.MAX_PAYLOAD_BYTES, (
        "the bounded spill report must keep the last-resort payload inside "
        "the contract cap even with 50 failed spills")
    sent = json.loads(payload)
    assert "checks" not in sent["evidence"], (
        "the fillers must have forced a last-resort stage")
    reports = sent["evidence"].get("spill_errors")
    assert reports, "the spill failures must still be reported"
    assert len(reports) == 5, (
        "four named reports plus one omission note — the bound holds")
    assert "+46" in reports[-1], (
        "the 46 failures past the cap are counted, not silently dropped")
