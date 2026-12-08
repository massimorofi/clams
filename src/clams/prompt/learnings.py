"""Relevance-gated Learnings injection into the composed task prompt.

The prompt an executor agent reads must carry only the lessons that actually
apply to *this* task. Two filters decide that, both owned by
:mod:`clams.planner.patch_classifier` / :mod:`clams.db.repo_learnings`:

* **validated only** — a learning is offered only once it is ``done`` (its
  recorded failing invocation reran green); a ``pending`` lesson has not
  proven itself and is never injected;
* **applicability match** — the learning's recorded context (paths/symbols
  it applies to, tool/command it was earned under, failure kind) must fit
  the task's context; a learning with no context, or a context that does not
  intersect the task's, matches nothing and is never injected. A task that
  is not patching existing code retrieves nothing at all.

:func:`relevant_learnings_block` renders the matches into one concise,
budget-capped section; :func:`compose_task_prompt` appends that section to
the rendered executor prompt, so a task with no matches composes
byte-identically to a prompt without the feature. The planner renders the
block at dispatch time (the executor is bus-only and never reads the store)
and ships it as ``Brief.learnings_block``; the executor appends whatever
shipped, unchanged.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any, Optional

from ..commands import LEARNINGS_MAX_CHARS, LEARNINGS_MAX_ITEMS

log = logging.getLogger("clams.prompt.learnings")

#: Heading of the injected relevance section.
RELEVANT_LEARNINGS_HEADING = "## Relevant Learnings"

#: One-line intro under the heading, so the agent knows what the list is.
_INTRO = ("Validated learnings whose recorded context matches this task. "
          "They apply to patching existing working code — follow them:")


def _bget(obj: Any, key: str, default: Any = None) -> Any:
    """``obj.key`` for a brief dict, a :class:`contracts.Brief`, or any object."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def render_relevant_block(learnings: Any) -> str:
    """The concise relevance section, or ``""`` when there is nothing to say.

    Accepts learning rows (``{text: ...}`` dicts) or bare strings, and caps
    the section at :data:`~clams.commands.LEARNINGS_MAX_ITEMS` lines /
    :data:`~clams.commands.LEARNINGS_MAX_CHARS` characters so a long history
    cannot crowd the task itself out of the dispatch budget.
    """
    lines: list[str] = []
    used = 0
    for item in learnings or []:
        text = (item.get("text") if isinstance(item, dict) else item) or ""
        text = str(text).strip()
        if not text:
            continue
        line = f"- {text}"
        if lines and (used + len(line) > LEARNINGS_MAX_CHARS
                      or len(lines) >= LEARNINGS_MAX_ITEMS):
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return ""
    return (f"{RELEVANT_LEARNINGS_HEADING}\n{_INTRO}\n"
            + "\n".join(lines) + "\n")


def relevant_learnings_block(conn, task: Any, *,
                             workspace: Optional[str] = None,
                             source: Optional[str] = None,
                             limit: Optional[int] = None) -> str:
    """The section to inject for ``task`` — validated matches only, or ``""``.

    Resolution order mirrors the dispatch contract: a block the planner
    already shipped on the brief wins (the executor is bus-only), otherwise
    the store is queried through
    :func:`clams.planner.patch_classifier.select_learnings_for_task` — a
    patch-existing-code task gets the ``done`` learnings whose applicability
    context matches its own, anything else gets nothing. Never raises: a
    database predating the learnings table simply has nothing to offer.
    """
    shipped = str(_bget(task, "learnings_block", "") or "")
    if shipped.strip():
        return shipped if shipped.endswith("\n") else shipped + "\n"
    try:
        from ..planner.patch_classifier import select_learnings_for_task
        rows = select_learnings_for_task(
            conn, task, workspace=workspace, source=source,
            limit=limit or LEARNINGS_MAX_ITEMS)
    except sqlite3.Error as exc:  # old schema: no learnings, no block
        log.warning("relevant learnings retrieval skipped: %s", exc)
        return ""
    return render_relevant_block(rows)


def compose_task_prompt(conn, brief: Any, *,
                        workspace: Optional[str] = None) -> str:
    """The executor task prompt for ``brief`` with its relevant learnings.

    The base prompt is the standard render (operator override honoured) with
    the legacy store fallback suppressed; the relevance section from
    :func:`relevant_learnings_block` is appended only when it is non-empty,
    so an unrelated or greenfield task composes exactly as it did without
    the feature.
    """
    from ..commands import build_task_prompt
    text = build_task_prompt(conn, brief, workspace=workspace, learnings=[])
    block = relevant_learnings_block(conn, brief, workspace=workspace)
    if block and block.strip() not in text:
        text = f"{text}\n\n{block}"
    return text
