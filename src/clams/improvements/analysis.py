"""Incremental self-improvement analysis of the collected backlog.

The improvements queue is collected from several feeds (workflow postmortems,
the Claudio learning APIs, manual triage) and the same underlying problem
tends to arrive two or three times with different wording. The analysis pass
behind the Analysis button (``POST /api/improvements/analyze``, see
:mod:`clams.api.improvements_api`) scans the collected improvements and emits
a compacted list:

* exact duplicates (same target, same normalized title) collapse into a
  single entry;
* related improvements (same target, high text similarity) merge into one
  larger improvement whose lineage names every improvement folded into it;
* unrelated improvements pass through unchanged.

Grouping shares its primitives with :mod:`clams.improvements.compaction`:
normalized text (case-folded, split on non-alphanumerics, stop words
dropped), the better of token-set overlap and the Levenshtein edit ratio,
union-find so transitive links still become one group, and grouping never
crosses targets.

Incremental by design. Every collected improvement carries a **content hash**
(sha256 over its normalized content, stored on the row by 029) and a
``last_analyzed_at`` stamp, and the hash actually analyzed in each pass is
recorded per improvement in ``improvement_analysis_state``. Each run

1. selects only the improvements **never analyzed** (``last_analyzed_at`` is
   null) or **changed** since the previous analysis (the stored content hash
   differs from the hash recorded at the last analysis),
2. records the analyzed hash and stamps ``last_analyzed_at`` on **every item
   it processes**, and
3. applies its consolidations **idempotently**: a proposal is keyed by the
   content hashes of its source improvements and stored in
   ``improvement_analysis_results`` under a ``UNIQUE`` key — a consolidation
   whose sources have not changed is skipped, and one whose sources changed
   updates the proposal it supersedes instead of duplicating it.

Re-running the pass over an unchanged backlog therefore selects nothing,
proposes nothing and leaves the stored results byte-identical; appending one
new improvement makes the next run analyze only that item.

Everything the pass writes lives in the two tables this module owns (created
by :func:`ensure_schema`, statement-by-statement so it is safe inside an
open transaction); on the collected queue it only stamps the analysis fields
(``last_analyzed_at``, plus a missing ``content_hash``) — absorbed members
stay queued for the operator's existing dismiss/file actions.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from ..db import repo_improvements
from .compaction import (apply_thresholds, normalize_text, similarity,
                         validate_thresholds)

log = logging.getLogger("clams.improvements.analysis")

#: Recorded as ``source`` on a consolidated entry when the canonical member
#: does not name its own origin (reference engine's Source constant).
SOURCE = "improvement-analysis"

#: Queue statuses out of the compaction scope: a filed proposal already has
#: its issue and a refused one was rejected on purpose.
TERMINAL_STATUSES = ("filed", "refused")

#: Text-similarity cut-offs, reference engine's defaults: at or above
#: the duplicate threshold two improvements are one proposal worded
#: differently; at or above the related threshold they are the same work and
#: merge into one larger improvement.
DUPLICATE_THRESHOLD = 0.90
RELATED_THRESHOLD = 0.55

#: The two tables this module owns.
STATE_TABLE = "improvement_analysis_state"
RESULTS_TABLE = "improvement_analysis_results"

# Reproduced verbatim as DDL below; ``ensure_schema`` is the only creator
# (migrations/ is owned by a different surface, so these tables are created
# at boot/API time exactly like repo_improvements.ensure_schema does for its
# pre-migration databases).
_STATE_DDL = f"""
CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
    improvement_key TEXT PRIMARY KEY,
    content_hash    TEXT NOT NULL,
    analyzed_at     TEXT NOT NULL
)
"""

_RESULTS_DDL = f"""
CREATE TABLE IF NOT EXISTS {RESULTS_TABLE} (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_key TEXT NOT NULL UNIQUE,
    target       TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT '',
    title        TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT '',
    source_ids   TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL,
    analyzed_at  TEXT NOT NULL
)
"""

# --------------------------------------------------------------- text utils
# ``normalize_text`` and ``similarity`` are the shared primitives imported
# from :mod:`clams.improvements.compaction` above: one normalization and one
# metric — token-set overlap or the Levenshtein edit ratio — for both
# consolidation passes, so a pair of texts scores identically wherever it is
# compared. (The two copies used to drift: lower vs casefold, difflib ratio vs
# Levenshtein ratio; the Go reference engine used one of each.)


# ------------------------------------------------------------- record utils
def _field(record: Any, key: str, default: str = "") -> str:
    value = record.get(key, default) if isinstance(record, dict) else \
        getattr(record, key, default)
    return default if value is None else str(value)


def _target(record: Any) -> str:
    return _field(record, "target").strip().casefold()


def group_key(record: Any) -> str:
    """The dedupe identity of an improvement: target plus normalized title."""
    return f"{_target(record)}|{normalize_text(_field(record, 'title'))}"


def body(record: Any) -> str:
    """The normalized text compared for similarity: title and detail."""
    return normalize_text(f"{_field(record, 'title')} "
                          f"{_field(record, 'detail')}")


def resolved_id(record: Any) -> str:
    """The identifier used in lineage: the record's own id, else a fingerprint."""
    raw = _field(record, "id").strip()
    if raw:
        return raw
    seed = f"{_target(record)}|{normalize_text(_field(record, 'title'))}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()


