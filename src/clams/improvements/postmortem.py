"""Postmortem generation for the self-improvement pipeline.

A workflow that finished with a completed/done status already carries the
evidence of how the work went: the task rows (id, title and status), the
failure records (``tasks.error_log`` plus the append-only ``task_attempts``
history) and the files each task result changed. This module collects those
three inputs, renders them into one bounded postmortem section and hands the
text to the analyst prompt (:mod:`clams.improvements.analyzer`), so a
completed workflow with reportable data never shows the
``(no postmortem available)`` placeholder.

A merge-landing workflow adds a fourth input: its conflict-resolution task
records ``evidence.merge_resolution`` (what conflicted, how each file was
resolved, which verification commands were re-run — see
``clams.executor.runner.parse_merge_resolution``). When that evidence exists
it renders as a ``### Conflict resolution`` section in place of the bare
``### Files touched`` list, and the analyzer's feedback slot carries it
instead of the bare ``(no feedback available)`` placeholder. Workflows
without conflict evidence keep the existing fallback rendering untouched.

Read-only and stdlib-only, like the repo layer below it: nothing here writes
a domain table, and every collector degrades to an empty result on missing
or malformed evidence. :func:`generate_postmortem` returns ``''`` when the
workflow has nothing reportable - the placeholder stays the graceful fallback
in that case.

Not to be confused with :mod:`clams.postmortem` (the standalone evidence
snapshot + report job): that package reports on terminal workflows in bulk;
this module renders the per-workflow section the analyst prompt needs.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from ..db import repo_attempts, repo_tasks

#: Workflow statuses whose postmortem this module generates for.
COMPLETED_STATUSES = ("done", "completed")

#: Task statuses whose row is a failed-task record.
FAILED_TASK_STATUSES = ("failed", "blocked")

#: Attempt statuses that record a failure the task then retried ('ready') or
#: ended on ('failed'). A 'success' attempt is never a failure, even when its
#: error excerpt carries the log tail.
FAILED_ATTEMPT_STATUSES = ("failed", "ready")

#: Rendering bounds: the section is embedded in a prompt that is itself
#: capped, so every list is bounded and every free-text field is trimmed —
#: except the failure text, which is rendered verbatim (see
#: :func:`_gate_failure_text`): the gate's rejection reason is the one piece
#: of evidence the analyst must read whole, and a mid-sentence cut at either
#: end turns "why the gate said no" into a guess.
MAX_TASK_OUTCOMES = 30
MAX_FAILURES = 12
MAX_FILES = 40
MAX_TITLE_CHARS = 80
#: how many distinct failure classes the pattern summary names before
#: collapsing the tail into a "+k more" note (the list is bounded, the counts
#: are not).
MAX_PATTERN_CLASSES = 12
#: Conflict-resolution bounds: a merge-landing workflow carries one
#: resolution task, but the bounds keep a retried history or a hand-built
#: record bounded like every other section.
MAX_MERGE_RESOLUTIONS = 12
MAX_VERIFICATION_COMMANDS = 20
MAX_APPROACH_CHARS = 300


# ------------------------------------------------------------------ collectors
def _field(row: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` off a sqlite3.Row or a plain dict, tolerating a missing
    column (same contract as ``repo_tasks._field``)."""
    try:
        keys = row.keys()
    except AttributeError:
        pass
    else:
        value = row[name] if name in keys else default
        return default if value is None else value
    try:
        value = row[name]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def _tasks(conn: Any, workflow_id: str) -> list[Any]:
    """Task rows in plan order ([] when the repo layer is unavailable)."""
    try:
        return list(repo_tasks.list_tasks(conn, workflow_id))
    except (sqlite3.Error, ImportError):
        return []


def _attempts(conn: Any, task_id: str) -> list[Any]:
    """The recorded attempts of one task, oldest first ([] on any failure)."""
    if not task_id:
        return []
    try:
        return list(repo_attempts.get_attempts(conn, task_id))
    except (sqlite3.Error, ImportError):
        return []


