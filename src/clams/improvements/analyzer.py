"""Self-improvement analysis of a terminated workflow.

A workflow that has reached a terminal state already knows something about how
the work went: ``clams.postmortem`` writes the report and Claudio collects
feedback along the way. This module turns those two inputs into improvement
proposals with exactly one consolidated request per workflow:

1. gather the postmortem output and the collected feedback - for a workflow
   that finished with a completed/done status and no postmortem report, the
   section is generated from the workflow's own records (per-task outcomes,
   failures encountered, files touched) by :mod:`clams.improvements.postmortem`,
   so the '(no postmortem available)' placeholder only survives for a
   completed workflow with nothing reportable; and when BOTH are still
   absent, fall back to an evidence bundle built from the workflow's own
   transcript data (task-level results, tool activity, final diff summary)
   so proposals stay grounded in execution evidence instead of the goal
   text alone,
2. send them to Claudio in a single chat request through the existing
   :class:`clams.claudio_client.ClaudioClient`,
3. validate each returned proposal (``target`` must be ``clams`` or
   ``claudio``, ``kind`` must be ``enhancement`` or ``bugfix``, and both
   ``title`` and ``detail`` must be non-empty),
4. persist the survivors through the improvements repository, skipping
   malformed entries and anything already stored for the same target+title.

Everything here is deliberately best-effort. Analysis is a side effect of a
workflow that has already finished, so a missing postmortem module, an
unreachable Claudio or an absent improvements repository must never change a
workflow's outcome: failures are recorded on :class:`AnalysisResult` and
logged, never raised to the planner.

The upstream modules this depends on (``clams.postmortem``, the improvements
repository and the feedback collector) are resolved lazily at call time and
each dependency can be injected, which is also how the unit tests run this
without a network or the ``improvement_proposals`` table.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .postmortem import COMPLETED_STATUSES

log = logging.getLogger("clams.improvements")

#: The only proposal targets we accept (mirrors the schema CHECK on
#: ``improvement_proposals.target``).
VALID_TARGETS: tuple[str, ...] = ("clams", "claudio")

#: The only proposal kinds we accept (mirrors the schema CHECK on
#: ``improvement_proposals.kind``).
VALID_KINDS: tuple[str, ...] = ("enhancement", "bugfix")

#: Recorded as ``source`` on every proposal this analyzer raises.
SOURCE = "workflow-postmortem"

#: Bound the single analysis request so a slow agent can never hold the
#: planner open indefinitely. The effective value comes from the editable
#: setting ``improvements_analysis_timeout_s`` (see :func:`analysis_timeout_s`);
#: this constant is only the fallback when neither is available.
ANALYSIS_TIMEOUT_S = 120.0


def analysis_timeout_s(settings: Any = None, conn: Any = None) -> float:
    """The effective analysis request timeout, in seconds.

    Resolution order: the runtime override persisted by ``settings_patch``
    (read from ``runtime_state.settings_overrides`` when a *conn* is given —
    the API process keeps its boot-time Settings object, so a timeout
    changed in the configuration UI only reaches it through the store), then
    the ``improvements_analysis_timeout_s`` attribute of *settings* (the
    planner applies overrides onto its own object each cycle), and finally
    :data:`ANALYSIS_TIMEOUT_S`. Non-positive or unparseable values fall back.
    """
    value = getattr(settings, "improvements_analysis_timeout_s", None)
    if conn is not None:
        try:
            from ..db.conn import get_runtime_state
            overrides = json.loads(
                get_runtime_state(conn, "settings_overrides") or "{}")
            if "improvements_analysis_timeout_s" in overrides:
                value = overrides["improvements_analysis_timeout_s"]
        except Exception:  # noqa: BLE001 - a broken override must not stop a pass
            pass
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return ANALYSIS_TIMEOUT_S
    return seconds if seconds > 0 else ANALYSIS_TIMEOUT_S

#: Module-level injection points. ``None`` means "resolve the production
#: default at call time"; tests assign stubs here (or pass the equivalent
#: keyword arguments to :func:`analyze_workflow`).
client_factory: Optional[Callable[[Any], Any]] = None
store: Optional[Any] = None
postmortem_provider: Optional[Callable[[Any, str], str]] = None
feedback_provider: Optional[Callable[[Any, str], str]] = None
#: Overrides the records-derived postmortem built for a completed workflow
#: that has no report of its own (same injection convention as above).
postmortem_generator: Optional[Callable[[Any, str], str]] = None

#: Entry points tried on ``clams.postmortem``, in order. The report module is
#: owned by a different task, so its renderer's name is not pinned here.
_POSTMORTEM_ENTRYPOINTS = (
    "build_report", "render_report", "report_for_workflow", "generate_report",
    "render_postmortem", "postmortem_for", "build_postmortem", "render",
)

#: ``(module, (function names))`` tried for the feedback Claudio collected.
_FEEDBACK_SOURCES = (
    ("clams.db.repo_feedback", ("list_for_workflow", "list_feedback", "list")),
    ("clams.postmortem", ("collect_feedback", "feedback_for_workflow", "list_feedback")),
    ("clams.planner.github_feedback", ("collect_feedback", "list_for_workflow", "feedback_text")),
)


@dataclass
class AnalysisResult:
    """What one analysis pass did. Never raises; inspect ``error`` instead."""

    workflow_id: str
    proposals: list[dict[str, str]] = field(default_factory=list)
    created_ids: list[str] = field(default_factory=list)
    skipped_invalid: int = 0
    skipped_duplicate: int = 0
    error: str = ""

    @property
    def created(self) -> list[str]:
        return list(self.created_ids)

    def __bool__(self) -> bool:
        return not self.error


def normalize_title(title: Any) -> str:
    """Whitespace-collapsed, case-folded title used as a dedupe key."""
    return " ".join(str(title or "").split()).casefold()


def fingerprint_for(target: str, title: str) -> str:
    """Stable identity of a proposal: one observation, one row."""
    seed = f"{str(target).strip().casefold()}|{normalize_title(title)}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()


def _row_get(row: Any, key: str, default: Any = "") -> Any:
    """Read ``key`` off a sqlite Row, a mapping, or an object."""
    if row is None:
        return default
    if isinstance(row, dict):
        value = row.get(key, default)
    else:
        try:
            value = row[key]
        except (KeyError, IndexError, TypeError):
            value = getattr(row, key, default)
    return default if value is None else value


# --------------------------------------------------------------- dependencies
def resolve_store(explicit: Any = None) -> Any:
    """The improvements repository, or ``None`` when it is not installed.

    Binds to the one canonical repository, ``clams.db.repo_improvements``
    (``migrations/024_improvement_proposals.sql`` owns its table). It used to
    try a list of candidate module names and take the first that imported, which
    silently bound to whichever copy of the queue was importable.
    """
    if explicit is not None:
        return explicit
    if store is not None:
        return store
    try:
        return importlib.import_module("clams.db.repo_improvements")
    except ImportError:
        return None


def resolve_client(settings: Any, explicit: Any = None) -> Any:
    """One Claudio client for the analysis request (planner agent by default)."""
    if explicit is not None:
        return explicit
    if client_factory is not None:
        return client_factory(settings)
    from ..claudio_client import ClaudioClient

    url = str(getattr(settings, "claudio_planner_url", "") or "")
    if not url:
        return None
    token = str(getattr(settings, "claudio_planner_token", "") or "")
    return ClaudioClient(url, token, timeout=analysis_timeout_s(settings))


def _try_call(fn: Callable, conn: Any, workflow_id: str) -> Any:
    """Call ``fn`` with the first argument shape it accepts."""
    for args, kwargs in (
        ((conn, workflow_id), {}),
        ((workflow_id,), {}),
        ((), {"conn": conn, "workflow_id": workflow_id}),
        ((), {"workflow_id": workflow_id}),
    ):
        try:
            return fn(*args, **kwargs)
        except TypeError:
            continue
    return None


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, indent=2, default=str, sort_keys=True)
    return str(value).strip()


def gather_postmortem(conn: Any, workflow_id: str,
                      provider: Optional[Callable[[Any, str], str]] = None) -> str:
    """The postmortem Clams already wrote for this workflow ('' when absent)."""
    if provider is None:
        provider = postmortem_provider
    if provider is not None:
        try:
            return _coerce_text(provider(conn, workflow_id))
        except Exception as exc:  # a broken report must not sink the analysis
            log.warning("postmortem provider failed for %s: %s", workflow_id, exc)
            return ""
    try:
        module = importlib.import_module("clams.postmortem")
    except ImportError:
        return ""
    for name in _POSTMORTEM_ENTRYPOINTS:
        fn = getattr(module, name, None)
        if not callable(fn):
            continue
        try:
            text = _coerce_text(_try_call(fn, conn, workflow_id))
        except Exception as exc:
            log.debug("postmortem %s failed for %s: %s", name, workflow_id, exc)
            continue
        if text:
            return text
    return ""


def gather_feedback(conn: Any, workflow_id: str,
                    provider: Optional[Callable[[Any, str], str]] = None) -> str:
    """The feedback Claudio collected for this workflow ('' when absent)."""
    if provider is None:
        provider = feedback_provider
    if provider is not None:
        try:
            return _coerce_text(provider(conn, workflow_id))
        except Exception as exc:
            log.warning("feedback provider failed for %s: %s", workflow_id, exc)
            return ""
    for module_name, names in _FEEDBACK_SOURCES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        for name in names:
            fn = getattr(module, name, None)
            if not callable(fn):
                continue
            try:
                text = _coerce_text(_try_call(fn, conn, workflow_id))
            except Exception as exc:
                log.debug("feedback %s.%s failed for %s: %s",
                          module_name, name, workflow_id, exc)
                continue
            if text:
                return text
    return ""


def _is_completed_workflow(workflow: Any) -> bool:
    """True for a workflow that finished with a completed/done status."""
    status = str(_row_get(workflow, "status", "") or "").strip().casefold()
    return status in COMPLETED_STATUSES


def generated_postmortem(conn: Any, workflow_id: str) -> str:
    """The postmortem section generated from the workflow's own records.

    Best-effort, like every other input here: the records-derived section
    (:mod:`clams.improvements.postmortem`) yields ``''`` when a workflow has
    nothing reportable, and a generator that raises is logged and yields
    ``''`` too - the analyst prompt keeps its ``(no postmortem available)``
    fallback rather than the analysis being lost.
    """
    if postmortem_generator is not None:
        generate = postmortem_generator
    else:
        from .postmortem import generate_postmortem
        generate = generate_postmortem
    try:
        return _coerce_text(generate(conn, workflow_id))
    except Exception as exc:
        log.warning("generated postmortem failed for %s: %s", workflow_id, exc)
        return ""


def conflict_resolution_feedback(conn: Any, workflow_id: str) -> str:
    """The workflow's conflict-resolution evidence for the feedback slot.

    A merge-landing workflow collects no feedback of its own; what it does
    record is how the conflicted merge was resolved — the task evidence
    under ``evidence.merge_resolution`` (what conflicted, how each file was
    resolved, which verification commands were re-run). Rendered here it
    replaces the bare ``(no feedback available)`` placeholder for these
    workflows. Best-effort like every other input here: a workflow without
    that evidence — or a collector that raises — yields ``''`` and the
    existing fallback rendering stays untouched.
    """
    try:
        from .postmortem import (collect_merge_resolutions,
                                 render_conflict_resolution)
        return _coerce_text(render_conflict_resolution(
            collect_merge_resolutions(conn, workflow_id)))
    except Exception as exc:
        log.warning("conflict-resolution feedback failed for %s: %s",
                    workflow_id, exc)
        return ""


# ------------------------------------------------- transcript fallback evidence
#: The sections of the fallback evidence bundle (see
#: :func:`build_transcript_evidence`), used only when both the postmortem and
#: the collected feedback are absent.
TRANSCRIPT_SECTIONS = ("task-results", "tool-activity", "diff-summary")

#: Caps that keep one fallback bundle (and the prompt it lands in) bounded.
MAX_TOOL_ACTIVITY = 40
MAX_CHANGED_FILES = 100


def _result_of(row: Any) -> dict[str, Any]:
    """The ``result_json`` payload of a task row (``{}`` when absent/broken)."""
    raw = _row_get(row, "result_json", "")
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _append_tool_activity(bundle: dict[str, Any], task_id: str,
                          checks: Any, *, ok_default: bool = True) -> None:
    """Record the commands/tool calls a task ran, with their results."""
    activity = bundle["tool-activity"]
    if not isinstance(checks, list):
        return
    for check in checks:
        if len(activity) >= MAX_TOOL_ACTIVITY:
            return
        if not isinstance(check, dict):
            continue
        cmd = str(check.get("cmd") or "").strip()
        if not cmd:
            continue
        tail_lines = [ln for ln in str(check.get("output_tail")
                                       or check.get("tail") or "").splitlines()
                      if ln.strip()]
        activity.append({
            "task_id": task_id,
            "cmd": cmd[:200],
            "exit": check.get("exit", check.get("detail", "?")),
            "ok": bool(check.get("ok", ok_default)),
            "tail": tail_lines[-1][:200] if tail_lines else "",
        })


def build_transcript_evidence(conn: Any, workflow_id: str) -> dict[str, Any]:
    """Fallback evidence bundle from the workflow's own transcript data.

    Built only when the postmortem and the feedback are both absent, so the
    analyst still sees what actually happened. Three sections
    (:data:`TRANSCRIPT_SECTIONS`), all derived from rows the planner itself
    wrote:

    * ``task-results``: per-task title, status and outcome,
    * ``tool-activity``: commands/tool calls recorded during execution (the
      evidence-gate ``run:`` checks with their exit codes and output tails,
      plus the failed-check record of every attempt),
    * ``diff-summary``: the changed files and a diffstat over the workflow.

    Best-effort: a missing table or a malformed payload yields an empty
    section, never an exception.
    """
    from ..db import repo_tasks

    bundle: dict[str, Any] = {
        "workflow_id": workflow_id,
        "task-results": [],
        "tool-activity": [],
        "diff-summary": {"changed_files": [], "commits": [],
                         "file_count": 0, "diffstat": ""},
    }
    changed: list[str] = []
    commits: list[str] = []
    try:
        rows = repo_tasks.list_tasks(conn, workflow_id)
    except Exception as exc:  # a broken schema must not sink the analysis
        log.warning("transcript evidence: cannot list tasks for %s: %s",
                    workflow_id, exc)
        return bundle

    for row in rows:
        task_id = str(_row_get(row, "task_id", ""))
        status = str(_row_get(row, "status", ""))
        result = _result_of(row)
        bundle["task-results"].append({
            "task_id": task_id,
            "title": str(_row_get(row, "title", "")).strip(),
            "status": status,
            "attempt": _row_get(row, "attempt", 0),
            "outcome": str(result.get("outcome") or status),
            "error": str(_row_get(row, "error_log", "")).strip()[:500],
        })
        evidence = result.get("evidence")
        _append_tool_activity(bundle, task_id,
                              evidence.get("checks") if isinstance(evidence, dict) else None)
        for files in (result.get("changed_files"),
                      evidence.get("changed_files") if isinstance(evidence, dict) else None):
            if not isinstance(files, list):
                continue
            for f in files:
                f = str(f)
                if f and f not in changed and len(changed) < MAX_CHANGED_FILES:
                    changed.append(f)
        commit = str(result.get("commit_sha")
                     or _row_get(row, "commit_sha", "")).strip()
        if commit and commit not in commits:
            commits.append(commit)
        # per-attempt failed checks: the result payload only survives while
        # the row does; task_attempts is the append-only record of every run
        try:
            from ..db import repo_attempts
            attempts = repo_attempts.get_attempts(conn, task_id)
        except Exception:  # table absent on an old schema: fine, skip
            attempts = []
        for att in attempts:
            try:
                checks = json.loads(att["checks_json"] or "[]")
            except (ValueError, TypeError, KeyError, IndexError):
                checks = []
            _append_tool_activity(bundle, task_id, checks, ok_default=False)

    diff = bundle["diff-summary"]
    diff["changed_files"] = changed
    diff["file_count"] = len(changed)
    diff["commits"] = commits
    diff["diffstat"] = (f"{len(changed)} file(s) changed across "
                        f"{len(commits)} commit(s)")
    return bundle


def render_transcript_evidence(bundle: dict[str, Any]) -> str:
    """The markdown rendering of a bundle, for the analyst prompt."""
    lines: list[str] = []

    lines.append("### task-results")
    task_results = bundle.get("task-results") or []
    if task_results:
        for t in task_results:
            line = (f"- {t.get('task_id') or '(no id)'} "
                    f"\"{t.get('title', '')}\" — status: {t.get('status', '')}, "
                    f"outcome: {t.get('outcome', '')}, "
                    f"attempt: {t.get('attempt', 0)}")
            if t.get("error"):
                line += f"; error: {t['error']}"
            lines.append(line)
    else:
        lines.append("- (no task results recorded)")

    lines.append("")
    lines.append("### tool-activity")
    activity = bundle.get("tool-activity") or []
    if activity:
        for a in activity:
            line = (f"- [{a.get('task_id', '')}] `{a.get('cmd', '')}` "
                    f"-> exit {a.get('exit', '?')}"
                    + ("" if a.get("ok") else " (failed)"))
            if a.get("tail"):
                line += f" | {a['tail']}"
            lines.append(line)
    else:
        lines.append("- (no tool activity recorded)")

    lines.append("")
    lines.append("### diff-summary")
    diff = bundle.get("diff-summary") or {}
    files = diff.get("changed_files") or []
    if files:
        lines.append(f"- changed files ({diff.get('file_count', len(files))}): "
                     + ", ".join(files))
    else:
        lines.append("- changed files: (none recorded)")
    commits = diff.get("commits") or []
    if commits:
        lines.append("- commits: " + ", ".join(commits))
    lines.append(f"- diffstat: {diff.get('diffstat', '')}")
    return "\n".join(lines)


def transcript_evidence_text(conn: Any, workflow_id: str) -> str:
    """The rendered fallback bundle (``''`` on any failure — best-effort)."""
    try:
        return render_transcript_evidence(build_transcript_evidence(conn,
                                                                    workflow_id))
    except Exception as exc:
        log.warning("transcript evidence failed for %s: %s", workflow_id, exc)
        return ""


# ------------------------------------------------------- prompt / parse / validate
#: The single consolidated request. One call, one JSON answer.
PROMPT_TEMPLATE = """\
You are Clams' self-improvement analyst. A workflow has finished and you must
propose the improvements it argues for.

