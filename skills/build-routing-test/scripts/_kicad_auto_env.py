"""Make ``kicad_auto_mcp`` importable for this skill's scripts, wherever the skill is installed.

Stdlib only; every script that uses ``kicad_auto_mcp.api`` imports this module first.

* Inside a kicad-auto checkout (the skill directory is, or links into, ``<repo>/skills``) the
  checkout's package source goes on ``sys.path``; ``kicad_auto_mcp.api`` then re-runs the script
  under the checkout's uv environment if this interpreter lacks the package's dependencies.
* Elsewhere, an interpreter that already has kicad-auto-mcp is used as is, and any other one
  re-runs the script through ``kicad-auto-mcp python`` from an installed kicad-auto-mcp.

Every skill's ``scripts/`` carries an identical copy (``tests/test_skill_public_contract_policy.py``).
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[3] / "kicad-auto-mcp" / "src"
_GUARD = "KICAD_AUTO_SKILL_LAUNCHED"

if (_SOURCE / "kicad_auto_mcp").is_dir():
    if str(_SOURCE) not in sys.path:
        sys.path.insert(0, str(_SOURCE))
elif importlib.util.find_spec("kicad_auto_mcp") is None:
    _launcher = shutil.which("kicad-auto-mcp")
    _script = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if _launcher is None or os.environ.get(_GUARD) or _script is None or not _script.is_file():
        raise ModuleNotFoundError(
            "kicad-auto skill scripts need kicad-auto-mcp: install it from a kicad-auto checkout "
            "(`uv tool install <kicad-auto>/kicad-auto-mcp`) so `kicad-auto-mcp` is on PATH, or "
            "use the skill from inside the checkout", name="kicad_auto_mcp")
    sys.stdout.flush()
    sys.stderr.flush()
    raise SystemExit(subprocess.call([_launcher, "python", str(_script.resolve()), *sys.argv[1:]],
                                     env={**os.environ, _GUARD: "1"}))
