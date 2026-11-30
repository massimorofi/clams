"""Context providers: the builtin SQLite one plus the opt-in externals.

Selection rule (enforced by :func:`build_provider`): the builtin provider is
always the durable primary. ``mem0`` and ``graphiti`` are opt-in mirrors only —
they are never the default and never a fallback, and every call into them is
time-boxed and error-swallowed by :class:`ResilientProvider`.
"""
from __future__ import annotations

from typing import Any, Optional

from .base import (CIRCUIT_FAILURE_THRESHOLD, CIRCUIT_OPEN_S,
                   MirroredProvider, ProviderUnavailable, PROVIDER_TIMEOUT_S,
                   CircuitBreaker, ContextProvider, ResilientProvider,
                   call_with_timeout)
from .builtin import BuiltinContextProvider
from .graphiti import GraphitiContextProvider
from .mem0 import Mem0ContextProvider

__all__ = [
    "ContextProvider",
    "ProviderUnavailable",
    "BuiltinContextProvider",
    "Mem0ContextProvider",
    "GraphitiContextProvider",
    "MirroredProvider",
    "ResilientProvider",
    "CircuitBreaker",
    "call_with_timeout",
    "PROVIDER_TIMEOUT_S",
    "CIRCUIT_FAILURE_THRESHOLD",
    "CIRCUIT_OPEN_S",
    "OPTIONAL_PROVIDERS",
    "build_provider",
]

#: name -> class for the opt-in providers. Absent "builtin" on purpose: the
#: builtin is the primary, not an option that can be chosen away.
OPTIONAL_PROVIDERS: dict[str, type] = {
    "mem0": Mem0ContextProvider,
    "graphiti": GraphitiContextProvider,
}


def build_provider(conn: Any, settings: Optional[Any] = None, *,
                   timeout: float = PROVIDER_TIMEOUT_S
                   ) -> MirroredProvider:
    """Durable builtin provider, mirrored to ``settings.context_provider``.

    ``claudio`` (the default) and ``off`` mean "builtin only, no mirror".
    ``mem0`` / ``graphiti`` attach that provider as a guarded mirror: if it
    raises, hangs past ``timeout`` or is unconfigured, the SQLite row it was
    mirroring stays committed and the caller sees no exception.
    """
    primary = BuiltinContextProvider(conn, settings)
    choice = str(getattr(settings, "context_provider", "claudio") or "claudio")
    cls = OPTIONAL_PROVIDERS.get(choice.lower())
    if cls is None:
        return MirroredProvider(primary, None)
    return MirroredProvider(primary, cls(settings), timeout=timeout)
