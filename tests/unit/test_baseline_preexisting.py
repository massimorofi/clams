"""#523: the clean-main baseline keeps pre-existing failures off the verdict.

#434's attempt 1 died on tests (test_bus, test_workflows_collapse) that the
agent had to re-discover as pre-existing by re-running them on a clean main
checkout. :mod:`clams.gate_baseline` computes that baseline once and
subtracts it from gate verdicts and from #401's circuit breaker.
"""
from __future__ import annotations

import pytest

from clams import gate_baseline as gb
from clams.gate_verdict import verdict_from_report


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


# --------------------------------------------------------------------------
# #523: the verdict path EXCLUDES baselined failures. The report and the
# baseline below are plain fixture data — no live main checkout is involved;
# in production the baseline is exactly what baseline_preexisting_failures()
# records from a clean-main run.


@pytest.fixture
def baselined_report() -> dict:
    """A failed gate report whose only failing check reproduces on clean main."""
    return {
        "passed": False,
        "checks": [
            {"check": "run", "cmd": "python -m pytest tests/unit",
             "ok": False, "exit": 1,
             "output": "FAILED tests/unit/test_bus.py::test_publish - "
                       "assert 1 == 0\n1 failed in 0.10s\n"},
        ],
    }


def test_baseline_preexisting_excluded_from_gate_verdict(baselined_report):
    # the suite command fails ONLY on a test that also fails on clean main:
    # the baseline covers it, so the verdict must not fail
    verdict = verdict_from_report(
        baselined_report, baseline=["tests/unit/test_bus.py::test_publish"])
    assert verdict["verdict"] == "pass"
    assert verdict["baseline_pre_existing"] == ["python -m pytest tests/unit"]


def test_baseline_preexisting_verdict_without_baseline_stays_fail(
        baselined_report):
    # no recorded baseline: nothing may be excluded — fail-closed
    assert verdict_from_report(baselined_report)["verdict"] == "fail"


def test_baseline_preexisting_introduced_failure_still_fails(baselined_report):
    # a second check failing on something NOT in the baseline: the baselined
    # check is excluded from the verdict, the introduced one still fails it
    baselined_report["checks"].append(
        {"check": "run", "cmd": "python -m pytest tests/unit/test_new.py",
         "ok": False, "exit": 1,
         "output": "FAILED tests/unit/test_new.py::test_broke - Assert\n"})
    verdict = verdict_from_report(
        baselined_report, baseline=["tests/unit/test_bus.py::test_publish"])
    assert verdict["verdict"] == "fail"
    assert verdict["baseline_pre_existing"] == ["python -m pytest tests/unit"]


def test_baseline_preexisting_partially_new_check_not_excluded(
        baselined_report):
    # one check whose output mixes a baselined and an introduced failure is
    # not fully covered: it stays charged and the verdict fails
    baselined_report["checks"][0]["output"] += (
        "FAILED tests/unit/test_new.py::test_broke - AssertionError\n")
    verdict = verdict_from_report(
        baselined_report, baseline=["tests/unit/test_bus.py::test_publish"])
    assert verdict["verdict"] == "fail"
    assert "baseline_pre_existing" not in verdict


def test_baseline_preexisting_check_id_match_excluded():
    # a check whose own recorded command is in the baseline is excluded even
    # without parsed output
    report = {"passed": False, "checks": [
        {"check": "run", "cmd": "pytest tests/unit/test_bus.py::test_publish",
         "ok": False, "exit": 1}]}
    verdict = verdict_from_report(
        report, baseline=["pytest tests/unit/test_bus.py::test_publish"])
    assert verdict["verdict"] == "pass"
