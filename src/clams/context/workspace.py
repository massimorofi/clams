"""The workflow workspace: a deterministic path and an inter-process lock.

One workflow owns exactly one directory, and the path is a pure function of
``(work_root, repo, workflow_id)``::

    <work_root>/<repo>/wf-<workflow_id>

Determinism is the whole point: the planner provisions the workspace when it
dispatches the first task, the executor re-opens it on every later task of the
same workflow, and a retry after a crash lands on the *same* path without
anyone having to store it. Nothing here reads a clock or the network.

Because two tasks of one workflow (or of two workflows sharing a checkout) can
run concurrently, the directory carries an advisory exclusive lock,
``<workspace>/.clams.lock``, taken with ``fcntl.flock(LOCK_EX)``. The lock is
bounded: :meth:`WorkflowLock.acquire` waits at most ``timeout_s`` (defaulting to
``settings.workspace_lock_timeout_s``) and then raises
:class:`WorkspaceLockTimeout`, a :class:`TimeoutError` subclass so the executor's
existing "requeue this task, do not fail it" path catches it. A lock that never
times out is a deadlock with extra steps.

Usage::

    with WorkflowLock(workspace, settings=settings) as lock:
        ...                 # runs with the workspace held exclusively
    # released on the way out, including when the block raises
"""
from __future__ import annotations

import errno
import fcntl
import os
import time
from pathlib import Path
from types import TracebackType
from typing import Any, Optional, Union

__all__ = [
    "WORKSPACE_PREFIX",
    "LOCK_FILENAME",
    "DEFAULT_LOCK_TIMEOUT_S",
    "WorkspaceLockTimeout",
    "workspace_path",
    "sanitize_component",
    "WorkflowLock",
]

#: Every workflow directory is named ``wf-<workflow_id>`` under the repo dir.
WORKSPACE_PREFIX = "wf-"

#: The lock file lives inside the workspace it guards.
LOCK_FILENAME = ".clams.lock"

#: Fallback when neither an explicit timeout nor a settings object is supplied.
DEFAULT_LOCK_TIMEOUT_S = 120.0

#: Poll interval while waiting for the flock to become available.
_POLL_S = 0.01


class WorkspaceLockTimeout(TimeoutError):
    """The workspace lock stayed busy past the bounded timeout.

    A :class:`TimeoutError` on purpose: a contended lock is a *timing* accident,
    not a defect in the task, so the caller requeues rather than fails.
    """

    def __init__(self, message: str, *, path: Optional[Path] = None,
                 timeout_s: Optional[float] = None):
        super().__init__(message)
        self.path = Path(path) if path is not None else None
        self.timeout_s = timeout_s


def sanitize_component(value: Any, *, fallback: str = "repo") -> str:
    """Make ``value`` safe to use as one path component.

    ``repo`` arrives as ``owner/name`` (and may carry other junk), so slashes and
    any character that is not ``[A-Za-z0-9._-]`` become ``_``. The mapping is
    deterministic and idempotent: the same input always yields the same
    component, which is what keeps :func:`workspace_path` reproducible.
    """
    text = "" if value is None else str(value).strip()
    kept = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in text)
    kept = kept.strip("._") or fallback
    return kept


def workspace_path(work_root: Union[str, Path, Any], repo: Any,
                   workflow_id: Any) -> Path:
    """``<work_root>/<repo>/wf-<workflow_id>`` (pure, no I/O).

    Same arguments -> same path, always. ``work_root`` may be a ``Path``, a
    string, or any object with a ``work_root`` attribute (a ``Settings``).
    """
    root = _work_root_of(work_root)
    wf = "" if workflow_id is None else str(workflow_id).strip()
    if not wf:
        raise ValueError("workspace_path needs a workflow_id")
    return Path(root) / sanitize_component(repo) / f"{WORKSPACE_PREFIX}{wf}"


