"""Self-improvement proposals raised from terminated workflows.

Public surface: :func:`analyze_workflow` (one consolidated Claudio request,
validated proposals persisted through the improvements repository) and
:func:`analyze_on_terminal`, the guarded entry point the planner calls when a
workflow reaches a terminal state.
"""
from __future__ import annotations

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

__all__ = [
    "ANALYSIS_TIMEOUT_S",
    "SOURCE",
    "VALID_KINDS",
    "VALID_TARGETS",
    "AnalysisResult",
    "analyze_on_terminal",
    "analyze_workflow",
    "build_prompt",
    "existing_keys",
    "gather_feedback",
    "gather_postmortem",
    "parse_proposals",
    "persist_proposals",
    "validate_proposal",
]
