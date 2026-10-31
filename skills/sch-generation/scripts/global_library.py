#!/usr/bin/env python3
"""Command line for the content-addressed global library (``kicad_auto_mcp.sch.global_library``)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import global_library_main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(global_library_main())
