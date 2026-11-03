#!/usr/bin/env python3
"""Two-sided closure of the declared signal paths in a semantic staging directory."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)

from kicad_auto_mcp.api import (  # noqa: E402
    SemanticBindingInvalid, power_tree_nets, projection_pin_nets, read_semantic_document,
    schematic_projection, signal_path_closure,
)


def check(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    documents = {kind: read_semantic_document(kind, staging / f"{kind}.json")
                 for kind in ("pcb_guidance", "signal_intent", "component_roles",
                              "semantic_manifest")}
    guidance = documents["pcb_guidance"]
    power_tree = documents["semantic_manifest"].get("power_tree") or guidance.get("power_tree")
    result = signal_path_closure(
        guidance, documents["signal_intent"], documents["component_roles"],
        projection_pin_nets(schematic_projection(Path(args.schematic).expanduser().resolve())),
        power_tree_nets(power_tree))
    print(json.dumps({"ok": result["closed"], **result}, ensure_ascii=False, indent=2))
    return {"pass": 0, "unknown": 1}.get(result["status"], 2)


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser(
        "check", help="closure of <staging>/pcb_guidance.json signal_paths: every interface "
                      "signal of signal_intent.json has a path, every suspect two-pin passive is "
                      "declared, every path resolves on the schematic. Exit 0 pass, 1 unknown "
                      "(something undeclared), 2 fail (unresolvable path or intent conflict)")
    command.add_argument("--staging", required=True)
    command.add_argument("--schematic", required=True, help="the analysed .kicad_sch")
    command.set_defaults(func=check)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError, SemanticBindingInvalid) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
