"""The ContextProvider contract, plus the guard rails that make an optional
provider impossible to fail a task with.

Every provider (the built-in SQLite one and the opt-in external ones) exposes
exactly five operations:

``append(event)``  durably record one event, returning it with ``seq`` and
                   ``created_at`` filled in.
``recent(...)``    the newest events of a workflow, optionally filtered by kind.
``recall(...)``    promoted, project-durable memory relevant to a query.
``learn(...)``     promote one event into project memory (idempotent upsert).
``purge(...)``     retention: drop a workflow's events.

Nothing else. There is deliberately no update/delete-an-event operation: the
log is append-only so the planner can replay it deterministically.

:class:`CircuitBreaker` + :func:`call_with_timeout` +
:class:`ResilientProvider` are the safety net around the opt-in providers.
A context provider is an enrichment, never a dependency: if mem0 or graphiti is
down, slow, or misconfigured, the task must still run. So every mirrored call is
(a) time-boxed to :data:`PROVIDER_TIMEOUT_S` and (b) swallowed on any error, and
after :data:`CIRCUIT_FAILURE_THRESHOLD` consecutive failures the breaker opens
and stops calling the provider for :data:`CIRCUIT_OPEN_S` seconds.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Iterable, Optional, Protocol, runtime_checkable

from ..events import ContextEvent

__all__ = [
    "ContextProvider",
    "ProviderUnavailable",
    "PROVIDER_TIMEOUT_S",
    "CIRCUIT_FAILURE_THRESHOLD",
    "CIRCUIT_OPEN_S",
    "CircuitBreaker",
    "call_with_timeout",
    "ResilientProvider",
    "MirroredProvider",
]

log = logging.getLogger("clams.context")

#: Hard wall-clock budget for one call into an optional provider.
PROVIDER_TIMEOUT_S = 2.0

#: Consecutive failures that trip the breaker open.
CIRCUIT_FAILURE_THRESHOLD = 3

#: How long the breaker stays open before a trial call is allowed again.
CIRCUIT_OPEN_S = 60.0


class ProviderUnavailable(RuntimeError):
    """An optional provider is not installed / configured / reachable."""


@runtime_checkable
class ContextProvider(Protocol):
    """Structural contract every context provider satisfies."""

    name: str

    def append(self, event: ContextEvent) -> ContextEvent:
        """Persist ``event``; return the stored copy (with ``seq``)."""
        ...

    def recent(self, workflow_id: str, kinds: Optional[Iterable[str]] = None,
               limit: int = 20) -> list[ContextEvent]:
        """Newest events of ``workflow_id``, oldest first."""
        ...

    def recall(self, workflow_id: str, query: str = "", *,
               limit: int = 5) -> list[ContextEvent]:
        """Promoted memory relevant to ``query`` ([] when promotion is off)."""
        ...

    def learn(self, project_key: str, event: ContextEvent, *,
              key: Optional[str] = None) -> None:
        """Upsert ``event`` into durable project memory."""
        ...

    def purge(self, workflow_id: str) -> int:
        """Drop ``workflow_id``'s events; return how many went away."""
        ...


# ------------------------------------------------------------------- breaker
class CircuitBreaker:
    """Opens after ``threshold`` consecutive failures, closes after ``open_s``.

    Thread-safe and monotonic-clock based; ``allow()`` is the only call a
    hot path needs.
    """

    def __init__(self, threshold: int = CIRCUIT_FAILURE_THRESHOLD,
                 open_s: float = CIRCUIT_OPEN_S):
        self.threshold = threshold
        self.open_s = open_s
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: Optional[float] = None
        self._tripped = 0

    @property
    def open(self) -> bool:
        with self._lock:
            return self._opened_at is not None

    @property
    def trips(self) -> int:
        with self._lock:
            return self._tripped

    @property
    def failures(self) -> int:
        with self._lock:
            return self._failures

    def allow(self) -> bool:
        """False while the circuit is open (skip the provider entirely)."""
        with self._lock:
            if self._opened_at is None:
                return True
            if time.monotonic() - self._opened_at >= self.open_s:
                # half-open: let exactly one trial call through
                self._opened_at = None
                self._failures = self.threshold - 1
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold and self._opened_at is None:
                self._opened_at = time.monotonic()
                self._tripped += 1
                log.warning("context provider circuit opened after %d "
                            "consecutive failures (cooling off %.0fs)",
                            self._failures, self.open_s)


