"""Contention-aware scheduling: serialize a plan's tasks against in-flight work.

The planner used to schedule a plan's tasks without ever asking what other
workflows were already touching: two workflows planned at the same time could
dispatch tasks that edit the same file concurrently, and the second one's
gate would trip over the first one's uncommitted tree. The file-contention
store (``clams.db.repo_contention``) answers "who is touching what right
now"; this module is the planner side of that contract: before a plan's
tasks are scheduled, each task's target-file set is compared against
:func:`clams.db.repo_contention.in_flight_file_sets`. On overlap the task is
**serialized** — ordered after the in-flight holder instead of running
concurrently with it — and a contention warning is emitted into the plan
output (the stored plan JSON and the workflow's event trail).

Two overlap triggers, per task file vs holder path:

* **direct overlap** — the same path, a glob on either side matching the
  other, or a directory-prefix relation (``src/clams/db/`` vs
  ``src/clams/db/repo_tasks.py``);
* **high-contention family** — both paths match the same pattern in
  :data:`HIGH_CONTENTION_PATHS`. Shared modules are where independent
  features collide even when they name different files: a task that declares
  ``src/clams/db/repo_tasks.py`` contends with an in-flight workflow that
  touched ``src/clams/db/repo_contention.py``, because both funnel through
  the ``src/clams/db/repo_*.py`` family. This is what lets the planner
  serialize on the *module path* alone, which is all that is known at
  planning time.

Serialization is expressed in the plan's own ordering: contending tasks move
after the non-contending ones (the in-flight holder is represented in the
schedule as a wave-0 barrier, so "after the holder" is literal in the
schedule order), each moved task chains ``depends_on`` its predecessor so
the ladder is serial, and ``depends_on`` references are remapped so the
DAG's "earlier tasks only" invariant (``contracts.validate_plan``) survives
the move. A contending task that other tasks depend on drags its transitive
dependents along in the same move — an edge may never point backwards, so
the dependent work travels with the task it waits on.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

from ..db import repo_contention

#: Paths every feature seems to funnel through. A task file and an in-flight
#: holder path that match the SAME pattern here contend even when the exact
#: paths differ — at planning time only the module path is known, and two
#: tasks editing different members of one shared family collide on it in
#: practice (imports, exports, migration touchpoints).
HIGH_CONTENTION_PATHS: tuple[str, ...] = (
    "package.json",
    "src/clams/db/repo_*.py",
    "src/clams/executor/runner.py",
)

#: Overlap reason labels, stable strings so warnings and tests can name the
#: trigger that fired.
REASON_EXACT = "exact path"
REASON_GLOB = "glob match"
REASON_PREFIX = "directory prefix"
REASON_HIGH_CONTENTION = "high-contention path"


def normalize_path(path: Any) -> str:
    """Repo-relative, slash-normalized, ``./``-stripped path for comparison."""
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


def _match_one(pattern: str, path: str) -> bool:
    """One pattern against one normalized path: glob either way, or a literal
    directory-prefix relation in either direction."""
    if not pattern or not path:
        return False
    if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(pattern, path):
        return True
    return path.startswith(pattern + "/") or pattern.startswith(path + "/")


def is_high_contention(path: Any) -> bool:
    """True when *path* belongs to a :data:`HIGH_CONTENTION_PATHS` family."""
    p = normalize_path(path)
    return any(_match_one(normalize_path(pat), p)
               for pat in HIGH_CONTENTION_PATHS)


def high_contention_pattern(path: Any) -> Optional[str]:
    """The first :data:`HIGH_CONTENTION_PATHS` pattern *path* matches."""
    p = normalize_path(path)
    for pat in HIGH_CONTENTION_PATHS:
        if _match_one(normalize_path(pat), p):
            return pat
    return None


def overlap_reason(task_file: Any, holder_path: Any) -> Optional[str]:
    """Why *task_file* and *holder_path* contend, or ``None`` if they don't.

    Direct overlap (exact / glob either side / directory prefix) always
    counts. Otherwise the pair counts only when BOTH sides match the same
    high-contention pattern — the family trigger that serializes features
    funneling through one shared module.
    """
    t, h = normalize_path(task_file), normalize_path(holder_path)
    if not t or not h:
        return None
    if t == h:
        return REASON_EXACT
    if fnmatch.fnmatch(h, t) or fnmatch.fnmatch(t, h):
        return REASON_GLOB
    if h.startswith(t + "/") or t.startswith(h + "/"):
        return REASON_PREFIX
    tp, hp = high_contention_pattern(t), high_contention_pattern(h)
    if tp is not None and tp == hp:
        return f"{REASON_HIGH_CONTENTION} ({tp})"
    return None


def target_files(task: Mapping[str, Any]) -> list[str]:
    """The task's target-file set: explicit ``target_files`` if present,
    else its declared ``writable`` globs (what the task will touch)."""
    raw = task.get("target_files")
    if raw is None:
        raw = task.get("writable") or []
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    for f in raw:
        p = normalize_path(f)
        if p and p not in out:
            out.append(p)
    return out


@dataclass
class ContentionHit:
    """One task contending with one in-flight holder workflow."""
    workflow_id: str
    paths: list[str]                       # holder paths that overlapped
    details: list[tuple[str, str, str]]    # (task file, holder path, reason)


def contention_hits(files: Iterable[str],
                    in_flight_sets: Mapping[str, Iterable[str]],
                    *, exclude_workflow: Optional[str] = None,
                    ) -> list[ContentionHit]:
    """In-flight workflows whose recorded files overlap *files*.

    *exclude_workflow* skips the planning workflow itself: a workflow's own
    recorded touches are not contention against itself. Holders come back in
    sorted workflow-id order for deterministic warnings.
    """
    files = [f for f in (normalize_path(x) for x in files) if f]
    hits: list[ContentionHit] = []
    for wf in sorted(in_flight_sets):
        if exclude_workflow is not None and wf == exclude_workflow:
            continue
        details: list[tuple[str, str, str]] = []
        for t in files:
            for h in sorted(normalize_path(p) for p in in_flight_sets[wf]):
                reason = overlap_reason(t, h)
                if reason:
                    details.append((t, h, reason))
        if details:
            paths = sorted({h for _, h, _ in details})
            hits.append(ContentionHit(wf, paths, details))
    return hits


@dataclass
class ScheduleResult:
    """Output of :func:`schedule`.

    ``entries`` is the schedule order: in-flight holder barriers (wave 0,
    already running) and the plan's tasks, each with its wave. A contending
    task lands in a wave after its holder's barrier — serialized, not
    concurrent. ``tasks`` is the plan's task list in scheduled order
    (``depends_on`` remapped, chain edges added on moved tasks); it is the
    input list unchanged when nothing contends. ``warnings`` is one line per
    (task, holder) contention pair.
    """
    entries: list[dict[str, Any]] = field(default_factory=list)
    tasks: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _dependents(tasks: Sequence[Mapping[str, Any]]) -> dict[int, set[int]]:
    """1-based position -> positions that declare a depends_on edge to it."""
    out: dict[int, set[int]] = {}
    for i, t in enumerate(tasks, start=1):
        for dep in (t.get("depends_on") or []):
            try:
                out.setdefault(int(dep), set()).add(i)
            except (TypeError, ValueError):
                continue
    return out


def _transitive_dependents(pos: int, dependents: dict[int, set[int]],
                           into: set[int]) -> None:
    """Add *pos* and everything (transitively) depending on it to *into*.

    A contending task cannot move past a task that depends on it without
    inverting the edge, so the whole dependent closure moves with it.
    """
    stack = [pos]
    while stack:
        p = stack.pop()
        if p in into:
            continue
        into.add(p)
        stack.extend(dependents.get(p, ()))


def schedule(tasks: Sequence[Mapping[str, Any]],
             in_flight_sets: Mapping[str, Iterable[str]],
             *, exclude_workflow: Optional[str] = None) -> ScheduleResult:
    """Order *tasks* against the in-flight file sets, serializing overlaps.

    Each task's target-file set (see :func:`target_files`) is compared
    against every in-flight holder's recorded paths. Non-contending tasks
    keep their input order and run concurrently (wave 0, alongside the
    holders). A contending task is flagged with a warning and serialized:
    moved after the wave-0 work (behind its holder's barrier) together with
    its transitive dependents, chained by ``depends_on`` so the ladder is
    serial, with all ``depends_on`` references remapped to the new positions.
    """
    tasks = [dict(t) for t in tasks]
    hits_by_pos: dict[int, list[ContentionHit]] = {}
    for i, t in enumerate(tasks, start=1):
        hits = contention_hits(target_files(t), in_flight_sets,
                               exclude_workflow=exclude_workflow)
        if hits:
            hits_by_pos[i] = hits

    result = ScheduleResult(tasks=[dict(t) for t in tasks])
    if not hits_by_pos:
        # nothing contends: the schedule is the input order, wave 0, no
        # barriers, no warnings — "scheduled unchanged".
        result.entries = [{"kind": "task", "title": t.get("title"),
                           "wave": 0, "serialized_after": [], "warning": None,
                           "task": dict(t)}
                          for t in tasks]
        return result

    dependents = _dependents(tasks)
    move: set[int] = set()
    for pos in hits_by_pos:
        _transitive_dependents(pos, dependents, move)

    front = [i for i in range(1, len(tasks) + 1) if i not in move]
    back = [i for i in range(1, len(tasks) + 1) if i in move]
    order = front + back
    remap = {old: new for new, old in enumerate(order, start=1)}

    # holder barriers, in first-encounter order across the input task order
    holder_order: list[str] = []
    for i in sorted(hits_by_pos):
        for hit in hits_by_pos[i]:
            if hit.workflow_id not in holder_order:
                holder_order.append(hit.workflow_id)
    in_flight_paths = {wf: sorted(normalize_path(p)
                                  for p in in_flight_sets.get(wf, ()))
                       for wf in holder_order}

    scheduled: list[dict[str, Any]] = []
    out_tasks: list[dict[str, Any]] = []
    prev_new: Optional[int] = None
    for old in order:
        t = dict(tasks[old - 1])
        t["depends_on"] = [remap[int(d)] for d in (t.get("depends_on") or [])
                           if str(d).strip()]
        hits = hits_by_pos.get(old, [])
        wave = 1 if old in move else 0
        if old in move:
            # serialize: chain behind the task that now precedes this one so
            # the contending tail runs strictly after the wave-0 work
            if prev_new is not None and prev_new not in t["depends_on"]:
                t["depends_on"].append(prev_new)
                t["depends_on"].sort()
        prev_new = remap[old]
        warnings = [_warning_text(t, hit) for hit in hits]
        for w in warnings:
            result.warnings.append(w)
        entry_warning = "; ".join(warnings) if warnings else None
        scheduled.append({
            "kind": "task", "title": t.get("title"), "wave": wave,
            "serialized_after": [h.workflow_id for h in hits],
            "warning": entry_warning, "task": t})
        out_tasks.append(t)

    result.entries = [{"kind": "in_flight", "workflow_id": wf, "wave": 0,
                       "paths": in_flight_paths[wf]}
                      for wf in holder_order] + scheduled
    result.tasks = out_tasks
    return result


def _warning_text(task: Mapping[str, Any], hit: ContentionHit) -> str:
    reasons = sorted({r for _, _, r in hit.details})
    return (f"contention: task {str(task.get('title') or '')!r} targets "
            f"{', '.join(sorted({t for t, _, _ in hit.details}))} which "
            f"in-flight workflow {hit.workflow_id!r} is also touching "
            f"({', '.join(hit.paths)}) via {' + '.join(reasons)}; "
            f"serialized after {hit.workflow_id!r}")


def plan_schedule(conn, tasks: Sequence[Mapping[str, Any]],
                  *, exclude_workflow: Optional[str] = None) -> ScheduleResult:
    """:func:`schedule` against the live contention store on *conn*."""
    return schedule(tasks, repo_contention.in_flight_file_sets(conn),
                    exclude_workflow=exclude_workflow)
