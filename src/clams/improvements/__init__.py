"""Self-improvement proposals raised from terminated workflows.

Public surface: :func:`analyze_workflow` (one consolidated Claudio request,
validated proposals persisted through the improvements repository) and
:func:`analyze_on_terminal`, the guarded entry point the planner calls when a
workflow reaches a terminal state; :func:`compaction.compact_queue`, the
compaction pass that consolidates duplicate/related queued improvements into
one successor and writes the merge lineage (``source_ids``/``superseded_by``)
atomically, and :func:`consolidate_queue`, the semantic pass behind the same
Analysis button: the planner agent groups proposals that describe one change
in different words and the validated grouping is applied through the same
lineage writes; :func:`actions.apply_action`, the action flow that turns one
pending improvement into a skill or a GitHub issue in the Claudio or Clams
project and marks it done; and
:func:`analyze_backlog` (the :mod:`clams.improvements.analysis` module), the
incremental compaction pass behind the Analysis button: it analyzes only the
collected improvements added or changed since the previous successful run,
records a per-improvement content hash and applies consolidations
idempotently.
"""
from __future__ import annotations

from . import actions
from . import analysis as backlog_analysis
from .actions import ACTIONS, ActionError, PROJECTS, apply_action
from .analysis import (
    IncrementalResult,
    analyze_backlog,
    content_hash,
    improvement_key,
)
from .analyzer import (
    ANALYSIS_TIMEOUT_S,
    SOURCE,
    VALID_KINDS,
    VALID_TARGETS,
    AnalysisResult,
    analyze_on_terminal,
    analyze_workflow,
    build_prompt,
    existing_keys,
    gather_feedback,
    gather_postmortem,
    parse_proposals,
    persist_proposals,
    validate_proposal,
)
from .compaction import (
    DUPLICATE_THRESHOLD,
    RELATED_THRESHOLD,
    Compaction,
    CompactionResult,
    apply_groups,
    compact_queue,
)
from .consolidate import (
    AppliedGroup,
    ConsolidationResult,
    consolidate_queue,
)

__all__ = [
    "ANALYSIS_TIMEOUT_S",
    "SOURCE",
    "VALID_KINDS",
    "VALID_TARGETS",
    "ACTIONS",
    "ActionError",
    "PROJECTS",
    "AnalysisResult",
    "IncrementalResult",
    "actions",
    "analyze_backlog",
    "analyze_on_terminal",
    "analyze_workflow",
    "apply_action",
    "backlog_analysis",
    "build_prompt",
    "content_hash",
    "existing_keys",
    "gather_feedback",
    "gather_postmortem",
    "improvement_key",
    "parse_proposals",
    "persist_proposals",
    "validate_proposal",
    "DUPLICATE_THRESHOLD",
    "RELATED_THRESHOLD",
    "Compaction",
    "CompactionResult",
    "apply_groups",
    "compact_queue",
    "AppliedGroup",
    "ConsolidationResult",
    "consolidate_queue",
]
