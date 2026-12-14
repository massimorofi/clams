"""Pre-dispatch issue dedupe: an issue already fixed on the branch is not
re-dispatched.

The planner can queue a second task — or a retry — for a GitHub issue whose
fix already landed: the target branch carries a commit referencing the issue
(``#42`` in the commit message) and that commit's required checks pass.
Dispatching anyway pays for an agent session and a gate run to rediscover
work the branch already contains — the same waste the sibling duplicate gate
(#314, :mod:`clams.planner.dedup`) prevents for in-plan duplicates, one
level up: this gate compares the task against the *branch*, not against its
siblings.

The gate runs in ``dispatch_ready`` beside the #314/#313/#311/#435 gates and
returns one of two verdicts for the ready task:

* ``valid``        — the task references no issue, the branch carries no
  commit referencing it, or the commit's required checks do not pass (or
  cannot be confirmed): dispatch unchanged.
* ``already-done`` — the branch already carries a commit referencing the
  issue and that commit's required checks pass: the task is closed without
  dispatch, with a reason naming the existing commit.

``already-done`` is the gate's terminal verdict. The DB row closes through the
legal terminal transition (``cancelled``, as #314 does for dropped
duplicates) with the reason recorded on it: the tasks table CHECK constraint
(migration 001) fixes the row-level status vocabulary, so the verdict lives
on the gate and the commit-referencing reason lives on the row.

Fail-open toward dispatch, mirroring the other pre-dispatch gates: a task
without an issue number, a missing workspace or branch, a branch that cannot
be read, and a checks source that cannot confirm the commit all yield
``valid`` — a check that cannot be made must never block the dispatch that
used to happen unconditionally. The default checks source confirms nothing
(:func:`default_required_checks_pass`), so wiring the gate changes behavior
only where a real per-commit required-checks verdict is supplied.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

VALID = "valid"
ALREADY_DONE = "already-done"

#: a callable that answers, for one commit SHA, whether that commit's
#: required checks pass. Missing evidence must answer False.
RequiredChecksPass = Callable[[str], bool]


@dataclass(frozen=True)
class IssueDedupeVerdict:
    """Outcome of checking one ready task against the target branch.

    ``status`` is :data:`VALID` or :data:`ALREADY_DONE`; ``commit`` is the
    full SHA of the referencing commit found on the branch (empty when none
    was found); ``reason`` names the existing commit and is recorded on the
    closed task.
    """
    status: str
    reason: str = ""
    commit: str = ""


def _field(task: Any, name: str) -> Any:
    """``task[name]`` for a dict, a sqlite3.Row, or an attribute holder."""
    if isinstance(task, dict):
        return task.get(name)
    try:
        return task[name]
    except (KeyError, IndexError, TypeError):
        return getattr(task, name, None)


def issue_number_of(task: Any) -> Optional[int]:
    """The issue number a task references, or ``None``.

    ``gh_issue_number`` (the tasks/workflows column) wins over ``issue_number``
    (the intake vocabulary); ``None`` and ``0`` mean "no issue" and are not
    dedupable.
    """
    for key in ("gh_issue_number", "issue_number"):
        raw = _field(task, key)
        try:
            number = int(raw)
        except (TypeError, ValueError):
            continue
        if number:
            return number
    return None


def issue_reference_regex(issue: int) -> str:
    """git ERE matching a commit message that references ``issue``.

    Matches ``#42`` (the form GitHub links: ``Fixes #42``, ``issue #42``,
    bare ``#42``); the trailing ``[^0-9]`` boundary stops ``#420`` from
    reading as a reference to issue 42.
    """
    return rf"#\s*{int(issue)}([^0-9]|$)"


def find_issue_commit(worktree: Path | str, branch: str, issue: int) -> str:
    """Full SHA of the newest commit on ``branch`` whose message references
    ``issue``; ``""`` when there is none or the branch cannot be read.

    A non-zero ``git log`` (unknown branch, missing checkout) is an ordinary
    not-found answer here, never an exception — the same convention the
    executor's pre-dispatch detector uses for git probes.
    """
    try:
        pattern = issue_reference_regex(issue)
    except (TypeError, ValueError):
        return ""
    proc = subprocess.run(
        ["git", "log", str(branch), "-E", f"--grep={pattern}",
         "--format=%H", "--max-count=1"],
        cwd=str(worktree), check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        return ""
    line = proc.stdout.strip().splitlines()
    return line[0].strip() if line else ""


def default_required_checks_pass(sha: str) -> bool:
    """The production checks source until a per-commit verdict is wired in.

    Clams records gate evidence for its own task dispatches, not required-
    check verdicts for arbitrary branch commits, so the default source can
    confirm nothing. Answering False keeps the gate fail-open toward dispatch:
    without evidence that the existing commit's required checks pass, the
    dispatch that used to happen unconditionally still happens.
    """
    return False


def check_task(task: Any, *, worktree: Optional[Path | str],
               branch: Optional[str],
               required_checks_pass: Optional[RequiredChecksPass] = None
               ) -> IssueDedupeVerdict:
    """Decide whether ``task`` duplicates work already on the target branch.

    Returns :data:`ALREADY_DONE` (with a reason naming the existing commit)
    only when both hold: the branch contains a commit referencing the task's
    issue, and that commit's required checks pass. Everything else — no
    issue, no workspace/branch, no commit, checks failing, missing or
    unconfirmable (a raising checker counts as not passing) — is
    :data:`VALID`: dispatch proceeds exactly as before.
    """
    issue = issue_number_of(task)
    if issue is None or not worktree or not branch:
        return IssueDedupeVerdict(VALID)
    sha = find_issue_commit(Path(worktree), branch, issue)
    if not sha:
        return IssueDedupeVerdict(VALID)
    checker = required_checks_pass or default_required_checks_pass
    try:
        passing = bool(checker(sha))
    except Exception:  # noqa: BLE001 - an unconfirmable check is not passing
        passing = False
    if not passing:
        return IssueDedupeVerdict(VALID, commit=sha)
    return IssueDedupeVerdict(
        ALREADY_DONE,
        reason=(f"already-done: branch {branch} already contains commit "
                f"{sha[:10]} referencing issue #{issue} and its required "
                "checks pass"),
        commit=sha)