def improvement_key(record: Any) -> str:
    """The stable per-improvement identity the analyzed hash is keyed by."""
    return resolved_id(record)


def content_hash(record: Any) -> str:
    """The content hash of one collected improvement, as the pass sees it.

    The stored ``content_hash`` column (029) is the row's content identity —
    derived at intake and re-derived whenever compaction rewrites the detail —
    so it is what the pass compares against the hash recorded at the last
    analysis. A record without a stored hash (a posted or legacy row) falls
    back to sha256 over the normalized target, title and detail: a re-wording
    that normalization folds (case, punctuation, stop words) is the same
    content and is not re-analyzed, while any change the analysis would
    actually see produces a new hash.
    """
    stored = _field(record, "content_hash").strip()
    if stored:
        return stored
    seed = (f"{_target(record)}|{normalize_text(_field(record, 'title'))}"
            f"|{normalize_text(_field(record, 'detail'))}")
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _is_terminal(record: Any) -> bool:
    return _field(record, "status").strip().casefold() in TERMINAL_STATUSES


def _in_scope(record: Any) -> bool:
    """Blank-target/title and terminal records are out of the compaction scope."""
    if not _field(record, "target").strip() or not _field(record, "title").strip():
        return False
    return not _is_terminal(record)


def _sort_order(record: Any, index: int) -> tuple[int, int]:
    """Queue order: rows with a numeric id first (oldest first), then the rest."""
    raw = _field(record, "id").strip()
    return (0, int(raw)) if raw.isdigit() else (1, index)


# -------------------------------------------------------------------- schema
def ensure_schema(conn) -> None:
    """Create the analysis state/results tables if they are missing.

    Statement-by-statement (never ``executescript``) so it is safe inside an
    open transaction, the same discipline ``repo_improvements`` follows.
    """
    conn.execute(_STATE_DDL)
    conn.execute(_RESULTS_DDL)


# ------------------------------------------------------------- state (hashes)
def load_state(conn) -> dict[str, str]:
    """The recorded analyzed hash per collected improvement."""
    rows = conn.execute(
        f"SELECT improvement_key, content_hash FROM {STATE_TABLE}").fetchall()
    return {r["improvement_key"]: r["content_hash"] for r in rows}


