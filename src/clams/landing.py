"""Landing step: merge a workflow's branch onto the base branch (main).

A workflow that finished green is only *successful* once its work is on the
base branch. This module is the git side of that rule: given a repository
worktree path, a workflow branch ref, and the base ref, :func:`land`
attempts the merge and classifies the outcome —

* clean merge -> ``landed``, with the merge commit recorded;
* conflicted merge -> the merge is aborted (the worktree is restored to the
  base tip, the branch ref left intact), the conflicting file paths are
  recorded, and the result is ``needs_landing``.

The status strings are the workflow landing states from
:data:`clams.contracts.WORKFLOW_LANDING_STATUSES`, so the step's result and
the persisted workflow status are one vocabulary, defined once.

This step never pushes: pushing stays the executor's business
(``clams.executor.worktree.merge_to_base``). ``land`` is a pure function of
(worktree, branch, base) over a checkout it is handed, which is what makes
it drivable from the completion path wherever a worktree is reachable — and
testable against temporary git repos.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field

from .contracts import WORKFLOW_LANDED, WORKFLOW_NEEDS_LANDING

#: The two landing states, spelled here so callers of :func:`land` compare
#: against the same constants the status contract enforces.
LANDED = WORKFLOW_LANDED
NEEDS_LANDING = WORKFLOW_NEEDS_LANDING


class LandingError(Exception):
    """The landing attempt could not start: the path is not a git worktree,
    one of the refs does not resolve, or the base branch cannot be checked
    out. Distinct from a conflicted merge, which is a normal
    :class:`LandingResult`."""


@dataclass(frozen=True)
class LandingResult:
    """Outcome of one landing attempt.

    ``status``: :data:`LANDED` or :data:`NEEDS_LANDING`.
    ``merge_commit``: sha of the merge commit on the base branch (LANDED).
    ``conflicts``: paths left unmerged by the aborted merge (NEEDS_LANDING).
    ``detail``: git's own output, bounded, for the operator-facing record.
    """
    status: str
    merge_commit: str = ""
    conflicts: list[str] = field(default_factory=list)
    detail: str = ""


def _git(worktree, *args: str):
    return subprocess.run(["git", "-C", str(worktree), *args],
                          capture_output=True, text=True)


def _require_git(worktree) -> None:
    probe = _git(worktree, "rev-parse", "--git-dir")
    if probe.returncode != 0:
        raise LandingError(
            f"{worktree} is not a git worktree: {probe.stderr.strip()}")


def ref_sha(worktree, ref: str) -> str:
    """The sha ``ref`` resolves to in ``worktree``, or '' when it does not
    resolve."""
    r = _git(worktree, "rev-parse", "--verify", "--quiet", ref)
    return r.stdout.strip() if r.returncode == 0 else ""


def is_merged(worktree, branch: str, base: str = "main") -> bool:
    """True when ``branch`` is already an ancestor of ``base`` — i.e. the
    work has landed and a merge would be a no-op."""
    return _git(worktree, "merge-base", "--is-ancestor", branch,
                base).returncode == 0


def land(worktree, branch: str, base: str = "main") -> LandingResult:
    """Attempt to land ``branch`` onto ``base`` inside ``worktree``.

    Checks ``base`` out, merges ``branch`` into it with an explicit merge
    commit, and returns the classification. On conflict the merge is aborted
    before anything is recorded: the worktree returns to the base tip, the
    branch ref is untouched, and the conflicting paths come back in
    ``result.conflicts`` so the caller can persist them with the
    ``needs_landing`` status. Raises :class:`LandingError` when the attempt
    cannot start at all (not a repo, unresolvable ref, dirty checkout).
    """
    _require_git(worktree)
    for ref in (base, branch):
        if not ref_sha(worktree, ref):
            raise LandingError(f"ref does not resolve in {worktree}: {ref}")
    checkout = _git(worktree, "checkout", "--quiet", base)
    if checkout.returncode != 0:
        raise LandingError(
            f"cannot check out {base} in {worktree}: "
            f"{checkout.stderr.strip() or checkout.stdout.strip()}")
    merge = _git(worktree, "merge", "--no-ff", "-m",
                 f"Clams: land {branch} onto {base}", branch)
    if merge.returncode == 0:
        return LandingResult(status=LANDED,
                             merge_commit=_git(worktree, "rev-parse",
                                               "HEAD").stdout.strip(),
                             detail=(merge.stdout or "").strip()[:1500])
    # The merge did not conclude. Record what conflicted *before* aborting
    # (the unmerged index is the authoritative list), then restore the
    # worktree to the base tip so nothing half-merged is left behind.
    conflicts = [line for line in _git(
        worktree, "diff", "--name-only", "--diff-filter=U"
    ).stdout.splitlines() if line]
    _git(worktree, "merge", "--abort")  # best effort: no merge -> no-op
    return LandingResult(
        status=NEEDS_LANDING, conflicts=conflicts,
        detail=((merge.stdout or "") + (merge.stderr or "")).strip()[:1500])