## Workflow
- id: {workflow_id}
- goal: {goal}
- final status: {status}

## Postmortem report
{postmortem}

## Feedback collected by Claudio
{feedback}
{evidence_block}
## Task
Propose at most 5 concrete improvements that follow from the evidence above.
Reply with ONLY a JSON array (no prose, no code fence) of objects shaped:
[
  {{"target": "clams" | "claudio",
    "kind": "enhancement" | "bugfix",
    "title": "<short imperative, <= 120 chars>",
    "detail": "<what to change and why, citing the evidence>"}}
]
Rules: "target" is the codebase that must change (clams = this orchestrator,
claudio = the agent runtime). "kind" is bugfix when something misbehaved and
enhancement when it is simply missing. Only propose what the evidence supports;
return [] if there is nothing to propose.
"""


def build_prompt(workflow: Any, postmortem_text: str, feedback_text: str,
                 evidence_text: str = "") -> str:
    """The one consolidated analysis request for a terminated workflow.

    ``evidence_text`` is the rendered transcript fallback bundle; it is only
    non-empty when both the postmortem and the feedback are absent (see
    :func:`analyze_workflow`), so a prompt with real evidence never mixes in
    the fallback.
    """
    evidence_block = ""
    text = (evidence_text or "").strip()
    if text:
        evidence_block = ("\n## Execution evidence (workflow transcript)\n"
                          + text[:12000] + "\n")
    return PROMPT_TEMPLATE.format(
        workflow_id=_row_get(workflow, "workflow_id", "") or "",
        goal=str(_row_get(workflow, "goal", "") or "(unknown)")[:2000],
        status=_row_get(workflow, "status", "") or "",
        postmortem=(postmortem_text or "(no postmortem available)")[:12000],
        feedback=(feedback_text or "(no feedback available)")[:8000],
        evidence_block=evidence_block,
    )


def _json_candidates(raw: str) -> list[str]:
    """Substrings of ``raw`` that could be the JSON payload."""
    text = raw.strip()
    candidates = [text]
    # strip a ```json fence if the agent wrapped its answer
    for match in re.finditer(r"```(?:json)?\s*(.+?)```", text, re.DOTALL):
        candidates.append(match.group(1).strip())
    # first balanced array / object
    for opener, closer in (("[", "]"), ("{", "}")):
        start = text.find(opener)
        if start == -1:
            continue
        depth = 0
        for idx in range(start, len(text)):
            ch = text[idx]
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    candidates.append(text[start:idx + 1])
                    break
    return candidates


def parse_proposals(raw: Any) -> list[Any]:
    """Extract the proposal list from the agent's answer ([] when unparsable)."""
    if isinstance(raw, list):
        return list(raw)
    text = raw if isinstance(raw, str) else str(raw or "")
    for candidate in _json_candidates(text):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("proposals", "improvements", "items", "data"):
                inner = data.get(key)
                if isinstance(inner, list):
                    return inner
    return []


