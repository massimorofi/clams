"""Workspace readiness classification for an expected checkout path.

Callers (planner dispatch, ops tooling, UI health views) need to know whether
a workspace directory is actually usable before handing it to an agent: a
path that does not exist is a different failure than one that exists but was
never populated, and each calls for a different remedy. This module turns
that three-way question into a structured answer instead of a bare boolean.

Classifications:

* ``ready``   — the path exists and contains at least one entry.
* ``missing`` — the path does not exist at all.
* ``empty``   — the path exists as a directory but contains no entries.

A path that exists but is not a directory (a file squatting on the checkout
location) is reported as ``empty``: it is present yet unusable as a
workspace, and callers treat both cases the same way (do not dispatch).

Standard library only; nothing is cached, every call re-checks the path.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Union

__all__ = [
    "WorkspaceReadiness",
    "WorkspaceStatus",
    "check_workspace_readiness",
]


class WorkspaceStatus:
    """The three classifications a workspace check can return."""

    READY = "ready"
    MISSING = "missing"
    EMPTY = "empty"


@dataclass(frozen=True)
class WorkspaceReadiness:
    """Structured result of a workspace readiness check.

    ``status`` is one of the :class:`WorkspaceStatus` values and ``path`` is
    the checked location, so callers can act on (or report) the classification
    without re-deriving the input.
    """

    status: str
    path: str

    @property
    def is_ready(self) -> bool:
        """Convenience predicate: ``True`` iff the workspace is usable."""
        return self.status == WorkspaceStatus.READY


def check_workspace_readiness(path: Union[str, "os.PathLike[str]"]) -> WorkspaceReadiness:
    """Classify the workspace at ``path`` as ready, missing, or empty.

    ``ready`` means the directory exists and holds at least one entry;
    ``missing`` means the path does not exist; ``empty`` means it exists but
    contains no entries (or is not a directory at all). Never raises for a
    nonexistent path; an unreadable existing directory is reported as
    ``empty`` because its contents cannot be confirmed.
    """
    checked = os.fspath(path)
    if not os.path.exists(checked):
        return WorkspaceReadiness(status=WorkspaceStatus.MISSING, path=checked)
    if not os.path.isdir(checked):
        return WorkspaceReadiness(status=WorkspaceStatus.EMPTY, path=checked)
    try:
        entries = os.scandir(checked)
    except OSError:
        return WorkspaceReadiness(status=WorkspaceStatus.EMPTY, path=checked)
    with entries:
        if next(entries, None) is None:
            return WorkspaceReadiness(status=WorkspaceStatus.EMPTY, path=checked)
    return WorkspaceReadiness(status=WorkspaceStatus.READY, path=checked)
