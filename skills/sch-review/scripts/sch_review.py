#!/usr/bin/env python3
"""The sch-review launcher: ``bundle ARGS`` runs review_bundle.py, anything else review_runner.py.

Both re-run themselves under the kicad-auto-mcp environment, so any ``python3`` can start this.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["bundle"]:
        script, args = SCRIPTS / "review_bundle.py", args[1:]
    else:
        script = SCRIPTS / "review_runner.py"
    sys.argv = [str(script), *args]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