def validate_proposal(item: Any) -> Optional[dict[str, str]]:
    """Normalise one proposal, or ``None`` when it is malformed.

    Accepted only when ``target`` is clams|claudio, ``kind`` is
    enhancement|bugfix and both ``title`` and ``detail`` are non-empty.
    """
    if not isinstance(item, dict):
        return None
    target = str(_row_get(item, "target", "")).strip().casefold()
    kind = str(_row_get(item, "kind", "")).strip().casefold()
    title = " ".join(str(_row_get(item, "title", "")).split())
    detail = " ".join(str(_row_get(item, "detail", "")).split())
    if target not in VALID_TARGETS or kind not in VALID_KINDS:
        return None
    if not title or not detail:
        return None
    return {"target": target, "kind": kind, "title": title[:500],
            "detail": detail[:4000]}


# ------------------------------------------------------------------ persistence
def _insert(store_obj: Any, conn: Any, workflow_id: str,
            prop: dict[str, str]) -> Optional[str]:
    """Insert one proposal through the repository, returning its id (or None).

    Supports the ``insert_proposal(conn, title, kind, target, source,
    fingerprint, ...)`` shape used by this codebase's proposal repositories and
    a plain all-keyword ``insert``/``create_proposal`` fallback.
    """
    fingerprint = fingerprint_for(prop["target"], prop["title"])
    evidence = [{"source": SOURCE, "workflow_id": workflow_id,
                 "detail": prop["detail"]}]
    fn = (getattr(store_obj, "insert_proposal", None)
          or getattr(store_obj, "insert", None)
          or getattr(store_obj, "create_proposal", None))
    if fn is None:
        raise AttributeError("improvements store exposes no insert_proposal")
    try:
        return fn(conn, prop["title"], prop["kind"], prop["target"], SOURCE,
                  fingerprint, workflow_id=workflow_id, detail=prop["detail"],
                  evidence=evidence)
    except TypeError as exc:
        if "argument" not in str(exc).lower():
            raise
    return fn(conn=conn, workflow_id=workflow_id, source=SOURCE,
              target=prop["target"], kind=prop["kind"], title=prop["title"],
              detail=prop["detail"], fingerprint=fingerprint, evidence=evidence)


