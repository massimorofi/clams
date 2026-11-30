"""Workflow context: an append-only event log plus pluggable memory providers.

Public surface:

``ContextEvent``          one validated, scrubbed unit of durable context.
``KINDS``                 objective|decision|change|failure|convention|
                          question|answer|checkpoint|plan.
``ContextProvider``       the append/recent/recall/learn/purge protocol.
``BuiltinContextProvider``the SQLite default (always the durable primary).
``build_provider``        factory: builtin + guarded opt-in mirror.

Two invariants the rest of Clams may rely on:

1. Nothing is persisted un-scrubbed — every provider path runs
   ``ContextEvent.scrub()`` before writing, so a token in a failing command's
   stderr cannot be replayed into the next prompt of the workflow.
2. A context provider can never fail a task. The builtin is local SQLite; the
   opt-in externals (mem0, graphiti) are mirrors behind a 2s timeout and a
   circuit breaker, and their exceptions are swallowed and logged.
"""
from __future__ import annotations

from typing import Any, Optional

from .events import (BODY_MAX_CHARS, KINDS, REDACTED, SECRET_PATTERNS,
                     TITLE_MAX_CHARS, ContextEvent, ContextEventError,
                     normalize_body, normalize_title, scrub_text, summarize)
from .providers import (CIRCUIT_FAILURE_THRESHOLD, CIRCUIT_OPEN_S,
                        PROVIDER_TIMEOUT_S, BuiltinContextProvider,
                        CircuitBreaker, ContextProvider,
                        GraphitiContextProvider, Mem0ContextProvider,
                        MirroredProvider, ProviderUnavailable,
                        ResilientProvider, build_provider, call_with_timeout)

__all__ = [
    "ContextEvent",
    "ContextEventError",
    "KINDS",
    "TITLE_MAX_CHARS",
    "BODY_MAX_CHARS",
    "REDACTED",
    "SECRET_PATTERNS",
    "scrub_text",
    "normalize_title",
    "normalize_body",
    "summarize",
    "ContextProvider",
    "BuiltinContextProvider",
    "Mem0ContextProvider",
    "GraphitiContextProvider",
    "MirroredProvider",
    "ResilientProvider",
    "CircuitBreaker",
    "ProviderUnavailable",
    "call_with_timeout",
    "build_context_provider",
    "build_provider",
    "PROVIDER_TIMEOUT_S",
    "CIRCUIT_FAILURE_THRESHOLD",
    "CIRCUIT_OPEN_S",
]


def build_context_provider(conn: Any, settings: Optional[Any] = None, *,
                           timeout: float = PROVIDER_TIMEOUT_S
                           ) -> MirroredProvider:
    """Context provider for ``conn``: always durable, never a task failure.

    Thin re-export of :func:`clams.context.providers.build_provider` so callers
    depend on ``clams.context`` rather than the package layout.
    """
    return build_provider(conn, settings, timeout=timeout)
