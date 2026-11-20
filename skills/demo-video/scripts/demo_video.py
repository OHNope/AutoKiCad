#!/usr/bin/env python3
"""Command line for demo recordings: start, stop, status, frames, render."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import demo_video_main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(demo_video_main())
