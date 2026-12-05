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

Grouping mirrors the ``internal/improvementanalysis`` engine: normalized
text (case-folded, split on non-alphanumerics, stop words dropped), the
better of token-set overlap and a sequence ratio, union-find so transitive
links still become one group, and grouping never crosses targets.

Incremental by design. Every collected improvement carries a **content hash**
(sha256 over its normalized target/title/detail) persisted in
``improvement_analysis_state``, one row per improvement. Each run

1. selects only the improvements **added or changed** since the previous
   successful analysis (recorded hash != current content hash),
2. records the analyzed hash for **every item it processes**, and
3. applies its consolidations **idempotently**: a proposal is identified by
   ``sha256(target | normalized title)`` and stored in
   ``improvement_analysis_results`` under a ``UNIQUE`` key, so a consolidation
   that was already applied is never proposed again.

Re-running the pass over an unchanged backlog therefore selects nothing,
proposes nothing and leaves the stored results byte-identical; appending one
new improvement makes the next run analyze only that item.

Everything the pass writes lives in the two tables this module owns (created
by :func:`ensure_schema`, statement-by-statement so it is safe inside an
open transaction); the collected queue itself is never mutated — absorbed
members stay queued for the operator's existing dismiss/file actions.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Iterable, Optional

from ..db import repo_improvements

log = logging.getLogger("clams.improvements.analysis")

#: Recorded as ``source`` on a consolidated entry when the canonical member
#: does not name its own origin (mirrors the Go engine's Source constant).
SOURCE = "improvement-analysis"

#: Queue statuses out of the compaction scope: a filed proposal already has
#: its issue and a refused one was rejected on purpose.
TERMINAL_STATUSES = ("filed", "refused")

#: Text-similarity cut-offs, mirroring the Go engine's defaults: at or above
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

#: Connectives that carry no signal when deciding whether two improvements
#: ask for the same change; dropped before comparison (the Go engine's list).
_STOP_WORDS = frozenset({
    "a", "about", "an", "and", "are", "as", "at", "be", "because", "but",
    "by", "can", "could", "did", "do", "does", "for", "from", "had", "has",
    "have", "how", "if", "in", "into", "is", "it", "its", "may", "must",
    "not", "of", "on", "or", "our", "should", "so", "than", "that", "the",
    "their", "them", "then", "this", "to", "too", "was", "we", "were", "when",
    "where", "which", "who", "why", "will", "with", "would",
})

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


# --------------------------------------------------------------- text utils
def normalize_text(text: Any) -> str:
    """Case-folded, stop-word-free, single-spaced comparable form of *text*."""
    tokens = [t for t in _TOKEN_RE.findall(str(text or "").casefold())
              if t not in _STOP_WORDS]
    return " ".join(tokens)


def tokens(text: Any) -> list[str]:
    """The normalized token slice of *text*."""
    normalized = normalize_text(text)
    return normalized.split() if normalized else []


def _jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    set_a, set_b = set(a), set(b)
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def similarity(a: Any, b: Any) -> float:
    """How much two texts ask for, in [0, 1]: token overlap or sequence ratio.

    The better of the two, mirroring the Go engine: token-set overlap is
    robust to reordering and extra prose, the sequence ratio to typos and
    short paraphrases that share few exact words.
    """
    norm_a, norm_b = normalize_text(a), normalize_text(b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    score = _jaccard(tokens(norm_a), tokens(norm_b))
    ratio = SequenceMatcher(None, norm_a, norm_b).ratio()
    return max(score, ratio)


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
    """The semantic content hash of one collected improvement.

    sha256 over the normalized target, title and detail: a re-wording that
    normalization folds (case, punctuation, stop words) is the same content
    and is not re-analyzed, while any change the analysis would actually see
    produces a new hash.
    """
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


def proposal_key_of(proposal: dict) -> str:
    """The consolidation identity: target plus normalized canonical title.

    Two runs proposing the same consolidation — even from different member
    ids or raw wordings — derive the same key, which is what makes the apply
    step idempotent.
    """
    seed = (f"{_target(proposal)}|"
            f"{normalize_text(_field(proposal, 'title'))}")
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _apply_result(conn, proposal: dict, *, analyzed_at: str) -> tuple[bool, dict]:
    """Store one consolidation unless it was already applied.

    Returns ``(applied, row)``: an existing consolidation is left exactly as
    it is (never updated, never duplicated), so a re-run over an unchanged
    backlog cannot re-propose it.
    """
    key = proposal["proposal_key"]
    existing = get_result_by_key(conn, key)
    if existing is not None:
        return False, existing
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


def _group(candidates: list[Any]) -> list[tuple[list[Any], bool]]:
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
            if score >= DUPLICATE_THRESHOLD:
                uf.union(i, j)
            elif score >= RELATED_THRESHOLD:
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
    """The canonical body first, then each absorbed body under its lineage id."""
    parts: list[str] = []
    canonical_detail = _field(members[0], "detail").strip()
    if canonical_detail:
        parts.append(canonical_detail)
    canonical_norm = normalize_text(canonical_detail)
    for member in members[1:]:
        detail = _field(member, "detail").strip()
        if not detail:
            continue
        normalized = normalize_text(detail)
        if normalized and normalized in canonical_norm:
            continue  # the canonical already says it
        parts.append(f"[from {resolved_id(member)}] {detail}")
    return "\n\n".join(parts)


def _lineage(members: list[Any]) -> list[str]:
    """Every member identifier, canonical first, deduped."""
    out: list[str] = []
    seen: set[str] = set()
    for member in members:
        rid = resolved_id(member)
        if rid and rid not in seen:
            seen.add(rid)
            out.append(rid)
    return out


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
    proposal["proposal_key"] = proposal_key_of(proposal)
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


def analyze_backlog(conn, backlog: Optional[Iterable[Any]] = None, *,
                    now: Optional[str] = None) -> IncrementalResult:
    """One incremental compaction pass over the collected improvements.

    *backlog* defaults to the canonical queue (``improvement_proposals``,
    every status; terminal rows are skipped). Each run selects only the
    improvements whose content hash is missing or differs from the recorded
    analyzed hash — added or changed since the previous successful analysis —
    groups them, applies one consolidation per group idempotently, and
    records the analyzed hash for every item it processed. An unchanged
    backlog selects nothing: zero new proposals, stored results untouched.
    """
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
    selected = [rec for rec in candidates
                if state.get(improvement_key(rec)) != hashes[improvement_key(rec)]]
    result.selected = [improvement_key(rec) for rec in selected]

    if selected:
        for members, related in _group(selected):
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

    result.improvements = list_results(conn)
    log.info("incremental improvement analysis: scanned %d, skipped %d, "
             "analyzed %d, proposed %d, deduped %d",
             result.scanned, result.skipped, len(result.selected),
             len(result.proposals), len(result.deduped))
    return result