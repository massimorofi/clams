"""Self-improvement proposals raised from terminated workflows.

Public surface: :func:`analyze_workflow` (one consolidated Claudio request,
validated proposals persisted through the improvements repository) and
:func:`analyze_on_terminal`, the guarded entry point the planner calls when a
workflow reaches a terminal state; :func:`compaction.compact_queue`, the
compaction pass that consolidates duplicate/related queued improvements into
one successor and writes the merge lineage (``source_ids``/``superseded_by``)
atomically; plus :func:`actions.apply_action`, the action flow that turns one
pending improvement into a skill or a GitHub issue in the Claudio or Clams
project and marks it done.
"""
from __future__ import annotations

from . import actions
from .actions import ACTIONS, ActionError, PROJECTS, apply_action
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
    compact_queue,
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
    "actions",
    "analyze_on_terminal",
    "analyze_workflow",
    "apply_action",
    "build_prompt",
    "existing_keys",
    "gather_feedback",
    "gather_postmortem",
    "parse_proposals",
    "persist_proposals",
    "validate_proposal",
    "DUPLICATE_THRESHOLD",
    "RELATED_THRESHOLD",
    "Compaction",
    "CompactionResult",
    "compact_queue",
]
