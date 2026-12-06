"""Backwards-compatible alias for the canonical queue repository.

The schema for ``improvement_proposals`` is owned by
``migrations/024_improvement_proposals.sql`` and by
:mod:`clams.db.repo_improvements` alone. This module used to carry its own
inline copy of the DDL and a second, slightly different set of queries, which
meant two modules could disagree about the shape of one table. It is now a
pure re-export: no schema of its own, no queries of its own.

It exists only because ``clams.api.improvements_api`` (and its tests) import
the repository under this name. New code should import
``clams.db.repo_improvements`` directly.
"""
from __future__ import annotations

from ..db.repo_improvements import (  # noqa: F401  (re-export surface)
    DECIDABLE_STATUSES, STATUS_ACCEPTED, STATUS_FILED, STATUS_PENDING,
    STATUS_REFUSED, TABLE, as_dict, backfill_content_hashes,
    content_hash_for, counts_by_status, delete_by_status, delete_proposals,
    ensure_schema, get_proposal, insert_proposal, list_by_status,
    list_proposals, mark_accepted, mark_analyzed, mark_filed,
    normalize_improvement_content, now_s, set_decision, set_lineage,
)

__all__ = [
    "DECIDABLE_STATUSES", "STATUS_ACCEPTED", "STATUS_FILED", "STATUS_PENDING",
    "STATUS_REFUSED", "TABLE", "as_dict", "backfill_content_hashes",
    "content_hash_for", "counts_by_status", "delete_by_status",
    "delete_proposals", "ensure_schema", "get_proposal", "insert_proposal",
    "list_by_status", "list_proposals", "mark_accepted", "mark_analyzed",
    "mark_filed",
    "normalize_improvement_content", "now_s", "set_decision", "set_lineage",
]