def collect_task_outcomes(conn: Any, workflow_id: str) -> list[dict[str, str]]:
    """Per-task outcome records: task id, title and status, in plan order."""
    return [{"task_id": str(_field(row, "task_id", "")),
             "title": str(_field(row, "title", "")),
             "status": str(_field(row, "status", ""))}
            for row in _tasks(conn, workflow_id)]


def collect_failures(conn: Any, workflow_id: str) -> list[dict[str, Any]]:
    """Failures encountered, as ``{task_id, title, label, error, fclass,
    recovered}`` records.

    Two sources, without double-counting:

    * every task that ended ``failed``/``blocked`` becomes one record whose
      error is ``tasks.error_log``, falling back to the newest attempt's
      ``error_excerpt`` (a lease-expiry failure has no attempt rows); these
      carry ``fclass='task'`` and ``recovered=False``;
    * the failed/retried attempts of tasks that did NOT end failed/blocked
      (a task that failed attempt 1 and succeeded on attempt 2) become one
      record per attempt, so a recovered failure stays visible; these carry
      the attempt's normalized failure class and ``recovered=True``.

    An attempt that recorded neither an excerpt nor a class is kept (not
    dropped): its error reads ``no failure detail recorded`` so the gap is
    visible to the analyst instead of silently vanishing.

    The error text of an attempt record prefers the attempt's complete gate
    verdict as persisted in ``result_json`` (:func:`_gate_failure_text`);
    the bounded ``error_excerpt`` column is only the fallback, so a long
    gate rejection reaches the postmortem whole rather than clipped
    mid-sentence at both ends.
    """
    failures: list[dict[str, Any]] = []
    tasks = _tasks(conn, workflow_id)
    ended_bad: set[str] = set()
    for row in tasks:
        tid = str(_field(row, "task_id", ""))
        status = str(_field(row, "status", ""))
        if status not in FAILED_TASK_STATUSES:
            continue
        ended_bad.add(tid)
        error = str(_field(row, "error_log", "")).strip()
        if not error:
            error = _last_error_excerpt(conn, tid)
        failures.append({"task_id": tid,
                         "title": str(_field(row, "title", "")),
                         "label": f"task {status}",
                         "error": error,
                         "fclass": "task",
                         "recovered": False})
    for row in tasks:
        tid = str(_field(row, "task_id", ""))
        if tid in ended_bad:
            continue
        for attempt in _attempts(conn, tid):
            attempt_status = str(_field(attempt, "status", ""))
            if attempt_status not in FAILED_ATTEMPT_STATUSES:
                continue
            excerpt = str(_field(attempt, "error_excerpt", "")).strip()
            raw_class = str(_field(attempt, "failure_class", "")).strip()
            fclass = raw_class or "unclassified"
            n = _field(attempt, "attempt_no", 0)
            failures.append({"task_id": tid,
                             "title": str(_field(row, "title", "")),
                             "label": f"attempt {n}/{fclass}",
                             "error": (_gate_failure_text(attempt) or excerpt
                                       or raw_class
                                       or "no failure detail recorded"),
                             "fclass": fclass,
                             "recovered": True})
    return failures


def summarize_failures(failures: list[dict]) -> dict:
    """Roll a failures list into {total, by_class, recovered, terminal, retried_tasks}.

    by_class counts attempt-level records (fclass != "task") keyed by fclass,
    keys inserted in ascending alphabetical order. terminal = task-level count,
    recovered = attempt-level count, retried_tasks = distinct task_ids of
    attempt-level records. Pure; deterministic; no DB.
    """
    counts: dict[str, int] = {}
    recovered = 0
    terminal = 0
    retried: set[str] = set()
    for failure in failures:
        fclass = str(failure.get("fclass") or "")
        if fclass == "task":
            terminal += 1
            continue
        recovered += 1
        retried.add(str(failure.get("task_id") or ""))
        key = fclass or "unclassified"
        counts[key] = counts.get(key, 0) + 1
    return {
        "total": len(failures),
        "by_class": dict(sorted(counts.items())),
        "recovered": recovered,
        "terminal": terminal,
        "retried_tasks": len(retried),
    }


