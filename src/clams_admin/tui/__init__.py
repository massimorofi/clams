"""``clams-admin`` terminal UI: see, change and apply the *live* config.

Entry points: ``python -m clams_admin.tui`` or ``./clams-admin`` with no
arguments (repo wrapper). See doc/clams-admin.md §12.
"""
from __future__ import annotations


def main(argv=None) -> int:
    from .app import ConfigTui
    ConfigTui().run()
    return 0
