"""Allow ``python -m clams_admin.tui ...``."""
from __future__ import annotations

from . import main

if __name__ == "__main__":
    raise SystemExit(main())