def _work_root_of(value: Any) -> Path:
    """Accept a path, a string, or a settings-like object."""
    if isinstance(value, Path):
        return value
    if isinstance(value, str):
        return Path(value)
    root = getattr(value, "work_root", None)
    if root is None:
        raise ValueError(f"cannot derive a work root from {value!r}")
    return Path(str(root))


class WorkflowLock:
    """Exclusive ``flock`` on ``<workspace>/.clams.lock`` with a bounded wait.

    ``acquire()`` retries a non-blocking ``flock(LOCK_EX | LOCK_NB)`` until the
    deadline; on expiry it raises :class:`WorkspaceLockTimeout` and leaves the
    lock unheld. ``release()`` (and ``__exit__``) always unlocks and closes, and
    both are idempotent, so a raising guarded block cannot leak the lock.
    """

    def __init__(self, workspace: Union[str, Path], *,
                 timeout_s: Optional[float] = None,
                 settings: Any = None,
                 lock_filename: str = LOCK_FILENAME,
                 poll_s: float = _POLL_S,
                 create: bool = True):
        self.workspace = Path(workspace)
        self.path = self.workspace / lock_filename
        self.timeout_s = _resolve_timeout(timeout_s, settings)
        self.poll_s = max(0.001, float(poll_s))
        self.create = create
        self._fh: Optional[Any] = None
        self._held = False

    # ------------------------------------------------------------------ state
    @property
    def held(self) -> bool:
        """True while this instance holds the flock."""
        return self._held

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f"WorkflowLock({str(self.path)!r}, held={self._held}, "
                f"timeout_s={self.timeout_s})")

    # ---------------------------------------------------------------- acquire
    def acquire(self) -> "WorkflowLock":
        """Take the exclusive lock, waiting at most ``self.timeout_s``.

        Raises :class:`WorkspaceLockTimeout` if it stays busy.
        """
        if self._held:
            return self
        self._open()
        deadline = time.monotonic() + max(0.0, self.timeout_s)
        while True:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._held = True
                return self
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN,
                                     errno.EWOULDBLOCK):
                    self._close_quietly()
                    self._held = False
                    raise
            if time.monotonic() >= deadline:
                self._close_quietly()
                self._held = False
                raise WorkspaceLockTimeout(
                    f"timed out after {self.timeout_s}s waiting for the "
                    f"workspace lock {self.path}",
                    path=self.path, timeout_s=self.timeout_s)
            time.sleep(self.poll_s)

    def release(self) -> None:
        """Unlock and close. Safe to call when not held, and idempotent."""
        if self._fh is not None:
            try:
                if self._held:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:  # pragma: no cover - already gone
                pass
            finally:
                self._held = False
                self._close_quietly()
        self._held = False

    # ------------------------------------------------------- context manager
    def __enter__(self) -> "WorkflowLock":
        return self.acquire()

    def __exit__(self, exc_type: Optional[type[BaseException]],
                 exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> bool:
        # Runs on the exception path too: the guarded block cannot leak the lock.
        self.release()
        return False

    # -------------------------------------------------------------- internals
    def _open(self) -> None:
        if self.create:
            self.workspace.mkdir(parents=True, exist_ok=True)
        try:
            self._fh = open(self.path, "a+b")
        except FileNotFoundError:
            # Someone removed the directory between mkdir and open.
            self.workspace.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.path, "a+b")
        try:
            os.fchmod(self._fh.fileno(), 0o644)
        except OSError:  # pragma: no cover - exotic filesystems
            pass

    def _close_quietly(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def _resolve_timeout(timeout_s: Optional[float], settings: Any) -> float:
    """Explicit timeout wins, then ``settings.workspace_lock_timeout_s``."""
    if timeout_s is not None:
        return max(0.0, float(timeout_s))
    value = getattr(settings, "workspace_lock_timeout_s", None)
    if value is None:
        return DEFAULT_LOCK_TIMEOUT_S
    return max(0.0, float(value))
