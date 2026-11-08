#!/usr/bin/env python3
"""Recover or validate pcb_guidance.v3 from component role records and declared signal paths."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)

from kicad_auto_mcp.api import (  # noqa: E402
    power_tree_nets, projection_pin_nets, recover_pcb_placement_semantics, schematic_components,
    schematic_projection, validate_pcb_guidance,
)


def load(path: str) -> dict:
    value = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def signal_inputs(args: argparse.Namespace, guidance: dict | None = None) -> dict:
    """The closure inputs: interface intent, the analysed nets and the power tree's nets."""
    manifest = load(args.semantic_manifest)
    power_tree = manifest.get("power_tree") or (guidance or {}).get("power_tree")
    return {"signal_intent": load(args.signal_intent),
            "nets": projection_pin_nets(schematic_projection(Path(args.schematic).expanduser())),
            "power_nets": power_tree_nets(power_tree)}


def recover(args: argparse.Namespace) -> int:
    graph = load(args.recovery_input)
    placement_requirements = graph.get("placement_requirements", {})
    if args.placement_evidence:
        evidence = load(args.placement_evidence)
        if evidence.get("schema_version") != "placement_analysis_evidence.v1":
            raise ValueError("placement evidence must use placement_analysis_evidence.v1")
        placement_requirements = {}
        for item in evidence.get("items", []):
            if not isinstance(item, dict):
                continue
            mpn = item.get("exact_mpn")
            semantics = item.get("datasheet_placement_semantics")
            if isinstance(mpn, str) and isinstance(semantics, dict):
                placement_requirements[mpn] = semantics
    guidance, coverage = recover_pcb_placement_semantics(
        args.analysis_id,
        list(graph.get("components", [])),
        placement_requirements,
        load(args.source_refs),
        graph.get("relative_placements", []),
        load(args.component_roles),
        [row["reference"] for row in schematic_components(args.schematic)],
        signal_declaration=load(args.signal_declaration), **signal_inputs(args),
    )
    result = {"pcb_guidance": guidance, "coverage": coverage}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def validate(args: argparse.Namespace) -> int:
    guidance = load(args.guidance)
    result = validate_pcb_guidance(
        guidance, load(args.object_refs), load(args.source_refs),
        load(args.footprint_assignment), schematic_components(args.schematic),
        load(args.component_roles), **signal_inputs(args, guidance),
    )
    print(json.dumps({"ok": not result["errors"], "authoritative": not result["blocking_reasons"],
                      **result}, ensure_ascii=False, indent=2))
    return 0 if not result["errors"] else 2


def add_signal_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--signal-intent", required=True,
                         help="signal_intent.v1 JSON: the interfaces whose signals need a path")
    command.add_argument("--semantic-manifest", required=True,
                         help="semantic_manifest.v1 JSON whose power_tree names the power nets")


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("recover")
    command.add_argument("--analysis-id", required=True)
    command.add_argument("--recovery-input", required=True)
    command.add_argument("--source-refs", required=True,
                         help="source_refs.json: the persisted sources every component-role "
                              "source_ref must resolve to")
    command.add_argument("--placement-evidence")
    command.add_argument("--component-roles", required=True,
                         help="component_roles.v1 JSON: the AI's role record of every part")
    command.add_argument("--schematic", required=True,
                         help="the analysed .kicad_sch; its placed components are the set the "
                              "role records must close over")
    add_signal_arguments(command)
    command.add_argument("--signal-declaration", required=True,
                         help="JSON object with the AI's signal_paths, non_series_passives and "
                              "special_net_classification (differential pairs) arrays")
    command.set_defaults(func=recover)
    command = commands.add_parser("validate")
    command.add_argument("--guidance", required=True)
    command.add_argument("--object-refs", required=True)
    command.add_argument("--source-refs", required=True)
    command.add_argument("--footprint-assignment", required=True)
    command.add_argument("--component-roles", required=True)
    command.add_argument("--schematic", required=True,
                         help="the analysed .kicad_sch: rejects stale assignment rows and checks "
                              "role closure over its placed components")
    add_signal_arguments(command)
    command.set_defaults(func=validate)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
