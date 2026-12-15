"""Pre-dispatch dedupe of retries for the same issue (#502).

The objective/acceptance duplicate gate (:mod:`clams.planner.dedup`)
compares task *text*. Two tasks can carry different text yet track the same
GitHub issue — a replan that reworded the objective, or an intake that
filed a second task for an issue already being worked — and both then reach
an executor, paying twice for one issue. This gate keys on the issue number
itself: a ready task whose ``gh_issue_number`` matches an *earlier* sibling
that is live (someone is still working the issue) or already delivered (the
issue's work landed) is cancelled before its retry is dispatched.

Conservative like the sibling gate: only same-workflow tasks count, only an
explicit issue number counts (``None`` never matches), and only the later
sequence index is dropped — the earlier task owns the issue, so two ready
tasks for one issue leave exactly one dispatch.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..db import repo_tasks

VALID = "valid"
DROPPED = "dropped"

#: sibling statuses that mean the issue is already claimed by live work
LIVE_STATUSES = ("pending", "ready", "dispatched", "running", "waiting_input")

#: a delivered sibling means the issue's work already landed
DELIVERED_STATUSES = ("success",)


@dataclass
class RetryDedupeVerdict:
    """Outcome of checking one ready task against same-issue siblings."""
    status: str
    reason: str = ""
    issue_number: int = 0
    other_task_id: str = ""


def check_task(conn, row) -> RetryDedupeVerdict:
    """Verdict for one ready task: DROPPED when an earlier sibling already
    owns (or already delivered) the same GitHub issue; VALID otherwise.

    Reads only: the caller applies the verdict (cancel the task, record the
    event). A task with no issue number is always VALID — nothing identifies
    it as a duplicate of anything.
    """
    issue = row["gh_issue_number"] if "gh_issue_number" in row.keys() else None
    if not issue:
        return RetryDedupeVerdict(VALID)
    seq = row["sequence_index"]
    for sib in repo_tasks.list_tasks(conn, row["workflow_id"]):
        if sib["task_id"] == row["task_id"]:
            continue
        if sib["gh_issue_number"] != issue:
            continue
        if sib["sequence_index"] >= seq:
            # the later task is the duplicate; the earlier one owns the issue
            continue
        if sib["status"] in LIVE_STATUSES:
            state = f"is already live ({sib['status']})"
        elif sib["status"] in DELIVERED_STATUSES:
            state = "was already delivered"
        else:
            continue
        return RetryDedupeVerdict(
            DROPPED,
            reason=(f"task '{sib['title']}' {state} for issue #{issue}; "
                    "dispatching this retry would duplicate it"),
            issue_number=int(issue), other_task_id=sib["task_id"])
    return RetryDedupeVerdict(VALID)
