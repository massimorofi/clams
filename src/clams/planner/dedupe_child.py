"""Pre-dispatch child-goal dedupe (dedupe-child): one task per child goal
and task kind, never two.

A workflow's goal decomposes into child goals, and every task brief that
serves one carries its identity: ``child_id`` (which child goal) plus a task
``kind`` (what slice of work — "land", "confirm", ...). A replan that proposes
a second task for a child goal already covered burns an executor on work
another task already owns — the live findings behind this gate are the #296
triple land tasks (three "land" tasks queued for one child) and the #400
duplicate confirm tasks (a "confirm" task re-run after its twin succeeded).

The gate runs in ``dispatch_ready`` beside the #314/#313/#311/#435 gates and
the issue-level dedupe (:mod:`clams.planner.dedupe_issue`), one level down:
this gate compares the task against *its workflow's other tasks serving the
same child goal*, by signature:

* ``child_id`` + ``kind`` when the brief declares a kind — two tasks for the
  same child with the same kind are the same work whatever their wording;
* otherwise ``child_id`` + the normalized objective token set (the goal
  signature), reusing #314's tokenizer and its genericity floor, so a
  one-word objective is never called a duplicate.

A task without a ``child_id``, a kindless task whose objective is too generic
to compare, and a malformed brief are all not dedupable: the gate fails open
toward dispatch, mirroring every sibling gate. Only *earlier* siblings count
(smaller ``sequence_index``): the first proposal owns the slot, and each later
duplicate is the one closed — never the task that got there first.

Verdicts for the ready task:

* ``valid``               — no earlier sibling shares the signature (or the
  sibling's work never landed: ``failed``/``blocked``/``cancelled`` siblings
  do not hold the slot; re-running failed work is legitimate). Dispatch
  proceeds unchanged.
* ``duplicate-open``      — an earlier sibling with the same signature is
  still open (pending/ready/dispatched/running/waiting_input): the duplicate
  is closed and never dispatched in parallel with its original.
* ``superseded-already-done`` — an earlier sibling with the same signature
  already reached ``success``: the work is delivered; the new proposal is
  closed through the same already-done terminal closure the issue-level
  dedupe uses (``cancelled`` + reason on the row), not re-run.

The status vocabulary on the row stays what the tasks CHECK constraint (
migration 001) allows: the verdict lives on the gate, the reason rides on
the closed row.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from ..db import repo_tasks
from . import dedup

VALID = "valid"
DUPLICATE_OPEN = "duplicate-open"
SUPERSEDED = "superseded-already-done"

#: statuses whose promised work still counts as held: an open sibling will
#: still run it
OPEN_STATUSES = ("pending", "ready", "dispatched", "running", "waiting_input")

#: the delivered status: an earlier sibling in it already did the work
SUCCESS_STATUS = "success"


@dataclass(frozen=True)
class ChildDedupeVerdict:
    """Outcome of checking one ready task against its workflow's tasks for
    the same child goal.

    ``status`` is :data:`VALID`, :data:`DUPLICATE_OPEN` or
    :data:`SUPERSEDED`; ``reason`` names the holding sibling and is recorded
    on the closed task.
    """
    status: str
    reason: str = ""
    other_task_id: str = ""
    other_title: str = ""


def _brief_of(task: Any) -> Optional[dict]:
    """The task's brief as a dict, or ``None`` when it cannot be read."""
    try:
        raw = task["brief_json"]
    except (KeyError, IndexError, TypeError):
        return None
    try:
        brief = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return brief if isinstance(brief, dict) else None


def child_id_of(brief: dict) -> Optional[str]:
    """The child-goal identity the task serves (brief ``child_id``).

    Empty/blank/absent means "no child goal": the task is not dedupable.
    """
    raw = brief.get("child_id")
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip()


def kind_of(brief: dict) -> Optional[str]:
    """The task kind within the child goal (brief ``kind``: "land",
    "confirm", ...), casefolded; ``None`` when absent."""
    raw = brief.get("kind")
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip().casefold()


def goal_signature(brief: dict) -> Optional[tuple]:
    """The task's child-goal signature, or ``None`` when it is not comparable.

    ``(child_id, "kind", kind)`` when a kind is declared — same child + same
    kind is the same work whatever the wording. Otherwise
    ``(child_id, "goal", objective tokens)`` using #314's tokenizer and
    genericity floor. No child id, or a kindless task whose objective is too
    generic to call a duplicate, yields ``None``: never deduped.
    """
    child = child_id_of(brief)
    if child is None:
        return None
    kind = kind_of(brief)
    if kind is not None:
        return (child, "kind", kind)
    tokens = dedup._tokens(brief.get("objective"))
    if len(tokens) < dedup.MIN_OBJECTIVE_TOKENS:
        return None
    return (child, "goal", tokens)


def check_task(conn, row: Any) -> ChildDedupeVerdict:
    """Verdict for one ready task against earlier siblings on its child goal.

    Reads only: the caller applies the verdict (close the task, record the
    reason). Only tasks earlier in the plan (smaller ``sequence_index``) hold
    the slot, so the first proposal is never closed by a later duplicate.
    """
    brief = _brief_of(row)
    if brief is None:
        return ChildDedupeVerdict(VALID)
    sig = goal_signature(brief)
    if sig is None:
        return ChildDedupeVerdict(VALID)
    seq = row["sequence_index"]
    for sib in repo_tasks.list_tasks(conn, row["workflow_id"]):
        if sib["task_id"] == row["task_id"]:
            continue
        if sib["sequence_index"] >= seq:
            continue
        if sib["status"] not in OPEN_STATUSES \
                and sib["status"] != SUCCESS_STATUS:
            continue
        sb = _brief_of(sib)
        if sb is None or goal_signature(sb) != sig:
            continue
        child = sig[0]
        if sib["status"] == SUCCESS_STATUS:
            return ChildDedupeVerdict(
                SUPERSEDED,
                reason=(f"superseded-already-done: child goal '{child}' was "
                        f"already delivered by succeeded task "
                        f"'{sib['title']}'; the work is not re-run"),
                other_task_id=sib["task_id"], other_title=sib["title"])
        return ChildDedupeVerdict(
            DUPLICATE_OPEN,
            reason=(f"duplicate-open: an equivalent task for child goal "
                    f"'{child}' is already open ('{sib['title']}', status "
                    f"{sib['status']}); the duplicate is not dispatched in "
                    "parallel"),
            other_task_id=sib["task_id"], other_title=sib["title"])
    return ChildDedupeVerdict(VALID)
