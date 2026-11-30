"""Graphiti (temporal knowledge graph) context provider — opt-in stub.

Selected only with ``CLAMS_CONTEXT_PROVIDER=graphiti``; never a default and
never a fallback. Every call raises
:class:`~clams.context.providers.base.ProviderUnavailable`, which the
:class:`~clams.context.providers.base.ResilientProvider` around it swallows, so
an unreachable or half-configured Graphiti deployment degrades the context
quality and nothing else.

A real implementation maps ``append`` onto Graphiti episode ingestion and
``recall`` onto its hybrid search, keeping the same five methods.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from ..events import ContextEvent
from .base import ProviderUnavailable

__all__ = ["GraphitiContextProvider", "DEFAULT_SELECTED"]

#: Opt-in only: the factory must never fall back to this provider.
DEFAULT_SELECTED = False


class GraphitiContextProvider:
    """Placeholder Graphiti provider (unconfigured -> raises, never selected)."""

    name = "graphiti"

    def __init__(self, settings: Optional[Any] = None):
        self.settings = settings

    def _client(self) -> Any:
        raise ProviderUnavailable(
            "graphiti context provider is not configured in this build "
            "(set CLAMS_CONTEXT_PROVIDER=graphiti only once a Graphiti "
            "deployment is reachable)")

    def append(self, event: ContextEvent) -> ContextEvent:
        self._client()
        return event

    def recent(self, workflow_id: str, kinds: Optional[Iterable[str]] = None,
               limit: int = 20) -> list[ContextEvent]:
        self._client()
        return []

    def recall(self, workflow_id: str, query: str = "", *,
               limit: int = 5) -> list[ContextEvent]:
        self._client()
        return []

    def learn(self, project_key: str, event: ContextEvent, *,
              key: Optional[str] = None) -> None:
        self._client()

    def purge(self, workflow_id: str) -> int:
        self._client()
        return 0
