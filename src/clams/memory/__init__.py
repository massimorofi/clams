"""Durable project memory: data model + persistence layer.

Owns the ``project_memories`` schema (``decay.ensure_schema``), the single
source of truth for the decay rule (``decay``) and the storage-access /
validation layer every caller (CLI today, HTTP API next) goes through
(``store``). Spec: ``todo/memory_management_specs.md``.

No HTTP here: endpoints live in ``clams.api`` and must call into this package
rather than re-implement any of it.
"""
from __future__ import annotations

from . import decay, store  # noqa: F401
from .decay import (  # noqa: F401
    MEMORY_DECAY_DAYS,
    MEMORY_DECAY_FACTOR,
    MEMORY_DROP_BELOW,
    DecayEvaluation,
    ensure_schema,
)
from .store import MemoryConflict, MemoryNotFound  # noqa: F401

__all__ = [
    "MEMORY_DECAY_DAYS",
    "MEMORY_DECAY_FACTOR",
    "MEMORY_DROP_BELOW",
    "DecayEvaluation",
    "MemoryConflict",
    "MemoryNotFound",
    "decay",
    "ensure_schema",
    "store",
]
