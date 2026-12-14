"""Post-merge gate: verify a merged tree before it is allowed onto ``main``.

The landing flow merges an integration branch into a throwaway checkout of
the base tip (the *merged tree*) and only then moves the result onto
``main``. This module is the stop between those two moves: it runs the
affected test suite — ``python -m pytest tests_admin -q`` — *inside the
merged tree* and returns a structured pass/fail result carrying the
captured output, so the caller can decide without re-reading the tree.

The test-runner invocation is a module-level function
(:func:`run_test_suite`) that :func:`run_post_merge_gate` resolves through
this module's namespace at call time. Callers — and unit tests — can
therefore substitute it (``monkeypatch.setattr(post_merge_gate,
"run_test_suite", stub)``) and exercise both outcomes regardless of the
merged tree's own test status.

This module is stdlib-only by design, like the rest of
:mod:`clams_admin` (see ``tests_admin/test_scaffold.py``).
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

__all__ = [
    "GATE_COMMAND",
    "DEFAULT_TIMEOUT",
    "PostMergeGateResult",
    "run_test_suite",
    "run_post_merge_gate",
]

#: The affected suite for a landing, run inside the merged tree.
#: ``sys.executable`` is the ``python`` of the interpreter driving the
#: landing, so the gate tests the tree with the same interpreter that would
#: run it — the literal command is ``python -m pytest tests_admin -q``.
GATE_COMMAND: tuple[str, ...] = (
    sys.executable,
    "-m",
    "pytest",
    "tests_admin",
    "-q",
)

#: Wall-clock budget for one gate invocation, in seconds. A merged tree runs
#: the whole admin suite; anything past this is treated as a hung run, not
#: a slow one.
DEFAULT_TIMEOUT: float = 900.0


@dataclass(frozen=True)
class PostMergeGateResult:
    """Structured outcome of one gate run against a merged tree.

    *passed* is the verdict (``returncode == 0``), *output* is everything
    the suite printed (stdout, then stderr when non-empty) so a failure can
    be surfaced verbatim, and *command* records what was run.
    """

    passed: bool
    returncode: int
    output: str
    command: tuple[str, ...] = GATE_COMMAND

    def failure_report(self) -> str:
        """The captured output formatted for surfacing in an abort message."""
        return (
            f"post-merge gate FAILED (exit {self.returncode})\n"
            f"$ {' '.join(self.command)}\n"
            f"{self.output.rstrip()}"
        )


def run_test_suite(
    cwd: Path,
    command: Sequence[str] = GATE_COMMAND,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, str]:
    """Invoke *command* inside *cwd* and return ``(returncode, output)``.

    This is the seam unit tests stub: :func:`run_post_merge_gate` looks this
    name up in the module namespace at call time, so replacing the attribute
    changes what the gate runs without touching the gate itself.
    """
    proc = subprocess.run(
        list(command),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    output = proc.stdout
    if proc.stderr:
        output = f"{output}\n{proc.stderr}" if output else proc.stderr
    return proc.returncode, output


def run_post_merge_gate(
    merged_tree: Path | str,
    *,
    test_runner: Optional[Callable[[Path, tuple[str, ...]], tuple[int, str]]] = None,
    command: Optional[Sequence[str]] = None,
) -> PostMergeGateResult:
    """Run the post-merge gate against *merged_tree*.

    *merged_tree* must be an existing checkout (the merge result to verify).
    The suite is invoked inside it via *test_runner* — by default
    :func:`run_test_suite`, resolved through this module at call time so it
    can be stubbed — running *command* (default :data:`GATE_COMMAND`).

    Returns a :class:`PostMergeGateResult`; a failing suite is a *result*,
    not an exception, so the caller (the landing step) owns the policy of
    what a failure means. Raises ``NotADirectoryError`` when the tree path
    does not exist — there is nothing to gate then.
    """
    tree = Path(merged_tree)
    if not tree.is_dir():
        raise NotADirectoryError(
            f"post-merge gate: merged tree {tree} does not exist; "
            "nothing to verify"
        )
    runner = test_runner if test_runner is not None else run_test_suite
    cmd = tuple(command) if command is not None else GATE_COMMAND
    returncode, output = runner(tree, cmd)
    return PostMergeGateResult(
        passed=returncode == 0,
        returncode=returncode,
        output=output,
        command=cmd,
    )
