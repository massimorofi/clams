"""Task commands: question resume, answer requeue, retry workspace policy.

Two runner-side policies live here so they are exercisable without a live bus or
a live Claudio agent (the runner calls them from its NEEDS_INPUT branch):

* **a question no longer destroys its worktree.** A ``NEEDS_INPUT`` answer is
  not a new attempt: the half-finished files and the engine session belong to
  the *same* task. ``record_question`` persists ``session_ref`` and the
  workspace on the task *and* the workflow and keeps the directory;
  ``requeue_after_answer`` puts the task back on ``ready`` carrying the stored
  ``session_ref`` plus an answer event and a short context capsule, so the
  human answer resumes the same engine session in the same tree.
* **the retry workspace policy.** Attempt 2 keeps uncommitted work when
  ``retry_keep_dirty`` is set; attempt >= 3 resets to ``checkpoint_sha``.

It also owns the retry prompt's *Previous failure* block: the capsule's
``Previous failure`` section is shipped as a titled section instead of the
bare ``prior_failure`` blob, so the agent sees a heading it can orient on.

Finally it owns **Recorded Learnings injection**: a task that patches existing
working code gets the executor learnings previously recorded in
``claudio_learnings`` appended to its prompt as a labelled section, so a lesson
once learned (e.g. "keep the diff minimal") is applied to the next patch
instead of being re-learned. A greenfield task gets nothing, and an empty
learnings store leaves the prompt byte-identical to what it was before.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import contracts, prompts
from .db import repo_events, repo_learnings, repo_tasks, repo_workflows
from .db.conn import immediate, utcnow_s

log = logging.getLogger("clams.commands")

#: A NEEDS_INPUT attempt keeps its worktree (see module docstring).
KEEP_WORKSPACE_ON_QUESTION = True

#: Heading the retry prompt uses for the capsule's failure section.
FAILURE_HEADING = "### Previous failure"

#: How much of the stored rolling summary is shipped as the answer capsule.
ANSWER_CAPSULE_CHARS = 1200

_FAILURE_RE = re.compile(r"^#{1,6}[ \t]*previous failure[ \t]*$", re.I)
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+\S")


def _get(row: Any, key: str, default: Any = "") -> Any:
    """``row[key]`` for a sqlite3.Row that may predate a column."""
    try:
        if row is None or key not in row.keys():
            return default
    except AttributeError:
        return getattr(row, key, default)
    val = row[key]
    return default if val is None else val


# --------------------------------------------------------------- capsule parts
def previous_failure_section(text: Optional[str]) -> str:
    """The ``Previous failure`` section body of a rendered capsule.

    Matches the capsule's own ``## Previous failure`` heading (any hash level)
    and stops at the next heading, so the retry prompt gets the section rather
    than the whole capsule or a bare one-line blob.
    """
    if not text:
        return ""
    body: list[str] = []
    seen = False
    for line in str(text).splitlines():
        if _FAILURE_RE.match(line.strip()):
            seen = True
            continue
        if not seen:
            continue
        if _HEADING_RE.match(line.strip()):
            break
        body.append(line)
    return "\n".join(body).strip()


def retry_failure_block(capsule_text: Optional[str],
                        prior_failure: Optional[str] = None) -> str:
    """The titled *Previous failure* block a retry prompt carries.

    Capsule section first; the gate-derived ``prior_failure`` summary is only a
    fallback for a workflow with no capsule yet. Empty when nothing is known.
    """
    body = previous_failure_section(capsule_text) or (prior_failure or "").strip()
    if not body:
        return ""
    return f"{FAILURE_HEADING}\n{body}\n"


def context_capsule_for(conn, workflow_id: str, max_chars: int = 0) -> str:
    """The workflow's stored rolling capsule.

    The summary is already budget-capped where it is written, so by default it
    is returned whole and the caller applies ``context_max_wire_bytes``; pass
    ``max_chars`` for an extra trim (e.g. a deliberately short capsule).
    """
    if not workflow_id:
        return ""
    wf = repo_workflows.get_workflow(conn, workflow_id)
    if wf is None:
        return ""
    text = str(_get(wf, "context_summary", "") or "").strip()
    return text[:max_chars] if max_chars > 0 else text


def ship_capsule(capsule: Optional[str], limit: int, *,
                 workflow_id: str = "") -> tuple[Optional[str], Optional[str]]:
    """Split a capsule into ``(context_capsule, context_ref)`` for the wire.

    The capsule text rides the dispatch only when it fits
    ``context_max_wire_bytes``; an oversized capsule ships as an opaque
    ``context_ref`` so the executor can pull it itself instead of the dispatch
    blowing past the wire budget.
    """
    text = (capsule or "").strip()
    if not text:
        return None, None
    try:
        budget = int(limit)
    except (TypeError, ValueError):
        budget = 6144
    if len(text.encode("utf-8")) <= budget:
        return text, None
    return None, f"ctx:{workflow_id or 'workflow'}"


def build_task_prompt(conn, brief: contracts.Brief, *,
                      workspace: Optional[str] = None,
                      learnings: Optional[list] = None) -> str:
    """Render the executor prompt for ``brief`` (operator override honoured).

    A *patch* task (see :func:`is_patch_task`) additionally carries a labelled
    *Recorded Learnings* section built from the learnings store; anything else
    renders exactly as it did before the section existed.
    """
    vars_ = {
        "objective": brief.objective,
        "acceptance": brief.acceptance,
        "prior_failure_block": (f"{brief.prior_failure}\n"
                                if brief.prior_failure else ""),
        "writable": ", ".join(brief.writable),
        "forbidden_line": (f"Forbidden paths (never touch): "
                           f"{', '.join(brief.forbidden)}\n"
                           if brief.forbidden else ""),
        "run": "; ".join(brief.run),
        "max_turns": brief.max_turns,
        "answer_block": (f"\nThe human answered your earlier question: "
                         f"{brief.answer}\n" if brief.answer else ""),
    }
    try:
        text = prompts.render(conn, "executor_task", **vars_)
    except Exception:  # noqa: BLE001 - a broken override must not lose the task
        log.exception("prompt render failed; using plain fallback")
        text = "\n".join([str(brief.objective), str(brief.acceptance),
                          str(brief.prior_failure or ""),
                          str(brief.answer or "")])
    block = learnings_for_prompt(conn, brief, workspace=workspace,
                                 learnings=learnings)
    if block and block.strip() not in text:
        text = f"{text}\n\n{block}"
    return text


# ---------------------------------------------------------- recorded learnings
#: Heading of the injected learnings section.
LEARNINGS_HEADING = "## Recorded Learnings"

#: ``task_kind`` values meaning "this task modifies existing working code".
PATCH_MARKERS = ("patch", "modification", "modify", "fix", "repair", "refactor")

#: ``task_kind`` values meaning "this task creates new files from scratch".
GREENFIELD_MARKERS = ("greenfield", "new", "new_file", "creation", "scaffold")

#: How many learnings are injected at most, and the size cap of the section
#: (the dispatch payload has a hard 16 KB budget, so the section stays small).
LEARNINGS_MAX_ITEMS = 5
LEARNINGS_MAX_CHARS = 2000

_GLOB_CHARS = frozenset("*?[")


def _bget(brief: Any, key: str, default: Any = None) -> Any:
    """``brief.key`` for a :class:`contracts.Brief` or a plain brief dict."""
    if isinstance(brief, dict):
        return brief.get(key, default)
    return getattr(brief, key, default)


def existing_targets(patterns: Any, root: Any) -> list[str]:
    """The writable patterns whose target already exists under ``root``.

    A pattern is a glob (as declared in a task's ``writable`` list) or a plain
    path. ``dir/**`` is treated as "the files under ``dir``", so a pattern that
    only matches an empty directory counts as *not* existing: there is no
    working code there to patch.
    """
    base = Path(str(root or "."))
    if not base.is_dir():
        return []
    found: list[str] = []
    for pattern in patterns or []:
        pat = str(pattern or "").strip()
        if not pat or Path(pat).is_absolute():
            continue
        if not any(ch in pat for ch in _GLOB_CHARS):
            if (base / pat).is_file():
                found.append(pat)
            continue
        hits = list(base.glob(pat))
        if pat.endswith("/**"):
            hits.extend(base.glob(pat + "/*"))
        if any(h.is_file() for h in hits):
            found.append(pat)
    return found


def is_patch_task(brief: Any, workspace: Optional[str] = None) -> bool:
    """True when ``brief`` modifies existing working code.

    An explicit ``task_kind`` marker wins (``patch``/``greenfield``); with no
    marker the task is a patch when one of its writable targets already exists
    as a file in the workspace it will run in.
    """
    kind = str(_bget(brief, "task_kind", "") or "").strip().lower()
    if kind in PATCH_MARKERS:
        return True
    if kind in GREENFIELD_MARKERS:
        return False
    root = workspace or _bget(brief, "workspace", None)
    if not root:
        return False
    return bool(existing_targets(_bget(brief, "writable", []) or [], root))


def retrieve_learnings(conn, source: str = repo_learnings.SOURCE_EXECUTOR,
                       limit: int = LEARNINGS_MAX_ITEMS) -> list[dict]:
    """The newest recorded learnings to inject, newest first.

    Never raises: a database predating the learnings table simply has no
    learnings to offer.
    """
    try:
        return repo_learnings.list_learnings(conn, source=source, limit=limit)
    except sqlite3.Error as exc:
        log.warning("learnings retrieval skipped: %s", exc)
        return []


def render_learnings_block(learnings: Any) -> str:
    """The labelled *Recorded Learnings* section, or "" when there is nothing.

    Accepts learning rows (``{text: ...}`` dicts) or bare strings. The section
    is capped so a long learning history cannot crowd out the task itself.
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
    return (f"{LEARNINGS_HEADING}\n"
            "Previously recorded executor learnings. They apply to patching "
            "existing working code — follow them:\n"
            + "\n".join(lines) + "\n")


def learnings_for_prompt(conn, brief: Any, *, workspace: Optional[str] = None,
                         learnings: Optional[list] = None) -> str:
    """The section to inject for ``brief``, or "" when it does not apply.

    Resolution order: an explicit ``learnings`` list wins, then a block the
    planner already shipped on the brief (the executor is bus-only and cannot
    read the store), then the store itself.
    """
    if not is_patch_task(brief, workspace):
        return ""
    if learnings is not None:
        return render_learnings_block(learnings)
    shipped = str(_bget(brief, "learnings_block", "") or "")
    if shipped.strip():
        return shipped if shipped.endswith("\n") else shipped + "\n"
    return render_learnings_block(retrieve_learnings(conn))


# ------------------------------------------------------------ question resume
def record_question(conn, settings, *, task_id: str, attempt: int,
                    session_ref: str, workspace: str, question: str = "",
                    options: Optional[list[str]] = None,
                    session_gen: Optional[int] = None) -> dict[str, Any]:
    """Persist a NEEDS_INPUT attempt so the answer can resume it.

    Writes ``session_ref`` on the task row *and* into the stored brief, records
    the workspace on both, and appends the question event. The worktree is
    deliberately **not** removed: ``worktree_removed`` is always False here, and
    the caller (the runner) must skip its cleanup for a question.
    """
    task = repo_tasks.get_task(conn, task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id}")
    ws = str(workspace or "")
    with immediate(conn):
        conn.execute(
            "UPDATE tasks SET session_ref=?, updated_at=? WHERE task_id=?",
            (session_ref, utcnow_s(), task_id))
        updates: dict[str, Any] = {"session_ref": session_ref, "workspace": ws}
        if session_gen is not None:
            updates["session_gen"] = int(session_gen)
        repo_tasks.set_brief_field(conn, task_id, updates)
        conn.execute(
            "UPDATE workflows SET session_ref=?, workspace_path=?, updated_at=?"
            " WHERE workflow_id=?",
            (session_ref, ws, utcnow_s(), task["workflow_id"]))
        opts = f" | options: {', '.join(options)}" if options else ""
        repo_events.append_event(
            conn, "task", task_id, "info",
            f"question (attempt {attempt}): {str(question)[:200]}{opts}")
    log.info("task %s attempt %d: question recorded, workspace %s kept",
             task_id, attempt, ws)
    return {"task_id": task_id, "attempt": attempt,
            "session_ref": session_ref, "workspace": ws,
            "worktree_removed": not KEEP_WORKSPACE_ON_QUESTION}


def requeue_after_answer(conn, settings, *, task_id: str, answer: str) -> dict[str, Any]:
    """Put an answered task back on ``ready`` on the *same* session.

    The stored ``session_ref`` and workspace are re-injected into the brief so
    the next dispatch resumes the same engine session in the same tree, an
    ``answer`` event is appended, and a short capsule is shipped (as
    ``context_capsule`` when it fits ``context_max_wire_bytes``, else as
    ``context_ref``). The attempt number is unchanged: an answer is not a retry.
    """
    task = repo_tasks.get_task(conn, task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id}")
    brief = json.loads(task["brief_json"])
    session_ref = str(brief.get("session_ref") or _get(task, "session_ref") or "")
    workspace = str(brief.get("workspace") or "")
    capsule = context_capsule_for(conn, task["workflow_id"])
    cap, ref = ship_capsule(capsule,
                            getattr(settings, "context_max_wire_bytes", 6144),
                            workflow_id=task["workflow_id"])
    updates: dict[str, Any] = {"answer": answer}
    if session_ref:
        updates["session_ref"] = session_ref
    if workspace:
        updates["workspace"] = workspace
    if cap is not None or ref is not None:
        updates["context_capsule"] = cap
        if ref is not None:
            updates["context_ref"] = ref
    with immediate(conn):
        repo_events.append_event(conn, "task", task_id, "info",
                                 f"answer: {str(answer)[:200]}")
        repo_tasks.set_brief_field(conn, task_id, updates)
        if repo_tasks.can_transition(task["status"], "ready"):
            conn.execute(
                "UPDATE tasks SET status='ready', lease_token=NULL,"
                " lease_expires_at=NULL, updated_at=? WHERE task_id=?",
                (utcnow_s(), task_id))
        else:
            log.warning("task %s: status %s cannot move to ready after answer",
                        task_id, task["status"])
    log.info("task %s: requeued on session %s after a human answer",
             task_id, session_ref)
    return {"task_id": task_id, "attempt": task["attempt"],
            "session_ref": session_ref, "workspace": workspace,
            "context_capsule": cap, "context_ref": ref, "requeued": True}


def answer_followup(conn, claudio, *, task_id: str,
                    approval_mode: str = "off",
                    timeout: Optional[float] = None) -> dict[str, Any]:
    """Issue the answer follow-up on the session the question was asked on."""
    task = repo_tasks.get_task(conn, task_id)
    if task is None:
        raise ValueError(f"unknown task {task_id}")
    brief = contracts.Brief(**json.loads(task["brief_json"]))
    session_ref = brief.session_ref or _get(task, "session_ref") or ""
    prompt = build_task_prompt(conn, brief)
    resp = claudio.chat(prompt, session_id=session_ref or None,
                        approval_mode=approval_mode,
                        workspace_dir=brief.workspace, timeout=timeout)
    return {"session_ref": session_ref, "workspace": brief.workspace,
            "prompt": prompt, "response": resp}



# ------------------------------------------------------ retry workspace policy
@dataclass(frozen=True)
class WorkspacePolicy:
    """What to do with the workspace at the start of attempt ``attempt``."""

    action: str                       # "fresh" | "keep" | "reset"
    base_ref: str = ""                # ref to reset to ("" when keeping)
    keep_uncommitted: bool = False
    reason: str = ""


def retry_workspace_policy(*, attempt: int, retry_keep_dirty: bool = True,
                           checkpoint_sha: str = "",
                           has_uncommitted: bool = False,
                           base_ref: str = "") -> WorkspacePolicy:
    """Decide how attempt N reuses the previous attempt's workspace.

    * attempt 1: nothing to reuse -> a fresh tree off ``base_ref``.
    * attempt 2: the previous attempt may have left good work *uncommitted*.
      With ``retry_keep_dirty`` the tree is kept as-is so the agent finishes it
      instead of redoing it; without it (or with a clean tree) the workspace is
      reset to the checkpoint.
    * attempt >= 3: two failures mean the tree is not trustworthy. It is reset
      hard to ``checkpoint_sha`` (the last state the context is consistent with)
      so the last attempt starts from known-good code.
    """
    attempt = int(attempt or 1)
    if attempt <= 1:
        return WorkspacePolicy("fresh", base_ref, False, "first attempt")
    if attempt == 2 and retry_keep_dirty and has_uncommitted:
        return WorkspacePolicy("keep", "", True,
                               "attempt 2 keeps uncommitted work "
                               "(retry_keep_dirty)")
    if attempt >= 3:
        return WorkspacePolicy("reset", checkpoint_sha or base_ref, False,
                               f"attempt {attempt} resets to checkpoint_sha")
    return WorkspacePolicy("reset", checkpoint_sha or base_ref, False,
                           "attempt 2 has no uncommitted work to keep")


def has_uncommitted_work(path: Any) -> bool:
    """True when the worktree has staged, unstaged or untracked changes."""
    p = Path(str(path))
    if not p.exists():
        return False
    try:
        r = subprocess.run(["git", "-C", str(p), "status", "--porcelain"],
                           capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001 - unreadable tree is treated as clean
        return False
    return bool(r.stdout.strip())


def apply_retry_workspace_policy(path: Any, policy: WorkspacePolicy) -> dict[str, Any]:
    """Carry out ``policy`` on the worktree at ``path``.

    ``keep`` touches nothing (uncommitted work survives); ``reset`` hard-resets
    and cleans back to ``policy.base_ref``. The directory itself is never
    removed, so the session's bound workspace stays valid.
    """
    p = Path(str(path))
    out: dict[str, Any] = {"action": policy.action, "path": str(p),
                           "reset_to": "", "removed": False}
    if policy.action == "keep" or not p.exists():
        return out
    target = policy.base_ref
    if not target:
        return out
    for args in (["reset", "--hard", target], ["clean", "-fd"]):
        try:
            subprocess.run(["git", "-C", str(p), *args],
                           capture_output=True, text=True, timeout=60,
                           check=False)
        except Exception:  # noqa: BLE001 - reported, never fatal
            log.exception("workspace reset failed: git %s in %s",
                          " ".join(args), p)
            return out
    out["reset_to"] = target
    return out
