"""`clams` command line (package form).

This package is the CLI entry point: ``pyproject.toml`` maps ``clams`` to
``clams.cli:main``, and Python resolves the package ahead of the legacy
single-module ``src/clams/cli.py`` that used to hold the same code. The workflow
subcommands (``workflow context``, ``workflow memory``) live here, so everything
about them is authored under ``src/clams/cli/``:

* ``workflow context <id> [--render] [--json]`` — the workflow's context events,
  the rendered capsule and the ``context_usage`` rollup. Its ``--json`` payload is
  produced by the very same builder the HTTP endpoint uses
  (``clams.api.context_api.context_payload``), so CLI and API cannot drift.
* ``workflow memory <project> [--list|--prune]`` — project-memory confidence
  decay/pruning (``confidence *= 0.9`` per 30 days untouched, dropped below 0.2).

See ``docs/workflow-memory.md``.
"""
from __future__ import annotations

from ._cli import (  # noqa: F401
    MEMORY_DECAY_DAYS,
    MEMORY_DECAY_FACTOR,
    MEMORY_DROP_BELOW,
    _ensure_memory_schema,
    _workflow_context,
    _workflow_memory,
    main,
)

__all__ = [
    "MEMORY_DECAY_DAYS",
    "MEMORY_DECAY_FACTOR",
    "MEMORY_DROP_BELOW",
    "main",
]
