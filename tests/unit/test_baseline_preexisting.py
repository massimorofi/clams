"""#523: the clean-main baseline keeps pre-existing failures off the verdict.

#434's attempt 1 died on tests (test_bus, test_workflows_collapse) that the
agent had to re-discover as pre-existing by re-running them on a clean main
checkout. :mod:`clams.gate_baseline` computes that baseline once and
subtracts it from gate verdicts and from #401's circuit breaker.
"""
from __future__ import annotations

from clams import gate_baseline as gb


def test_baseline_preexisting_parses_failed_and_error_lines():
    out = ("FAILED tests/unit/test_a.py::test_x - assert 1 == 0\n"
           "FAILED tests/unit/test_b.py::test_y\n"
           "ERROR tests/unit/test_c.py - ImportError\n"
           "2 failed, 1 error in 0.1s\n")
    assert gb.collect_failing_tests(out) == [
        "tests/unit/test_a.py::test_x",
        "tests/unit/test_b.py::test_y",
        "tests/unit/test_c.py"]


def test_baseline_preexisting_computed_from_clean_main_run(tmp_path):
    seen = {}

    def fake_run(command, cwd):
        seen["command"] = command
        seen["cwd"] = str(cwd)
        return "FAILED tests/unit/test_bus.py::test_publish\n"

    base = gb.baseline_preexisting_failures(
        tmp_path, command="python -m pytest tests/unit", run=fake_run)
    assert base["failing"] == ["tests/unit/test_bus.py::test_publish"]
    assert seen["cwd"] == str(tmp_path)


def test_baseline_preexisting_partition():
    split = gb.partition_failures(
        ["a::x", "a::y", "b::z"], ["a::x", "b::z"])
    assert split["pre_existing"] == ["a::x", "b::z"]
    assert split["introduced"] == ["a::y"]


def test_baseline_preexisting_annotate_verdict_all_preexisting():
    ev = {"passed": False,
          "checks": [{"check": "run", "cmd": "pytest a::x", "ok": False}]}
    out = gb.annotate_verdict_with_baseline(ev, ["pytest a::x"])
    assert out["pre_existing"] is True
    assert "baseline" in out["root_cause"]
    assert out["baseline_introduced"] == []


def test_baseline_preexisting_annotate_keeps_introduced_failures():
    ev = {"passed": False,
          "checks": [{"check": "run", "cmd": "pytest a::x", "ok": False},
                     {"check": "run", "cmd": "pytest new::y", "ok": False}]}
    out = gb.annotate_verdict_with_baseline(ev, ["pytest a::x"])
    assert "pre_existing" not in out or not out.get("pre_existing")
    assert out["baseline_introduced"] == ["pytest new::y"]


def test_baseline_preexisting_circuit_breaker_respects_baseline():
    # identical repeats that reproduce on clean main must NOT trip #401's
    # breaker: the task cannot fix a red the repo already had
    assert gb.circuit_break_allowed(["pytest a::x"], ["pytest a::x"]) is False
    # a genuinely introduced repeat may still trip it
    assert gb.circuit_break_allowed(["pytest a::x", "pytest n::y"],
                                    ["pytest a::x"]) is True
    # unknown baseline: fail open to the breaker's original behavior
    assert gb.circuit_break_allowed(["pytest a::x"], []) is True
