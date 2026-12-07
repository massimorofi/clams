"""Pre-dispatch duplicate and subsumed task detection (#314).

The planner can propose the same work twice: two tasks with the same
objective, or a narrow task whose every demand is already inside a broader
sibling. Dispatching both burns an executor on work another task already
promises — and, when the covering task has already succeeded, on work that
is already delivered. This gate runs in ``dispatch_ready`` beside the
premise (#311) and criteria (#313) gates and returns one of three verdicts
for the ready task:

* ``valid``   — independent work; dispatch unchanged.
* ``dropped`` — an exact duplicate of an earlier live sibling (same
  normalized objective and acceptance), or work a sibling has already
  delivered: the task is cancelled and never dispatched.
* ``merged``  — subsumed: the task's objective and writable scope are a
  subset of a live sibling's; its acceptance is folded into the sibling's
  stored brief and the task is cancelled.

Deliberately conservative, mirroring :mod:`clams.planner.premise`: a
one-word objective ("o") is too generic to call a duplicate, a task whose
slot live dependents wait on is never dropped (the dependency ladder is
load-bearing), only same-workflow siblings count, and an unspecified
writable scope is treated as universal (so it subsumes nothing). A false
drop costs more than a missed one.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from ..db import repo_tasks

log = logging.getLogger("clams.dedup")

VALID = "valid"
DROPPED = "dropped"
MERGED = "merged"

#: objectives with fewer words than this are too generic to compare
MIN_OBJECTIVE_TOKENS = 4

#: sibling statuses whose promised work counts: a live sibling will still
#: run it, a ``success`` sibling already delivered it
COMPARED_STATUSES = ("pending", "ready", "dispatched", "running",
                     "waiting_input", "success")

#: statuses that still occupy a slot in the dependency ladder
LIVE_STATUSES = ("pending", "ready", "dispatched", "running", "waiting_input")

_WORD = re.compile(r"[a-z0-9_]+")


@dataclass
class DedupVerdict:
    """Outcome of checking one ready task against its workflow siblings."""
    status: str
    reason: str = ""
    other_task_id: str = ""
    other_title: str = ""
    merged_brief: dict[str, Any] = field(default_factory=dict)


def _tokens(text: Any) -> frozenset[str]:
    return frozenset(_WORD.findall(str(text or "").casefold()))


def _writable(brief: dict[str, Any]) -> Optional[frozenset[str]]:
    w = brief.get("writable")
    if not isinstance(w, list) or not w:
        return None
    return frozenset(str(x).strip() for x in w if str(x).strip())


def _inside(inner: frozenset[str], outer: frozenset[str]) -> bool:
    """True when every ``inner`` glob sits inside some ``outer`` glob.

    A pattern ending in ``**`` covers its directory prefix, so
    ``src/auth/**`` is inside ``src/**``; anything else must match exactly.
    """
    return all(any(c == k or (k.endswith("**") and c.startswith(k[:-2]))
                   for k in outer) for c in inner)


def _deps(row: Any) -> list[int]:
    try:
        return [int(d) for d in json.loads(row["depends_on"] or "[]")]
    except (TypeError, ValueError):
        return []


def is_duplicate(candidate: dict[str, Any], other: dict[str, Any]) -> bool:
    """True when both tasks demand exactly the same work (word order and
    casing irrelevant). Too-short objectives never match: "o" is a
    placeholder, not a promise."""
    co = _tokens(candidate.get("objective"))
    oo = _tokens(other.get("objective"))
    if len(co) < MIN_OBJECTIVE_TOKENS or co != oo:
        return False
    return _tokens(candidate.get("acceptance")) == _tokens(other.get("acceptance"))


def is_subsumed(candidate: dict[str, Any],
                covering: dict[str, Any]) -> bool:
    """True when everything the candidate asks for is already inside the
    covering task: its objective words are a subset of the covering
    objective's, its writable scope fits inside the covering scope, and
    either the objective is strictly narrower or its acceptance bar is no
    higher than the covering task's."""
    co = _tokens(candidate.get("objective"))
    ko = _tokens(covering.get("objective"))
    if len(co) < MIN_OBJECTIVE_TOKENS or not co <= ko:
        return False
    cw, kw = _writable(candidate), _writable(covering)
    if cw is None or kw is None or not _inside(cw, kw):
        return False
    if co < ko:
        return True
    return _tokens(candidate.get("acceptance")) <= _tokens(covering.get("acceptance"))


def merge_brief(covering: dict[str, Any],
                candidate: dict[str, Any]) -> dict[str, Any]:
    """The covering task's brief after absorbing the subsumed task's demands.

    Acceptance text is appended, and the list-valued scope keys (``writable``,
    ``run``, ``acceptance_criteria``) are unioned, covering order first. The
    inputs are never mutated.
    """
    merged = dict(covering)

    def union(key: str) -> list[Any]:
        base = merged.get(key)
        base = list(base) if isinstance(base, list) else ([base] if base else [])
        extra = candidate.get(key)
        extra = list(extra) if isinstance(extra, list) else ([extra] if extra else [])
        out = list(base)
        for item in extra:
            if item not in out:
                out.append(item)
        return out

    for key in ("writable", "run", "acceptance_criteria"):
        if key in covering or key in candidate:
            merged[key] = union(key)
    extra_acc = str(candidate.get("acceptance") or "").strip()
    acc = str(merged.get("acceptance") or "").strip()
    if extra_acc and extra_acc not in acc:
        merged["acceptance"] = f"{acc}; {extra_acc}" if acc else extra_acc
    return merged


def check_task(conn, row: Any) -> DedupVerdict:
    """Verdict for one ready task against its workflow's other tasks.

    Reads only: the caller applies the verdict (cancel the task, write the
    merged brief). A task with live dependents is always VALID — dropping it
    would strand the ladder below it, and re-parenting dependents onto the
    covering task is the replan's job (#314 supersede), not the dispatcher's.
    """
    try:
        brief = json.loads(row["brief_json"])
    except (TypeError, ValueError):
        return DedupVerdict(VALID)
    siblings = repo_tasks.list_tasks(conn, row["workflow_id"])
    seq = row["sequence_index"]
    for sib in siblings:
        if sib["task_id"] != row["task_id"] and sib["status"] in LIVE_STATUSES \
                and seq in _deps(sib):
            return DedupVerdict(VALID)
    for sib in siblings:
        if sib["task_id"] == row["task_id"] or sib["status"] not in COMPARED_STATUSES:
            continue
        try:
            sb = json.loads(sib["brief_json"])
        except (TypeError, ValueError):
            continue
        if is_duplicate(brief, sb) and sib["sequence_index"] < seq:
            return DedupVerdict(
                DROPPED, reason=f"exact duplicate of task '{sib['title']}'",
                other_task_id=sib["task_id"], other_title=sib["title"])
        if is_subsumed(brief, sb):
            if sib["status"] == "success":
                return DedupVerdict(
                    DROPPED,
                    reason=f"subsumed by delivered task '{sib['title']}'",
                    other_task_id=sib["task_id"], other_title=sib["title"])
            return DedupVerdict(
                MERGED, reason=f"subsumed by task '{sib['title']}'",
                other_task_id=sib["task_id"], other_title=sib["title"],
                merged_brief=merge_brief(sb, brief))
    return DedupVerdict(VALID)
