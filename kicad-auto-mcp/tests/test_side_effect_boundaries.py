"""Side-effect boundaries: only provider adapters start processes.

A static scan is a regression guard, not a proof: it cannot see a process started through some
other wrapper.  The transaction and provider tests prove the paths that matter.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PACKAGE = REPO / "kicad-auto-mcp" / "src" / "kicad_auto_mcp"

#: The provider adapters: kicad-cli and its install discovery, the pcbnew rule probe, git, poppler,
#: HTTP, the routing engine, the review binary and the renderer's pcbnew/inkscape helpers.
PROCESS_ADAPTERS = {
    "core/cli.py", "core/kicad_install.py", "core/drc_custom_rules.py", "core/git.py",
    "core/pdf_tools.py", "core/http_fetch.py", "pcb/pcb_routing_engine.py",
    "pcb/pcb_routing_review.py", "pcb/pcb_render.py",
}

#: Skill scripts that start a process: the uv self-re-exec, and one skill CLI calling another's.
SKILL_PROCESS_STARTERS = {"_kicad_auto_env.py", "build-routing-test/scripts/build_semantic.py"}

_PROCESS = re.compile(r"^\s*(import subprocess|from subprocess import)|create_subprocess_",
                      re.MULTILINE)


def test_only_provider_adapters_start_processes() -> None:
    starters = {path.relative_to(PACKAGE).as_posix() for path in PACKAGE.rglob("*.py")
                if _PROCESS.search(path.read_text(encoding="utf-8"))}
    assert starters == PROCESS_ADAPTERS


def test_skill_scripts_reach_providers_through_the_api() -> None:
    offenders = sorted(
        path.relative_to(REPO / "skills").as_posix()
        for path in (REPO / "skills").glob("*/scripts/*.py")
        if _PROCESS.search(path.read_text(encoding="utf-8"))
        and path.name not in SKILL_PROCESS_STARTERS
        and path.relative_to(REPO / "skills").as_posix() not in SKILL_PROCESS_STARTERS)
    assert not offenders, offenders
