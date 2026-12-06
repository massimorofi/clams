"""Compaction of the collected improvements queue, with auditable lineage.

The analyzer keeps raising one proposal per workflow, so the queue fills with
improvements that ask for the same change in different words. :func:`compact_queue`
is the compaction pass: it groups the queued improvements that are duplicates or
closely related (normalized-text dedupe, similarity as the better of token-set
overlap and the Levenshtein edit ratio, thresholds 0.90/0.55), consolidates each
group into one successor
and writes the lineage of that merge into the queue itself:

* the successor is the group's oldest member, kept in place -- its
  ``source_ids`` become the ids of every consolidated improvement
  (successor first, mirrors :func:`clams.db.repo_improvements.set_lineage`);
* every absorbed improvement gets ``superseded_by`` pointing at the successor,
  so nothing is ever deleted and the merge stays auditable before an issue is
  opened;
* a related (not duplicate) group also folds the absorbed bodies into the
  successor's detail, each under its ``Merged from <id> (<title>):`` lineage
  marker.

The whole pass runs as **one operation**: when the caller has no transaction
open, the lineage writes are wrapped in a single ``BEGIN IMMEDIATE`` so a
failure mid-pass rolls the entire compaction back and no partial linkage is
ever visible. When the caller already holds a transaction (``drain_commands``
wraps planner work in one), the writes simply join it.

Like the analyzer, this module is best-effort: failures are recorded on the
returned :class:`CompactionResult` and logged, never raised to the caller.
The improvements repository (``clams.db.repo_improvements``) can be injected
per call or replaced module-wide for tests.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from ..db.conn import immediate
from .analyzer import resolve_store

log = logging.getLogger("clams.improvements")

#: Two improvements at or above this similarity are duplicates: one successor
#: absorbs the other without merging their bodies.
DUPLICATE_THRESHOLD = 0.90

#: Two improvements at or above this (but below the duplicate threshold) are
#: related: one successor absorbs the other and folds their bodies together.
RELATED_THRESHOLD = 0.55

#: Statuses whose improvements must never be compacted: ``filed`` already has
#: an issue and ``refused`` rows await deletion by the planner command.
_TERMINAL_STATUSES = ("filed", "refused")

# Connectives that carry no signal when deciding whether two improvements ask
# for the same change; dropped before comparison (the reference engine's list).
_STOP_WORDS = frozenset("""
    a about an and are as at be because but by can could did do does for from
    had has have how if in into is it its may must not of on or our should so
    than that the their them then this to too was we were when where which who
    why will with would
""".split())

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def normalize_text(text: Any) -> str:
    """Fold free text into a comparable form: case-folded, split on anything
    that is not a letter or a digit, stop words dropped, joined by spaces."""
    fields = _TOKEN_RE.findall(str(text or "").lower())
    return " ".join(t for t in fields if t not in _STOP_WORDS)


def _tokens(text: Any) -> list[str]:
    normalized = normalize_text(text)
    return normalized.split() if normalized else []


def _jaccard(a: list[str], b: list[str]) -> float:
    set_a, set_b = set(a), set(b)
    if not set_a or not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    union = len(set_a) + len(set_b) - intersection
    return intersection / union if union else 0.0


def levenshtein(a: str, b: str) -> int:
    """Edit distance with unit costs over code points, computed with the
    two-row Wagner-Fischer DP (reference engine's ``levenshtein``)."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1,            # deletion
                               current[j - 1] + 1,        # insertion
                               previous[j - 1] + (ca != cb)))  # substitution
        previous = current
    return previous[len(b)]


def levenshtein_ratio(a: str, b: str) -> float:
    """1 - distance / max(len) over the two strings, in [0, 1] (mirrors the
    reference engine's ``levenshteinRatio``). The thresholds were tuned
    against this metric, not against difflib's SequenceMatcher ratio — the
    two disagree on borderline pairs, so parity with the reference means
    using this one."""
    if not a and not b:
        return 1.0
    longest = max(len(a), len(b))
    return 1.0 - levenshtein(a, b) / longest if longest else 1.0


def similarity(a: Any, b: Any) -> float:
    """How much two texts ask for, in [0, 1]: the better of token-set overlap
    (robust to reordering and extra prose) and an edit-distance ratio (robust
    to typos and short paraphrases). Mirrors the reference engine's ``Similarity``."""
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    score = _jaccard(_tokens(na), _tokens(nb))
    ratio = levenshtein_ratio(na, nb)
    return max(score, ratio)


def apply_thresholds(duplicate_threshold: Optional[float],
                     related_threshold: Optional[float]) -> tuple[float, float]:
    """Clamp non-positive thresholds back to the module defaults (Go:
    ``Options.apply``) — a zero threshold would link everything, which is
    never what the caller meant."""
    if not duplicate_threshold or duplicate_threshold <= 0:
        duplicate_threshold = DUPLICATE_THRESHOLD
    if not related_threshold or related_threshold <= 0:
        related_threshold = RELATED_THRESHOLD
    return float(duplicate_threshold), float(related_threshold)


