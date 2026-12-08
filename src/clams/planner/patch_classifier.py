"""Task-kind classifier: does this task **patch existing code**?

Recorded learnings only teach lessons about modifying working code, so
retrieval must first know whether a candidate task is that kind of task.
:func:`classify_task` answers that with the same resolution order the
prompt-side detection uses, expressed as a standalone classifier:

1. an explicit ``task_kind`` marker on the task wins
   (``patch``/``fix``/``refactor``… vs ``greenfield``/``new``/``scaffold``…);
2. with no marker, a task whose writable targets already exist as files in
   the workspace it will run in patches existing code;
3. with no marker and no workspace to inspect, objective/acceptance wording
   decides (greenfield cues first, then patch cues);
4. anything undecided is treated as **new code** — learnings stay withheld
   rather than guessed onto the wrong task.

:func:`task_applicability_context` extracts the dimensions a learning's
applicability context is matched against (affected paths/symbols, the
tool/command the task runs, failure kind), and
:func:`select_learnings_for_task` glues the two together: a task that is
not patching existing code retrieves nothing, and a patching task retrieves
only the validated learnings whose context matches
(:func:`clams.db.repo_learnings.select_applicable_learnings`).
"""
from __future__ import annotations

import sqlite3
from typing import Any, Optional

from ..db import repo_learnings

#: Classifier outcomes.
TASK_PATCH_EXISTING_CODE = "patch_existing_code"
TASK_NEW_CODE = "new_code"

#: Explicit ``task_kind`` values meaning "modifies existing working code"
#: (same vocabulary as ``clams.commands``).
PATCH_MARKERS = ("patch", "modification", "modify", "fix", "repair", "refactor")

#: Explicit ``task_kind`` values meaning "creates new files from scratch".
NEW_CODE_MARKERS = ("greenfield", "new", "new_file", "creation", "scaffold")

#: Wording that marks a task as creating new code. Checked before the patch
#: cues because patch tasks' boilerplate ("never modify unrelated code")
#: mentions modification in the negative, while greenfield tasks state it
#: positively ("add new modules as new files").
_GREENFIELD_CUES = ("new file", "new files", "new module", "new modules",
                    "new package", "new packages", "from scratch",
                    "greenfield", "scaffold", "create new", "creates new",
                    "add new")

#: Wording that marks a task as patching existing code.
_PATCH_CUES = ("patch", "fix", "fixes", "modify", "modifying", "repair",
               "refactor", "update existing", "change existing",
               "edit existing", "existing code", "existing working code",
               "pre-existing")


def _bget(task: Any, key: str, default: Any = None) -> Any:
    """``task.key`` for a brief dict, a :class:`contracts.Brief`, or any object."""
    if isinstance(task, dict):
        return task.get(key, default)
    return getattr(task, key, default)


def _existing_targets(patterns: Any, root: Any) -> list[str]:
    """Writable patterns whose target already exists under ``root``.

    Delegates to :func:`clams.commands.existing_targets` (imported lazily,
    the way ``planner.dispatch`` imports ``commands``) so the existence rule
    has exactly one implementation; a failure to probe the tree simply means
    "nothing known to exist".
    """
    try:
        from ..commands import existing_targets
        return existing_targets(patterns, root)
    except Exception:  # noqa: BLE001 - probing the tree must not raise here
        return []


def classify_task(task: Any, *, workspace: Optional[str] = None) -> str:
    """``TASK_PATCH_EXISTING_CODE`` or ``TASK_NEW_CODE`` for ``task``.

    ``task`` is a brief dict or a :class:`clams.contracts.Brief`; the
    resolution order is documented in the module docstring.
    """
    kind = str(_bget(task, "task_kind", "") or "").strip().lower()
    if kind in PATCH_MARKERS:
        return TASK_PATCH_EXISTING_CODE
    if kind in NEW_CODE_MARKERS:
        return TASK_NEW_CODE
    root = workspace or _bget(task, "workspace", None)
    if root and _existing_targets(_bget(task, "writable", []) or [], root):
        return TASK_PATCH_EXISTING_CODE
    text = (f"{_bget(task, 'objective', '') or ''} "
            f"{_bget(task, 'acceptance', '') or ''}").lower()
    if any(cue in text for cue in _GREENFIELD_CUES):
        return TASK_NEW_CODE
    if any(cue in text for cue in _PATCH_CUES):
        return TASK_PATCH_EXISTING_CODE
    return TASK_NEW_CODE


def is_patch_existing_code(task: Any, *, workspace: Optional[str] = None) -> bool:
    """True when ``classify_task`` says the task modifies existing working code."""
    return classify_task(task, workspace=workspace) == TASK_PATCH_EXISTING_CODE


def _clean_list(value: Any) -> list[str]:
    if value is None or isinstance(value, str):
        value = [value] if value else []
    return [str(v).strip() for v in value if str(v or "").strip()]


def task_applicability_context(task: Any) -> dict:
    """The dimensions of ``task`` a learning's applicability is matched on.

    Paths come from the task's writable targets (or an explicit ``paths``
    key), the command from an explicit ``command`` or the first ``run``
    entry; ``symbols``, ``tool`` and ``failure_kind`` ride the task when the
    planner set them. Only dimensions the task actually declares are
    returned — an absent dimension constrains nothing.
    """
    context: dict[str, Any] = {}
    paths = _clean_list(_bget(task, "paths", None)
                        or _bget(task, "writable", None))
    if paths:
        context["paths"] = paths
    symbols = _clean_list(_bget(task, "symbols", None))
    if symbols:
        context["symbols"] = symbols
    tool = str(_bget(task, "tool", "") or "").strip()
    if tool:
        context["tool"] = tool
    command = str(_bget(task, "command", "") or "").strip()
    if not command:
        run = _clean_list(_bget(task, "run", None))
        command = run[0] if run else ""
    if command:
        context["command"] = command
    failure_kind = str(_bget(task, "failure_kind", "") or "").strip()
    if failure_kind:
        context["failure_kind"] = failure_kind
    return context


def select_learnings_for_task(conn: sqlite3.Connection, task: Any, *,
                              workspace: Optional[str] = None,
                              source: Optional[str] = None,
                              limit: Optional[int] = None) -> list[dict]:
    """The validated learnings that apply to ``task`` — retrieval entry point.

    A task that is not patching existing code retrieves nothing. A patching
    task retrieves the ``done`` learnings whose applicability context
    matches the task's context, newest first; ``source`` restricts to one
    agent and ``limit`` caps the result size.
    """
    if not is_patch_existing_code(task, workspace=workspace):
        return []
    context = task_applicability_context(task)
    return repo_learnings.select_applicable_learnings(
        conn, context, source=source, limit=limit)
