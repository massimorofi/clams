"""Readiness-gated dispatch of filesystem-dependent tasks.

The planner promotes a task the moment its dependencies land, but a task that
needs a checkout on disk fails — expensively, after a full agent session has
started — when the workspace was never populated. This module puts a cheap
filesystem check in front of the dispatch decision so the failure is handled
up front instead of being discovered (and recovered from) by the agent:

* workspace ``ready``: the task dispatches normally, unchanged.
* workspace ``missing``/``empty`` and a checkout flow is available: the
  checkout is triggered and the dispatch is *deferred* to a later cycle, when
  the tree exists.
* workspace ``missing``/``empty`` and no checkout capability: the task is
  flagged for remote inspection (``metadata["remote_inspection"]`` and
  ``status``) *before* dispatch, so the executor and any UI reading task
  metadata know up front that the agent must work from the remote repository
  rather than a local tree.

Filesystem-independent tasks never touch the readiness gate: they dispatch
exactly as before, with no filesystem check performed.

Every collaborator is injected (dispatch sink, checkout capability and
trigger, readiness checker, filesystem-dependence predicate) so the gate is
testable without a database or a bus, and so the planner can wrap its existing
dispatch loop with it without this module importing the DB layer.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .workspace_readiness import WorkspaceReadiness, check_workspace_readiness

__all__ = [
    "CHECKOUT_PENDING_KEY",
    "DispatchAction",
    "DispatchOutcome",
    "REMOTE_INSPECTION_KEY",
    "ReadinessDispatcher",
]

#: metadata key marking a task that dispatches without a local checkout
REMOTE_INSPECTION_KEY = "remote_inspection"
#: metadata key marking a task whose dispatch waits on a triggered checkout
CHECKOUT_PENDING_KEY = "checkout_pending"


class DispatchAction:
    """The two outcomes a gated dispatch attempt can have."""

    DISPATCHED = "dispatched"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class DispatchOutcome:
    """What the gate decided for one task.

    ``action`` is a :class:`DispatchAction` value; ``readiness`` is the
    classification that drove the decision (``None`` when the gate was not
    consulted, i.e. a filesystem-independent task); ``checkout_triggered``
    and ``remote_inspection`` record which remediation path was taken.
    """

    action: str
    task: dict
    readiness: Optional[WorkspaceReadiness] = None
    checkout_triggered: bool = False
    remote_inspection: bool = False
    reason: str = ""


def _default_is_filesystem_dependent(task: dict) -> bool:
    """A task needs a local checkout unless it says otherwise.

    An explicit ``requires_filesystem`` key always wins; otherwise the task is
    filesystem-dependent iff it names a workspace path to work in.
    """
    if "requires_filesystem" in task:
        return bool(task["requires_filesystem"])
    return bool(task.get("workspace_path") or task.get("workspace"))


class ReadinessDispatcher:
    """Dispatch gate: check workspace readiness before handing a task over.

    ``dispatch`` is the sink that actually sends a ready task (called with the
    task dict, after any flags have been stamped on it). ``checkout_available``
    answers whether a checkout flow can populate the workspace for this task;
    ``trigger_checkout(task, path)`` starts that flow. When no checkout flow
    exists, the task is flagged for remote inspection and dispatched anyway.
    """

    def __init__(
        self,
        dispatch: Callable[[dict], None],
        *,
        checkout_available: Optional[Callable[[dict], bool]] = None,
        trigger_checkout: Optional[Callable[[dict, str], None]] = None,
        readiness_check: Callable[..., WorkspaceReadiness] = (
            check_workspace_readiness
        ),
        is_filesystem_dependent: Optional[Callable[[dict], bool]] = None,
    ) -> None:
        if not callable(dispatch):
            raise TypeError("dispatch must be callable")
        if (checkout_available is None) != (trigger_checkout is None):
            raise ValueError(
                "checkout_available and trigger_checkout must be provided "
                "together"
            )
        self._dispatch = dispatch
        self._checkout_available = checkout_available or (lambda task: False)
        self._trigger_checkout = trigger_checkout
        self._readiness_check = readiness_check
        self._is_fs_dependent = (
            is_filesystem_dependent or _default_is_filesystem_dependent
        )

    def dispatch_task(self, task: dict) -> DispatchOutcome:
        """Apply the readiness gate to ``task`` and act on the result."""
        if not self._is_fs_dependent(task):
            self._dispatch(task)
            return DispatchOutcome(
                action=DispatchAction.DISPATCHED,
                task=task,
                reason="filesystem-independent: dispatched unchanged",
            )
        path = task.get("workspace_path") or task.get("workspace")
        if not path:
            self._dispatch(task)
            return DispatchOutcome(
                action=DispatchAction.DISPATCHED,
                task=task,
                reason="no workspace path declared: dispatched unchanged",
            )
        readiness = self._readiness_check(path)
        if readiness.is_ready:
            self._dispatch(task)
            return DispatchOutcome(
                action=DispatchAction.DISPATCHED,
                task=task,
                readiness=readiness,
                reason="workspace ready",
            )
        if self._checkout_available(task):
            self._trigger_checkout(task, readiness.path)
            task.setdefault("metadata", {})[CHECKOUT_PENDING_KEY] = True
            return DispatchOutcome(
                action=DispatchAction.DEFERRED,
                task=task,
                readiness=readiness,
                checkout_triggered=True,
                reason=(
                    f"workspace {readiness.status}: checkout triggered, "
                    "dispatch deferred"
                ),
            )
        metadata = task.setdefault("metadata", {})
        metadata[REMOTE_INSPECTION_KEY] = True
        task["status"] = DispatchAction.DISPATCHED
        self._dispatch(task)
        return DispatchOutcome(
            action=DispatchAction.DISPATCHED,
            task=task,
            readiness=readiness,
            remote_inspection=True,
            reason=(
                f"workspace {readiness.status} and no checkout capability: "
                "flagged for remote inspection before dispatch"
            ),
        )

    def dispatch_all(self, tasks) -> list[DispatchOutcome]:
        """Gate each task in order; returns one outcome per task."""
        return [self.dispatch_task(task) for task in tasks]