def call_with_timeout(fn: Any, *args: Any, timeout: float = PROVIDER_TIMEOUT_S,
                      **kwargs: Any) -> tuple[bool, Any, Optional[BaseException]]:
    """Run ``fn`` on a daemon thread, abandoning it after ``timeout`` seconds.

    Returns ``(ok, value, error)`` and never raises: a timeout or an exception
    comes back as ``error``. The abandoned thread is a daemon, so a hung
    provider can delay nothing at exit either.
    """
    box: dict[str, Any] = {}
    done = threading.Event()

    def runner() -> None:
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - swallowed by contract
            box["error"] = exc
        finally:
            done.set()

    t = threading.Thread(target=runner, name="clams-context-provider",
                         daemon=True)
    try:
        t.start()
    except (RuntimeError, OSError) as exc:      # thread could not be created
        return False, None, exc
    if not done.wait(timeout):
        return False, None, TimeoutError(
            f"context provider call {getattr(fn, '__name__', fn)!r} exceeded "
            f"{timeout}s")
    if "error" in box:
        return False, None, box["error"]
    return True, box.get("value"), None


class ResilientProvider:
    """Wrap an optional provider so it can never break a task.

    Every call is time-boxed and error-swallowed, and once the breaker is open
    the provider is not called at all until it cools off. ``fallback`` supplies
    the value returned on failure (e.g. the durable SQLite result).
    """

    def __init__(self, inner: Any, *, timeout: float = PROVIDER_TIMEOUT_S,
                 breaker: Optional[CircuitBreaker] = None,
                 fallback: Any = None, name: Optional[str] = None):
        self.inner = inner
        self.timeout = timeout
        self.breaker = breaker or CircuitBreaker()
        self.fallback = fallback
        self.name = name or getattr(inner, "name", "provider")

    def _call(self, method: str, *args: Any, default: Any = None,
              **kwargs: Any) -> Any:
        if not self.breaker.allow():
            log.debug("context provider %s skipped: circuit open", self.name)
            return self.fallback if default is None else default
        fn = getattr(self.inner, method, None)
        if fn is None:
            self.breaker.record_failure()
            return default
        ok, value, err = call_with_timeout(fn, *args, timeout=self.timeout,
                                           **kwargs)
        if ok:
            self.breaker.record_success()
            return value
        log.warning("context provider %s.%s failed, ignoring: %r",
                    self.name, method, err)
        self.breaker.record_failure()
        return self.fallback if default is None and self.fallback is not None \
            else default


class MirroredProvider:
    """Durable-first provider: write SQLite, then mirror to an optional one.

    The SQLite write happens first and is committed before the mirror is
    touched, so a mirror that raises, hangs or is unconfigured leaves the row
    durable and the caller none the wiser. ``mirror=None`` (the default
    configuration) makes this a plain pass-through to the builtin provider.
    """

    name = "builtin+mirror"

    def __init__(self, primary: Any, mirror: Optional[Any] = None, *,
                 timeout: float = PROVIDER_TIMEOUT_S):
        self.primary = primary
        self.mirror = (ResilientProvider(mirror, timeout=timeout)
                       if mirror is not None else None)
        if self.mirror is not None:
            self.name = f"{getattr(primary, 'name', 'primary')}+" \
                        f"{getattr(mirror, 'name', 'mirror')}"

    @property
    def healthy(self) -> bool:
        """False once the mirror's breaker has opened (surfaced as health)."""
        return self.mirror is None or not self.mirror.breaker.open

    def append(self, event: ContextEvent) -> ContextEvent:
        stored = self.primary.append(event)          # durable first, always
        if self.mirror is not None:
            self.mirror._call("append", stored, default=stored)
        return stored

    def recent(self, workflow_id: str, kinds: Optional[Iterable[str]] = None,
               limit: int = 20) -> list[ContextEvent]:
        return self.primary.recent(workflow_id, kinds, limit)

    def recall(self, workflow_id: str, query: str = "", *,
               limit: int = 5) -> list[ContextEvent]:
        if self.mirror is None:
            return self.primary.recall(workflow_id, query, limit=limit)
        got = self.mirror._call("recall", workflow_id, query, limit=limit,
                                 default=None)
        if got is not None:
            return list(got)
        return self.primary.recall(workflow_id, query, limit=limit)

    def learn(self, project_key: str, event: ContextEvent, *,
              key: Optional[str] = None) -> None:
        self.primary.learn(project_key, event, key=key)
        if self.mirror is not None:
            self.mirror._call("learn", project_key, event, key=key,
                              default=None)

    def purge(self, workflow_id: str) -> int:
        n = self.primary.purge(workflow_id)
        if self.mirror is not None:
            self.mirror._call("purge", workflow_id, default=0)
        return n