def record_state(conn, hashes: dict[str, str], *,
                 analyzed_at: str) -> None:
    """Persist the analyzed hash for every improvement this run processed."""
    if not hashes:
        return
    conn.executemany(
        f"INSERT INTO {STATE_TABLE}(improvement_key, content_hash, analyzed_at)"
        " VALUES(?,?,?)"
        " ON CONFLICT(improvement_key) DO UPDATE SET"
        " content_hash=excluded.content_hash, analyzed_at=excluded.analyzed_at",
        [(key, digest, analyzed_at) for key, digest in sorted(hashes.items())])


# ------------------------------------------------------------------ results
def _result_row(conn, row_id: int) -> dict:
    row = conn.execute(
        f"SELECT * FROM {RESULTS_TABLE} WHERE id=?", (int(row_id),)).fetchone()
    return _decode_result(row)


def _decode_result(row: Any) -> dict:
    d = dict(row)
    try:
        d["source_ids"] = json.loads(d.get("source_ids") or "[]")
    except (TypeError, ValueError):
        d["source_ids"] = []
    return d


def get_result_by_key(conn, proposal_key: str) -> Optional[dict]:
    """The stored consolidation for *proposal_key*, or ``None``."""
    row = conn.execute(
        f"SELECT * FROM {RESULTS_TABLE} WHERE proposal_key=?",
        (proposal_key,)).fetchone()
    return _decode_result(row) if row else None


def list_results(conn) -> list[dict]:
    """Every applied consolidation, oldest first (the compacted view)."""
    rows = conn.execute(
        f"SELECT * FROM {RESULTS_TABLE} ORDER BY id ASC").fetchall()
    return [_decode_result(r) for r in rows]


def proposal_key_of(members: Iterable[Any]) -> str:
    """The consolidation identity: the content hashes of its source improvements.

    A proposed consolidation is keyed by *what its sources contain* — the
    sha256 over the members' content hashes, sorted so member order carries
    no meaning — not by how one member happens to be worded. Re-analysing the
    same content derives the same key (the store skips the duplicate), and
    any source content change derives a new key (the store updates the
    affected proposal instead of duplicating it), which is what makes
    repeated runs converge to identical output.
    """
    seeds = sorted(content_hash(member) for member in members)
    return hashlib.sha256("|".join(seeds).encode("utf-8")).hexdigest()


def _find_affected_result(conn, source_ids: list[str]) -> Optional[dict]:
    """The stored consolidation a re-proposed consolidation supersedes.

    The key changed because a source improvement's content changed, so the
    new proposal is matched to the stored row whose lineage shares the most
    source improvements with it (ties: the oldest row). A proposal whose
    lineage overlaps nothing stored is new work and matches no row.
    """
    wanted = {str(s) for s in source_ids}
    if not wanted:
        return None
    best: Optional[dict] = None
    best_overlap = 0
    for row in list_results(conn):
        overlap = len(wanted & {str(s) for s in row.get("source_ids") or []})
        if overlap > best_overlap:
            best, best_overlap = row, overlap
    return best


