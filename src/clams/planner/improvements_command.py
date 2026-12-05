"""``file_improvements`` — turn decided proposals into GitHub issues (§9.1).

The operator decides proposals through ``/api/improvements``; this command is
the only place that acts on those decisions:

* every ``accepted`` proposal enqueues **one** ``gh_issue`` outbox row (the
  relay is the only path to GitHub — invariant 3) routed by target:
  ``clams`` -> the Clams repo, ``claudio`` -> the Claudio project. The issue
  carries the proposal title, the detail plus the workflow evidence that
  justified it, and the ``self-improvement`` label.
* every ``refused`` proposal is deleted: the decision is final and the queue
  must not accumulate rejected noise.
* ``pending`` and already ``filed`` proposals are untouched, so the command is
  idempotent and safe to run repeatedly.

The proposal is only marked ``filed`` once GitHub actually returns an issue;
that happens in :func:`on_issue_created`, which the outbox relay calls after a
successful ``create_issue``. A failed delivery leaves the row ``accepted`` and
the relay retries it.

NOTE: runs inside ``drain_commands``' BEGIN IMMEDIATE — must not open its own.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from ..db import repo_events, repo_improvements as repo
from ..outbox import enqueue_issue

log = logging.getLogger("clams.improvements.command")

#: The command kind this module implements (registered by migrations/025 and
#: dispatched from :mod:`clams.planner.commands`).
COMMAND_KIND = "file_improvements"

#: Label every filed improvement issue gets.
LABEL = "self-improvement"


def schedule(conn, *, issued_by: str = "operator",
             payload: Optional[dict] = None,
             target: Optional[str] = None) -> int:
    """Enqueue a ``file_improvements`` command and return its command_id.

    Writes the ``commands`` row directly rather than through
    ``repo_commands.insert_command``: that repository keeps its own kind
    whitelist, which is shared with the API and outside this change's scope,
    while the schema CHECK rebuilt by migrations/025 is what authorises the
    kind. Same columns, same RETURNING id contract.
    """
    with conn.execute(
        "INSERT INTO commands(kind, target, payload, issued_by) "
        "VALUES(?,?,?,?) RETURNING command_id",
        (COMMAND_KIND, target, json.dumps(payload or {}), issued_by)) as cur:
        return int(cur.fetchone()["command_id"])

#: target -> GitHub repository. Overridable per command via
#: ``payload["repos"]`` so a deployment can point the two targets anywhere.
REPO_FOR_TARGET: dict[str, str] = {
    "clams": "massimorofi/clams",
    "claudio": "massimorofi/claudio",
}


def resolve_repo(target: str, payload: Optional[dict] = None) -> str:
    """GitHub repo for a proposal target (``payload['repos']`` wins)."""
    override = (payload or {}).get("repos") or {}
    if target in override:
        return str(override[target])
    repo = REPO_FOR_TARGET.get(target)
    if repo is None:
        raise ValueError(f"no GitHub repo configured for target {target!r}")
    return repo


def render_body(proposal: dict) -> str:
    """Issue body: the proposal detail followed by its workflow evidence."""
    parts = [(proposal.get("detail") or "").strip()]
    evidence = proposal.get("evidence") or []
    if evidence:
        lines = ["", "## Workflow evidence", ""]
        for item in evidence:
            if isinstance(item, dict):
                lines.append("- " + "; ".join(
                    f"{k}: {v}" for k, v in item.items() if v not in (None, "")))
            else:
                lines.append(f"- {item}")
        parts.append("\n".join(lines))
    workflow_id = proposal.get("workflow_id") or ""
    if workflow_id:
        parts.append(f"\n---\nRaised from workflow `{workflow_id}` "
                     f"(proposal #{proposal.get('id')}).")
    return "\n".join(p for p in parts if p).strip()


def file_improvements(conn, payload: dict, issuer: str) -> dict[str, Any]:
    """Enqueue an issue for each accepted proposal; drop the refused ones."""
    repo.ensure_schema(conn)

    refused = repo.delete_by_status(conn, repo.STATUS_REFUSED)

    accepted = repo.list_by_status(conn, repo.STATUS_ACCEPTED)
    enqueued: list[int] = []
    for proposal in accepted:
        if str(proposal.get("superseded_by") or "").strip():
            # Absorbed by a compaction pass: the successor carries its
            # lineage and files the merged issue; filing it too would open
            # a duplicate of the same work.
            continue
        target = proposal.get("target") or ""
        try:
            target_repo = resolve_repo(target, payload)
        except ValueError as exc:
            repo_events.append_event(conn, "improvement", str(proposal["id"]),
                                     "error", f"file_improvements: {exc}")
            log.warning("proposal %s skipped: %s", proposal["id"], exc)
            continue
        body = render_body(proposal)
        if enqueue_issue(conn,
                         {"repo": target_repo,
                          "title": proposal.get("title") or "",
                          "body": body,
                          "labels": [LABEL],
                          "proposal_id": proposal["id"],
                          "target": target},
                         f"improvement:{proposal['id']}") is not None:
            enqueued.append(proposal["id"])

    repo_events.append_event(
        conn, "improvement", "queue", "info",
        f"file_improvements by {issuer}: {len(enqueued)} issue(s) queued"
        + (f", {len(refused)} refused deleted" if refused else ""))
    return {"queued": len(enqueued), "queued_ids": enqueued,
            "refused_deleted": len(refused)}


def on_issue_created(conn, proposal_id: int, issue_url: str) -> bool:
    """Outbox callback: the issue exists, so the proposal is done."""
    filed = repo.mark_filed(conn, proposal_id, issue_url)
    if filed:
        repo_events.append_event(conn, "improvement", str(proposal_id), "info",
                                 f"filed as {issue_url}")
    return filed
