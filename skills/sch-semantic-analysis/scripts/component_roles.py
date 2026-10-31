#!/usr/bin/env python3
"""Neutral component facts for the AI to classify from, and the closure check of its records."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)

from kicad_auto_mcp.api import (  # noqa: E402
    component_facts, component_role_closure, schematic_components,
)


def facts(args: argparse.Namespace) -> int:
    document = component_facts(args.schematic, args.project_root)
    text = json.dumps(document, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).expanduser().write_text(text + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "output": args.output,
                          "components": len(document["components"])}))
    else:
        print(text)
    return 0


def check(args: argparse.Namespace) -> int:
    staging = Path(args.staging).expanduser().resolve()
    roles = json.loads((staging / "component_roles.json").read_text(encoding="utf-8"))
    sources = json.loads((staging / "source_refs.json").read_text(encoding="utf-8"))
    result = component_role_closure(
        roles, [row["reference"] for row in schematic_components(args.schematic)],
        {item.get("source_id") for item in sources.get("items", []) if isinstance(item, dict)})
    print(json.dumps({"ok": not result["errors"], **result}, ensure_ascii=False, indent=2))
    return 0 if not result["errors"] else 2


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser(
        "facts", help="component_facts.v1: symbol, value, fields, footprint geometry and every "
                      "pin's net context per placed component; no classification")
    command.add_argument("--schematic", required=True)
    command.add_argument("--project-root",
                         help="project whose library tables resolve the footprints "
                              "(default: the schematic's folder)")
    command.add_argument("--output", help="write the facts here instead of stdout")
    command.set_defaults(func=facts)
    command = commands.add_parser(
        "check", help="closure of <staging>/component_roles.json: invalid records, references "
                      "without a record, open needs_user questions")
    command.add_argument("--staging", required=True)
    command.add_argument("--schematic", required=True)
    command.set_defaults(func=check)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
