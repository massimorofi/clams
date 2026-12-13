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

The module also owns the two composition-side answers to the same class of
mistake:

* :func:`derive_writable_patterns` builds a task's writable allowlist from
  the repository's actual top-level layout and the file locations the spec
  names, instead of letting a generic template (``src/**`` on a repo whose
  code lives in ``lib/``) reach the executor; and
* :func:`repair_scope_only_failure` turns a gate failure whose only failed
  check is ``scope`` (every functional check passed) into an allowlist repair
  or a file reassignment to the owning task — the retry never replays the
  same brief against the same list.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from ..executor.scope import is_writable
from . import criteria

VALID = "valid"
REJECTED = "rejected"

#: responses to a scope-only gate failure
REPAIR_ALLOWLIST = "repair_allowlist"
REASSIGN = "reassign"
NO_ACTION = "none"

#: top-level checkout entries that are tooling noise, never writable scope
_LAYOUT_NOISE = {".git", ".hg", ".svn", "node_modules", ".venv", "venv",
                 "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                 ".tox", ".DS_Store"}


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


# ---------------------------------------------------------------------------
# Allowlist derivation: repo layout + spec file locations, not a template
# ---------------------------------------------------------------------------

def top_level_layout(root: Optional[Any]) -> list[str]:
    """The repository checkout's actual top-level entries, sorted.

    ``[]`` when no checkout is available — callers then keep the task's
    declared globs rather than inventing a layout from nothing.
    """
    if not root:
        return []
    p = Path(str(root))
    if not p.is_dir():
        return []
    try:
        names = sorted(e.name for e in p.iterdir())
    except OSError:  # pragma: no cover - racing removal must not wedge
        return []
    return [n for n in names if n not in _LAYOUT_NOISE]


def spec_file_locations(spec: dict[str, Any]) -> list[str]:
    """Every repo-relative path the spec names.

    The required deliverables and test file come first (they are what the
    task must produce), then paths mentioned in the objective, acceptance
    text, declared acceptance criteria and run commands.
    """
    out = list(required_deliverables(spec))
    texts: list[str] = [str(spec.get("objective") or ""),
                        str(spec.get("acceptance") or "")]
    crits = spec.get("acceptance_criteria")
    if isinstance(crits, str):
        crits = [crits]
    texts += [str(c) for c in (crits or [])]
    run = spec.get("run")
    if isinstance(run, str):
        run = [run]
    texts += [str(c) for c in (run or [])]
    for t in texts:
        for f in criteria.file_locations(t):
            if f not in out:
                out.append(f)
    return out


def derive_writable_patterns(layout: Sequence[str],
                             spec_files: Sequence[str],
                             required: Sequence[str] = ()) -> list[str]:
    """Build a task's writable allowlist from the repository's actual
    top-level layout and the spec's file locations.

    A nested path becomes its top-level directory pattern (``src/**``), a
    top-level path stays itself (``README.md``) — but only when that entry
    really exists in the layout: the repo's actual top level, not the
    planner's generic template, decides what is grantable. A required
    deliverable (#435) whose directory does not exist yet is still granted —
    the task is the one creating it. Returns ``[]`` when nothing can be
    derived, so the caller can fall back to the task's declared globs.
    """
    top = {str(e).strip("/") for e in (layout or []) if str(e).strip("/")}
    req = {_clean_path(r) for r in (required or [])}
    out: list[str] = []
    for raw in spec_files or []:
        f = _clean_path(raw)
        if not f:
            continue
        head, sep, _rest = f.partition("/")
        grounded = (head in top) if sep else (f in top)
        if not grounded and f not in req:
            continue
        pat = f"{head}/**" if sep else f
        if pat not in out:
            out.append(pat)
    return out


# ---------------------------------------------------------------------------
# Scope-only gate failure: repair, never replay
# ---------------------------------------------------------------------------

def gate_checks(result_json: Optional[str]) -> list[dict]:
    """The evidence gate's check list from a stored ``result_json``.

    ``[]`` when absent or unparseable — a task with no recorded gate evidence
    has nothing to repair.
    """
    if not result_json:
        return []
    try:
        res = json.loads(result_json)
    except (TypeError, ValueError):
        return []
    ev = (res or {}).get("evidence") or {}
    checks = ev.get("checks")
    return checks if isinstance(checks, list) else []


def _scope_entry(checks: Sequence[dict]) -> Optional[dict]:
    for c in checks or []:
        if isinstance(c, dict) and str(c.get("check") or "") == "scope":
            return c
    return None


def is_scope_only_failure(checks: Sequence[dict]) -> bool:
    """True when the gate failed and the writable-scope check is the ONLY
    failure: every functional (run-command) check — and every other gate
    check — passed.

    That shape is the planner's allowlist mistake, not the agent's work: the
    code is right, the writable list was wrong. Re-dispatching the same brief
    against the same list would burn another attempt on the same verdict.
    """
    entries = [c for c in (checks or []) if isinstance(c, dict)]
    scope = _scope_entry(entries)
    if scope is None or scope.get("ok"):
        return False
    return all(bool(c.get("ok")) for c in entries if c is not scope)


@dataclass
class ScopeRepair:
    """The planner's response to a scope-only gate failure.

    ``repaired`` lists the violating files folded into this task's allowlist
    (``writable`` is the repaired list); ``reassigned`` lists the files that
    belong to another task and their owner. ``action`` is one of
    ``repair_allowlist``, ``reassign`` or ``none`` — never "re-dispatch the
    same brief".
    """
    action: str
    writable: list[str] = field(default_factory=list)
    repaired: list[str] = field(default_factory=list)
    reassigned: list[dict] = field(default_factory=list)
    reason: str = ""


def _scope_pattern(path: str) -> str:
    """The writable pattern covering a violating file: its top-level
    directory when nested, the file itself at top level."""
    head, sep, _rest = path.partition("/")
    return f"{head}/**" if sep else path


def repair_scope_only_failure(brief: dict[str, Any],
                              checks: Sequence[dict],
                              siblings: Optional[Sequence[dict]] = None,
                              ) -> ScopeRepair:
    """Repair a scope-only gate failure instead of re-dispatching the same
    brief against the same allowlist.

    Each file the scope check flagged goes one of two ways: a sibling task
    whose writable globs already cover it OWNS the file (reassignment — this
    task should not have touched it), and a file no task owns is folded into
    this task's allowlist as its top-level pattern (repair). When any file
    is repaired the returned ``writable`` differs from the brief's, so the
    next dispatch is never the same brief against the same list.
    """
    scope = _scope_entry(checks or []) or {}
    violations = [str(v) for v in (scope.get("violations") or [])]
    writable = [str(g) for g in (brief.get("writable") or [])]
    if not violations:
        return ScopeRepair(NO_ACTION, writable=list(writable),
                           reason="scope check failed without violations")
    sibs = [s for s in (siblings or []) if isinstance(s, dict)]
    new = list(writable)
    repaired: list[str] = []
    reassigned: list[dict] = []
    for f in violations:
        owner = ""
        for sib in sibs:
            sw = [str(g) for g in (sib.get("writable") or [])]
            sf = [str(g) for g in (sib.get("forbidden") or [])]
            if sw and is_writable(f, sw, sf):
                owner = str(sib.get("task_id") or sib.get("title") or "")
                break
        if owner:
            reassigned.append({"file": f, "owner": owner})
            continue
        pat = _scope_pattern(f)
        if pat not in new:
            new.append(pat)
        repaired.append(f)
    if repaired:
        action = REPAIR_ALLOWLIST
    elif reassigned:
        action = REASSIGN
    else:  # pragma: no cover - violations is non-empty above
        action = NO_ACTION
    parts = []
    if repaired:
        parts.append("allowlist repaired for: " + ", ".join(repaired))
    if reassigned:
        parts.append("reassigned: " + ", ".join(
            f"{r['file']} -> {r['owner']}" for r in reassigned))
    return ScopeRepair(action, writable=new, repaired=repaired,
                       reassigned=reassigned, reason="; ".join(parts))
