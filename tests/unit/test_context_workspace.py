"""Tests for the workflow workspace path and the bounded workspace lock."""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from clams.context.workspace import (  # noqa: E402
    LOCK_FILENAME,
    WORKSPACE_PREFIX,
    WorkflowLock,
    WorkspaceLockTimeout,
    sanitize_component,
    workspace_path,
)


# --------------------------------------------------------------------- path
def test_workspace_path_is_deterministic_for_a_workflow_id(tmp_path):
    """Same (root, repo, workflow_id) -> the same path, every call."""
    first = workspace_path(tmp_path, "massimorofi/clams", "wf-abc")
    second = workspace_path(tmp_path, "massimorofi/clams", "wf-abc")
    assert first == second
    assert first == tmp_path / "massimorofi_clams" / "wf-wf-abc"


def test_workspace_path_shape_is_work_root_repo_wf_workflow_id(tmp_path):
    path = workspace_path(tmp_path, "acme/app", "42")
    assert path.parent.name == "acme_app"
    assert path.name == f"{WORKSPACE_PREFIX}42"
    assert path == tmp_path / "acme_app" / "wf-42"


def test_workspace_path_differs_per_workflow_and_per_repo(tmp_path):
    a = workspace_path(tmp_path, "acme/app", "one")
    b = workspace_path(tmp_path, "acme/app", "two")
    c = workspace_path(tmp_path, "other/app", "one")
    assert a != b and a != c


def test_workspace_path_accepts_a_settings_object(tmp_path):
    settings = SimpleNamespace(work_root=str(tmp_path))
    assert workspace_path(settings, "acme/app", "7") == \
        tmp_path / "acme_app" / "wf-7"


def test_workspace_path_sanitizes_repo_without_escaping_root(tmp_path):
    path = workspace_path(tmp_path, "../../etc/passwd", "1")
    assert tmp_path in path.parents or path.parent.parent == tmp_path
    assert ".." not in path.parts


def test_sanitize_component_is_idempotent():
    once = sanitize_component("org/na me")
    assert sanitize_component(once) == once
    assert once == "org_na_me"


def test_workspace_path_requires_a_workflow_id(tmp_path):
    with pytest.raises(ValueError):
        workspace_path(tmp_path, "acme/app", "")


# -------------------------------------------------------------------- lock
def test_lock_file_lives_inside_the_workspace(tmp_path):
    lock = WorkflowLock(tmp_path / "ws")
    assert lock.path == tmp_path / "ws" / LOCK_FILENAME
    assert lock.path.name == ".clams.lock"


def test_acquire_creates_the_workspace_and_holds_the_lock(tmp_path):
    ws = tmp_path / "ws"
    with WorkflowLock(ws) as lock:
        assert lock.held is True
        assert ws.is_dir()
        assert lock.path.exists()
    assert lock.held is False


def test_second_acquire_on_same_workspace_times_out_within_timeout(tmp_path):
    """The contended wait is bounded by ``workspace_lock_timeout_s``."""
    settings = SimpleNamespace(workspace_lock_timeout_s=0.05)
    ws = tmp_path / "ws"
    holder = WorkflowLock(ws, settings=settings).acquire()
    contender = WorkflowLock(ws, settings=settings)

    started = time.monotonic()
    with pytest.raises(WorkspaceLockTimeout) as exc:
        contender.acquire()
    waited = time.monotonic() - started

    assert waited >= settings.workspace_lock_timeout_s
    # Bounded: a little poll slack, never an unbounded block.
    assert waited < settings.workspace_lock_timeout_s + 1.0
    assert isinstance(exc.value, TimeoutError)
    assert exc.value.timeout_s == pytest.approx(0.05)
    assert contender.held is False
    # The holder is untouched by the loser's timeout.
    assert holder.held is True
    holder.release()


def test_explicit_timeout_s_overrides_settings(tmp_path):
    settings = SimpleNamespace(workspace_lock_timeout_s=30)
    ws = tmp_path / "ws"
    holder = WorkflowLock(ws, settings=settings).acquire()
    try:
        with pytest.raises(TimeoutError):
            with WorkflowLock(ws, settings=settings, timeout_s=0.02):
                pytest.fail("should not have acquired")
    finally:
        holder.release()


def test_lock_is_released_when_the_guarded_block_raises(tmp_path):
    ws = tmp_path / "ws"
    with pytest.raises(RuntimeError, match="boom"):
        with WorkflowLock(ws, timeout_s=0.05) as lock:
            assert lock.held is True
            raise RuntimeError("boom")

    # Released on the exception path: the next acquirer gets in immediately.
    fresh = WorkflowLock(ws, timeout_s=0.05)
    started = time.monotonic()
    fresh.acquire()
    assert time.monotonic() - started < 0.5
    assert fresh.held is True
    fresh.release()


def test_lock_is_reusable_after_release(tmp_path):
    ws = tmp_path / "ws"
    lock = WorkflowLock(ws, timeout_s=0.05)
    lock.acquire()
    lock.release()
    assert lock.held is False
    lock.release()  # idempotent
    lock.acquire()
    assert lock.held is True
    lock.release()


def test_two_locks_in_one_process_really_conflict(tmp_path):
    """flock is per open file description, so a second fd in-process blocks."""
    ws = tmp_path / "ws"
    a = WorkflowLock(ws, timeout_s=0.05).acquire()
    b = WorkflowLock(ws, timeout_s=0.05)
    with pytest.raises(WorkspaceLockTimeout):
        b.acquire()
    a.release()
    b.acquire()
    assert b.held is True
    b.release()


def test_timeout_message_names_the_lock_path(tmp_path):
    ws = tmp_path / "ws"
    holder = WorkflowLock(ws, timeout_s=0.05).acquire()
    try:
        with pytest.raises(WorkspaceLockTimeout, match=".clams.lock"):
            WorkflowLock(ws, timeout_s=0.01).acquire()
    finally:
        holder.release()