def existing_keys(store_obj: Any, conn: Any) -> set[tuple[str, str]]:
    """``(target, normalised title)`` pairs already stored for any workflow."""
    keys: set[tuple[str, str]] = set()
    for name in ("list_proposals", "list_improvements", "list_all"):
        fn = getattr(store_obj, name, None)
        if not callable(fn):
            continue
        rows: Any = None
        for args in ((), (None,)):
            try:
                rows = fn(conn, *args)
                break
            except TypeError:
                continue
        if rows is None:
            continue
        for row in rows:
            target = str(_row_get(row, "target", "")).strip().casefold()
            title = normalize_title(_row_get(row, "title", ""))
            if target and title:
                keys.add((target, title))
        break
    return keys


def persist_proposals(store_obj: Any, conn: Any, workflow_id: str,
                      proposals: list[dict[str, str]],
                      existing: Optional[set[tuple[str, str]]] = None
                      ) -> tuple[list[str], int]:
    """Store ``proposals``, skipping any target+title already present.

    Returns ``(created_ids, skipped_duplicate)``. A repository that dedupes on
    its own (returning ``None`` for a known fingerprint) counts as a duplicate
    rather than an insert.
    """
    seen = existing if existing is not None else existing_keys(store_obj, conn)
    created: list[str] = []
    duplicates = 0
    for prop in proposals:
        key = (prop["target"], normalize_title(prop["title"]))
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        proposal_id = _insert(store_obj, conn, workflow_id, prop)
        if proposal_id is None:
            duplicates += 1
            continue
        created.append(str(proposal_id))
    return created, duplicates


