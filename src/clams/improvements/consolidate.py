"""Semantic consolidation of the improvements queue, driven by the planner.

The deterministic compaction pass (:mod:`clams.improvements.compaction`)
groups rows by lexical similarity. Proposals that describe one coherent
change in different words — "expose recorded learnings through a query
interface" and "tag learnings with applicability contexts" score around
0.2 against each other, far below the related threshold — and would stay
separate forever. This module adds the semantic stage behind the same
Analysis button: the planner agent groups the in-scope queue *by meaning*,
and the grouping it returns is applied through the same auditable lineage
writes as the deterministic pass (``apply_groups``).

The LLM decides membership only — never titles, details, statuses, or ids
that were not in the prompt:

* every member id must name a queued, in-scope proposal; a hallucinated id
  drops the whole group with a warning;
* a group needs at least two distinct members of one single target (rows
  for different repositories are different work and never group);
* ids may appear in at most one group; the first valid group wins;
* the successor is the group's oldest member and the absorbed bodies fold
  into its detail under the ``Merged from`` lineage marker, exactly as the
  deterministic pass writes them — so the merge stays auditable and
  converges: absorbed rows leave the pool and a second pass sees them no
  more.

Anything the pass cannot honour is recorded in
:attr:`ConsolidationResult.warnings` (surfaced by the UI) or
:attr:`~ConsolidationResult.error`; the pass is best-effort and never
raises to the caller, and a failed apply rolls the whole stage back so no
partial linkage is ever visible.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from .. import prompts
from .analyzer import ANALYSIS_TIMEOUT_S, resolve_client, resolve_store
from .compaction import apply_groups, in_scope

log = logging.getLogger("clams.improvements")


def _format_proposals(candidates: list[dict]) -> str:
    """The prompt block: one labelled record per in-scope proposal."""
    blocks: list[str] = []
    for row in candidates:
        blocks.append(
            "id: {}\ntarget: {}\ntitle: {}\ndetail: {}".format(
                row.get("id"),
                str(row.get("target") or "").strip(),
                str(row.get("title") or "").strip(),
                str(row.get("detail") or "").strip(),
            ))
    return "\n\n".join(blocks)


def _render_prompt(conn: Any, block: str) -> str:
    """The operator-overridable template, with a built-in fallback so a bad
    override (or a missing runtime_state table) can never wedge the pass."""
    try:
        return prompts.render(conn, "consolidate", proposals=block)
    except Exception:  # noqa: BLE001 - a broken override must not stop the pass
        spec = prompts.PROMPTS["consolidate"]
        return prompts.render_template(spec.default, "consolidate",
                                       proposals=block)


def _chat(client: Any, prompt: str) -> Any:
    """One chat request, bounded by ``ANALYSIS_TIMEOUT_S`` when supported
    (mirrors the analyzer's send so scripted doubles stay interchangeable)."""
    try:
        return client.chat(prompt, approval_mode="off",
                           timeout=ANALYSIS_TIMEOUT_S)
    except TypeError:
        return client.chat(prompt)


def _parse_groups(reply: Any) -> tuple[list, str]:
    """The ``groups`` list of the planner's JSON reply, or a warning.

    Accepts a fenced or prose-wrapped reply: ``extract_json`` pulls the
    first balanced JSON object out of the model's answer.
    """
    text = getattr(reply, "final_output", None)
    if text is None:
        text = reply if isinstance(reply, str) else ""
    text = str(text or "")
    from ..planner.plan import extract_json  # lazy: keeps the import graph acyclic
    try:
        data = extract_json(text)
    except ValueError as exc:
        return [], f"planner consolidation reply had no parseable JSON ({exc})"
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return [], "planner consolidation reply carried no 'groups' list"
    return groups, ""


def _as_id(value: Any) -> Optional[int]:
    """Coerce one member id: an int (not a bool) or an all-digit string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        candidate = value.strip()
        if candidate.isdigit():
            return int(candidate)
    return None


def _validate_groups(groups_raw: list,
                     pool: dict[int, dict]) -> tuple[list[list[dict]], list[str]]:
    """Filter the planner's groups down to ones the queue can actually honour.

    A group survives only when every member id names an in-scope proposal,
    the group holds at least two distinct members of one single target, and
    no member was already claimed by an earlier group. Every drop is a
    warning — the pass never fails silently.
    """
    warnings: list[str] = []
    accepted: list[list[dict]] = []
    claimed: set[int] = set()
    for number, group in enumerate(groups_raw, start=1):
        if not isinstance(group, dict):
            warnings.append(f"group {number}: not an object; dropped")
            continue
        raw_ids = group.get("member_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            warnings.append(f"group {number}: carries no member_ids list; "
                            "dropped")
            continue
        ids: list[int] = []
        drop = ""
        for raw in raw_ids:
            pid = _as_id(raw)
            if pid is None:
                drop = (f"group {number}: member id {raw!r} is not a number; "
                        "dropped")
                break
            if pid not in pool:
                drop = (f"group {number}: id {pid} is not an in-scope "
                        "proposal in the queue; dropped")
                break
            if pid in claimed:
                drop = (f"group {number}: id {pid} was already claimed by an "
                        "earlier group; dropped")
                break
            if pid not in ids:
                ids.append(pid)
        if drop:
            warnings.append(drop)
            continue
        if len(ids) < 2:
            warnings.append(f"group {number}: fewer than two distinct "
                            "members; dropped")
            continue
        members = [pool[pid] for pid in sorted(ids)]
        targets = {str(m.get("target") or "").strip().lower()
                   for m in members}
        if len(targets) != 1:
            warnings.append(
                f"group {number}: mixes targets {sorted(targets)}; proposals "
                "for different repositories are different work; dropped")
            continue
        claimed.update(ids)
        accepted.append(members)
    return accepted, warnings


@dataclass
class AppliedGroup:
    """One consolidation the planner's grouping produced: the successor row
    that stands in for ``absorbed_ids``, with the full merge lineage."""
    successor_id: int
    absorbed_ids: list[int]
    source_ids: list[str]
    title: str


@dataclass
class ConsolidationResult:
    """What one semantic consolidation pass scanned, grouped and absorbed."""
    scanned: int = 0
    candidates: int = 0
    applied: list[AppliedGroup] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def absorbed(self) -> int:
        return sum(len(g.absorbed_ids) for g in self.applied)

    def as_response(self) -> dict:
        """The wire shape of this stage, nested under the analyze response."""
        return {
            "scanned": self.scanned,
            "candidates": self.candidates,
            "absorbed": self.absorbed,
            "applied": [{"successor_id": g.successor_id,
                         "absorbed_ids": list(g.absorbed_ids),
                         "source_ids": list(g.source_ids),
                         "title": g.title} for g in self.applied],
            "warnings": list(self.warnings),
            "error": self.error,
        }


def consolidate_queue(conn: Any, settings: Any = None, *,
                      client: Any = None, store: Any = None
                      ) -> ConsolidationResult:
    """One semantic consolidation pass over the improvements queue.

    Groups the in-scope proposals (the deterministic pass's ``in_scope``
    rule, so absorbed and terminal rows never re-enter) by meaning through
    the planner agent, validates the returned grouping against the queue,
    and applies every surviving group through :func:`apply_groups` — the
    same atomic lineage writes the deterministic pass uses. The planner is
    resolved with :func:`analyzer.resolve_client` (the ``CLAMS_CLAUDIO_
    PLANNER_URL`` agent, injectable for tests). Best-effort: failures are
    recorded on the returned :class:`ConsolidationResult` and logged, never
    raised.
    """
    result = ConsolidationResult()
    store_obj = resolve_store(store)
    if store_obj is None:
        result.error = "improvements repository is not available"
        return result
    try:
        store_obj.ensure_schema(conn)
        rows = store_obj.list_proposals(conn)
        result.scanned = len(rows)
        candidates = sorted((row for row in rows if in_scope(row)),
                            key=lambda row: int(row.get("id") or 0))
        result.candidates = len(candidates)
        if len(candidates) < 2:
            # Nothing to group: skip the LLM call entirely.
            return result
        llm = resolve_client(settings, client)
        if llm is None:
            result.warnings.append(
                "no planner agent configured (CLAMS_CLAUDIO_PLANNER_URL is "
                "empty); skipped semantic consolidation")
            return result
        prompt = _render_prompt(conn, _format_proposals(candidates))
        reply = _chat(llm, prompt)
        groups_raw, warning = _parse_groups(reply)
        if warning:
            result.warnings.append(warning)
            return result
        pool = {int(row.get("id") or 0): row for row in candidates}
        accepted, warnings = _validate_groups(groups_raw, pool)
        result.warnings.extend(warnings)
        if not accepted:
            return result
        compacted, _duplicates, _merges = apply_groups(
            conn, store_obj, [(members, True) for members in accepted])
        for group in compacted:
            successor = pool.get(int(group.successor_id)) or {}
            result.applied.append(AppliedGroup(
                successor_id=int(group.successor_id),
                absorbed_ids=list(group.absorbed_ids),
                source_ids=list(group.source_ids),
                title=str(successor.get("title") or "")))
        log.info("semantic consolidation: %d group(s), %d absorbed",
                 len(compacted), result.absorbed)
    except Exception as exc:  # best-effort: recorded, never raised
        result.error = f"improvement consolidation failed: {exc}"
        log.warning("improvement consolidation failed: %s", exc)
    return result