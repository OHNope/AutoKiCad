"""Skill code reaches kicad_auto_mcp only through ``from kicad_auto_mcp.api import ...``."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kicad_auto_mcp import api

SKILLS = Path(__file__).resolve().parents[2] / "skills"


def _skill_imports() -> list[tuple[str, str, str | None]]:
    """``(file, module, name)`` for every kicad_auto_mcp import under skills/."""
    found: list[tuple[str, str, str | None]] = []
    for path in sorted(SKILLS.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found += [(str(path), alias.name, None) for alias in node.names
                          if alias.name.split(".")[0] == "kicad_auto_mcp"]
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "kicad_auto_mcp":
                found += [(str(path), node.module, alias.name) for alias in node.names]
    return found


def test_every_public_name_resolves() -> None:
    assert len(api.__all__) == len(set(api.__all__))
    assert [name for name in api.__all__ if not hasattr(api, name)] == []


def test_skills_import_only_the_public_api() -> None:
    imports = _skill_imports()
    assert [(path, module) for path, module, name in imports
            if module != "kicad_auto_mcp.api" or name is None] == []
    assert {name for _, _, name in imports} == set(api.__all__)


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv on PATH")
def test_skill_scripts_call_the_package_in_process() -> None:
    """A skill script is argparse -> api -> JSON; it never starts an MCP server and talks to it."""
    offenders = sorted(str(path.relative_to(SKILLS)) for path in SKILLS.glob("*/scripts/*.py")
                       if "stdio_client" in path.read_text(encoding="utf-8")
                       or "mcp.client" in path.read_text(encoding="utf-8"))
    assert offenders == []


def test_skill_script_reexecs_under_uv_from_a_bare_interpreter(tmp_path: Path) -> None:
    # ``-S`` drops site-packages, as a system python3 without pydantic would.
    env = {key: value for key, value in os.environ.items() if key != "KICAD_AUTO_SKILL_REEXEC"}
    completed = subprocess.run(
        [sys.executable, "-S", str(SKILLS / "sch-generation/scripts/bundle.py"), "contract"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["cli"] == "bundle.py"
