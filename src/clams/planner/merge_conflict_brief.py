"""Deterministic text source for the merge-conflict-resolution brief.

When a finished workflow's done-path merge onto the base branch conflicts,
the planner enqueues a single-task resolution workflow whose brief tells
the executor how to resolve the conflicts. This module owns that brief
text — the production call site ``clams.planner.review._resolution_plan``
builds its brief through :func:`build_resolution_brief` instead of
carrying inline copies, so every conflict workflow emits the same rules:

* the ``preserving BOTH sides' intent`` guidance, scoped to list and
  other mergeable fields — the base branch moved and the workflow's
  gate-passed work must survive;
* the scalar tie-break rule for single-valued fields: for a field that
  holds one value the executor keeps the base branch's value unless the
  workflow explicitly bumped it, and records the reason in the resolution
  notes whenever it deviates from that rule;
* the structured ``MERGE_RESOLUTION:`` report instruction, so every
  resolution objective tells the executor to emit the audit line the
  runner parses back into ``contracts.MergeResolutionReport``.

The brief is built from plain arguments (no DB, no git) so the generated
text is testable as a returned string. The rule text lives here — the
generator source — not in docs or fixtures, and
``tests/unit/test_merge_conflict_brief.py`` pins it.

The ``version``/``package.json`` illustration of the scalar rule is only
emitted when a Node manifest is among the conflicts: a no-manifest brief
must stay free of manifest wording (pinned by
``tests/unit/test_merge_conflict_manifest_brief.py``), and the example is
only actionable when the manifest is actually conflicted.
"""
from __future__ import annotations

from typing import Optional

from ..landing import LOCKFILE_SCRIPT_CHECK_COMMAND
from ..prompts import (CONFLICT_TESTS_RUNNABLE_REQUIREMENT,
                       SCALAR_TIEBREAK_POLICY)

#: Node manifest files whose conflict makes the merged result machine-
#: checkable: npm can prove manifest/lockfile sync and script integrity with
#: a runnable command, so the resolution brief must demand that instead of
#: eyeballing the hunks (a hand-eyeballed manifest merge silently drops
#: dependencies or scripts and nothing downstream notices until install).
MANIFEST_CONFLICT_FILES = ("package.json", "package-lock.json")

#: The deterministic tie-break for scalar (single-valued) conflicted
#: fields. Kept as one constant so the sentinel phrase
#: ``unless the workflow explicitly bumped it`` exists exactly once in
#: the generated brief.
SCALAR_TIE_BREAK_RULE = (
    "Scalar tie-break for single-valued fields: for a field that holds "
    "one value, keep the base branch's value unless the workflow "
    "explicitly bumped it; when the workflow did bump the field, keep "
    "the bumped value. Whenever you deviate from this rule, record the "
    "reason in the resolution notes.")

#: The manifest illustration of the scalar rule, appended to the objective
#: only when a Node manifest is among the conflicts (see the module
#: docstring).
SCALAR_TIE_BREAK_MANIFEST_EXAMPLE = (
    " It covers manifest scalars such as `version` in package.json.")

#: Appended to the resolution objective when a manifest is among the
#: conflicts: the executor must verify the merged manifest with runnable
#: machine checks, never by declaring it unverifiable.
MANIFEST_VERIFICATION_REQUIREMENT = (
    "\n\nManifest conflict: package.json and/or package-lock.json is among "
    "the conflicted files, so the merged manifest must be verified with "
    "machine checks instead of manual eyeballing:\n"
    "1. Run a runnable lockfile check — `npm ci --dry-run` or `npm ls` — "
    "and confirm it exits 0, proving the merged package.json and "
    "package-lock.json are in sync.\n"
    "2. Confirm the merged package.json scripts are runnable (execute the "
    "scripts the merge touched, e.g. `npm run <script>`); do not declare "
    "them unverifiable.")

#: The acceptance-side twin of MANIFEST_VERIFICATION_REQUIREMENT, so the
#: gate's acceptance text states the same machine check the objective demands.
MANIFEST_VERIFICATION_ACCEPTANCE = (
    " Additionally, the merged manifest is machine-verified: a runnable "
    "lockfile check (`npm ci --dry-run` or `npm ls`) exits 0 and the merged "
    "package.json scripts are confirmed runnable.")