def _decoded_result(attempt: Any) -> dict:
    """The attempt's stored ``result_json`` decoded to a dict ({} when absent
    or malformed) — the executor's verbatim record of the run."""
    raw = _field(attempt, "result_json", "")
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    else:
        data = raw
    return data if isinstance(data, dict) else {}


def _gate_failure_text(attempt: Any) -> str:
    """The complete gate failure text recorded for one attempt, verbatim.

    The attempt's ``error_excerpt`` column is a bounded slice (the DB layer
    clips it on write), so reading the rejection from that column alone
    hands the postmortem a sentence cut mid-way at both ends. The gate's
    actual verdict — its rejection ``reason``, each failed check's captured
    ``output_tail``, and the ``output_artifact`` path when the command
    output was oversized and spilled — is persisted whole in the attempt's
    ``result_json``; this reads that record instead, so the full text (plus
    the link to the full attempt transcript) survives per failed attempt.

    Returns '' when the attempt carries no readable verdict text, leaving
    the caller's excerpt fallback in charge.
    """
    result = _decoded_result(attempt)
    evidence = result.get("evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    parts: list[str] = []
    reason = str(evidence.get("reason") or "").strip()
    if reason:
        parts.append(reason)
    for check in evidence.get("checks") or []:
        if not isinstance(check, dict) or check.get("ok"):
            continue
        tail = str(check.get("output_tail") or "")
        if tail.strip():
            parts.append(tail)
        artifact = str(check.get("output_artifact") or "").strip()
        if artifact:
            parts.append(f"full output: {artifact}")
    if not parts:
        log_tail = str(result.get("log_tail") or "").strip()
        if log_tail:
            parts.append(log_tail)
    return "\n".join(parts)


def _last_error_excerpt(conn: Any, task_id: str) -> str:
    """The newest non-empty failure text of a task's attempts ('').

    Prefers the attempt's complete gate verdict (``result_json``); falls
    back to the bounded ``error_excerpt`` column when no verdict text was
    recorded.
    """
    for attempt in reversed(_attempts(conn, task_id)):
        full = _gate_failure_text(attempt)
        if full:
            return full
        excerpt = str(_field(attempt, "error_excerpt", "")).strip()
        if excerpt:
            return excerpt
    return ""


def collect_changed_files(conn: Any, workflow_id: str) -> list[str]:
    """Paths modified during the workflow, deduped in first-seen order.

    Per task in plan order: the task's final ``result_json`` first, then each
    recorded attempt's ``result_json`` - a retried task can change files on
    an attempt that never became the final result.
    """
    files: list[str] = []
    seen: set[str] = set()
    for row in _tasks(conn, workflow_id):
        for raw in [_field(row, "result_json")] + [
                _field(a, "result_json") for a in
                _attempts(conn, str(_field(row, "task_id", "")))]:
            for path in _paths_from(raw):
                if path not in seen:
                    seen.add(path)
                    files.append(path)
    return files


def _paths_from(raw: Any) -> list[str]:
    """``changed_files`` out of one stored result JSON ([] when absent).

    Accepts the raw TEXT or an already-decoded mapping, and reads both
    placements the executor writes (the top-level ``changed_files`` of the
    task result and ``evidence.changed_files`` of the gate snapshot). The
    runner's last-resort payload summarizes an omitted list as
    "N files (list omitted)": that is a note, not a path, and is skipped.
    """
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return []
    else:
        data = raw
    if not isinstance(data, dict):
        return []
    evidence = data.get("evidence")
    out: list[str] = []
    for candidate in (data.get("changed_files"),
                      evidence.get("changed_files")
                      if isinstance(evidence, dict) else None):
        if not isinstance(candidate, list):
            continue
        for item in candidate:
            path = str(item or "").strip()
            if not path or "(list omitted)" in path or path in out:
                continue
            out.append(path)
    return out


def _merge_resolution_from(raw: Any) -> Optional[dict[str, Any]]:
    """The ``evidence.merge_resolution`` report inside one stored result JSON.

    Accepts the raw TEXT or an already-decoded mapping; anything absent,
    malformed or empty reads as ``None``. The shape mirrors
    ``contracts.MergeResolutionReport`` (conflicted files, per-file
    resolutions, verification commands) but is validated leniently here: a
    partial record still renders what it has instead of vanishing.
    """
    if not raw:
        return None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
    else:
        data = raw
    if not isinstance(data, dict):
        return None
    evidence = data.get("evidence")
    if not isinstance(evidence, dict):
        return None
    report = evidence.get("merge_resolution")
    if not isinstance(report, dict):
        return None
    conflicted = [str(p).strip() for p in (report.get("conflicted_files") or [])
                  if str(p or "").strip()]
    resolutions: list[dict[str, str]] = []
    for entry in (report.get("resolutions") or []):
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("file") or "").strip()
        approach = " ".join(str(entry.get("approach") or "").split())
        if path or approach:
            resolutions.append({"file": path, "approach": approach})
    commands = [str(c).strip()
                for c in (report.get("verification_commands") or [])
                if str(c or "").strip()]
    if not (conflicted or resolutions or commands):
        return None
    return {"conflicted_files": conflicted,
            "resolutions": resolutions,
            "verification_commands": commands}


