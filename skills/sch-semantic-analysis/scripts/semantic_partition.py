#!/usr/bin/env python3
"""Recover anchor-owned semantic blocks from graph-derived object/service evidence.

This module deliberately consumes roles and service relations, not coordinates, reference
prefixes, or pre-existing KiCad groups.  It is shared as a deterministic recovery primitive so
callers can turn graph analysis into an auditable block assignment before presentation.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any


PRIMARY_ANCHOR_KINDS = {
    "ic", "mcu", "soc", "module", "power_converter", "ldo", "external_interface_connector",
    "discrete_transistor",
}
BLOCK_LEVELS = {"top_level", "subfunction"}
ANCHOR_RESPONSIBILITIES = {
    "external_interface_connector": [
        "functional_blocks", "interfaces", "service_relations", "pcb_guidance",
    ],
    "ldo": ["functional_blocks", "service_relations", "pcb_guidance"],
    "power_converter": ["functional_blocks", "service_relations", "pcb_guidance"],
}
DEFAULT_ANCHOR_RESPONSIBILITIES = ["functional_blocks", "service_relations", "pcb_guidance"]
SMALL_SCHEMATIC_MAX_COMPONENTS = 30
# A generated run's orchestrator already owns the full design intent, so below this size it
# recovers the compiler's gap scopes itself instead of dispatching anchor workers.
GENERATED_SERIAL_MAX_COMPONENTS = 60


def _string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _served_anchors(relations: list[dict[str, Any]], anchors: set[str]) -> set[str]:
    result: set[str] = set()
    for relation in relations:
        target = _string(relation.get("served_object_ref") or relation.get("protected_object_ref"))
        if target in anchors:
            result.add(target)
    return result


def recover_blocks(objects: list[dict[str, Any]], candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """Return top-level anchor blocks plus nested subfunctions and shared-boundary findings.

    ``objects`` must already be graph-rebound semantic objects with ``object_ref_id`` and a
    role-derived ``anchor_kind`` when eligible.  ``candidates`` provide members and service
    relationships.  A candidate containing no primary anchor is attached to the unique served
    anchor; a multi-anchor or unresolved peripheral candidate remains an explicit boundary item
    instead of becoming a passive-only top-level block.
    """
    by_id = {str(item.get("object_ref_id")): item for item in objects
             if _string(item.get("object_ref_id"))}
    anchors = {object_id: str(item["anchor_kind"]) for object_id, item in by_id.items()
               if item.get("anchor_kind") in PRIMARY_ANCHOR_KINDS}
    top: dict[str, dict[str, Any]] = {}
    subfunctions: list[dict[str, Any]] = []
    shared: list[dict[str, Any]] = []
    used_members: defaultdict[str, set[str]] = defaultdict(set)

    def top_id(anchor: str) -> str:
        return f"block.{anchor}"

    def ensure_top(anchor: str) -> dict[str, Any]:
        identifier = top_id(anchor)
        return top.setdefault(identifier, {
            "block_id": identifier, "anchor_object_ref": anchor,
            "anchor_kind": anchors[anchor], "parent_block_id": None,
            "block_level": "top_level", "member_object_refs": [anchor],
            "service_relations": [],
        })

    for raw in candidates:
        block_id = _string(raw.get("block_id"))
        members = [member for member in raw.get("member_object_refs", raw.get("members", []))
                   if member in by_id]
        members = list(dict.fromkeys(members))
        relations = [item for item in raw.get("service_relations", []) if isinstance(item, dict)]
        explicit = raw.get("user_confirmed")
        candidate_anchors = [member for member in members if member in anchors]
        served = _served_anchors(relations, set(anchors))
        if len(candidate_anchors) == 1:
            anchor = candidate_anchors[0]
            parent = ensure_top(anchor)
            parent["member_object_refs"] = list(dict.fromkeys(parent["member_object_refs"] + members))
            parent["service_relations"].extend(relations)
            used_members[parent["block_id"]].update(members)
            continue
        if not candidate_anchors and len(served) == 1:
            anchor = next(iter(served))
            parent = ensure_top(anchor)
            subfunctions.append({
                "block_id": block_id or f"{parent['block_id']}.subfunction.{len(subfunctions) + 1}",
                "anchor_object_ref": anchor, "anchor_kind": anchors[anchor],
                "parent_block_id": parent["block_id"], "block_level": "subfunction",
                "member_object_refs": members, "service_relations": relations,
            })
            used_members[parent["block_id"]].update(members)
            continue
        explicit_anchor = _string(raw.get("anchor_object_ref"))
        if (explicit and isinstance(explicit, dict) and _string(explicit.get("reason")) and
                explicit_anchor in members):
            anchor = explicit_anchor
            top[block_id or top_id(anchor)] = {
                "block_id": block_id or top_id(anchor), "anchor_object_ref": anchor,
                "anchor_kind": "user_confirmed", "parent_block_id": None,
                "block_level": "top_level", "member_object_refs": members,
                "service_relations": relations, "user_confirmed": explicit,
            }
            continue
        shared.append({
            "block_id": block_id, "member_object_refs": members,
            "candidate_anchor_object_refs": sorted(set(candidate_anchors).union(served)),
            "service_relations": relations, "classification": "shared_boundary",
            "reason": "peripheral members do not have one primary anchor",
        })

    # A top-level anchor owns any directly recovered dependent members; subfunction membership
    # intentionally remains a nested view and is therefore also present in its parent closure.
    for item in subfunctions:
        parent = top[item["parent_block_id"]]
        parent["member_object_refs"] = list(dict.fromkeys(
            parent["member_object_refs"] + item["member_object_refs"]
        ))
    return {"schema_version": "semantic_block_recovery.v1", "top_level_blocks": list(top.values()),
            "subfunctions": subfunctions, "shared_boundary": shared}


def _scale_profile(recovery: dict[str, Any], objects: list[dict[str, Any]]) -> dict[str, Any]:
    component_ids = {
        str(item.get("object_ref_id")) for item in objects
        if _string(item.get("object_ref_id"))
    }
    page_values: set[str] = set()
    for item in objects:
        if not isinstance(item, dict):
            continue
        for key in ("sheet_path", "sheet", "page", "page_id"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                page_values.add(value.strip())
            elif isinstance(value, int):
                page_values.add(str(value))
                break
    for page in recovery.get("pages", []) if isinstance(recovery.get("pages"), list) else []:
        if isinstance(page, (str, int)):
            page_values.add(str(page))
    top_level = [item for item in recovery.get("top_level_blocks", [])
                 if isinstance(item, dict) and item.get("block_level") == "top_level"]
    interface_count = sum(
        1 for item in top_level if item.get("anchor_kind") == "external_interface_connector"
    )
    power_kinds = {"power_converter", "ldo"}
    power_anchor_count = sum(1 for item in top_level if item.get("anchor_kind") in power_kinds)
    power_relation_count = sum(
        len([relation for relation in item.get("service_relations", [])
             if isinstance(relation, dict) and any(
                 token in str(relation.get("kind", "")).lower()
                 for token in ("power", "rail", "decoupl", "regulator")
             )])
        for item in top_level
    )
    complex_power = power_anchor_count >= 2 or power_relation_count >= 3
    page_count = len(page_values) or 1
    small_simple = (
        page_count == 1 and len(component_ids) < SMALL_SCHEMATIC_MAX_COMPONENTS
        and interface_count <= 1 and not complex_power
    )
    return {
        "component_count": len(component_ids),
        "page_count": page_count,
        "interface_count": interface_count,
        "power_anchor_count": power_anchor_count,
        "power_relation_count": power_relation_count,
        "complex_power": complex_power,
        "mode": "single_semantic_worker" if small_simple else "anchor_workers",
    }


def plan_anchor_workers(
    recovery: dict[str, Any],
    objects: list[dict[str, Any]],
    gap_scopes: list[str] | None = None,
    analysis_mode: str = "imported_recovery",
) -> dict[str, Any]:
    """Choose one small-design worker or split a complex design by primary anchor.

    A ``generated_compile`` run on one page with fewer than ``GENERATED_SERIAL_MAX_COMPONENTS``
    components plans ``serial_orchestrator``: no dispatch, the orchestrator recovers each listed
    scope itself and records it in ``coverage.recovered_serially``.
    """
    references = {
        str(item.get("object_ref_id")): str(item.get("reference"))
        for item in objects
        if _string(item.get("object_ref_id")) and _string(item.get("reference"))
    }
    top_level = [
        item for item in recovery.get("top_level_blocks", [])
        if isinstance(item, dict) and item.get("block_level") == "top_level"
    ]
    member_owners: defaultdict[str, set[str]] = defaultdict(set)
    for block in top_level:
        anchor = _string(block.get("anchor_object_ref"))
        if not anchor:
            continue
        for member in block.get("member_object_refs", []):
            if _string(member):
                member_owners[str(member)].add(anchor)

    requested_gaps = list(dict.fromkeys(gap_scopes or []))
    scale = _scale_profile(recovery, objects)
    partitions: list[dict[str, Any]] = []
    unplanned_anchors: list[dict[str, Any]] = []
    planned_anchors: set[str] = set()
    valid_blocks: list[dict[str, Any]] = []
    for block in sorted(top_level, key=lambda item: str(item.get("anchor_object_ref", ""))):
        anchor = _string(block.get("anchor_object_ref"))
        anchor_kind = _string(block.get("anchor_kind"))
        if not anchor or not anchor_kind:
            unplanned_anchors.append({
                "block_id": block.get("block_id"),
                "anchor_object_ref": anchor,
                "reason": "top-level block is missing an anchor object or kind",
            })
            continue
        if anchor in planned_anchors:
            unplanned_anchors.append({
                "block_id": block.get("block_id"),
                "anchor_object_ref": anchor,
                "reason": "top-level anchor is duplicated",
            })
            continue
        if anchor not in references:
            unplanned_anchors.append({
                "block_id": block.get("block_id"),
                "anchor_object_ref": anchor,
                "reason": "anchor has no uniquely rebound reference",
            })
            continue
        planned_anchors.add(anchor)
        responsibilities = ANCHOR_RESPONSIBILITIES.get(
            anchor_kind, DEFAULT_ANCHOR_RESPONSIBILITIES
        )
        members = list(dict.fromkeys(
            str(member) for member in block.get("member_object_refs", []) if _string(member)
        ))
        owned = [member for member in members if member_owners[member] == {anchor}]
        boundary = [member for member in members if member_owners[member] != {anchor}]
        applicable_gaps = [
            scope for scope in requested_gaps
            if not scope.endswith(".interfaces") or "interfaces" in responsibilities
        ]
        valid_blocks.append({
            "scope_id": f"semantic.anchor.{anchor}",
            "anchor": {
                "object_ref": anchor,
                "reference": references[anchor],
                "kind": anchor_kind,
            },
            "owned_object_refs": owned,
            "boundary_object_refs": boundary,
            "responsibilities": responsibilities,
            "gap_scopes": applicable_gaps,
            "worker_kind": "semantic",
            "reasoning_effort": "high",
        })
    if (analysis_mode == "generated_compile" and scale["page_count"] == 1
            and scale["component_count"] < GENERATED_SERIAL_MAX_COMPONENTS):
        scale["mode"] = "serial_orchestrator"
        return {
            "schema_version": "semantic_anchor_worker_plan.v1",
            "scale": scale,
            "partitions": [],
            "serial_scopes": [{**block, "worker_kind": "orchestrator"} for block in valid_blocks],
            "shared_boundary": recovery.get("shared_boundary", []),
            "unplanned_anchors": unplanned_anchors,
        }
    if scale["mode"] == "single_semantic_worker" and valid_blocks:
        all_members = list(dict.fromkeys(
            member for block in valid_blocks for member in block["owned_object_refs"]
        ))
        all_boundary = list(dict.fromkeys(
            member for block in valid_blocks for member in block["boundary_object_refs"]
        ))
        responsibilities = list(dict.fromkeys(
            item for block in valid_blocks for item in block["responsibilities"]
        ))
        partitions = [{
            "scope_id": "semantic.scope.all",
            "anchor": {
                "object_ref": "semantic.scope.all",
                "reference": "ALL",
                "kind": "user_confirmed",
            },
            "anchor_refs": [item["anchor"] for item in valid_blocks],
            "owned_object_refs": all_members,
            "boundary_object_refs": all_boundary,
            "responsibilities": responsibilities,
            "gap_scopes": requested_gaps,
            "worker_kind": "semantic",
            "reasoning_effort": "high",
        }]
    else:
        partitions = valid_blocks
    return {
        "schema_version": "semantic_anchor_worker_plan.v1",
        "scale": scale,
        "partitions": partitions,
        "shared_boundary": recovery.get("shared_boundary", []),
        "unplanned_anchors": unplanned_anchors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan = subparsers.add_parser(
        "plan-workers", help="plan one semantic recovery worker per top-level anchor"
    )
    plan.add_argument("--recovery", required=True, type=Path)
    plan.add_argument("--objects", required=True, type=Path)
    plan.add_argument("--gap-scope", action="append", default=[])
    plan.add_argument(
        "--analysis-mode", choices=("imported_recovery", "generated_compile"),
        default="imported_recovery",
        help="the handoff analysis_mode; generated_compile below the size threshold plans "
             "serial_orchestrator recovery instead of workers",
    )
    args = parser.parse_args()
    recovery = json.loads(args.recovery.read_text(encoding="utf-8"))
    objects_document = json.loads(args.objects.read_text(encoding="utf-8"))
    objects = (
        objects_document.get("items", objects_document)
        if isinstance(objects_document, dict)
        else objects_document
    )
    if not isinstance(recovery, dict) or not isinstance(objects, list):
        raise ValueError("recovery must be an object and objects must be an array or items document")
    print(json.dumps(
        plan_anchor_workers(recovery, objects, args.gap_scope, args.analysis_mode),
        ensure_ascii=False,
        separators=(",", ":"),
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
