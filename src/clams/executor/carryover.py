"""Cancellation carryover: a task cancelled mid-run hands its partial
work to its successor instead of losing it.

The gap this closes: an operator cancels a running task after 40 minutes of
agent work. The planner fences the row, stops the agent run, purges the
queue — and the uncommitted diff the agent had built (new files, half-edited
modules) dies with the worktree when the reaper gets to it. The replanner
then dispatches a successor that starts from a clean base ref and redoes the
work from scratch, because none of the partial work was ever committed.

The mechanism, entirely executor-side (the worktrees live here, and the
runner stays bus-only/stateless like every other executor module):

1. **Capture** — when a ``task.cancel`` message reaches the runner, the
   cancelled task's worktree (kept after a failed/cancelled run until the
   reaper takes it) is snapshotted: staged + unstaged + untracked changes
   as one applicable patch, written under ``<work_root>/carryover/`` keyed
   by ``<workflow_id>__<task_id>``. The capture never disturbs the worktree:
   untracked files enter the diff via ``git add --intent-to-add`` and the
   index is restored to exactly its prior state afterwards.
2. **Seed** — when the runner creates a successor task's worktree, every
   pending carryover patch of that workflow is applied to the fresh tree
   (atomic ``git apply``), so the successor's first turn already contains
   the cancelled task's partial changes. A patch is consumed on first
   application (renamed ``.patch.applied``); one that does not apply is
   parked as ``.patch.conflict`` and the successor tree is left untouched —
   carryover is an accelerator, never a corruption risk.

Patches are scoped by workflow id: a cancelled task of workflow A can never
leak its half-finished diff into a task of workflow B. A capture with no
workflow id (a legacy cancel message predating the field) is skipped —
there is no safe scope to file it under.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Optional

from .worktree import GitError, WorktreeManager, _run, trust_env

log = logging.getLogger("clams.carryover")

__all__ = ["CARRYOVER_DIRNAME", "carryover_dir", "capture_partial_diff",
           "save_carryover_patch", "list_carryover_patches",
           "apply_partial_diff", "apply_carryover_patch",
           "capture_cancelled_worktree", "seed_successor_from_carryover"]

#: directory under ``work_root`` holding the patches; deliberately *not*
#: inside a project dir so ``reap_old_failures`` (which rmtree's stale
#: project subdirs) cannot take the whole store — and the reaper is taught
#: to skip the name explicitly (see ``WorktreeManager.reap_old_failures``).
CARRYOVER_DIRNAME = "carryover"

PENDING_SUFFIX = ".patch"
APPLIED_SUFFIX = ".patch.applied"
CONFLICT_SUFFIX = ".patch.conflict"


def carryover_dir(work_root: str | Path) -> Path:
    return Path(work_root) / CARRYOVER_DIRNAME


def _patch_stem(workflow_id: str, task_id: str) -> str:
    return f"{workflow_id or 'no-workflow'}__{task_id}"


# ------------------------------------------------------------------- capture
def capture_partial_diff(worktree: Path) -> str:
    """The worktree's uncommitted diff — staged, unstaged *and* untracked —
    as a single ``git apply``-able patch ("" when the tree is clean).

    Untracked files are made visible to ``git diff HEAD`` with
    ``--intent-to-add``; the index is then restored to exactly what it was
    (the intent-to-add entries are dropped with ``git reset -- <path>``,
    which leaves genuinely staged paths staged). The capture is therefore
    safe against a worktree that outlives it (failed trees are kept for
    ``keep_failed_worktree_hours`` and may be resumed).
    """
    worktree = Path(worktree)
    untracked = [l for l in _run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=worktree).splitlines() if l.strip()]
    if untracked:
        _run(["git", "add", "--intent-to-add", "--", *untracked], cwd=worktree)
    try:
        return _run(["git", "diff", "HEAD", "--binary"], cwd=worktree)
    finally:
        for path in untracked:
            try:
                _run(["git", "reset", "-q", "--", path], cwd=worktree)
            except GitError:
                log.warning("carryover capture: could not restore index "
                            "entry for %s in %s", path, worktree)


def save_carryover_patch(work_root: str | Path, workflow_id: str,
                         task_id: str, patch: str) -> Optional[Path]:
    """Persist one captured patch; ``None`` when there is nothing to carry
    (clean tree) or no workflow to scope it to."""
    if not patch or not patch.strip():
        return None
    if not str(workflow_id or "").strip():
        log.info("carryover: refusing to store patch for task %s without a "
                 "workflow id (no safe scope)", task_id)
        return None
    d = carryover_dir(work_root)
    d.mkdir(parents=True, exist_ok=True)
    path = d / (_patch_stem(workflow_id, task_id) + PENDING_SUFFIX)
    path.write_text(patch)
    return path


# --------------------------------------------------------------------- apply
def list_carryover_patches(work_root: str | Path,
                           workflow_id: str) -> list[Path]:
    """Pending (not yet applied/conflicted) patches of one workflow, oldest
    first — a successor that supersedes several cancelled tasks inherits
    their work in cancellation order."""
    d = carryover_dir(work_root)
    if not d.is_dir():
        return []
    prefix = _patch_stem(workflow_id, "")
    pending = [p for p in d.glob("*" + PENDING_SUFFIX)
               if p.name.startswith(prefix)]
    return sorted(pending, key=lambda p: (p.stat().st_mtime, p.name))


def apply_partial_diff(worktree: Path, patch: str) -> bool:
    """``git apply`` a captured patch into ``worktree``; True on a clean
    application. The patch arrives on stdin (no temp file, no argv length
    limit).

    Deliberately *not* ``--3way``: a three-way apply does a partial merge and
    leaves conflict markers in the tree on a non-clean fit, which is exactly
    the corruption carryover must never cause. Plain ``git apply`` is atomic —
    if any hunk does not fit it refuses the whole patch and the tree is left
    exactly as it was, so the caller can park the patch as a conflict."""
    if not patch or not patch.strip():
        return False
    proc = subprocess.run(["git", "apply", "-"],
                          cwd=str(Path(worktree)), input=patch.encode(),
                          capture_output=True, env=trust_env())
    if proc.returncode != 0:
        log.warning("carryover patch did not apply in %s: %s",
                    worktree, (proc.stderr or b"").decode(errors="replace")
                    [:400])
        return False
    return True


def apply_carryover_patch(worktree: Path, patch_path: Path) -> str:
    """Apply one stored patch and consume it: ``'applied'`` on success
    (renamed ``.patch.applied`` for the audit trail), ``'conflict'`` when it
    does not fit the successor tree (renamed ``.patch.conflict``, tree
    untouched)."""
    patch = Path(patch_path).read_text()
    if apply_partial_diff(worktree, patch):
        Path(patch_path).rename(Path(patch_path).with_name(
            Path(patch_path).stem + APPLIED_SUFFIX))
        return "applied"
    Path(patch_path).rename(Path(patch_path).with_name(
        Path(patch_path).stem + CONFLICT_SUFFIX))
    return "conflict"


# ------------------------------------------------------------ orchestration
def capture_cancelled_worktree(wt: WorktreeManager, repo: str, task_id: str,
                               attempt: int, workflow_id: str,
                               name: Optional[str] = None
                               ) -> Optional[Path]:
    """Snapshot a cancelled task's worktree into a carryover patch.

    Returns the stored patch path, or ``None`` when there is nothing to
    carry: the worktree is already gone (removed on a gate pass — a passed
    gate means a clean tree anyway), or it holds no uncommitted changes.
    """
    path = wt.worktree_path(repo, task_id, attempt, name=name)
    if not (path / ".git").exists():
        log.info("carryover: no worktree for cancelled task %s at %s — "
                 "nothing to capture", task_id, path)
        return None
    try:
        patch = capture_partial_diff(path)
    except GitError as exc:
        log.warning("carryover: capture failed for task %s: %s", task_id, exc)
        return None
    saved = save_carryover_patch(wt.work_root, workflow_id, task_id, patch)
    if saved:
        log.info("carryover: cancelled task %s partial diff saved to %s",
                 task_id, saved)
    return saved


def seed_successor_from_carryover(wt: WorktreeManager, workflow_id: str,
                                  worktree: Path) -> list[str]:
    """Apply every pending carryover patch of ``workflow_id`` to a freshly
    created successor worktree. Returns the applied patch file names.

    Best-effort by construction: a patch that conflicts is parked and the
    loop continues — the successor always starts from at least its normal
    base, never from a half-applied mess.
    """
    applied: list[str] = []
    for patch_path in list_carryover_patches(wt.work_root, workflow_id):
        try:
            outcome = apply_carryover_patch(worktree, patch_path)
        except (GitError, OSError) as exc:
            log.warning("carryover: applying %s errored: %s",
                        patch_path.name, exc)
            continue
        if outcome == "applied":
            applied.append(patch_path.name)
            log.info("carryover: %s applied to successor tree %s",
                     patch_path.name, worktree)
    return applied
