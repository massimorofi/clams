"""mem0 context provider — opt-in stub, never selected by default.

Selected only with ``CLAMS_CONTEXT_PROVIDER=mem0``. This build ships the
integration point, not the client: every call raises
:class:`~clams.context.providers.base.ProviderUnavailable`, which the
:class:`~clams.context.providers.base.ResilientProvider` wrapping it swallows
(and trips the breaker on) so a task can never fail because of it.

Wiring a real mem0 deployment later means replacing ``_client()`` with an httpx
call to ``settings.mem0_api_url`` and keeping the same five methods.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from ..events import ContextEvent
from .base import ProviderUnavailable

__all__ = ["Mem0ContextProvider", "DEFAULT_SELECTED"]

#: Opt-in only: the factory must never fall back to this provider.
DEFAULT_SELECTED = False


class Mem0ContextProvider:
    """Placeholder mem0 provider (unconfigured -> raises, never selected)."""

    name = "mem0"

    def __init__(self, settings: Optional[Any] = None):
        self.settings = settings

    def _client(self) -> Any:
        raise ProviderUnavailable(
            "mem0 context provider is not configured in this build "
            "(set CLAMS_CONTEXT_PROVIDER=mem0 only once a mem0 endpoint is "
            "reachable)")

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
