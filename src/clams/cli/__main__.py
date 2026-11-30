"""Allow ``python -m clams.cli`` (the legacy single module had a __main__ guard)."""
from __future__ import annotations

import sys

from ._cli import main

if __name__ == "__main__":
    sys.exit(main())
