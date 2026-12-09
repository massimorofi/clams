"""Gate tests for 'add tests' tasks (issue #418).

#418: an 'add tests' task cleared the plan gate with a run list that never
executed the tests it added — commands like ``python3 -m py_compile
tests/test_new.py`` or ``ls tests/`` exit zero whether the new tests pass,
fail, or exist at all, so "verification commands ran clean" proved nothing.

These tests pin the gate rule: an 'add tests' task is accepted only when its
run list actually executes the tests in a machine-checkable way — a test
runner whose non-zero exit on test failure propagates to the command's exit
status — and is rejected, with an actionable reason naming the missing test
execution in the #312 rejection-record shape, when it does not.
"""
from __future__ import annotations

import pytest

from clams import contracts
from clams.gate_add_tests import (
    CRITERION_ADD_TESTS_EXECUTION,
    check_add_tests_task,
    command_executes_tests,
    is_add_tests_task,
    run_list_executes_tests,
)

#: an 'add tests' task whose run command executes the new tests: pytest runs
#: them and exits non-zero when one fails.
ADD_TESTS_EXECUTING = {
    "title": "Add regression tests for the parser",
    "objective": "Add tests in tests/test_parser_418.py covering the "
                 "empty-input crash.",
    "acceptance": "python3 -m pytest tests/test_parser_418.py -q exits 0.",
    "run": ["python3 -m pytest tests/test_parser_418.py -q"],
    "writable": ["tests/test_parser_418.py"],
}

#: the same 'add tests' task, but the run list never executes the tests:
#: py_compile only byte-compiles the file and ls only lists it — both exit
#: zero even if every new test fails or the file was never written.
ADD_TESTS_NOT_EXECUTING = {
    "title": "Add regression tests for the parser",
    "objective": "Add tests in tests/test_parser_418.py covering the "
                 "empty-input crash.",
    "acceptance": "tests/test_parser_418.py exists and passes.",
    "run": ["python3 -m py_compile tests/test_parser_418.py",
            "ls -la tests/"],
    "writable": ["tests/test_parser_418.py"],
}


# ---------------------------------------------------------------- the two
# required cases: executing run list accepted, non-executing rejected.

def test_add_tests_task_executing_new_tests_is_accepted():
    result = check_add_tests_task(dict(ADD_TESTS_EXECUTING))
    assert result["accepted"] is True
    assert result["rejections"] == []


def test_add_tests_task_not_executing_new_tests_is_rejected():
    result = check_add_tests_task(dict(ADD_TESTS_NOT_EXECUTING))
    assert result["accepted"] is False
    # the reason names the missing test execution and is actionable
    reason = result["reason"]
    assert "does not execute the new tests" in reason
    assert "python3 -m py_compile tests/test_parser_418.py" in reason
    assert "exits non-zero" in reason
    assert "python3 -m pytest" in reason  # tells the planner what to add


def test_rejection_carries_312_record_shape():
    result = check_add_tests_task(dict(ADD_TESTS_NOT_EXECUTING))
    assert len(result["rejections"]) == 1
    record = result["rejections"][0]
    assert record["criterion"] == CRITERION_ADD_TESTS_EXECUTION
    assert "executes the new tests" in record["expected"]
    assert "does not execute the new tests" in record["observed"]
    assert "ls -la tests/" in record["observed"]
    assert "evaluated_commit" in record


def test_rejection_works_with_plan_task_objects():
    """The gate reads the same brief fields on a contracts.PlanTask as on a
    dict, so validate_plan can call it directly."""
    task = contracts.PlanTask(**ADD_TESTS_NOT_EXECUTING)
    assert check_add_tests_task(task)["accepted"] is False
    ok = contracts.PlanTask(**ADD_TESTS_EXECUTING)
    assert check_add_tests_task(ok)["accepted"] is True


# ------------------------------------------------------- what counts as a
# ------------------------------------------------------- machine-checkable run

@pytest.mark.parametrize("cmd", [
    "python3 -m pytest tests/test_parser_418.py -q",
    "pytest",                                   # full suite runs the new tests
    "python -m unittest discover tests",
    "go test ./...",
    "cargo test",
    "npm test",
    "make test",
    "set -e; pytest -q; echo done",            # errexit keeps the failure
    "set -o pipefail && pytest -q | tee log",  # pipefail keeps the failure
    'pytest -q 2>&1 | grep -q -- "--- PASS"',  # claudio#283 success marker
])
def test_commands_that_execute_tests(cmd):
    assert command_executes_tests(cmd) is True


