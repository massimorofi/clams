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

The prompt asks the planner for a two-phase answer — first one line of
understanding per proposal, then the relations between them — and the LLM
decides membership only — never titles, details, statuses, or ids that
were not in the prompt:

* **similar** groups merge: every member id must name a queued, in-scope
  proposal (a hallucinated id drops the whole group with a warning), the
  group needs at least two distinct members of one single target (rows
  for different repositories are different work and never group), and ids
  may appear in at most one group — the first valid group wins;
* **subsumption** groups additionally name a ``successor_id`` — the
  subsuming proposal, which must be one of the group's members and becomes
  the successor instead of the oldest member (an invalid or missing
  successor falls back to the oldest with a warning);
* **conflicts** name two or more proposals that cannot both be done. They
  are never merged: the pair is validated against the queue, deduped and
  reported in the structured ``conflicts`` field for the operator to
  decide (malformed conflict entries drop with a warning). The invariant
  is enforced against the grouping too — a group naming a proposal that a
  validated conflict also names is dropped with a warning, and so is a
  group the planner itself marked ``relation: "conflict"``;
* the per-proposal **understanding** lines are kept for the UI as context
  (unknown ids and repeats are dropped silently).

For a surviving group the absorbed bodies fold into the successor's detail
under the ``Merged from`` lineage marker, exactly as the deterministic pass
writes them — so the merge stays auditable and converges: absorbed rows
leave the pool and a second pass sees them no more.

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
from .analyzer import (ANALYSIS_TIMEOUT_S, analysis_timeout_s, resolve_client,
                       resolve_store)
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


def _chat(client: Any, prompt: str,
          timeout: Optional[float] = None) -> Any:
    """One chat request, bounded by the effective analysis timeout when
    supported (``ANALYSIS_TIMEOUT_S`` when the caller passed none; mirrors
    the analyzer's send so scripted doubles stay interchangeable)."""
    if timeout is None:
        timeout = ANALYSIS_TIMEOUT_S
    try:
        return client.chat(prompt, approval_mode="off", timeout=timeout)
    except TypeError:
        return client.chat(prompt)


def _parse_reply(reply: Any) -> tuple[list, list, list, str]:
    """The planner's JSON reply split into ``(groups, conflicts,
    understanding, warning)``.

    Accepts a fenced or prose-wrapped reply: ``extract_json`` pulls the
    first balanced JSON object out of the model's answer. The three lists
    default to empty when absent — a reply from an older override template
    that only carries ``groups`` stays valid — and the warning is set only
    when the reply is not JSON at all or names no ``groups`` list.
    """
    text = getattr(reply, "final_output", None)
    if text is None:
        text = reply if isinstance(reply, str) else ""
    text = str(text or "")
    from ..planner.plan import extract_json  # lazy: keeps the import graph acyclic
    try:
        data = extract_json(text)
    except ValueError as exc:
        return [], [], [], f"planner consolidation reply had no parseable JSON ({exc})"
    if not isinstance(data, dict):
        return [], [], [], "planner consolidation reply carried no 'groups' list"
    warning = ""
    groups = data.get("groups")
    if not isinstance(groups, list):
        groups = []
        warning = "planner consolidation reply carried no 'groups' list"
    conflicts = data.get("conflicts")
    if not isinstance(conflicts, list):
        conflicts = []
    understanding = data.get("understanding")
    if not isinstance(understanding, list):
        understanding = []
    return groups, conflicts, understanding, warning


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


