"""#523 wiring: the clean-main baseline actually reaches the gate verdict.

``test_baseline_preexisting.py`` pins the baseline module's pure functions.
Those functions only exclude pre-existing failures from verdicts if something
in the production path calls them — before this wiring, nothing did, and the
module was a tested island. These tests pin the live path:

* :meth:`EvidenceGate.annotate_pre_existing` accepts a ``baseline`` and
  partitions the verdict against it (blame shifts to ``pre_existing`` only
  when *every* failing check is in the baseline);
* the runner sources that baseline from the persisted JSON named by
  ``CLAMS_GATE_BASELINE_FILE`` (``gate_baseline.baseline_from_env``), and a
  missing/malformed file degrades to "no baseline", never a crash;
* without a baseline the verdict is byte-for-byte what it was before.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from clams import gate_baseline as gb
from clams.executor.evidence import (GATE_PRE_EXISTING_ERROR_CODE,
                                     EvidenceGate, gate_error_code)

REPO = Path(__file__).resolve().parents[2]


def _gate(tmp_path, monkeypatch, base_rc=0):
    """An EvidenceGate whose base-ref re-run is a stub (no subprocess)."""
    gate = EvidenceGate(SimpleNamespace(work_root=tmp_path))
    monkeypatch.setattr(gate, "_exec",
                        lambda cmd, wt: (base_rc, "", "") if base_rc else
                        (0, "all good\n", ""))
    return gate


def _failed_verdict(*cmds):
    return {"passed": False, "outcome": "failed", "base_ref": "main",
            "checks": [{"check": "run", "cmd": c, "ok": False, "exit": 1}
                       for c in cmds]}


def test_baseline_preexisting_wiring_all_failing_checks_in_baseline(tmp_path,
                                                                   monkeypatch):
    cmd = "python -m pytest tests/unit"
    ev = _failed_verdict(cmd)
    out = _gate(tmp_path, monkeypatch).annotate_pre_existing(
        ev, tmp_path, baseline=[cmd])
    assert out["pre_existing"] is True
    assert "baseline" in out["root_cause"]
    assert out["baseline_pre_existing"] == [cmd]
    assert out["baseline_introduced"] == []
    # the runner's error code follows the shifted blame
    assert gate_error_code(out) == GATE_PRE_EXISTING_ERROR_CODE


def test_baseline_preexisting_wiring_introduced_failure_keeps_blame(tmp_path,
                                                                    monkeypatch):
    old, new = "python -m pytest tests/unit", "python -m pytest tests/contract"
    ev = _failed_verdict(old, new)
    out = _gate(tmp_path, monkeypatch).annotate_pre_existing(
        ev, tmp_path, baseline=[old])
    assert not out.get("pre_existing")
    assert out["baseline_pre_existing"] == [old]
    assert out["baseline_introduced"] == [new]


def test_baseline_preexisting_wiring_without_baseline_is_unchanged(tmp_path,
                                                                  monkeypatch):
    ev = _failed_verdict("python -m pytest tests/unit")
    out = _gate(tmp_path, monkeypatch).annotate_pre_existing(ev, tmp_path)
    assert "baseline_pre_existing" not in out
    assert "baseline_introduced" not in out
    assert not out.get("pre_existing")


def test_baseline_preexisting_wiring_passing_verdict_untouched(tmp_path,
                                                              monkeypatch):
    ev = {"passed": True, "checks": []}
    out = _gate(tmp_path, monkeypatch).annotate_pre_existing(
        ev, tmp_path, baseline=["anything"])
    assert out is ev and "baseline_pre_existing" not in out


def test_baseline_preexisting_wiring_loads_persisted_json(tmp_path):
    good = tmp_path / "baseline.json"
    good.write_text(json.dumps(
        {"failing": ["tests/unit/test_bus.py::test_publish"],
         "command": "python -m pytest tests/unit", "dir": "/main"}),
        encoding="utf-8")
    assert gb.load_baseline_file(good) == [
        "tests/unit/test_bus.py::test_publish"]
    assert gb.load_baseline_file(tmp_path / "missing.json") == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert gb.load_baseline_file(bad) == []
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"nope": 1}), encoding="utf-8")
    assert gb.load_baseline_file(wrong) == []


def test_baseline_preexisting_wiring_env_selection(tmp_path):
    assert gb.baseline_from_env({}) is None
    assert gb.baseline_from_env({"CLAMS_GATE_BASELINE_FILE": "  "}) is None
    good = tmp_path / "b.json"
    good.write_text(json.dumps({"failing": ["a::x"]}), encoding="utf-8")
    assert gb.baseline_from_env({"CLAMS_GATE_BASELINE_FILE": str(good)}) == \
        ["a::x"]
    # a file that exists but yields no ids is "no baseline", not an empty one
    empty = tmp_path / "e.json"
    empty.write_text(json.dumps({"failing": []}), encoding="utf-8")
    assert gb.baseline_from_env({"CLAMS_GATE_BASELINE_FILE": str(empty)}) is None


def test_baseline_preexisting_wiring_production_callers_static_pin():
    """The wiring must not silently rot back into a tested island."""
    evidence_src = (REPO / "src" / "clams" / "executor" /
                    "evidence.py").read_text(encoding="utf-8")
    runner_src = (REPO / "src" / "clams" / "executor" /
                  "runner.py").read_text(encoding="utf-8")
    assert "annotate_verdict_with_baseline(evidence, baseline)" in evidence_src
    assert "baseline=gate_baseline.baseline_from_env()" in runner_src