# -------------------------------------------------------------------- analysis
def analyze_workflow(conn: Any, workflow_id: str, settings: Any, *,
                     client: Any = None, store: Any = None,
                     postmortem_text: Optional[str] = None,
                     feedback_text: Optional[str] = None) -> AnalysisResult:
    """Run one consolidated improvement analysis for a terminated workflow.

    Never raises: every failure mode is reported on the returned
    :class:`AnalysisResult` so the planner's terminal path is unaffected.
    """
    result = AnalysisResult(workflow_id=workflow_id)
    store_obj = resolve_store(store)
    if store_obj is None:
        result.error = "no improvements repository (repo_improvements) installed"
        log.info("improvement analysis skipped for %s: %s", workflow_id, result.error)
        return result

    from ..db import repo_workflows

    workflow = repo_workflows.get_workflow(conn, workflow_id)
    if workflow is None:
        result.error = f"unknown workflow {workflow_id}"
        return result

    if postmortem_text is None:
        postmortem = gather_postmortem(conn, workflow_id)
        if not postmortem and _is_completed_workflow(workflow):
            # A finished workflow's own records are the postmortem: per-task
            # outcomes, failures encountered and files touched. Explicit
            # postmortem_text always wins; only the gather path falls back.
            postmortem = generated_postmortem(conn, workflow_id)
    else:
        postmortem = postmortem_text
    feedback = (gather_feedback(conn, workflow_id) if feedback_text is None
                else feedback_text)
    if feedback_text is None and not (feedback or "").strip():
        # A merge-landing workflow has no collected feedback; its recorded
        # conflict-resolution evidence replaces the bare placeholder. A
        # workflow without that evidence keeps the existing
        # '(no feedback available)' fallback. Explicit feedback_text
        # always wins; only the gather path falls back (same rule as the
        # generated postmortem above).
        feedback = conflict_resolution_feedback(conn, workflow_id)

    # Fallback: with no postmortem AND no feedback the analyst would see the
    # goal text alone, so ground it in the workflow's own transcript data.
    # Present postmortem/feedback evidence always wins; nothing is injected.
    evidence_text = ""
    if not (postmortem or "").strip() and not (feedback or "").strip():
        evidence_text = transcript_evidence_text(conn, workflow_id)

    cl = resolve_client(settings, client)
    if cl is None:
        result.error = "no claudio client configured"
        log.info("improvement analysis skipped for %s: %s", workflow_id, result.error)
        return result

    prompt = build_prompt(workflow, postmortem, feedback,
                          evidence_text=evidence_text)
    try:
        response = _send(cl, prompt, analysis_timeout_s(settings, conn))
    except Exception as exc:
        result.error = f"claudio analysis request failed: {exc}"
        log.warning("improvement analysis failed for %s: %s", workflow_id, exc)
        return result

    raw = getattr(response, "final_output", None)
    if raw is None:
        raw = response if isinstance(response, str) else ""
    for item in parse_proposals(raw):
        validated = validate_proposal(item)
        if validated is None:
            result.skipped_invalid += 1
            continue
        result.proposals.append(validated)

    created, duplicates = persist_proposals(
        store_obj, conn, workflow_id, result.proposals,
        existing_keys(store_obj, conn))
    result.created_ids = created
    result.skipped_duplicate = duplicates
    log.info("improvement analysis for %s: %d created, %d duplicate, "
             "%d malformed", workflow_id, len(created), duplicates,
             result.skipped_invalid)
    return result


