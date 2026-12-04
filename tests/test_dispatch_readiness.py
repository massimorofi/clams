"""Unit tests for clams.dispatcher: readiness-gated dispatch."""
from __future__ import annotations

import copy

import pytest

from clams.dispatcher import (
    CHECKOUT_PENDING_KEY,
    REMOTE_INSPECTION_KEY,
    DispatchAction,
    DispatchOutcome,
    ReadinessDispatcher,
)
from clams.workspace_readiness import WorkspaceStatus, check_workspace_readiness


def make_task(tmp_path, *, task_id="t1", **extra):
    task = {
        "task_id": task_id,
        "workflow_id": "w1",
        "workspace_path": str(tmp_path / "checkout"),
        "status": "ready",
    }
    task.update(extra)
    return task


def ready_workspace(tmp_path):
    ws = tmp_path / "checkout"
    ws.mkdir()
    (ws / "file.txt").write_text("content")
    return ws


class Sink:
    """Dispatch sink recording a snapshot of each task at dispatch time."""

    def __init__(self):
        self.calls = []

    def __call__(self, task):
        self.calls.append(
            {
                "task_id": task["task_id"],
                "metadata": copy.deepcopy(task.get("metadata", {})),
                "status": task.get("status"),
            }
        )

    @property
    def dispatched_ids(self):
        return [call["task_id"] for call in self.calls]


class CheckoutSpy:
    def __init__(self, available=True):
        self.available = available
        self.calls = []

    def is_available(self, task):
        return self.available

    def trigger(self, task, path):
        self.calls.append((task["task_id"], path))


