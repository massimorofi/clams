"""Unit tests for the post-merge gate and its wiring into the landing step.

The gate's test-runner invocation (:func:`clams_admin.post_merge_gate.run_test_suite`)
is stubbed throughout — via the ``test_runner`` parameter or by monkeypatching
the module attribute — so these tests pass **regardless of the merged tree's
own test status**: no real pytest subprocess is ever spawned.

Both outcomes are covered end-to-end through the landing step:

* a failing post-merge suite **blocks** landing (nothing merges, the failing
  output is surfaced in the raised ``LandingAborted``);
* a passing post-merge suite **allows** landing (the merge onto main runs).
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

import pytest

from clams_admin import post_merge_gate
from clams_admin.post_merge_gate import (
    GATE_COMMAND,
    PostMergeGateResult,
    run_post_merge_gate,
)
from clams_admin.landing import LandingAborted, LandingResult, land_merged_tree
from clams_admin.landing import step as landing_step

PASS_OUTPUT = "12 passed in 3.41s\n"
FAIL_OUTPUT = (
    "F..\n"
    "FAILED tests_admin/test_something.py::test_broken - assert False\n"
    "1 failed, 2 passed in 0.98s\n"
)


def stub_runner(returncode: int, output: str) -> Callable:
    """A stand-in for ``run_test_suite`` that records calls and returns a verdict."""
    calls: list[tuple[Path, tuple[str, ...]]] = []

    def runner(cwd: Path, command) -> tuple[int, str]:
        calls.append((cwd, tuple(command)))
        return returncode, output

    runner.calls = calls
    return runner


def stub_merge(sha: str = "cafef00d") -> Callable:
    """A stand-in for the merge-onto-main action that records calls."""
    calls: list[tuple[Path, str]] = []

    def merge(tree: Path, main_ref: str) -> str:
        calls.append((tree, main_ref))
        return sha

    merge.calls = calls
    return merge


@pytest.fixture()
def merged_tree(tmp_path: Path) -> Path:
    """A throwaway directory standing in for the merged tree."""
    tree = tmp_path / "merged-tree"
    tree.mkdir()
    return tree


# ---------------------------------------------------------------------------
# the gate entry point
# ---------------------------------------------------------------------------


class TestPostMergeGate:
    def test_gate_command_is_the_tests_admin_suite(self):
        assert GATE_COMMAND == (sys.executable, "-m", "pytest", "tests_admin", "-q")

    def test_passing_suite_reports_pass(self, merged_tree):
        runner = stub_runner(0, PASS_OUTPUT)

        result = run_post_merge_gate(merged_tree, test_runner=runner)

        assert isinstance(result, PostMergeGateResult)
        assert result.passed is True
        assert result.returncode == 0
        assert PASS_OUTPUT in result.output
        assert result.command == GATE_COMMAND

    def test_failing_suite_reports_failure_and_captures_output(self, merged_tree):
        runner = stub_runner(1, FAIL_OUTPUT)

        result = run_post_merge_gate(merged_tree, test_runner=runner)

        assert result.passed is False
        assert result.returncode == 1
        assert "test_broken" in result.output

    def test_suite_is_invoked_inside_the_merged_tree(self, merged_tree):
        runner = stub_runner(0, PASS_OUTPUT)

        run_post_merge_gate(merged_tree, test_runner=runner)

        assert runner.calls == [(merged_tree, GATE_COMMAND)]

    def test_module_runner_is_resolved_at_call_time(self, merged_tree, monkeypatch):
        """Stubbing the module attribute redirects the gate — no injection needed."""
        runner = stub_runner(0, PASS_OUTPUT)
        monkeypatch.setattr(post_merge_gate, "run_test_suite", runner)

        result = run_post_merge_gate(merged_tree)

        assert result.passed is True
        assert runner.calls == [(merged_tree, GATE_COMMAND)]

    def test_custom_command_is_passed_through(self, merged_tree):
        runner = stub_runner(0, "ok\n")

        result = run_post_merge_gate(
            merged_tree, test_runner=runner, command=["true"]
        )

        assert runner.calls == [(merged_tree, ("true",))]
        assert result.command == ("true",)

    def test_missing_tree_raises(self, tmp_path):
        with pytest.raises(NotADirectoryError):
            run_post_merge_gate(tmp_path / "no-such-tree")

    def test_failure_report_surfaces_command_and_output(self, merged_tree):
        result = run_post_merge_gate(
            merged_tree, test_runner=stub_runner(1, FAIL_OUTPUT)
        )

        report = result.failure_report()
        assert "post-merge gate FAILED" in report
        assert "pytest tests_admin -q" in report
        assert "test_broken" in report


# ---------------------------------------------------------------------------
# the landing step: gate blocks/allows the merge onto main
# ---------------------------------------------------------------------------


class TestLandingStepWiring:
    def test_failing_suite_blocks_landing(self, merged_tree, monkeypatch):
        """A failing post-merge suite aborts landing and surfaces the output."""
        monkeypatch.setattr(
            post_merge_gate, "run_test_suite", stub_runner(1, FAIL_OUTPUT)
        )
        merge = stub_merge()

        with pytest.raises(LandingAborted) as excinfo:
            land_merged_tree(merged_tree, merge_onto_main=merge)

        assert merge.calls == []  # the merge onto main was never reached
        assert "test_broken" in str(excinfo.value)  # failing output surfaced
        assert excinfo.value.result.passed is False

    def test_passing_suite_allows_landing(self, merged_tree, monkeypatch):
        """A passing post-merge suite lets the merge onto main proceed."""
        monkeypatch.setattr(
            post_merge_gate, "run_test_suite", stub_runner(0, PASS_OUTPUT)
        )
        merge = stub_merge(sha="beef1234")

        result = land_merged_tree(merged_tree, merge_onto_main=merge)

        assert isinstance(result, LandingResult)
        assert result.landed is True
        assert result.sha == "beef1234"
        assert result.gate.passed is True
        assert merge.calls == [(merged_tree, "main")]

    def test_landing_defaults_to_the_gate_module(self, merged_tree, monkeypatch):
        """Without an injected gate, landing runs the gate module's entry point."""
        runner = stub_runner(0, PASS_OUTPUT)
        monkeypatch.setattr(post_merge_gate, "run_test_suite", runner)
        monkeypatch.setattr(
            landing_step, "git_land_merged_tree", stub_merge(sha="d00dcafe")
        )

        result = land_merged_tree(merged_tree)

        assert result.landed is True
        assert runner.calls == [(merged_tree, GATE_COMMAND)]

    def test_default_merge_action_pushes_then_reports_sha(self, merged_tree, monkeypatch):
        """The default action pushes HEAD onto the main ref and returns the sha."""
        git_calls: list[tuple[str, ...]] = []

        def fake_git(cwd: Path, *args: str) -> str:
            git_calls.append(tuple(args))
            return "sha-abc" if args[0] == "rev-parse" else ""

        monkeypatch.setattr(landing_step, "_git", fake_git)

        sha = landing_step.git_land_merged_tree(merged_tree, "main")

        assert sha == "sha-abc"
        assert git_calls == [
            ("push", "origin", "HEAD:refs/heads/main"),
            ("rev-parse", "HEAD"),
        ]

    def test_landing_step_source_wires_the_gate(self):
        """Static pin: the landing step must keep calling the gate before merging."""
        source = Path(landing_step.__file__).read_text(encoding="utf-8")

        assert "run_post_merge_gate" in source
        assert "raise LandingAborted" in source
        # the gate call must precede the merge-onto-main call in the body
        gate_at = source.index("run_gate(tree)")
        merge_at = source.index("merge(tree, main_ref)")
        assert gate_at < merge_at