@pytest.mark.parametrize("cmd", [
    "python3 -m py_compile tests/test_parser_418.py",  # compiles, never runs
    "ls tests/",
    "grep -c 'def test_' tests/test_parser_418.py",   # counts, never runs
    "echo 'pytest tests/test_parser_418.py'",         # mentions, never runs
    "cat tests/test_parser_418.py",
    "pytest || true",        # failure swallowed
    "pytest; echo done",     # trailing segment masks the exit status
    "pytest | tee log",      # bare pipe: tee's status wins without pipefail
    "true || pytest",        # runner skipped whenever the left side passes
    "",
])
def test_commands_that_do_not_execute_tests(cmd):
    assert command_executes_tests(cmd) is False


@pytest.mark.parametrize("cmd", [
    # a runner that only enumerates exits zero whatever the tests would
    # have said: it can never fail on a failing test, so it executes nothing
    "pytest --collect-only tests/test_parser_418.py",
    "pytest --co -q",
    "go test -list '.*' ./...",
    "go test -list=TestParser ./...",
    "cargo test --list",
    "rspec --dry-run",
    "npx jest --listTests",
])
def test_runner_invocations_that_only_enumerate_do_not_execute_tests(cmd):
    assert command_executes_tests(cmd) is False


def test_collect_only_run_list_is_rejected():
    """An 'add tests' task whose only runner collects instead of executes
    never runs the new tests: rejected with the reason naming the missing
    test execution."""
    task = dict(ADD_TESTS_EXECUTING,
                run=["pytest --collect-only tests/test_parser_418.py -q"])
    result = check_add_tests_task(task)
    assert result["accepted"] is False
    assert "does not execute the new tests" in result["reason"]
    assert "pytest --collect-only tests/test_parser_418.py -q" in \
        result["reason"]


def test_executing_command_alongside_a_collect_only_one_is_accepted():
    """The enumerate-only rule removes a command from consideration; one
    real executing command in the run list still satisfies the gate."""
    task = dict(ADD_TESTS_EXECUTING,
                run=["pytest --collect-only tests/test_parser_418.py",
                     "python3 -m pytest tests/test_parser_418.py -q"])
    assert check_add_tests_task(task)["accepted"] is True


def test_run_list_needs_only_one_executing_command():
    assert run_list_executes_tests(
        ["ls tests/", "python3 -m pytest tests/test_parser_418.py -q"])
    assert not run_list_executes_tests(["ls tests/"])
    assert not run_list_executes_tests([])


# ------------------------------------------------------------- task scoping

def test_non_add_tests_task_is_not_gated():
    """A task that does not add tests keeps its old contract: a run list
    without a test runner is fine for it."""
    task = {
        "title": "Fix the parser crash",
        "objective": "Return an empty result instead of raising on empty "
                     "input.",
        "acceptance": "the reproduction script exits 0.",
        "run": ["python3 scripts/repro_418.py"],
        "writable": ["src/parser.py"],
    }
    assert is_add_tests_task(task) is False
    assert check_add_tests_task(task)["accepted"] is True


def test_removing_tests_is_not_an_add_tests_task():
    task = {
        "title": "Remove obsolete snapshot tests",
        "objective": "Delete the retired snapshot tests and their fixtures.",
        "acceptance": "the suite still passes.",
        "run": ["python3 -m pytest"],
        "writable": ["tests/"],
    }
    assert is_add_tests_task(task) is False


def test_add_tests_detection_reads_objective_and_acceptance():
    task = {
        "title": "Parser hardening",
        "objective": "Harden the parser and add tests for the new edges.",
        "acceptance": "",
        "run": ["ls"],
        "writable": ["*"],
    }
    assert is_add_tests_task(task) is True
    assert check_add_tests_task(task)["accepted"] is False


def test_empty_run_list_rejected_with_reason():
    task = dict(ADD_TESTS_NOT_EXECUTING, run=[])
    result = check_add_tests_task(task)
    assert result["accepted"] is False
    assert "run list is empty" in result["reason"]