def _apply_result(conn, proposal: dict, *, analyzed_at: str) -> tuple[bool, dict]:
    """Store one consolidation, skipping or upserting duplicates.

    Returns ``(applied, row)``. A row already stored under this key
    describes exactly this source content and is left untouched
    (``applied=False``) — a re-run over an unchanged backlog cannot re-propose
    it. When the key is new but an existing proposal already consolidated one
    of these sources — the content changed since — that affected row is
    updated in place (same id, new key and content, original ``created_at``,
    lineage unioned so the merge stays auditable) instead of growing a
    duplicate. Only a consolidation no stored row covers is inserted.
    """
    key = proposal["proposal_key"]
    existing = get_result_by_key(conn, key)
    if existing is not None:
        return False, existing
    source_ids = [str(s) for s in (proposal.get("source_ids") or [])]
    affected = _find_affected_result(conn, source_ids)
    if affected is not None:
        merged = normalize_lineage(
            source_ids + [str(s) for s in affected.get("source_ids") or []])
        conn.execute(
            f"UPDATE {RESULTS_TABLE} SET proposal_key=?, target=?, kind=?,"
            " title=?, detail=?, source=?, source_ids=?, analyzed_at=?"
            " WHERE id=?",
            (key, _field(proposal, "target"), _field(proposal, "kind"),
             _field(proposal, "title"), _field(proposal, "detail"),
             _field(proposal, "source") or SOURCE,
             json.dumps(merged), analyzed_at, int(affected["id"])))
        return True, _result_row(conn, int(affected["id"]))
    cur = conn.execute(
        f"INSERT INTO {RESULTS_TABLE}(proposal_key, target, kind, title,"
        " detail, source, source_ids, created_at, analyzed_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (key, _field(proposal, "target"), _field(proposal, "kind"),
         _field(proposal, "title"), _field(proposal, "detail"),
         _field(proposal, "source") or SOURCE,
         json.dumps(proposal.get("source_ids") or []),
         analyzed_at, analyzed_at))
    return True, _result_row(conn, cur.lastrowid)


# ----------------------------------------------------------------- grouping
class _UnionFind:
    def __init__(self, size: int):
        self._parent = list(range(size))

    def find(self, i: int) -> int:
        while self._parent[i] != i:
            self._parent[i] = self._parent[self._parent[i]]
            i = self._parent[i]
        return i

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[rb] = ra


def _group(candidates: list[Any],
           duplicate_threshold: float = DUPLICATE_THRESHOLD,
           related_threshold: float = RELATED_THRESHOLD,
           ) -> list[tuple[list[Any], bool]]:
    """Cluster candidates into consolidation groups, in order of first appearance.

    Same target + same normalized title is a duplicate set; otherwise two
    same-target candidates are linked when their bodies score at or above
    the duplicate threshold (collapse) or the related threshold (merge).
    Returns ``(members, related)`` per group; ``related`` marks a merge that
    folds the bodies together rather than a pure duplicate set.
    """
    uf = _UnionFind(len(candidates))
    related_roots: set[int] = set()
    related_edges: list[tuple[int, int]] = []

    seen: dict[str, int] = {}
    for i, rec in enumerate(candidates):
        key = group_key(rec)
        if key in seen:
            uf.union(seen[key], i)
        else:
            seen[key] = i

    for i in range(len(candidates)):
        for j in range(i + 1, len(candidates)):
            if uf.find(i) == uf.find(j):
                continue
            if _target(candidates[i]) != _target(candidates[j]):
                continue  # different codebases are different work
            score = similarity(body(candidates[i]), body(candidates[j]))
            if score >= duplicate_threshold:
                uf.union(i, j)
            elif score >= related_threshold:
                uf.union(i, j)
                related_edges.append((i, j))

    for a, b in related_edges:
        related_roots.add(uf.find(a))

    order: list[int] = []
    buckets: dict[int, list[int]] = {}
    for i in range(len(candidates)):
        root = uf.find(i)
        if root not in buckets:
            buckets[root] = []
            order.append(root)
        buckets[root].append(i)

    return [([candidates[i] for i in buckets[root]], root in related_roots)
            for root in order]


def _merge_detail(members: list[Any]) -> str:
    """The canonical body first, then each absorbed body under its
    ``Merged from <id> (<title>):`` lineage marker — the reference engine's
    ``mergeDetail``, matching :func:`clams.improvements.compaction.merge_detail`
    so both consolidation passes render the same merge identically: an
    absorbed member with no detail contributes its title instead of being
    dropped, and a body already seen (exact normalized match against the
    canonical or any earlier absorbed member) is never repeated."""
    parts: list[str] = []
    seen: set[str] = set()
    base = _field(members[0], "detail").strip()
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
            resolved_id(member), _field(member, "title").strip(), detail))
    return "\n\n".join(parts)


