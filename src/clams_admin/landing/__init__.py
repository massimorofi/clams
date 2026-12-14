"""Landing step: move a merged tree onto ``main``, only past the post-merge gate.

The landing step receives a *merged tree* — a checkout in which the
integration branch has already been merged onto the base tip — and lands it
on ``main``. The merge onto main proceeds **only** when the post-merge gate
(:mod:`clams_admin.post_merge_gate`) reports success; when the gate fails,
the landing is aborted and the failing test output is surfaced verbatim in
the raised :class:`LandingAborted`.

Public surface::

    from clams_admin.landing import land_merged_tree, LandingAborted, LandingResult

Stdlib-only by design, like the rest of :mod:`clams_admin`.
"""
from __future__ import annotations

from .step import (
    LandingAborted,
    LandingResult,
    git_land_merged_tree,
    land_merged_tree,
)

__all__ = [
    "LandingAborted",
    "LandingResult",
    "git_land_merged_tree",
    "land_merged_tree",
]
