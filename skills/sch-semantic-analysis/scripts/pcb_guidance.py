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
    schematic_projection, validate_pcb_guidance, write_json_atomic as write,
)
from semantic_bundle import bind_file, close_scopes  # noqa: E402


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
    staging = Path(args.staging).expanduser().resolve()
    handoff_path = staging / "handoff.json"
    handoff = load(str(handoff_path))
    consumed = []
    args = argparse.Namespace(**vars(args))
    for name in ("recovery_input", "placement_evidence", "signal_declaration", "source_refs",
                 "component_roles", "semantic_manifest", "signal_intent"):
        source = getattr(args, name)
        if source is None:
            continue
        kind = f"recover.{name}"
        bound = bind_file(staging, handoff, kind, Path(source).expanduser().resolve(), recover=True)
        consumed.append(kind)
        setattr(args, name, str(bound))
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
    handoff["recover_input_kinds"] = consumed
    write(handoff_path, handoff)
    write(staging / "pcb_guidance.json", guidance)
    merge_placement_coverage(staging, coverage)
    result = close_scopes(staging, coverage["covered_scopes"])
    print(json.dumps({"pcb_guidance": str(staging / "pcb_guidance.json"),
                      "coverage": str(staging / "coverage.json"),
                      "placement_scopes": {scope["scope_id"]: scope["status"]
                                           for scope in guidance["placement_scopes"]},
                      "status": result["status"], "readiness": result["readiness"]},
                     ensure_ascii=False, indent=2))
    return 0


def merge_placement_coverage(staging: Path, recovered: dict) -> None:
    """Replace the placement scopes in the staging's coverage with ``recovered``'s, keeping
    every other scope (the ones derive-blocks closed) and its readiness, so a rerun replaces
    its own earlier gaps instead of piling them up."""
    path = staging / "coverage.json"
    coverage = load(str(path))
    ids = {scope["scope_id"] for scope in recovered["placement_scopes"]}
    earlier = {gap for scope in coverage.get("placement_scopes", []) if isinstance(scope, dict)
               for gap in scope.get("gaps", [])}
    for key in ("covered_scopes", "degraded_scopes", "blocked_scopes"):
        kept = [scope for scope in coverage.get(key, []) if scope not in ids]
        coverage[key] = list(dict.fromkeys([*kept, *recovered[key]]))
    coverage["unresolved_items"] = list(dict.fromkeys([
        *(item for item in coverage.get("unresolved_items", [])
          if item not in earlier and item not in ids), *recovered["unresolved_items"]]))
    coverage["placement_scopes"] = recovered["placement_scopes"]
    write(path, coverage)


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
    command.add_argument("--staging", required=True,
                         help="the semantic staging: recover writes pcb_guidance.json there and "
                              "merges its placement scopes into coverage.json (readiness "
                              "recomputed, other scopes kept)")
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