def _send(client: Any, prompt: str, timeout: Optional[float] = None) -> Any:
    """One chat request, bounded by the effective analysis timeout when
    supported (``ANALYSIS_TIMEOUT_S`` when the caller passed none)."""
    if timeout is None:
        timeout = ANALYSIS_TIMEOUT_S
    try:
        return client.chat(prompt, approval_mode="off", timeout=timeout)
    except TypeError:
        return client.chat(prompt)


def flag_enabled(settings: Any = None) -> bool:
    """The ``improvements_analysis_enabled`` gate defined in ``clams.config``.

    The flag lives on :class:`clams.config.Settings` (default ``False``); a
    settings instance is authoritative when the caller has one. The config
    import is lazy and guarded so this module stays importable in environments
    where the settings stack is not installed.
    """
    value = getattr(settings, "improvements_analysis_enabled", None)
    if value is not None:
        return bool(value)
    try:
        from ..config import improvements_analysis_enabled
    except Exception:  # pragma: no cover - settings stack unavailable
        return False
    try:
        return bool(improvements_analysis_enabled(settings))
    except Exception:  # pragma: no cover - defensive
        return False


def analyze_on_terminal(conn: Any, workflow_id: str, settings: Any) -> Optional[AnalysisResult]:
    """Planner-facing entry point: analyse ``workflow_id`` if the flag is on.

    Returns ``None`` when disabled or when anything went wrong - the caller is a
    workflow that has already reached its verdict and must not be disturbed.
    """
    if not flag_enabled(settings):
        return None
    try:
        return analyze_workflow(conn, workflow_id, settings)
    except Exception:  # pragma: no cover - defensive: analysis never propagates
        log.exception("improvement analysis crashed for %s", workflow_id)
        return None