def _validate_groups(groups_raw: list, pool: dict[int, dict],
                     conflicted: frozenset[int] = frozenset()
                     ) -> tuple[list[tuple[list[dict], str]], list[str]]:
    """Filter the planner's groups down to ones the queue can actually honour.

    A group survives only when every member id names an in-scope proposal,
    the group holds at least two distinct members of one single target, no
    member was already claimed by an earlier group, and no member is named
    in a validated conflict — conflicting proposals are the operator's to
    decide, never merged, and a group the planner itself marked
    ``relation: "conflict"`` is dropped rather than silently coerced into
    a merge. Every drop is a warning — the pass never fails silently.

    Each accepted group comes back as ``(members, relation)`` with the
    members ordered successor-first: a ``subsumption`` group names its
    ``successor_id`` (the subsuming proposal), which must be one of the
    members and is moved to the front so the lineage writes make it the
    successor; a missing or invalid successor degrades to the oldest member
    with a warning, and a subsumption without any usable successor is
    recorded as a plain ``similar`` merge.
    """
    warnings: list[str] = []
    accepted: list[tuple[list[dict], str]] = []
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
        clash = sorted(set(ids) & set(conflicted))
        if clash:
            warnings.append(
                f"group {number}: ids {clash} are reported as a conflict; "
                "conflicting proposals are never merged; dropped")
            continue
        relation = str(group.get("relation") or "similar").strip().lower()
        if relation == "conflict":
            warnings.append(
                f"group {number}: relation 'conflict' belongs under "
                "conflicts, not groups; dropped")
            continue
        if relation not in ("similar", "subsumption"):
            warnings.append(f"group {number}: unknown relation "
                            f"{relation!r}; treated as similar")
            relation = "similar"
        successor_id = _as_id(group.get("successor_id"))
        if successor_id is not None and successor_id not in ids:
            warnings.append(
                f"group {number}: successor_id {successor_id} is not one of "
                "the member ids; using the oldest member")
            successor_id = None
        if relation == "subsumption" and successor_id is None:
            warnings.append(
                f"group {number}: subsumption without a member successor_id; "
                "treated as a plain merge")
            relation = "similar"
        if successor_id is not None:
            members = [pool[successor_id]] + \
                      [m for m in members
                       if int(m.get("id") or 0) != successor_id]
        claimed.update(ids)
        accepted.append((members, relation))
    return accepted, warnings


def _validate_conflicts(conflicts_raw: list, pool: dict[int, dict]
                        ) -> tuple[list[dict], list[str]]:
    """Filter the planner's conflict reports to ones naming real proposals.

    A conflict needs at least two distinct in-scope ids; the id set is
    stored sorted and deduped (order carries no meaning). Conflicts never
    touch the queue — they are flagged for the operator, never merged.
    """
    warnings: list[str] = []
    out: list[dict] = []
    seen: set[tuple[int, ...]] = set()
    for number, conflict in enumerate(conflicts_raw, start=1):
        if not isinstance(conflict, dict):
            warnings.append(f"conflict {number}: not an object; dropped")
            continue
        raw_ids = conflict.get("member_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            warnings.append(f"conflict {number}: carries no member_ids "
                            "list; dropped")
            continue
        ids: list[int] = []
        drop = ""
        for raw in raw_ids:
            pid = _as_id(raw)
            if pid is None:
                drop = (f"conflict {number}: member id {raw!r} is not a "
                        "number; dropped")
                break
            if pid not in pool:
                drop = (f"conflict {number}: id {pid} is not an in-scope "
                        "proposal in the queue; dropped")
                break
            if pid not in ids:
                ids.append(pid)
        if drop:
            warnings.append(drop)
            continue
        if len(ids) < 2:
            warnings.append(f"conflict {number}: fewer than two distinct "
                            "members; dropped")
            continue
        pair = tuple(sorted(ids))
        if pair in seen:
            continue
        seen.add(pair)
        out.append({"member_ids": list(pair),
                    "why": " ".join(str(conflict.get("why") or "").split())})
    return out, warnings


