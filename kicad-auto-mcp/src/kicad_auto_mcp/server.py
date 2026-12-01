"""Stdio entry point for the KiCad Auto MCP server.

Importing this module registers every tool on the shared FastMCP instance; tool implementations
and their dependencies live in the imported modules and are patched there, not here.
"""

from __future__ import annotations

import argparse
import json
import runpy
import sys
from pathlib import Path

# Pins the build identity, then registers every tool on the shared FastMCP instance.
from . import tool_registry  # noqa: F401
from .runtime import toolsets
from .tool_cli import describe_main, list_main, main as call_main, run_call
from .runtime.pcb_copper_command import copper_main
from .runtime.pcb_route_trial import trial_main
from .runtime.mcp_responses import TOOL_VISIBILITY
from .runtime.mcp_runtime import mcp
from .runtime.tool_visibility import profile_savings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kicad-auto-mcp",
        description="KiCad Auto MCP server (stdio transport).",
        epilog=(
            "Without a live MCP client, `kicad-auto-mcp call <tool> --json <file|->` runs one "
            "tool through the same dispatch path; see `kicad-auto-mcp call --help`.  "
            "`kicad-auto-mcp list` prints the registered tool names, `kicad-auto-mcp "
            "describe <tool>` one tool's description and input schema, and `kicad-auto-mcp "
            "python <script>` runs a skill script in this installation's interpreter. "
            "`kicad-auto-mcp route-copper --help` runs the PCB copper stages in a workspace. "
            "`kicad-auto-mcp route-trial --help` evaluates an agent-selected local repair."
        ),
    )
    parser.add_argument(
        "--profile", default=None, choices=sorted(toolsets.PROFILES),
        help=(
            "Tool surface to register.  Schematic and PCB sessions do not need each "
            "other's write tools, and registering only one area removes roughly half "
            f"the tool schemas from the client's context.  Defaults to "
            f"${toolsets.PROFILE_ENV_VAR} or {toolsets.DEFAULT_PROFILE!r}."
        ),
    )
    parser.add_argument(
        "--list-profiles", action="store_true",
        help="Print each profile's tool names as JSON and exit.",
    )
    return parser


def python_main(argv: list[str]) -> int:
    """``kicad-auto-mcp python SCRIPT [ARGS]``: run a kicad-auto skill script in this
    installation's interpreter, which a skill installed outside the checkout re-runs itself
    through."""
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: kicad-auto-mcp python SCRIPT [ARGS...]", file=sys.stderr)
        return 2
    script = Path(argv[0]).resolve()
    sys.argv = [str(script), *argv[1:]]
    sys.path.insert(0, str(script.parent))
    runpy.run_path(str(script), run_name="__main__")
    return 0


def _copper_call(tool: str, arguments: dict) -> dict:
    status, envelope = run_call(tool, arguments)
    if status:
        raise ValueError(f"{tool}: {envelope['error']}")
    result = envelope["result"]
    if result.get("success") is False and "plan" not in result:
        raise ValueError(f"{tool}: {result}")
    return result


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["route-copper"]:
        raise SystemExit(copper_main(argv[1:], _copper_call))
    if argv[:1] == ["route-trial"]:
        raise SystemExit(trial_main(argv[1:], _copper_call))
    subcommands = {"call": call_main, "describe": describe_main, "list": list_main,
                   "python": python_main}
    if argv[:1] and argv[0] in subcommands:
        raise SystemExit(subcommands[argv[0]](argv[1:]))
    arguments = _parser().parse_args(argv)
    if arguments.list_profiles:
        json.dump(profile_savings(TOOL_VISIBILITY), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return
    profile = arguments.profile or toolsets.configured_profile()
    # Activate only once every tool module above has registered, so the snapshot
    # the visibility controller freezes is the complete surface.
    TOOL_VISIBILITY.activate(profile)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
