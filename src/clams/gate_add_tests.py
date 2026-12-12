"""'add tests' task gate check (issue #418).

Root cause (#418): an 'add tests' task could clear the plan gate with a run
list that never *executed* the tests it added — e.g.
``python3 -m py_compile tests/test_new.py`` or ``ls tests/``. Every such
command exits zero whether the new tests pass, fail, or were never written,
so the workflow recorded "verification commands ran clean" for a task whose
deliverable — a machine-checkable test run — had never run once.

The fix: when a task's brief is to add tests, the gate requires that its run
list contains at least one command that actually **executes** the tests in a
machine-checkable way — a test-runner invocation (``pytest``,
``python -m unittest``, ``go test``, ``npm test``, ``make test``, …) whose
non-zero exit on test failure propagates to the command's exit status. A
runner whose status is swallowed (``pytest || true``, ``pytest; echo done``,
a bare pipe without ``pipefail``) is not machine-checkable and does not
count, and neither does a runner that only enumerates (``pytest
--collect-only``, ``go test -list``, ``rspec --dry-run``): it exits zero
whatever the tests would have said. A task whose run list does not execute
the tests is rejected with an
actionable reason naming the missing test execution, in the structured
rejection-record shape of the #312 taxonomy (``criterion`` / ``expected`` /
``observed`` / ``evaluated_commit``) that :mod:`clams.gate_verdict` and the
evidence gate use, so every rejection travels with the same machine-readable
cause.

The vacuous-check judgement is delegated to
:func:`clams.contracts.is_vacuous_check` — the same rule the plan gate
applies to every task — so this check and ``validate_plan`` can never
disagree about what "can exit zero without proving anything" means
(mirroring how :mod:`clams.gate_verdict` imports the #312 taxonomy from
:mod:`clams.executor.evidence`).

Intended call site: the plan gate (``clams.contracts.validate_plan`` /
``clams.planner.plan``) — outside this issue's writable paths, so the check
ships as a standalone module the gate calls with each planned task.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from .contracts import (FOCUSED_TEST_DIR, focused_test_path,
                        is_focused_test_location, is_vacuous_check)

#: criterion identifier for this check (#312 record shape, like
#: ``CRITERION_STRUCTURED_EVIDENCE`` in :mod:`clams.gate_verdict`)
CRITERION_ADD_TESTS_EXECUTION = "add_tests_execution"

#: what a task's title/objective/acceptance must look like to count as an
#: 'add tests' task: an add/write/create-style verb with "test(s)" in the
#: same clause. Removals and refactors of tests do not match.
_ADD_TESTS_RE = re.compile(
    r"\b(?:add|adds|adding|write|writes|writing|create|creates|creating|"
    r"include|includes|introduce|introduces|cover|covers|covering)\b"
    r"[^.;\n]{0,60}?\btests?\b",
    re.IGNORECASE)

#: shell separators that end a command segment, longest alternative first so
#: ``&&`` / ``||`` are not mistaken for two single-char separators
_SEP_RE = re.compile(r"&&|\|\||[;\n|]")

#: leading ``VAR=value`` assignments (``PYTHONPATH=. pytest``) still run the
#: command that follows them
_ENV_ASSIGN_RE = re.compile(r"^\w+=\S*\s+")

#: invocations that *execute* a test suite. Matched at segment start, so
#: ``echo "pytest"`` or ``cat pytest.log`` never counts as a test run.
_TEST_RUNNER_RES = (
    re.compile(r"python3?(?:\.\d+)?\s+-m\s+pytest\b"),
    re.compile(r"python3?(?:\.\d+)?\s+-m\s+unittest\b"),
    re.compile(r"pytest(?:\s|$)"),
    re.compile(r"py\.test(?:\s|$)"),
    re.compile(r"go\s+test\b"),
    re.compile(r"cargo\s+test\b"),
    re.compile(r"(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?test\b"),
    re.compile(r"make\s+(?:-\S+\s+)*test\b"),
    re.compile(r"(?:npx\s+)?(?:rspec|jest|vitest|mocha|phpunit)(?:\s|$)"),
    re.compile(r"dotnet\s+test\b"),
    re.compile(r"(?:mvn|gradle|\./gradlew)\s+(?:[\w:.-]+\s+)*test\b"),
)

#: runner flags that prove the invocation does not *execute* any test:
#: pytest's ``--collect-only``/``--co`` imports and reports tests without
#: running one, ``go test -list`` / ``cargo test --list`` / ``jest
#: --listTests`` enumerate, and ``rspec --dry-run`` reports as if it had
#: run. None of them can exit non-zero on a test failure, so a runner
#: carrying one is not machine-checkable execution and never counts.
_NON_EXECUTING_RUNNER_FLAGS = {"--collect-only", "--co", "--dry-run",
                               "--listtests", "-list", "--list"}

#: ``set -e`` (also bundled forms like ``set -euo pipefail``) makes a runner
#: followed by ``;`` still fail the compound; ``set -o pipefail`` makes a
#: runner piped onward propagate its status.
_SET_E_RE = re.compile(r"\bset\s+(?:-\w+\s+)*-\w*e\w*\b"
                       r"|\bset\s+-o\b[^;\n]*\berrexit\b")
_PIPEFAIL_RE = re.compile(r"\bset\s+-o\b[^;\n]*\bpipefail\b")

#: a piped grep asserting a *success* marker fails when the run is broken —
#: the claudio#283 pattern ``contracts.is_vacuous_check`` already accepts,
#: honoured here too so the two checks agree.
_PIPED_GREP_RE = re.compile(r"^grep\b")
_SUCCESS_MARKER_RE = re.compile(
    r"\bpass(?:ed|es|ing)?\b|\bok\b|\bsuccess(?:ful)?\b", re.IGNORECASE)


def _field(task: Any, name: str) -> Any:
    """Read one brief field from a dict-shaped or attribute-shaped task."""
    if isinstance(task, dict):
        return task.get(name)
    return getattr(task, name, None)


def is_add_tests_task(task: Any) -> bool:
    """True when the task's brief is to add tests.

    Scans title, objective and acceptance for an add/write/create-style
    verb next to "test(s)"; a task that merely happens to mention tests
    without adding them (a removal, a rename) is not an 'add tests' task.
    """
    if task is None:
        return False
    text = " ".join(str(_field(task, f) or "")
                    for f in ("title", "objective", "acceptance"))
    return bool(_ADD_TESTS_RE.search(text))


def _split_segments(cmd: str) -> list[tuple[str, str]]:
    """``[(separator_before, segment_text), ...]`` in shell order.

    The first segment's separator is ``""``. Quoting is not interpreted —
    the same deliberate limit :func:`clams.contracts.is_vacuous_check`
    works with.
    """
    segments: list[tuple[str, str]] = []
    pos = 0
    sep = ""
    for m in _SEP_RE.finditer(cmd):
        segments.append((sep, cmd[pos:m.start()]))
        sep = m.group(0)
        pos = m.end()
    segments.append((sep, cmd[pos:]))
    return segments


def _segment_is_test_runner(text: str) -> bool:
    """True when the segment invokes a test runner at command position."""
    t = text.strip()
    while True:
        m = _ENV_ASSIGN_RE.match(t)
        if not m:
            break
        t = t[m.end():]
    return any(p.match(t) for p in _TEST_RUNNER_RES)


def _segment_executes_tests(text: str) -> bool:
    """True when the segment invokes a test runner *and* actually runs tests.

    A runner invoked with a collect/list/dry-run flag (see
    ``_NON_EXECUTING_RUNNER_FLAGS``) exits zero whatever the tests would
    have said, so it executes nothing and does not count.
    """
    if not _segment_is_test_runner(text):
        return False
    for tok in text.split():
        flag = tok.split("=", 1)[0].lower()
        if flag in _NON_EXECUTING_RUNNER_FLAGS:
            return False
    return True


def _runner_status_propagates(segments: list[tuple[str, str]], i: int,
                              cmd: str) -> bool:
    """True when a failing test run at segment ``i`` exits the command non-zero.

    The runner's status must reach the compound's exit status: a leading
    ``||``/``|`` can skip or swallow it, and a trailing ``;``/``|`` lets a
    later segment's status mask it — unless the command opts into
    ``set -e`` / ``set -o pipefail``, or the pipe asserts a success marker
    (the claudio#283 pattern).
    """
    sep_before = segments[i][0]
    if sep_before == "||":
        return False  # runs only when the left side failed
    if sep_before == "|" and not _PIPEFAIL_RE.search(cmd):
        return False
    if i + 1 >= len(segments):
        return True
    sep_after = segments[i + 1][0]
    if sep_after == "&&":
        return True  # short-circuits on failure: the runner's status wins
    if sep_after in (";", "\n"):
        return bool(_SET_E_RE.search(cmd))
    if sep_after == "|":
        if _PIPEFAIL_RE.search(cmd):
            return True
        nxt = segments[i + 1][1].strip()
        return bool(_PIPED_GREP_RE.match(nxt)
                    and _SUCCESS_MARKER_RE.search(nxt))
    return False  # '||' after the runner swallows its failure


def command_executes_tests(cmd: str) -> bool:
    """True when ``cmd`` executes a test suite and exits non-zero on failure.

    A command counts only when it invokes a test runner at command position
    (not ``echo``/``cat``/``py_compile``, which never run the tests), the
    invocation actually runs tests (not ``--collect-only``/``-list``/
    ``--dry-run``, which only enumerate them), and the runner's non-zero
    exit propagates to the command's exit status. A vacuous command
    (:func:`clams.contracts.is_vacuous_check`) never counts.
    """
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    if is_vacuous_check(cmd):
        return False
    segments = _split_segments(cmd)
    return any(_segment_executes_tests(text)
               and _runner_status_propagates(segments, i, cmd)
               for i, (_, text) in enumerate(segments))


def run_list_executes_tests(run: Optional[list[str]]) -> bool:
    """True when at least one command in the run list executes the tests."""
    return any(command_executes_tests(cmd) for cmd in (run or []))


def check_add_tests_task(task: Any) -> dict[str, Any]:
    """Gate a task brief that adds tests on its run list actually running them.

    Returns ``{"accepted": bool, "reason": str, "rejections": [...]}``. A
    task that is not an 'add tests' task is accepted untouched — this check
    only constrains test-adding tasks. A rejection carries the #312 record
    shape (``criterion`` / ``expected`` / ``observed`` /
    ``evaluated_commit``) and a ``reason`` naming the missing test
    execution and how to fix it.
    """
    if not is_add_tests_task(task):
        return {"accepted": True, "reason": "", "rejections": []}

    run = [str(r) for r in (_field(task, "run") or []) if str(r).strip()]
    # #494: the task contract requires focused tests at exactly one location
    # (FOCUSED_TEST_DIR). A declared test_file elsewhere — the tests/ root
    # especially — is invisible to the gate's default run, so the gate says
    # where it expects the file instead of letting the task fail on a test
    # nobody collects (6b12b4f5 attempt 1: focused tests at
    # tests/test_budget_warning.py, gate looked elsewhere).
    declared_test = str(_field(task, "test_file") or "").strip()
    if declared_test and not is_focused_test_location(declared_test):
        expected = focused_test_path(declared_test)
        reason = (
            f"task declares its focused test at {declared_test!r}, outside "
            f"the single required focused-test location. Expected path: "
            f"{expected}. Move the test there and point the run command at "
            f"it.")
        return {
            "accepted": False,
            "reason": reason,
            "rejections": [{
                "criterion": "focused_test_location",
                "expected": (f"the task's focused test lives under "
                             f"{FOCUSED_TEST_DIR}/ (the single required "
                             f"location stated in the task contract)"),
                "observed": f"declared test_file: {declared_test}",
                "evaluated_commit": "",
            }],
        }
    if run_list_executes_tests(run):
        return {"accepted": True, "reason": "", "rejections": []}

    title = str(_field(task, "title") or "").strip()
    listed = ", ".join(repr(r) for r in run) or "the run list is empty"
    reason = (
        f"task {title!r} adds tests but its run list does not execute the "
        f"new tests: none of its run commands ({listed}) runs a test suite "
        "in a machine-checkable way (a command that exits non-zero when a "
        "test fails). A test file that is only compiled, listed or grepped "
        "has never been executed. Add a run command that executes the new "
        "tests with a real test runner, e.g. "
        f"`python3 -m pytest {FOCUSED_TEST_DIR}/test_new.py -q` (focused "
        f"tests live under {FOCUSED_TEST_DIR}/ — the single required "
        "location), and make sure its exit "
        "status is not swallowed (`|| true`, a bare pipe without "
        "`set -o pipefail`, or a trailing `; echo` mask a failing run).")
    return {
        "accepted": False,
        "reason": reason,
        "rejections": [{
            "criterion": CRITERION_ADD_TESTS_EXECUTION,
            "expected": ("an 'add tests' task declares at least one run "
                         "command that executes the new tests with a test "
                         "runner whose non-zero exit on test failure "
                         "propagates to the command's exit status"),
            "observed": (f"the run list does not execute the new tests: "
                         f"{listed}"),
            "evaluated_commit": "",
        }],
    }