def _validate_understanding(understanding_raw: list,
                            pool: dict[int, dict]) -> list[dict]:
    """The per-proposal understanding lines, keyed to real queue ids.

    Entries naming an unknown id, repeating an id or carrying no text are
    dropped silently: this is operator context, not a write.
    """
    out: list[dict] = []
    seen: set[int] = set()
    for entry in understanding_raw:
        if not isinstance(entry, dict):
            continue
        pid = _as_id(entry.get("id"))
        if pid is None or pid not in pool or pid in seen:
            continue
        asks = " ".join(str(entry.get("asks") or "").split())
        if not asks:
            continue
        seen.add(pid)
        out.append({"id": pid, "asks": asks})
    return out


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
    """What one semantic consolidation pass scanned, grouped and absorbed.

    ``conflicts`` carries the validated conflict reports (``member_ids`` +
    ``why``) — flagged for the operator, never merged — and ``understanding``
    the per-proposal one-line summaries the planner produced before relating
    anything. ``subsumptions`` counts the applied groups whose relation was
    ``subsumption``.
    """
    scanned: int = 0
    candidates: int = 0
    applied: list[AppliedGroup] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str = ""
    conflicts: list[dict] = field(default_factory=list)
    understanding: list[dict] = field(default_factory=list)
    subsumptions: int = 0

    @property
    def absorbed(self) -> int:
        return sum(len(g.absorbed_ids) for g in self.applied)

    def as_response(self) -> dict:
        """The wire shape of this stage, nested under the analyze response."""
        return {
            "scanned": self.scanned,
            "candidates": self.candidates,
            "absorbed": self.absorbed,
            "subsumptions": self.subsumptions,
            "applied": [{"successor_id": g.successor_id,
                         "absorbed_ids": list(g.absorbed_ids),
                         "source_ids": list(g.source_ids),
                         "title": g.title} for g in self.applied],
            "conflicts": [{"member_ids": list(c["member_ids"]),
                           "why": c["why"]} for c in self.conflicts],
            "understanding": [{"id": u["id"], "asks": u["asks"]}
                              for u in self.understanding],
            "warnings": list(self.warnings),
            "error": self.error,
        }


def consolidate_queue(conn: Any, settings: Any = None, *,
                      client: Any = None, store: Any = None
                      ) -> ConsolidationResult:
    """One semantic consolidation pass over the improvements queue.

    Groups the in-scope proposals (the deterministic pass's ``in_scope``
    rule, so absorbed and terminal rows never re-enter) by meaning through
    the planner agent — which first understands each proposal on its own,
    then reports similar groups, subsumption groups (with the subsumer as
    successor) and conflicts — validates the reply against the queue, and
    applies every surviving group through :func:`apply_groups` — the same
    atomic lineage writes the deterministic pass uses. Conflicts are only
    flagged, never applied. The planner is resolved with
    :func:`analyzer.resolve_client` (the ``CLAMS_CLAUDIO_PLANNER_URL``
    agent, injectable for tests) and the request is bounded by the
    ``improvements_analysis_timeout_s`` setting. Best-effort: failures are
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
        reply = _chat(llm, prompt, analysis_timeout_s(settings, conn))
        pool = {int(row.get("id") or 0): row for row in candidates}
        groups_raw, conflicts_raw, understanding_raw, warning = \
            _parse_reply(reply)
        # The operator-facing context and the conflict flags are recorded
        # even when the grouping itself is unusable: a reply that carries
        # conflicts but no groups still tells the operator something.
        result.understanding = _validate_understanding(understanding_raw, pool)
        conflicts, conflict_warnings = _validate_conflicts(conflicts_raw, pool)
        result.conflicts = conflicts
        result.warnings.extend(conflict_warnings)
        if warning:
            result.warnings.append(warning)
            return result
        accepted, warnings = _validate_groups(
            groups_raw, pool,
            frozenset(pid for c in conflicts for pid in c["member_ids"]))
        result.warnings.extend(warnings)
        if not accepted:
            return result
        compacted, _duplicates, _merges = apply_groups(
            conn, store_obj,
            [(members, True) for members, _relation in accepted])
        # Counted from what actually applied, not from what was accepted:
        # a failed apply (the whole stage rolls back) or a group whose
        # members left the queue during the LLM round-trip must not report
        # subsumptions that never happened.
        relation_by_successor = {
            int(members[0].get("id") or 0): relation
            for members, relation in accepted}
        result.subsumptions = sum(
            1 for group in compacted
            if relation_by_successor.get(int(group.successor_id))
            == "subsumption")
        for group in compacted:
            successor = pool.get(int(group.successor_id)) or {}
            result.applied.append(AppliedGroup(
                successor_id=int(group.successor_id),
                absorbed_ids=list(group.absorbed_ids),
                source_ids=list(group.source_ids),
                title=str(successor.get("title") or "")))
        log.info("semantic consolidation: %d group(s), %d absorbed, "
                 "%d subsumption(s), %d conflict(s)",
                 len(compacted), result.absorbed, result.subsumptions,
                 len(result.conflicts))
    except Exception as exc:  # best-effort: recorded, never raised
        result.error = f"improvement consolidation failed: {exc}"
        log.warning("improvement consolidation failed: %s", exc)
    return result