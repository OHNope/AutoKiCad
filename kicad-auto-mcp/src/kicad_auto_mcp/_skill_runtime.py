"""Run skill scripts under the kicad-auto-mcp environment whatever interpreter started them.

Skill docs invoke scripts as ``python3 scripts/<name>.py``.  A system ``python3`` lacks this
package's third-party dependencies, so the first ``from kicad_auto_mcp.api import ...`` would fail
with ``ModuleNotFoundError``.  Instead, the calling script is re-executed once under
``uv run --frozen --project <kicad-auto-mcp>``.  ``--project`` (not ``--directory``) keeps the
working directory, so relative arguments still resolve.  Stdlib only: this runs before any
dependency is importable.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

_GUARD = "KICAD_AUTO_SKILL_REEXEC"
# Probed, not imported: the first third-party module ``api`` needs.
_PROBE = "pydantic"
_PROJECT = Path(__file__).resolve().parents[2]


def ensure_skill_runtime() -> None:
    if importlib.util.find_spec(_PROBE) is not None:
        return
    working = f"uv run --frozen --project {_PROJECT} python <script> ..."
    script = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if os.environ.get(_GUARD) or script is None or not script.is_file():
        raise ModuleNotFoundError(
            f"No module named {_PROBE!r}: kicad-auto skill scripts need the kicad-auto-mcp "
            f"environment; run them as `{working}`", name=_PROBE)
    uv = shutil.which("uv")
    if uv is None:
        raise ModuleNotFoundError(
            f"No module named {_PROBE!r} and `uv` is not on PATH; install uv or run "
            f"`{working}` from an environment that has it", name=_PROBE)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(uv, [uv, "run", "--frozen", "--quiet", "--project", str(_PROJECT), "python",
                   str(script.resolve()), *sys.argv[1:]], {**os.environ, _GUARD: "1"})