class ReadinessSpy:
    """Wraps the real check and counts calls, to prove when the gate runs."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        return self.inner(path)


class TestReadyWorkspace:
    """(a) A ready workspace dispatches normally."""

    def test_ready_dispatches_normally(self, tmp_path):
        ready_workspace(tmp_path)
        sink = Sink()
        outcome = ReadinessDispatcher(sink).dispatch_task(make_task(tmp_path))
        assert outcome.action == DispatchAction.DISPATCHED
        assert sink.dispatched_ids == ["t1"]

    def test_ready_sets_no_flags(self, tmp_path):
        ready_workspace(tmp_path)
        sink = Sink()
        ReadinessDispatcher(sink).dispatch_task(make_task(tmp_path))
        metadata = sink.calls[0]["metadata"]
        assert REMOTE_INSPECTION_KEY not in metadata
        assert CHECKOUT_PENDING_KEY not in metadata

    def test_ready_never_triggers_checkout(self, tmp_path):
        ready_workspace(tmp_path)
        checkout = CheckoutSpy(available=True)
        dispatcher = ReadinessDispatcher(
            Sink(),
            checkout_available=checkout.is_available,
            trigger_checkout=checkout.trigger,
        )
        outcome = dispatcher.dispatch_task(make_task(tmp_path))
        assert checkout.calls == []
        assert outcome.checkout_triggered is False

    def test_ready_outcome_carries_readiness(self, tmp_path):
        ready_workspace(tmp_path)
        outcome = ReadinessDispatcher(Sink()).dispatch_task(make_task(tmp_path))
        assert outcome.readiness is not None
        assert outcome.readiness.status == WorkspaceStatus.READY


class TestMissingWithCheckoutAvailable:
    """(b) Missing checkout + checkout available: trigger and defer."""

    def test_checkout_triggered_and_dispatch_deferred(self, tmp_path):
        task = make_task(tmp_path)
        checkout = CheckoutSpy(available=True)
        sink = Sink()
        dispatcher = ReadinessDispatcher(
            sink,
            checkout_available=checkout.is_available,
            trigger_checkout=checkout.trigger,
        )
        outcome = dispatcher.dispatch_task(task)
        assert outcome.action == DispatchAction.DEFERRED
        assert outcome.checkout_triggered is True
        assert checkout.calls == [("t1", task["workspace_path"])]
        assert sink.calls == []

    def test_deferred_task_marked_checkout_pending(self, tmp_path):
        task = make_task(tmp_path)
        checkout = CheckoutSpy(available=True)
        dispatcher = ReadinessDispatcher(
            Sink(),
            checkout_available=checkout.is_available,
            trigger_checkout=checkout.trigger,
        )
        outcome = dispatcher.dispatch_task(task)
        assert outcome.task["metadata"][CHECKOUT_PENDING_KEY] is True
        assert REMOTE_INSPECTION_KEY not in task.get("metadata", {})

    def test_empty_workspace_also_defers(self, tmp_path):
        (tmp_path / "checkout").mkdir()
        checkout = CheckoutSpy(available=True)
        sink = Sink()
        dispatcher = ReadinessDispatcher(
            sink,
            checkout_available=checkout.is_available,
            trigger_checkout=checkout.trigger,
        )
        outcome = dispatcher.dispatch_task(make_task(tmp_path))
        assert outcome.action == DispatchAction.DEFERRED
        assert len(checkout.calls) == 1
        assert sink.calls == []

    def test_deferred_outcome_carries_missing_readiness(self, tmp_path):
        task = make_task(tmp_path)
        checkout = CheckoutSpy(available=True)
        dispatcher = ReadinessDispatcher(
            Sink(),
            checkout_available=checkout.is_available,
            trigger_checkout=checkout.trigger,
        )
        outcome = dispatcher.dispatch_task(task)
        assert outcome.readiness.status == WorkspaceStatus.MISSING


class TestMissingWithoutCheckoutCapability:
    """(c) Missing checkout, no capability: remote-inspection flag up front."""

    def test_remote_inspection_flag_set_before_dispatch(self, tmp_path):
        seen = []

        def sink(task):
            # snapshot at dispatch time: the flag must already be on the task
            seen.append(copy.deepcopy(task.get("metadata", {})))

        dispatcher = ReadinessDispatcher(sink)  # no checkout capability
        outcome = dispatcher.dispatch_task(make_task(tmp_path))
        assert outcome.action == DispatchAction.DISPATCHED
        assert outcome.remote_inspection is True
        assert seen[0][REMOTE_INSPECTION_KEY] is True

    def test_flag_visible_in_task_metadata_after_dispatch(self, tmp_path):
        task = make_task(tmp_path)
        sink = Sink()
        ReadinessDispatcher(sink).dispatch_task(task)
        assert task["metadata"][REMOTE_INSPECTION_KEY] is True
        assert sink.calls[0]["metadata"][REMOTE_INSPECTION_KEY] is True

    def test_flag_visible_in_task_status(self, tmp_path):
        task = make_task(tmp_path, status="ready")
        sink = Sink()
        ReadinessDispatcher(sink).dispatch_task(task)
        assert sink.calls[0]["status"] == DispatchAction.DISPATCHED

    def test_no_checkout_triggered_without_capability(self, tmp_path):
        checkout = CheckoutSpy(available=False)
        dispatcher = ReadinessDispatcher(
            Sink(),
            checkout_available=checkout.is_available,
            trigger_checkout=checkout.trigger,
        )
        outcome = dispatcher.dispatch_task(make_task(tmp_path))
        assert checkout.calls == []
        assert outcome.checkout_triggered is False
        assert outcome.remote_inspection is True

    def test_empty_workspace_without_capability_sets_flag(self, tmp_path):
        (tmp_path / "checkout").mkdir()
        sink = Sink()
        outcome = ReadinessDispatcher(sink).dispatch_task(make_task(tmp_path))
        assert outcome.action == DispatchAction.DISPATCHED
        assert sink.calls[0]["metadata"][REMOTE_INSPECTION_KEY] is True


class TestFilesystemIndependentTasks:
    """Filesystem-independent tasks dispatch unchanged."""

    def test_dispatched_even_when_checkout_missing(self, tmp_path):
        task = make_task(tmp_path, requires_filesystem=False)
        sink = Sink()
        spy = ReadinessSpy(check_workspace_readiness)
        dispatcher = ReadinessDispatcher(sink, readiness_check=spy)
        outcome = dispatcher.dispatch_task(task)
        assert outcome.action == DispatchAction.DISPATCHED
        assert sink.dispatched_ids == ["t1"]
        assert spy.calls == []

    def test_no_flags_stamped_on_independent_task(self, tmp_path):
        task = make_task(tmp_path, requires_filesystem=False)
        sink = Sink()
        ReadinessDispatcher(sink).dispatch_task(task)
        assert sink.calls[0]["metadata"] == {}

    def test_task_without_workspace_path_skips_gate(self, tmp_path):
        task = {"task_id": "t1", "status": "ready"}
        sink = Sink()
        spy = ReadinessSpy(check_workspace_readiness)
        dispatcher = ReadinessDispatcher(sink, readiness_check=spy)
        outcome = dispatcher.dispatch_task(task)
        assert outcome.action == DispatchAction.DISPATCHED
        assert sink.dispatched_ids == ["t1"]
        assert spy.calls == []


class TestDispatchAll:
    def test_mixed_batch_returns_one_outcome_per_task(self, tmp_path):
        ready_workspace(tmp_path)
        ready_task = make_task(tmp_path, task_id="ready")
        missing_task = make_task(tmp_path, task_id="missing",
                                 workspace_path=str(tmp_path / "nope"))
        independent = make_task(tmp_path, task_id="free",
                                requires_filesystem=False)
        sink = Sink()
        outcomes = ReadinessDispatcher(sink).dispatch_all(
            [ready_task, missing_task, independent]
        )
        assert [o.action for o in outcomes] == [
            DispatchAction.DISPATCHED,
            DispatchAction.DISPATCHED,
            DispatchAction.DISPATCHED,
        ]
        assert outcomes[1].remote_inspection is True
        assert sink.dispatched_ids == ["ready", "missing", "free"]

    def test_mixed_batch_with_checkout_defers_missing(self, tmp_path):
        ready_workspace(tmp_path)
        ready_task = make_task(tmp_path, task_id="ready")
        missing_task = make_task(tmp_path, task_id="missing",
                                 workspace_path=str(tmp_path / "nope"))
        checkout = CheckoutSpy(available=True)
        sink = Sink()
        dispatcher = ReadinessDispatcher(
            sink,
            checkout_available=checkout.is_available,
            trigger_checkout=checkout.trigger,
        )
        outcomes = dispatcher.dispatch_all([ready_task, missing_task])
        assert outcomes[0].action == DispatchAction.DISPATCHED
        assert outcomes[1].action == DispatchAction.DEFERRED
        assert sink.dispatched_ids == ["ready"]


class TestDispatcherConstruction:
    def test_dispatch_must_be_callable(self):
        with pytest.raises(TypeError):
            ReadinessDispatcher("not-callable")

    def test_checkout_capability_requires_trigger(self):
        with pytest.raises(ValueError):
            ReadinessDispatcher(lambda task: None,
                                checkout_available=lambda task: True)

    def test_trigger_requires_capability(self):
        with pytest.raises(ValueError):
            ReadinessDispatcher(lambda task: None,
                                trigger_checkout=lambda task, path: None)

    def test_outcome_is_frozen_dataclass(self, tmp_path):
        ready_workspace(tmp_path)
        outcome = ReadinessDispatcher(Sink()).dispatch_task(make_task(tmp_path))
        assert isinstance(outcome, DispatchOutcome)
        with pytest.raises(Exception):
            outcome.action = "mutated"