#: The structured-report instruction appended to every conflict-resolution
#: objective. The executor parses this line back into
#: ``contracts.MergeResolutionReport`` (see clams.executor.runner
#: .parse_merge_resolution) and records it in the task result's evidence, so
#: the resolution is auditable without reading the session transcript: which
#: files actually conflicted, how each was resolved, and what was re-run to
#: verify after resolving.
RESOLUTION_REPORT_INSTRUCTIONS = (
    "When you finish, append exactly one line to your final message "
    "reporting the resolution as JSON on a single line, in exactly this "
    "schema:\n"
    "MERGE_RESOLUTION: {\"conflicted_files\": [\"<path>\", ...], "
    "\"resolutions\": [{\"file\": \"<path>\", \"approach\": \"<how you "
    "resolved it>\"}, ...], \"verification_commands\": [\"<command>\", "
    "...]}\n"
    "- conflicted_files: every file that ACTUALLY conflicted when you ran "
    "the merge (the list above is what the failed merge reported — correct "
    "it if reality differed);\n"
    "- resolutions: one entry per conflicted file, each naming the file and "
    "the resolution approach you applied to it (both sides preserved, and "
    "how);\n"
    "- verification_commands: the commands you ran AFTER resolving to "
    "verify the landing (e.g. the landed features' tests), exactly as run.")


def manifest_conflict(files: Optional[list[str]]) -> bool:
    """True when any conflicted path is a Node manifest.

    Matched on the basename so nested workspaces (``frontend/package.json``)
    count the same as a root manifest.
    """
    return any((f or "").rsplit("/", 1)[-1] in MANIFEST_CONFLICT_FILES
               for f in files or [])


def build_resolution_objective(*, workflow_id: str, base_ref: str,
                               integration_ref: str,
                               conflicted: Optional[list[str]] = None,
                               detail: str = "") -> str:
    """The objective text of the conflict-resolution brief.

    ``integration_ref`` is the workflow's integration branch (the ref the
    executor merges); ``conflicted`` and ``detail`` are the recovered
    conflict context (conflicted paths and the merge output).
    """
    files = ", ".join(conflicted or []) or "(see the merge output below)"
    objective = (
        f"The finished workflow {workflow_id} could not be merged into "
        f"`{base_ref}` automatically: the merge conflicted.\n\n"
        f"Conflicting files: {files}\n\n"
        f"Merge output:\n```\n{(detail or '')[:1500]}\n```\n\n"
        f"In this worktree run `git merge --no-edit {integration_ref}` — "
        f"the ref exists in the shared clone. Resolve every conflict "
        f"preserving BOTH sides' intent for list and other mergeable "
        f"fields: the base branch moved and this workflow's gate-passed "
        f"work must survive; read the conflicted hunks instead of "
        f"picking a side blindly. {SCALAR_TIE_BREAK_RULE} "
        f"Scalar-field tie-break policy: {SCALAR_TIEBREAK_POLICY} "
        f"Test-runnability requirement: "
        f"{CONFLICT_TESTS_RUNNABLE_REQUIREMENT}")
    if manifest_conflict(conflicted):
        objective += SCALAR_TIE_BREAK_MANIFEST_EXAMPLE
    objective += (
        " After resolving, `git add` the files and `git commit --no-edit` "
        "to conclude the merge. Do not push, do not rebase, do not squash.")
    if manifest_conflict(conflicted):
        objective += MANIFEST_VERIFICATION_REQUIREMENT
    objective += "\n\n" + RESOLUTION_REPORT_INSTRUCTIONS
    return objective


def build_resolution_brief(*, workflow_id: str, repo: str, base_ref: str,
                           integration_ref: str,
                           conflicted: Optional[list[str]] = None,
                           detail: str = "") -> dict:
    """The full conflict-resolution brief dict (objective, acceptance,
    repo, base_ref, writable/forbidden scope and the gate ``run``
    commands), shaped exactly like the brief the planner enqueues."""
    objective = build_resolution_objective(
        workflow_id=workflow_id, base_ref=base_ref,
        integration_ref=integration_ref, conflicted=conflicted,
        detail=detail)
    acceptance = (
        f"HEAD has {integration_ref} as an ancestor, no conflict markers "
        f"remain anywhere in the tree, and the worktree is clean. Every "
        f"test file the resolution touched stays runnable and collected, "
        f"and the workflow is complete only once this work has landed on "
        f"`{base_ref}` — an ancestor check of the merged branch against "
        f"the base tip, not merely a gate pass on this side branch.")
    if manifest_conflict(conflicted):
        acceptance += MANIFEST_VERIFICATION_ACCEPTANCE
    run = [
        f"git merge-base --is-ancestor {integration_ref} HEAD",
        "! grep -rIl '^<<<<<<< ' . --exclude-dir=.git",
    ]
    # #509: a conflict that touches a Node manifest must end with a
    # runnable manifest: the lockfile has to cover every declared
    # dependency (the deterministic hotspot merge can otherwise union two
    # sides into a manifest no lockfile can install).
    if manifest_conflict(conflicted):
        run.append(LOCKFILE_SCRIPT_CHECK_COMMAND)
    return {
        "objective": objective,
        "acceptance": acceptance,
        "repo": repo,
        "base_ref": base_ref,
        "writable": ["**"],
        "forbidden": [".env", "**/*.db"],
        "run": run,
    }
