#!/usr/bin/env python3
"""Report PCB review provider availability without changing a project."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import KiCadCliError, kicad_cli_executable  # noqa: E402


def run_json(argv: list[str], timeout: int = 30) -> dict:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc)}
    result = {"ok": proc.returncode == 0, "exit_code": proc.returncode}
    if proc.stderr.strip():
        result["stderr"] = proc.stderr.strip()
    try:
        result["output"] = json.loads(proc.stdout)
    except json.JSONDecodeError:
        result["stdout"] = proc.stdout.strip()
    return result


def main() -> int:
    try:
        cli = kicad_cli_executable()
    except KiCadCliError:
        cli = None
    report = {
        "schema_version": "pcb_review_provider_preflight.v1",
        "python": {"executable": sys.executable, "version": sys.version.split()[0]},
        "kicad_cli": {
            "available": bool(cli),
            "executable": cli,
            "version": run_json([cli, "version"]) if cli else None,
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
