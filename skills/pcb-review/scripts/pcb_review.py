#!/usr/bin/env python3
"""The pcb-review launcher.

    pcb_review.py init|validate|publish ARGS   (review_bundle.py)
    pcb_review.py run --staging PATH [ARGS]    (review_runner.py)
    pcb_review.py preflight                    (provider_preflight.py)

Each script re-runs itself under the kicad-auto-mcp environment, so any ``python3`` can start this.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent


def main() -> None:
    command, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else (None, [])
    if command in ("init", "validate", "publish"):
        script, args = SCRIPTS / "review_bundle.py", [command, *args]
    elif command == "run":
        script = SCRIPTS / "review_runner.py"
    elif command == "preflight":
        script = SCRIPTS / "provider_preflight.py"
    else:
        sys.stderr.write(__doc__.split("\n\n")[1] + "\n")
        raise SystemExit(2)
    sys.argv = [str(script), *args]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