def collect_merge_resolutions(conn: Any, workflow_id: str) -> list[dict[str, Any]]:
    """Conflict-resolution records reported by the workflow's tasks.

    Only a merge-landing conflict-resolution task records
    ``evidence.merge_resolution`` (the executor parses the agent's
    ``MERGE_RESOLUTION:`` line — see clams.executor.runner
    .parse_merge_resolution), so this is empty for every ordinary workflow.
    One record per task that has one, in plan order: the task's final
    ``result_json`` wins; when it carries no report, the newest attempt that
    does is used, so a retried resolution task keeps its audit trail.
    """
    out: list[dict[str, Any]] = []
    for row in _tasks(conn, workflow_id):
        tid = str(_field(row, "task_id", ""))
        report = _merge_resolution_from(_field(row, "result_json"))
        if report is None:
            for attempt in reversed(_attempts(conn, tid)):
                report = _merge_resolution_from(_field(attempt, "result_json"))
                if report is not None:
                    break
        if report is not None:
            out.append({"task_id": tid, **report})
    return out


# -------------------------------------------------------------------- rendering
def _clip(text: Any, limit: int) -> str:
    """Whitespace-collapsed, bounded free text for one rendered line."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def render_conflict_resolution(merge_resolutions: list[dict]) -> str:
    """The ``### Conflict resolution`` section ('' when there is nothing to say).

    For a merge-landing workflow this replaces the bare 'Files touched' list
    and the '(no feedback available)' placeholder with what the resolution
    task actually recorded: which files conflicted, how each was resolved,
    and which verification commands were run after resolving.
    """
    if not merge_resolutions:
        return ""
    lines = ["### Conflict resolution"]
    for rec in merge_resolutions[:MAX_MERGE_RESOLUTIONS]:
        conflicted = [str(p) for p in rec.get("conflicted_files") or []]
        line = f"- {rec.get('task_id', '')}: merge landed"
        if conflicted:
            shown = conflicted[:MAX_FILES]
            line += (f" after resolving {len(conflicted)} conflicted file(s): "
                     + ", ".join(shown))
            if len(conflicted) > MAX_FILES:
                line += f", +{len(conflicted) - MAX_FILES} more"
        lines.append(line)
        for res in rec.get("resolutions") or []:
            lines.append(f"  - {res.get('file', '')}: "
                         f"{_clip(res.get('approach', ''), MAX_APPROACH_CHARS)}")
        commands = [str(c) for c in rec.get("verification_commands") or []]
        if commands:
            shown = commands[:MAX_VERIFICATION_COMMANDS]
            text = "; ".join(shown)
            if len(commands) > MAX_VERIFICATION_COMMANDS:
                text += f" (+{len(commands) - MAX_VERIFICATION_COMMANDS} more)"
            lines.append(f"  - verification commands run after resolving: {text}")
    if len(merge_resolutions) > MAX_MERGE_RESOLUTIONS:
        lines.append(f"- showing {MAX_MERGE_RESOLUTIONS} of "
                     f"{len(merge_resolutions)} resolution(s)")
    return "\n".join(lines)


def render_postmortem(outcomes: list[dict[str, str]],
                      failures: list[dict[str, str]],
                      files: list[str],
                      merge_resolutions: Optional[list[dict]] = None) -> str:
    """Render the collected evidence into the postmortem section.

    Empty sections are omitted; a workflow with nothing reportable renders
    to ``''`` (the caller keeps its placeholder fallback). When the workflow
    carries conflict-resolution evidence it renders as the
    ``### Conflict resolution`` section in place of the bare
    ``### Files touched`` list; without it the files-touched fallback is
    rendered exactly as before.
    """
    sections: list[str] = []
    if outcomes:
        lines = ["### Task outcomes"]
        for outcome in outcomes[:MAX_TASK_OUTCOMES]:
            lines.append(
                f"- {outcome.get('task_id', '')} "
                f"\"{_clip(outcome.get('title', ''), MAX_TITLE_CHARS)}\": "
                f"{outcome.get('status', '')}")
        sections.append("\n".join(lines))
    if failures:
        pattern = summarize_failures(failures)
        plines = ["### Failure pattern summary"]
        items = list(pattern["by_class"].items())
        cls_txt = ", ".join(f"{c} x{n}" for c, n in items[:MAX_PATTERN_CLASSES])
        if len(items) > MAX_PATTERN_CLASSES:
            cls_txt += f", +{len(items) - MAX_PATTERN_CLASSES} more"
        plines.append(f"- {pattern['total']} failure(s): {cls_txt}"
                      if cls_txt else f"- {pattern['total']} failure(s)")
        plines.append(f"- {pattern['recovered']} attempt failure(s) across "
                      f"{pattern['retried_tasks']} task(s) recovered; "
                      f"{pattern['terminal']} task(s) ended failed/blocked")
        if len(failures) > MAX_FAILURES:
            plines.append(f"- showing {MAX_FAILURES} of {len(failures)} "
                          f"failures (list capped at {MAX_FAILURES})")
        sections.append("\n".join(plines))
        lines = ["### Failures encountered"]
        for failure in failures[:MAX_FAILURES]:
            line = (f"- {failure.get('task_id', '')} "
                    f"\"{_clip(failure.get('title', ''), MAX_TITLE_CHARS)}\"")
            label = str(failure.get("label", "") or "")
            if label:
                line += f" [{label}]"
            # the gate failure text is rendered verbatim: no length clip, no
            # trailing ellipsis, no whitespace collapse — the rejection
            # reason is the evidence, and a clipped sentence is not
            error = str(failure.get("error", "") or "")
            if error:
                line += f": {error}"
            lines.append(line)
        sections.append("\n".join(lines))
    conflict = render_conflict_resolution(merge_resolutions or [])
    if conflict:
        sections.append(conflict)
    elif files:
        lines = ["### Files touched"]
        lines.extend(f"- {path}" for path in files[:MAX_FILES])
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def generate_postmortem(conn: Any, workflow_id: str) -> str:
    """The postmortem section for one workflow ('' when nothing is reportable).

    Collects the per-task outcomes, the failures encountered, the files
    touched and any conflict-resolution evidence, then renders them.
    Read-only end to end.
    """
    outcomes = collect_task_outcomes(conn, workflow_id)
    failures = collect_failures(conn, workflow_id)
    files = collect_changed_files(conn, workflow_id)
    merge_resolutions = collect_merge_resolutions(conn, workflow_id)
    return render_postmortem(outcomes, failures, files, merge_resolutions)