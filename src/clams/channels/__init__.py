"""Channel integrations — optional adapters that connect Clams to an
external messaging service.

A channel registers itself here at import time under a stable name; the CLI
startup wiring looks it up by that name to run it. The registry is
deliberately import-light: importing this package has no side effects and
does not pull in any concrete channel. Callers opt in by importing the
channel module (which self-registers) or by calling
:func:`load_builtin_channels`.

This replaces Clams' deleted bespoke channel: the Telegram transport,
polling, session routing and delivery now live in the separate
``claudio-gateway`` service, and Clams only integrates with it.
"""
from __future__ import annotations

from typing import Dict, Optional

#: name -> channel instance, populated by :func:`register_channel`.
_REGISTRY: Dict[str, object] = {}


def register_channel(channel: object) -> object:
    """Register ``channel`` under its ``name``. Usable as a decorator.

    Re-registering the same name replaces the prior entry, so importing a
    channel module twice (or after a reload) stays idempotent.
    """
    name = getattr(channel, "name", None)
    if not isinstance(name, str) or not name:
        raise ValueError("a channel must expose a non-empty string 'name'")
    _REGISTRY[name] = channel
    return channel


def get_channel(name: str) -> Optional[object]:
    """Return the registered channel for ``name``, or ``None``."""
    return _REGISTRY.get(name)


def registered_channels() -> Dict[str, object]:
    """A snapshot copy of the registry (name -> channel)."""
    return dict(_REGISTRY)


def load_builtin_channels() -> Dict[str, object]:
    """Import the bundled channel modules so they self-register.

    Returns the registry snapshot after loading. Importing a channel module
    is what performs its registration; this helper is the single place the
    startup wiring reaches to make every built-in channel available without
    each call site importing it by hand.
    """
    from . import claudio_telegram  # noqa: F401  (import registers it)
    return registered_channels()