def normalize_lineage(ids: Iterable[str]) -> list[str]:
    """The deterministic form of a lineage: deduped, sorted by a stable key.

    A lineage is a *set* of member identifiers — the order the members
    happened to be grouped, unioned or received in carries no meaning.
    Emitting or hashing one straight from that incidental order would make
    repeated analysis over unchanged inputs order-dependent, so every
    lineage is normalized (deduped and sorted by the id itself) before it
    is hashed or emitted.
    """
    return sorted({str(i) for i in ids if str(i)})


def _lineage(members: list[Any]) -> list[str]:
    """Every member identifier, deduped and in normalized (sorted) order."""
    return normalize_lineage(resolved_id(member) for member in members)


def _consolidate(members: list[Any], related: bool) -> dict:
    """Fold one group into a single consolidated proposal."""
    canonical = members[0]
    proposal = {
        "target": _field(canonical, "target").strip(),
        "kind": _field(canonical, "kind"),
        "title": _field(canonical, "title"),
        "detail": (_merge_detail(members) if related
                   else _field(canonical, "detail")),
        "source": _field(canonical, "source"),
        "source_ids": _lineage(members),
    }
    proposal["proposal_key"] = proposal_key_of(members)
    return proposal


# -------------------------------------------------------------------- result
@dataclass
class IncrementalResult:
    """What one incremental analysis pass did.

    ``selected``/``proposals`` describe this run only: the improvements it
    analyzed (added or changed since the previous successful run) and the
    consolidations it applied. ``improvements`` is the full persisted
    compacted view, existing results included.
    """
    scanned: int = 0
    skipped: int = 0
    selected: list[str] = field(default_factory=list)
    proposals: list[dict] = field(default_factory=list)
    deduped: list[dict] = field(default_factory=list)
    improvements: list[dict] = field(default_factory=list)
    duplicates: int = 0
    merges: int = 0
    warnings: list[str] = field(default_factory=list)

    def as_response(self) -> dict:
        """The JSON payload of the analysis endpoint (the UI's wire shape)."""
        def public(row: dict) -> dict:
            return {k: v for k, v in row.items() if k != "proposal_key"}

        return {
            "improvements": [public(r) for r in self.improvements],
            "proposals": [public(r) for r in self.proposals],
            "selected": list(self.selected),
            "scanned": self.scanned,
            "skipped": self.skipped,
            "duplicates": self.duplicates,
            "merges": self.merges,
            "warnings": list(self.warnings),
        }


# --------------------------------------------------------------------- pass
def load_queue(conn) -> list[dict]:
    """The collected improvements: every row of the canonical queue."""
    return repo_improvements.list_proposals(conn, None)


def compact_records(records: Iterable[Any], *,
                    duplicate_threshold: Optional[float] = None,
                    related_threshold: Optional[float] = None,
                    ) -> dict:
    """Group posted improvement records without touching any store.

    The posted-records mode of the analyze endpoint (the reference engine's
    ``{"improvements": [...]}`` body): the same deterministic grouping as a
    queue pass — scope skips, duplicate collapse, related merge with folded
    bodies and lineage — but nothing is persisted and the stored queue is
    neither read nor written. Returns the consolidated list and the pass
    counters in the endpoint's wire shape. Thresholds are clamped and
    validated exactly like :func:`analyze_backlog`."""
    duplicate_threshold, related_threshold = apply_thresholds(
        duplicate_threshold, related_threshold)
    threshold_error = validate_thresholds(duplicate_threshold,
                                          related_threshold)
    if threshold_error:
        raise ValueError(threshold_error)
    records = list(records)
    candidates = [rec for rec in records if _in_scope(rec)]
    groups = _group(candidates, duplicate_threshold, related_threshold)
    improvements: list[dict] = []
    duplicates = merges = 0
    for members, related in groups:
        proposal = _consolidate(members, related)
        proposal.pop("proposal_key", None)
        improvements.append(proposal)
        if len(members) > 1:
            if related:
                merges += len(members) - 1
            else:
                duplicates += len(members) - 1
    return {"improvements": improvements, "scanned": len(records),
            "skipped": len(records) - len(candidates),
            "duplicates": duplicates, "merges": merges}


