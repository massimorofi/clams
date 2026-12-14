"""Pre-dispatch writable-glob validation (#435).

The plan contract already forces every task to declare at least one writable
glob, and the executor's evidence gate later charges any changed file that
falls outside them. But a spec can *require* files its own globs cannot
reach — "create ``docs/guide.md``" planned with ``writable: ["src/**"]" —
and nothing stops that task from being dispatched: the agent burns a full
session discovering it is not allowed to write its own deliverable, and the
attempt fails the gate for a reason the planner could have seen up front.

This gate closes that gap before the claim. A spec declares its required
deliverables — the files it must create or modify (``deliverables``) and the
test file the task is required to produce (#435, ``test_file``) — and the
gate checks each one against the task's declared writable globs using the
same matcher the executor's scope check applies after the fact
(:func:`clams.executor.scope.is_writable`), so pre-dispatch validation and
post-hoc enforcement agree on what "covered" means.

Verdicts:

* ``valid``    — every required deliverable is covered by at least one
  writable glob (or the spec declares no deliverables at all); dispatch
  proceeds unchanged.
* ``rejected`` — a required deliverable falls outside every writable glob;
  the dispatch is refused and the reason names the offending deliverable(s)
  and the task's globs.

Deliberately conservative, mirroring :mod:`clams.planner.criteria` and
:mod:`clams.planner.premise`: a brief that predates the contract declares no
deliverables, validates nothing, and passes through untouched. A false
rejection costs more than a missed one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..executor.scope import is_writable

VALID = "valid"
REJECTED = "rejected"


@dataclass
class DeliverableScopeVerdict:
    """Outcome of checking one task spec's deliverables against its globs.

    ``uncovered`` lists the required deliverables that no writable glob
    matches; ``writable`` echoes the task's declared globs so the rejection
    can name them.
    """
    status: str
    reason: str = ""
    uncovered: list[str] = field(default_factory=list)
    writable: list[str] = field(default_factory=list)


def _clean_path(raw: Any) -> str:
    """Repo-relative form of a declared deliverable path."""
    p = str(raw or "").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def required_deliverables(brief: dict[str, Any]) -> list[str]:
    """The files the spec requires the task to create or modify.

    The declared ``deliverables`` list plus the required test file (#435);
    the test file counts even when the spec forgot to list it among the
    deliverables, because #435 makes producing it non-optional.
    """
    raw = brief.get("deliverables")
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    for d in (raw or []):
        p = _clean_path(d)
        if p and p not in out:
            out.append(p)
    test_file = _clean_path(brief.get("test_file"))
    if test_file and test_file not in out:
        out.append(test_file)
    return out


def landing_scope(conflicting_paths: Any, deliverable_files: Any) -> list[str]:
    """The writable globs for a landing follow-up task: exactly the recorded
    conflicting paths plus the workflow's declared deliverable files, in
    that order, de-duplicated.

    A workflow flagged ``needs_landing`` is green work stranded on the
    integration ref; its follow-up (:func:`clams.planner.dispatch
    .landing_followup_plan`) must be able to touch every file the merge
    conflicted on and every file the workflow declared as its deliverable —
    and nothing else. That is the same narrow-scope rule :func:`check_brief`
    enforces for ordinary tasks, applied to the merge side: the result
    doubles as the follow-up brief's ``deliverables`` list, so the
    writable-glob gate validates the follow-up with the same matcher it
    applies to every other task. An empty result means nothing was recorded
    on either side; the caller then falls back to a broad scope rather than
    shipping a brief with no writable glob at all.
    """
    out: list[str] = []
    for raw in [*(conflicting_paths or []), *(deliverable_files or [])]:
        p = _clean_path(raw)
        if p and p not in out:
            out.append(p)
    return out


def check_brief(brief: dict[str, Any]) -> DeliverableScopeVerdict:
    """Check that ``brief``'s writable globs cover every required deliverable.

    Returns ``VALID`` for a brief that declares no deliverables (nothing to
    check, dispatch unchanged) and for a brief whose globs cover them all;
    ``REJECTED`` when any deliverable falls outside every writable glob, with
    a reason naming the deliverable and the task's globs.
    """
    working = dict(brief or {})
    writable = [str(g) for g in (working.get("writable") or []) if str(g).strip()]
    deliverables = required_deliverables(working)
    if not deliverables:
        return DeliverableScopeVerdict(VALID, writable=writable)
    uncovered = [d for d in deliverables
                 if not is_writable(d, writable, [])]
    if uncovered:
        plural = "y" if len(uncovered) == 1 else "ies"
        reason = (
            f"required deliverable{plural} outside the writable globs: "
            + ", ".join(repr(d) for d in uncovered)
            + " (writable globs: "
            + ", ".join(repr(g) for g in writable) + ")")
        return DeliverableScopeVerdict(REJECTED, reason=reason,
                                       uncovered=uncovered, writable=writable)
    return DeliverableScopeVerdict(VALID, writable=writable)
