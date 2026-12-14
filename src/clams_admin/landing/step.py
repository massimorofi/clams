"""The landing step proper: gate first, merge onto ``main`` second.

:func:`land_merged_tree` is the wiring between :mod:`clams_admin.post_merge_gate`
and the move onto main. The order is the contract:

1. run the post-merge gate against the merged tree;
2. **only** when the gate reports success, perform the merge onto main
   (default: push the merged tree's HEAD onto ``refs/heads/<main_ref>``);
3. when the gate fails, abort — raise :class:`LandingAborted` carrying the
   gate result, whose message surfaces the failing suite's output verbatim.
   Nothing is merged or pushed on a failed gate.

Both seams are injectable (*gate*, *merge_onto_main*) so unit tests can drive
both outcomes without a real repository or a real test run.

Stdlib-only by design, like the rest of :mod:`clams_admin`.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..errors import AdminError
from ..post_merge_gate import PostMergeGateResult, run_post_merge_gate

__all__ = [
    "LandingAborted",
    "LandingResult",
    "git_land_merged_tree",
    "land_merged_tree",
]


class LandingAborted(AdminError):
    """The post-merge gate refused a landing; nothing was merged or pushed.

    The message carries the gate's failure report — the command and the
    captured failing output — so the operator sees *why* without re-running
    anything. The full :class:`PostMergeGateResult` rides on ``.result``.
    """

    exit_code = 1

    def __init__(self, result: PostMergeGateResult) -> None:
        self.result = result
        super().__init__(
            result.failure_report(),
            corrective_action=(
                "fix the failing tests_admin suite on the integration branch "
                "and re-run the landing; the merged tree was left untouched"
            ),
        )


@dataclass(frozen=True)
class LandingResult:
    """What a completed landing produced: the landed sha and the gate verdict."""

    landed: bool
    sha: str
    gate: PostMergeGateResult


def _git(cwd: Path, *args: str) -> str:
    """Run git in *cwd*, return trimmed stdout; raise on any git failure."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AdminError(
            f"landing step: git {' '.join(args)} failed in {cwd} "
            f"(exit {proc.returncode})\n{proc.stderr.strip()}",
            corrective_action="resolve the git failure and re-run the landing",
        )
    return proc.stdout.strip()


def git_land_merged_tree(merged_tree: Path, main_ref: str) -> str:
    """Default merge-onto-main action: push the merged tree's HEAD to main.

    The merged tree is a checkout of the merge result (base tip plus the
    integration branch), so landing it is the push of that result onto the
    base branch — the same final move the executor's landing merge makes
    once its merge commit exists. Returns the landed sha.
    """
    _git(merged_tree, "push", "origin", f"HEAD:refs/heads/{main_ref}")
    return _git(merged_tree, "rev-parse", "HEAD")


def land_merged_tree(
    merged_tree: Path | str,
    *,
    main_ref: str = "main",
    gate: Optional[Callable[[Path], PostMergeGateResult]] = None,
    merge_onto_main: Optional[Callable[[Path, str], str]] = None,
) -> LandingResult:
    """Land *merged_tree* onto *main_ref*, gated by the post-merge gate.

    The gate runs first: :func:`clams_admin.post_merge_gate.run_post_merge_gate`
    by default (injectable via *gate*). A failing gate raises
    :class:`LandingAborted` — the merge onto main is never reached and the
    failing output is in the exception message. On a passing gate the merge
    onto main runs (default :func:`git_land_merged_tree`, injectable via
    *merge_onto_main*) and a :class:`LandingResult` is returned.
    """
    tree = Path(merged_tree)
    run_gate = gate if gate is not None else run_post_merge_gate
    result = run_gate(tree)
    if not result.passed:
        raise LandingAborted(result)
    merge = merge_onto_main if merge_onto_main is not None else git_land_merged_tree
    sha = merge(tree, main_ref)
    return LandingResult(landed=True, sha=sha, gate=result)
