#!/usr/bin/env python3
"""Report PCB review provider availability without changing a project."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import KiCadCliError, kicad_cli_executable, kicad_version  # noqa: E402


def main() -> int:
    kicad_cli: dict = {"available": False, "executable": None, "version": None}
    try:
        kicad_cli["executable"] = kicad_cli_executable()
        kicad_cli["version"] = kicad_version()
        kicad_cli["available"] = True
    except KiCadCliError as exc:
        kicad_cli["error"] = {"error_code": exc.code, "message": exc.message}
    report = {
        "schema_version": "pcb_review_provider_preflight.v1",
        "python": {"executable": sys.executable, "version": sys.version.split()[0]},
        "kicad_cli": kicad_cli,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