def validate_thresholds(duplicate_threshold: float,
                        related_threshold: float) -> str:
    """Return "" or the error for a threshold pair (Go: ``Options.validate``):
    a related threshold above the duplicate threshold makes the bands
    contradictory — every related pair would classify as a duplicate."""
    if related_threshold > duplicate_threshold:
        return (f"related threshold {related_threshold:.2f} must not exceed "
                f"duplicate threshold {duplicate_threshold:.2f}")
    return ""


def _field(row: Any, key: str) -> str:
    value = row.get(key) if isinstance(row, dict) else None
    return str(value or "")


def _target(row: Any) -> str:
    return _field(row, "target").strip().lower()


def _body(row: Any) -> str:
    return f"{_field(row, 'title')} {_field(row, 'detail')}"


def _group_key(row: Any) -> str:
    """The dedupe key of a row: improvements of one target whose titles
    normalize identically ask for the same change, whatever the wording."""
    return normalize_text(_field(row, "title"))


def _resolved_id(row: Any) -> str:
    return str(row.get("id") or "")


def in_scope(row: Any) -> bool:
    """Whether an improvement may be compacted: it must name a target and a
    title, must not be terminal (filed/refused) or already filed with an
    issue, and must not already carry a ``superseded_by`` reference -- rows
    absorbed by an earlier pass stand still, so compaction converges."""
    if not _field(row, "target").strip() or not _field(row, "title").strip():
        return False
    if _field(row, "status") in _TERMINAL_STATUSES:
        return False
    if _field(row, "issue_url").strip():
        return False
    if _field(row, "superseded_by").strip():
        return False
    return True


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, i: int, j: int) -> None:
        root_i, root_j = self.find(i), self.find(j)
        if root_i != root_j:
            self.parent[root_j] = root_i


def _group(candidates: list[dict], duplicate_threshold: float,
           related_threshold: float) -> list[tuple[list[dict], bool]]:
    """Partition ``candidates`` (oldest first) into ``(members, related)``
    groups, reference engine's ``group``: rows sharing a dedupe key
    (target + normalized title) are one pure-duplicate group; otherwise rows
    scoring at least ``duplicate_threshold`` are duplicates and rows scoring
    at least ``related_threshold`` are a related merge. A group is *related*
    when any recorded edge in it was a related link, so a duplicate set keeps
    the canonical body while a related group folds them together."""
    n = len(candidates)
    uf = _UnionFind(n)
    related_edges: list[tuple[int, int]] = []

    def link(i: int, j: int, related: bool) -> None:
        uf.union(i, j)
        if related:
            related_edges.append((i, j))

    seen: dict[tuple[str, str], int] = {}
    for i, row in enumerate(candidates):
        key = (_target(row), _group_key(row))
        if key in seen:
            link(seen[key], i, False)
        else:
            seen[key] = i
    for i in range(n):
        for j in range(i + 1, n):
            if uf.find(i) == uf.find(j):
                continue
            if _target(candidates[i]) != _target(candidates[j]):
                continue
            score = similarity(_body(candidates[i]), _body(candidates[j]))
            if score >= duplicate_threshold:
                link(i, j, False)
            elif score >= related_threshold:
                link(i, j, True)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(uf.find(i), []).append(i)
    related_roots = {uf.find(a) for a, _ in related_edges}
    out: list[tuple[list[dict], bool]] = []
    for idxs in groups.values():
        members = [candidates[i] for i in idxs]
        out.append((members, uf.find(idxs[0]) in related_roots))
    return out


def merge_detail(members: list[dict]) -> str:
    """The successor's consolidated detail, reference engine's
    ``mergeDetail``: the oldest member's body first, then every absorbed body
    not already covered by an exact normalized match, each kept under its
    ``Merged from <id> (<title>):`` lineage marker so the merge stays
    auditable."""
    parts: list[str] = []
    seen: set[str] = set()
    canonical = members[0]
    base = _field(canonical, "detail").strip()
    if base:
        parts.append(base)
        seen.add(normalize_text(base))
    for member in members[1:]:
        detail = _field(member, "detail").strip()
        normalized = normalize_text(detail)
        if not normalized:
            detail = _field(member, "title").strip()
            normalized = normalize_text(detail)
            if not normalized or normalized in seen:
                continue
        if normalized in seen:
            continue
        seen.add(normalized)
        parts.append("Merged from {} ({}):\n{}".format(
            member.get("id"), _field(member, "title").strip(), detail))
    return "\n\n".join(parts)


@dataclass
class Compaction:
    """One consolidated group: the successor that stands in for every
    ``absorbed_ids`` member, whose ids are listed in ``source_ids``."""
    successor_id: int
    source_ids: list[str]
    absorbed_ids: list[int]
    related: bool