def analyze_backlog(conn, backlog: Optional[Iterable[Any]] = None, *,
                    now: Optional[str] = None,
                    duplicate_threshold: Optional[float] = None,
                    related_threshold: Optional[float] = None,
                    ) -> IncrementalResult:
    """One incremental compaction pass over the collected improvements.

    *backlog* defaults to the canonical queue (``improvement_proposals``,
    every status; terminal rows are skipped). Each run selects only the
    improvements whose ``last_analyzed_at`` is null (never analyzed) or whose
    stored content hash differs from the hash recorded at the previous
    analysis — added or changed since then — groups them, applies one
    consolidation per group idempotently, records the analyzed hash and
    stamps ``last_analyzed_at`` on every item it processed. An unchanged
    backlog selects nothing: zero new proposals, stored results untouched.

    The thresholds default to the module constants; non-positive values are
    clamped back to them and an inverted pair (related above duplicate) is
    rejected with ``ValueError`` before anything is scanned, exactly like the
    reference engine's option handling.
    """
    duplicate_threshold, related_threshold = apply_thresholds(
        duplicate_threshold, related_threshold)
    threshold_error = validate_thresholds(duplicate_threshold,
                                          related_threshold)
    if threshold_error:
        raise ValueError(threshold_error)
    ensure_schema(conn)
    stamp = now or repo_improvements.now_s()

    records = list(load_queue(conn) if backlog is None else backlog)
    candidates: list[Any] = []
    skipped = 0
    for record in records:
        if _in_scope(record):
            candidates.append(record)
        else:
            skipped += 1
    ordered = sorted(enumerate(candidates),
                     key=lambda pair: _sort_order(pair[1], pair[0]))
    candidates = [rec for _, rec in ordered]

    result = IncrementalResult(scanned=len(records), skipped=skipped)
    state = load_state(conn)
    hashes = {improvement_key(rec): content_hash(rec) for rec in candidates}

    def _in_analysis_scope(rec: Any) -> bool:
        """Never analyzed (no ``last_analyzed_at``) or changed since."""
        if not _field(rec, "last_analyzed_at").strip():
            return True
        key = improvement_key(rec)
        return state.get(key) != hashes[key]

    selected = [rec for rec in candidates if _in_analysis_scope(rec)]
    result.selected = [improvement_key(rec) for rec in selected]

    if selected:
        for members, related in _group(selected, duplicate_threshold,
                                       related_threshold):
            proposal = _consolidate(members, related)
            applied, row = _apply_result(conn, proposal, analyzed_at=stamp)
            if applied:
                result.proposals.append(row)
                if related:
                    result.merges += len(members) - 1
                else:
                    result.duplicates += len(members) - 1
            else:
                result.deduped.append(row)
        # Every processed item is recorded, even when its consolidation was
        # already applied — the hash marks it analyzed, not unproposed.
        record_state(conn, {improvement_key(rec): hashes[improvement_key(rec)]
                            for rec in selected}, analyzed_at=stamp)
        # and the queue row itself carries the stamp: last_analyzed_at plus
        # the analyzed hash on rows that were missing one.
        stamped = [(int(_field(rec, "id")), hashes[improvement_key(rec)])
                   for rec in selected
                   if _field(rec, "id").strip().isdigit()]
        if stamped:
            repo_improvements.mark_analyzed(conn, stamped, analyzed_at=stamp)

    result.improvements = list_results(conn)
    log.info("incremental improvement analysis: scanned %d, skipped %d, "
             "analyzed %d, proposed %d, deduped %d",
             result.scanned, result.skipped, len(result.selected),
             len(result.proposals), len(result.deduped))
    return result