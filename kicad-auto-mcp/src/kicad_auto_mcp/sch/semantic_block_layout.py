"""Resolve semantic functional blocks into deterministic local layout operations."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .block_geometry import terminals_share_wire
from .blocks import constrained_block_plan, local_label_cleanup
from ..core.cli import generate_netlist
from .edits import apply_operations
from .pins import list_pin_locations
from .schematic import read_graph
from .semantic_presentation import (
    SEMANTIC_HANDOFF_SCHEMA,
    SEMANTIC_MANIFEST_SCHEMA,
)
from ..core.hash_utils import file_sha256
from ..core.fileio import is_within
from ..core.net_names import is_rail_net_name


OBJECT_REFS_SCHEMA = "semantic_object_refs.v1"
def _normalize_net(value: str) -> str:
    return str(value).lstrip("/")


def _artifact(handoff_path: Path, handoff: dict[str, Any],
              kind: str, schema_version: str) -> tuple[dict[str, Any], Path]:
    matches = [
        item for item in handoff.get("artifacts", [])
        if isinstance(item, dict) and item.get("kind") == kind
    ]
    if len(matches) != 1:
        raise ValueError(f"semantic handoff must contain exactly one {kind} artifact")
    record = matches[0]
    relative = record.get("path")
    expected = record.get("sha256")
    if not isinstance(relative, str) or not expected:
        raise ValueError(f"{kind} artifact needs path and sha256")
    path = (handoff_path.parent / relative).resolve()
    if not is_within(path, handoff_path.parent) or not path.is_file():
        raise ValueError(f"{kind} artifact is unsafe or missing")
    if file_sha256(path) != expected:
        raise ValueError(f"{kind} artifact hash mismatch")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != schema_version:
        raise ValueError(f"{kind} artifact must use {schema_version}")
    return value, path


def _reference(entry: dict[str, Any]) -> str | None:
    mcp_ref = entry.get("mcp_ref")
    locator = mcp_ref.get("locator") if isinstance(mcp_ref, dict) else None
    value = locator.get("reference") if isinstance(locator, dict) else entry.get("reference")
    return str(value) if value else None


def _semantic_blocks(schematic_path: Path, handoff_path: Path,
                     selected_block_ids: list[str] | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    if not isinstance(handoff, dict) or handoff.get("schema_version") != SEMANTIC_HANDOFF_SCHEMA:
        raise ValueError(f"semantic handoff must use {SEMANTIC_HANDOFF_SCHEMA}")
    if handoff.get("state") != "ready":
        raise ValueError("semantic block layout requires a ready semantic handoff")
    manifest, manifest_path = _artifact(
        handoff_path, handoff, "semantic_manifest", SEMANTIC_MANIFEST_SCHEMA,
    )
    object_refs, object_refs_path = _artifact(
        handoff_path, handoff, "object_refs", OBJECT_REFS_SCHEMA,
    )
    topology = generate_netlist(schematic_path)
    expected_topology = str(handoff.get("project", {}).get("topology_fingerprint", ""))
    if expected_topology and expected_topology != topology.get("topology_fingerprint"):
        raise ValueError("semantic handoff topology fingerprint is stale for the current schematic")

    bindings = {
        str(item.get("object_ref_id")): item
        for item in object_refs.get("items", [])
        if isinstance(item, dict) and item.get("binding_status") == "unique"
    }
    requested = set(selected_block_ids or [])
    blocks: list[dict[str, Any]] = []
    candidates = [
        item for item in manifest.get("items", [])
        if isinstance(item, dict) and item.get("block_id")
        and item.get("block_level", "top_level") == "top_level"
        and "relation_id" not in item
    ]
    available = {str(item["block_id"]) for item in candidates}
    missing = sorted(requested - available)
    if missing:
        raise ValueError(f"unknown semantic block_ids: {missing}")
    for item in candidates:
        block_id = str(item["block_id"])
        if requested and block_id not in requested:
            continue
        scope = item.get("rigid_scope")
        if not isinstance(scope, dict):
            raise ValueError(f"semantic block {block_id} has no rigid_scope")
        movable = scope.get("movable_symbols")
        if not isinstance(movable, list) or not movable:
            raise ValueError(f"semantic block {block_id} has no movable_symbols")
        by_object: dict[str, str] = {}
        for entry in movable:
            if not isinstance(entry, dict):
                raise ValueError(f"semantic block {block_id} has invalid movable symbol")
            object_id = str(entry.get("object_ref_id") or "")
            reference = _reference(entry)
            if not reference and object_id in bindings:
                reference = _reference(bindings[object_id])
            if not object_id or not reference:
                continue
            by_object[object_id] = reference
        declared = [str(value) for value in item.get("member_object_refs", [])]
        unresolved = sorted(set(declared) - by_object.keys())
        if unresolved:
            raise ValueError(f"semantic block {block_id} members are not in rigid_scope: {unresolved}")
        anchor_id = str(item.get("anchor_object_ref") or "")
        anchor_reference = by_object.get(anchor_id)
        if not anchor_reference:
            raise ValueError(f"semantic block {block_id} anchor is not uniquely bound in rigid_scope")
        boundary_names = {
            _normalize_net(str(boundary.get("name") or boundary.get("net") or ""))
            for boundary in scope.get("boundary_nets", [])
            if isinstance(boundary, dict)
        }
        blocks.append({
            "block_id": block_id,
            "members": [by_object[value] for value in declared],
            "anchor_reference": anchor_reference,
            "boundary_nets": sorted(name for name in boundary_names if name),
        })
    if not blocks:
        raise ValueError("semantic manifest contains no selected top-level functional blocks")
    evidence = {
        "semantic_handoff_path": str(handoff_path),
        "semantic_handoff_sha256": file_sha256(handoff_path),
        "semantic_manifest_path": str(manifest_path),
        "semantic_manifest_sha256": file_sha256(manifest_path),
        "object_refs_path": str(object_refs_path),
        "object_refs_sha256": file_sha256(object_refs_path),
        "topology_fingerprint": topology["topology_fingerprint"],
    }
    return blocks, evidence


def semantic_block_layout_plan(
    schematic_path: Path,
    semantic_handoff_path: Path,
    *,
    block_ids: list[str] | None = None,
    distance: float = 15.24,
    lane_spacing: float = 7.62,
    symbol_clearance: float = 2.54,
    allow_rotation: bool = True,
    max_placement_rings: int = 8,
    reconstruct_only: bool = False,
) -> dict[str, Any]:
    """Compile same-label, wholly in-block nets without changing boundary or power nets.

    ``reconstruct_only`` keeps every symbol fixed and emits only the wire/label replacement
    operations.  The active generation workflow uses that narrower form after topology freeze.
    """
    blocks, artifact_evidence = _semantic_blocks(
        schematic_path, semantic_handoff_path, block_ids,
    )
    graph = read_graph(schematic_path)
    symbols = {item["reference"]: item for item in graph["symbols"]}
    topology = generate_netlist(schematic_path)["topology"]
    label_counts: dict[str, int] = {}
    label_types: dict[str, str] = {}
    for label in graph["labels"]:
        name = _normalize_net(label["text"])
        label_counts[name] = label_counts.get(name, 0) + 1
        label_types.setdefault(name, str(label.get("label_type") or "label"))

    owner: dict[str, str] = {}
    for block in blocks:
        for reference in block["members"]:
            if reference in owner:
                raise ValueError(f"semantic block member belongs to multiple top-level blocks: {reference}")
            if reference not in symbols or symbols[reference].get("is_power_symbol"):
                raise ValueError(f"semantic block member is not a movable ordinary symbol: {reference}")
            owner[reference] = block["block_id"]

    operations: list[dict[str, Any]] = []
    block_evidence: list[dict[str, Any]] = []
    preserved: list[dict[str, Any]] = []
    fd, candidate_name = tempfile.mkstemp(
        prefix=f".{schematic_path.stem}.semantic-layout-",
        suffix=".kicad_sch",
        dir=schematic_path.parent,
    )
    os.close(fd)
    candidate = Path(candidate_name)
    shutil.copy2(schematic_path, candidate)
    try:
        for block in blocks:
            pins = list_pin_locations(candidate)
            pins_by_terminal = {
                (str(pin["reference"]), str(pin["number"])): pin for pin in pins
            }
            members = set(block["members"])
            boundary_names = set(block["boundary_nets"])
            local_nets: list[dict[str, Any]] = []
            fixed_boundary_members: set[str] = set()
            for net in sorted(topology.get("nets", []), key=lambda item: _normalize_net(item["name"])):
                name = _normalize_net(net["name"])
                terminals = {
                    (str(node["reference"]), str(node["pin"]))
                    for node in net.get("nodes", [])
                    if not str(node["reference"]).startswith("#")
                }
                reason = None
                if is_rail_net_name(name):
                    reason = "power_net"
                elif name in boundary_names or any(reference not in members for reference, _ in terminals):
                    reason = "boundary_or_cross_block"
                    fixed_boundary_members.update(
                        reference for reference, _ in terminals if reference in members
                    )
                elif label_counts.get(name, 0) < 2:
                    reason = "not_repeated_label"
                elif len(terminals) < 2:
                    reason = "fewer_than_two_terminals"
                elif any(terminal not in pins_by_terminal for terminal in terminals):
                    reason = "unresolved_terminal"
                elif len([
                    operation for operation in local_label_cleanup(
                        candidate,
                        [{"reference": reference, "pin": pin}
                         for reference, pin in sorted(terminals)],
                        name,
                    )
                    if operation["op"] == "delete_label"
                ]) != label_counts.get(name, 0):
                    reason = "label_scope_not_wholly_local"
                    fixed_boundary_members.update(
                        reference for reference, _ in terminals if reference in members
                    )
                elif terminals_share_wire(candidate, terminals):
                    reason = "already_wired"
                if reason:
                    if any(reference in members for reference, _ in terminals):
                        preserved.append({
                            "block_id": block["block_id"], "net": name, "reason": reason,
                        })
                    continue
                local_nets.append({
                    "net": name,
                    "terminals": [
                        {"reference": reference, "pin": pin}
                        for reference, pin in sorted(terminals)
                    ],
                    "preserve_net_name": True,
                    "label_type": label_types.get(name, "label"),
                })

            participating = {
                item["reference"] for net in local_nets for item in net["terminals"]
            }
            fixed_participants = sorted(fixed_boundary_members.intersection(participating))
            anchor_reference = (
                fixed_participants[0] if fixed_participants else block["anchor_reference"]
            )
            candidate_anchor_nodes = [
                terminal for net in local_nets for terminal in net["terminals"]
                if terminal["reference"] == anchor_reference
            ]
            if not candidate_anchor_nodes and local_nets:
                first = local_nets[0]["terminals"][0]
                anchor_reference = first["reference"]
                candidate_anchor_nodes = [first]
            if not candidate_anchor_nodes:
                block_evidence.append({
                    "block_id": block["block_id"], "members": sorted(members),
                    "local_nets": [], "status": "no_repeated_local_labels",
                })
                continue
            anchor = {
                "reference": anchor_reference,
                "pin": candidate_anchor_nodes[0]["pin"],
            }
            placed = set(fixed_boundary_members)
            placed.add(anchor_reference)
            remaining = set(members) - placed
            intents: list[dict[str, Any]] = []
            while remaining and not reconstruct_only:
                choice = None
                for reference in sorted(remaining):
                    for net in local_nets:
                        own = [item for item in net["terminals"] if item["reference"] == reference]
                        served = [item for item in net["terminals"] if item["reference"] in placed]
                        if own and served:
                            choice = (reference, net, own[0], served[0])
                            break
                    if choice:
                        break
                if choice is None:
                    break
                reference, net, terminal, served = choice
                served_pin = pins_by_terminal[(served["reference"], served["pin"])]
                side = {
                    0: "right", 90: "above", 180: "left", 270: "below",
                }[int(served_pin["outward_angle"]) % 360]
                intents.append({
                    "reference": reference,
                    "terminal_pin": terminal["pin"],
                    "served_reference": served["reference"],
                    "served_pin": served["pin"],
                    "side": side,
                    "order": len(intents),
                    "served_net": net["net"],
                    "provenance": "semantic_block_and_authoritative_topology",
                })
                placed.add(reference)
                remaining.remove(reference)

            compiled = constrained_block_plan(
                candidate, anchor, intents, local_nets, distance, lane_spacing, True,
                allow_rotation=allow_rotation and not reconstruct_only,
                avoid_symbol_overlap=True,
                symbol_clearance=symbol_clearance,
                max_placement_rings=max_placement_rings,
            )
            for operation in compiled["operations"]:
                target = operation.get("target")
                locator = target.get("locator") if isinstance(target, dict) else None
                reference = locator.get("reference") if isinstance(locator, dict) else None
                if (isinstance(target, dict) and target.get("kind") == "symbol"
                        and reference in symbols):
                    operation["target"] = symbols[reference]["mcp_ref"]
            apply_operations(candidate, compiled["operations"], dry_run=False)
            operations.extend(compiled["operations"])
            block_evidence.append({
                "block_id": block["block_id"],
                "members": sorted(members),
                "anchor": anchor,
                "local_nets": [item["net"] for item in local_nets],
                "placement_intents": intents,
                "fixed_boundary_members": sorted(fixed_boundary_members),
                "unmoved_members": sorted(remaining),
                "placements": compiled["placements"],
                "rotations": compiled["rotations"],
                "routes": compiled["routes"],
                "status": "compiled",
            })
    finally:
        candidate.unlink(missing_ok=True)
    return {
        "schema_version": "semantic_block_layout_plan.v1",
        "operations": operations,
        "blocks": block_evidence,
        "preserved_nets": preserved,
        "artifacts": artifact_evidence,
        "policy": {
            "grid_mm": 1.27,
            "ordinary_repeated_labels_only": True,
            "preserve_boundary_and_cross_block_nets": True,
            "preserve_power_nets": True,
            "allow_rotation": allow_rotation,
            "reconstruct_only": reconstruct_only,
            "moves_symbols": not reconstruct_only,
            "symbol_clearance_mm": symbol_clearance,
            "text_overlap_ignored": True,
        },
    }


__all__ = ["semantic_block_layout_plan"]