def apply_groups(conn: Any, store_obj: Any,
                 groups: list[tuple[list[dict], bool]]
                 ) -> tuple[list[Compaction], int, int]:
    """Write the lineage of every group of two or more, in one operation.

    The public application boundary shared by the deterministic pass
    (:func:`compact_queue`) and the semantic pass
    (:mod:`clams.improvements.consolidate`): joins the caller's transaction
    when one is open (``drain_commands`` wraps planner work in one), and
    otherwise wraps the writes in a single ``BEGIN IMMEDIATE`` so a failure
    mid-pass rolls the whole compaction back and no partial linkage is ever
    visible. Raises on failure — the caller decides whether a broken pass is
    a recorded error or a propagated exception.
    """
    if conn.in_transaction:
        return _compact(conn, store_obj, groups)
    with immediate(conn):
        return _compact(conn, store_obj, groups)


@dataclass
class CompactionResult:
    """What one :func:`compact_queue` pass scanned, skipped and compacted.
    ``error`` is set (and nothing written) when the pass failed."""
    scanned: int = 0
    skipped: int = 0
    duplicates: int = 0
    merges: int = 0
    compacted: list[Compaction] = field(default_factory=list)
    error: str = ""

    @property
    def absorbed(self) -> int:
        return sum(len(c.absorbed_ids) for c in self.compacted)

    def __bool__(self) -> bool:
        return not self.error


def _compact(conn: Any, store_obj: Any,
             groups: list[tuple[list[dict], bool]]) -> tuple[
                 list[Compaction], int, int]:
    """Write the lineage of every group of two or more. Called inside the
    caller's transaction; raises on failure so the whole pass rolls back.

    Each member is re-read at write time and dropped from its group when it
    no longer passes :func:`in_scope`: the semantic pass's pool was read
    before the (minutes-long) LLM round-trip, and a decision landing in
    that window may have accepted or filed a member meanwhile. Absorbing a
    row that left the queue on its own would dangle the successor's lineage
    and hide the decided row, so the grouping is honoured only against rows
    still live when the write commits; a group left with fewer than two
    live members is skipped.
    """
    compacted: list[Compaction] = []
    duplicates = merges = 0
    getter = getattr(store_obj, "get_proposal", None)
    for members, related in groups:
        if getter is not None:
            fresh: list[dict] = []
            for member in members:
                current = getter(conn, int(member.get("id") or 0))
                if current is not None and in_scope(current):
                    fresh.append(current)
            members = fresh
        if len(members) < 2:
            continue
        successor = members[0]
        successor_id = int(successor["id"])
        absorbed = members[1:]
        source_ids = [_resolved_id(m) for m in members]
        store_obj.set_lineage(conn, successor_id, source_ids=source_ids)
        if related:
            store_obj.update_detail(conn, successor_id,
                                    merge_detail(members))
        for member in absorbed:
            store_obj.set_lineage(conn, int(member["id"]),
                                  superseded_by=str(successor_id))
        compacted.append(Compaction(
            successor_id=successor_id,
            source_ids=source_ids,
            absorbed_ids=[int(m["id"]) for m in absorbed],
            related=related))
        if related:
            merges += len(absorbed)
        else:
            duplicates += len(absorbed)
    return compacted, duplicates, merges


def compact_queue(conn: Any, *, store: Any = None,
                  duplicate_threshold: float = DUPLICATE_THRESHOLD,
                  related_threshold: float = RELATED_THRESHOLD,
                  ) -> CompactionResult:
    """Compact the improvements queue in one operation.

    Groups every in-scope improvement (see :func:`in_scope`), consolidates
    each group of two or more into its oldest member and writes the lineage --
    successor ``source_ids`` plus each absorbed improvement's
    ``superseded_by`` -- in a single transaction, so the merge is atomic and
    auditable before an issue is opened. The repository can be injected with
    ``store`` (the analyzer's module-level ``store`` injection point is the
    fallback). Returns a :class:`CompactionResult`; failures are recorded on
    it and logged, never raised.
    """
    store_obj = resolve_store(store)
    result = CompactionResult()
    if store_obj is None:
        result.error = "improvements repository is not available"
        return result
    duplicate_threshold, related_threshold = apply_thresholds(
        duplicate_threshold, related_threshold)
    threshold_error = validate_thresholds(duplicate_threshold,
                                          related_threshold)
    if threshold_error:
        result.error = threshold_error
        return result
    try:
        store_obj.ensure_schema(conn)
        rows = store_obj.list_proposals(conn)
        candidates = [row for row in rows if in_scope(row)]
        candidates.sort(key=lambda row: int(row.get("id") or 0))
        result.scanned = len(rows)
        result.skipped = len(rows) - len(candidates)
        if not candidates:
            return result
        groups = _group(candidates, duplicate_threshold, related_threshold)
        compacted, duplicates, merges = apply_groups(conn, store_obj, groups)
    except Exception as exc:
        result.error = f"improvement compaction failed: {exc}"
        log.warning("improvement compaction failed: %s", exc)
        return result
    result.compacted = compacted
    result.duplicates = duplicates
    result.merges = merges
    return result