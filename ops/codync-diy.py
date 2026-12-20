#!/usr/bin/env python3
"""Compatibility entry point for the unified ``tools/cli.py`` implementation.

All projection, doctor, and lifecycle logic lives in ``core/projection.py`` and
``tools/cli.py``; this file exists so existing checks and launchers that call
``ops/codync-diy.py`` keep working.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.cli import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
