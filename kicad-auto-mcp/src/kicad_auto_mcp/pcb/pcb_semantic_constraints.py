"""Compile persisted schematic placement intent into PCB placement constraints.

The semantic handoff deliberately stores intent in schematic object-reference space while the
layout planner operates on exact PCB footprint/pad object IDs.  This module is the narrow bridge
between those two spaces.  It is conservative about identity (a reference must resolve to one
footprint), keeps inferred service relations soft, and reports unresolved/unsupported items rather
than silently dropping the whole semantic input.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any
from .connector_access import compile_connector_anchor
from ..sch.component_roles import role_records
from ..core.net_names import is_ground_net_name, is_rail_net_name


CONSTRAINTS_SCHEMA = "placement_constraints.v1"
DEFAULT_SERVICE_MAX_DISTANCE_MM = 4.0
AUTO_SERVICE_MAX_NET_FANOUT = 6


def _items(document: dict[str, Any] | None) -> list[dict[str, Any]]:
    value = (document or {}).get("items", [])
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _object_ref(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("object."):
        return value
    if isinstance(value, dict):
        candidate = value.get("object_ref_id") or value.get("component_ref")
        if isinstance(candidate, str) and candidate.startswith("object."):
            return candidate
    return None


def _reference(value: Any) -> str | None:
    if isinstance(value, dict):
        reference = value.get("reference")
        if isinstance(reference, str) and reference:
            return reference
        locator = value.get("locator")
        if isinstance(locator, dict):
            reference = locator.get("reference")
            if isinstance(reference, str) and reference:
                return reference
        mcp_ref = value.get("mcp_ref")
        if isinstance(mcp_ref, dict):
            return _reference(mcp_ref)
    return None


def _register_binding(references: dict[str, str], value: Any) -> None:
    if not isinstance(value, dict):
        return
    object_ref = _object_ref(value)
    reference = _reference(value)
    if object_ref and reference:
        references.setdefault(object_ref, reference)


def _collect_references(documents: tuple[dict[str, Any] | None, ...]) -> dict[str, str]:
    references: dict[str, str] = {}
    for document in documents:
        for item in _items(document):
            for key in ("binding", "subject", "reference_object", "provider", "consumer"):
                _register_binding(references, item.get(key))
            object_ref = _object_ref(item.get("object_ref_id"))
            if object_ref and _reference(item):
                references.setdefault(object_ref, _reference(item) or "")
            scope = item.get("rigid_scope")
            if isinstance(scope, dict):
                for member in scope.get("movable_symbols", []):
                    _register_binding(references, member)
    return {key: value for key, value in references.items() if value}


def _evidence(owner: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    values: list[Any] = []
    for key in ("evidence_refs", "source_refs", "evidence_ref"):
        value = item.get(key)
        if isinstance(value, list):
            values.extend(value)
        elif isinstance(value, str) and value:
            values.append(value)
    result: list[dict[str, Any]] = []
    for value in values:
        if isinstance(value, dict):
            result.append({**value, "semantic_owner": owner})
        else:
            result.append({"source_ref": str(value), "semantic_owner": owner})
    if not result:
        result.append({"semantic_owner": owner, "provenance": "semantic_manifest"})
    return result


def _strength(value: Any, default: str = "soft") -> str:
    if value in {"hard", "soft"}:
        return value
    if value == "must":
        return "hard"
    return default


def _weight(kind: str, confidence: Any = None) -> float:
    normalized = str(kind).casefold()
    if "decoupl" in normalized:
        value = 20.0
    elif any(token in normalized for token in ("reset", "enable", "boot", "strap", "clock")):
        value = 14.0
    elif "power" in normalized:
        value = 8.0
    elif "usb" in normalized or "esd" in normalized:
        value = 6.0
    else:
        value = 4.0
    if confidence == "low":
        value *= 0.5
    elif confidence == "medium":
        value *= 0.75
    return value


_MERGEABLE_CONSTRAINT_KEYS = frozenset({"weight", "evidence_refs"})


def _safe_id(value: str) -> str:
    result = re.sub(r"[^A-Za-z0-9_.:-]+", "_", value)
    return result.strip("._:") or "unnamed"


def _net_hints(item: dict[str, Any]) -> set[str]:
    hints: set[str] = set()
    for key in ("rail", "net", "evidence_ref", "evidence_refs", "source_net",
                "served_pin_or_pad_group"):
        values = item.get(key)
        if not isinstance(values, list):
            values = [values]
        for value in values:
            if not isinstance(value, str):
                continue
            for token in value.split(","):
                token = token.strip()
                if token.startswith("net:"):
                    token = token[4:]
                if token.startswith("/"):
                    token = token[1:]
                if token and not token.startswith("source."):
                    hints.add(token.casefold())
    return hints


def _normalize_net_name(value: Any) -> str:
    return str(value or "").strip().lstrip("/").casefold()


def _is_plane_net_name(name: Any) -> bool:
    """Return whether a net is normally implemented by a copper plane/zone.

    Plane nets are intentionally excluded from inferred local service geometry.  An explicit
    ``net:GND``/``net:AGND`` hint remains an opt-in, because a schematic may still document a
    deliberately short same-net connection that must be preserved as placement intent.
    """
    return is_ground_net_name(str(name or ""))

def _pad_groups(graph: dict[str, Any], source: str, target: str,
                item: dict[str, Any]) -> tuple[list[str], list[str]]:
    pads = graph.get("objects", {}).get("pads", [])
    by_footprint: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pad in pads:
        if isinstance(pad, dict) and pad.get("net", 0) > 0:
            by_footprint[str(pad.get("footprint_id"))].append(pad)
    source_pads, target_pads = by_footprint.get(source, []), by_footprint.get(target, [])
    source_names = {_normalize_net_name(pad.get("net_name")) for pad in source_pads
                    if _normalize_net_name(pad.get("net_name"))}
    target_names = {_normalize_net_name(pad.get("net_name")) for pad in target_pads
                    if _normalize_net_name(pad.get("net_name"))}
    hints = _net_hints(item)
    common = source_names & target_names
    # A shared GND pad is normally a plane/thermal connection, not a local service edge.  Keep
    # explicit net hints authoritative, but do not let an unspecified service relation pull every
    # provider toward the target through its GND pad.
    selected = (common & hints) if hints else {
        name for name in common if not _is_plane_net_name(name)
    }
    if not selected:
        return [], []
    source_numbers = sorted({str(pad["number"]) for pad in source_pads
                             if _normalize_net_name(pad.get("net_name")) in selected})
    target_numbers = sorted({str(pad["number"]) for pad in target_pads
                             if _normalize_net_name(pad.get("net_name")) in selected})
    return source_numbers, target_numbers


def _constraint_geometry(raw: Any) -> dict[str, Any] | None:
    """Normalize semantic bounds/polygons to the planner's local geometry shape."""
    if not isinstance(raw, dict):
        return None
    geometry = raw.get("geometry", raw)
    if not isinstance(geometry, dict):
        return None
    polygons = geometry.get("polygons")
    if isinstance(polygons, list) and polygons:
        normalized: list[list[dict[str, float]]] = []
        for polygon in polygons:
            if not isinstance(polygon, list) or len(polygon) < 3:
                return None
            points: list[dict[str, float]] = []
            for point in polygon:
                if (not isinstance(point, dict) or
                        not isinstance(point.get("x_mm"), (int, float)) or
                        not isinstance(point.get("y_mm"), (int, float)) or
                        not math.isfinite(float(point["x_mm"])) or
                        not math.isfinite(float(point["y_mm"]))):
                    return None
                points.append({"x_mm": float(point["x_mm"]), "y_mm": float(point["y_mm"])})
            normalized.append(points)
        return {"geometry": {"polygons": normalized}}
    bounds = geometry.get("bounds_mm")
    if not isinstance(bounds, dict):
        return None
    required = ("x_min", "x_max", "y_min", "y_max")
    if (any(not isinstance(bounds.get(key), (int, float)) for key in required) or
            any(not math.isfinite(float(bounds[key])) for key in required)):
        return None
    return {"geometry": {"polygons": [[
        {"x_mm": float(bounds["x_min"]), "y_mm": float(bounds["y_min"])},
        {"x_mm": float(bounds["x_max"]), "y_mm": float(bounds["y_min"])},
        {"x_mm": float(bounds["x_max"]), "y_mm": float(bounds["y_max"])},
        {"x_mm": float(bounds["x_min"]), "y_mm": float(bounds["y_max"])},
    ]]}}


def footprint_pad_counts(graph: dict[str, Any]) -> dict[str, int]:
    """Numbered pads per footprint: the one neutral fact generic placement orders parts by.

    Placement never guesses what a part is.  A two-pad part serves a part with more pads; every
    other distinction (connector, control, antenna) comes from the component role records.
    """
    counts: dict[str, set[str]] = defaultdict(set)
    for pad in graph.get("objects", {}).get("pads", []):
        if isinstance(pad, dict) and str(pad.get("number") or ""):
            counts[str(pad.get("footprint_id"))].add(str(pad["number"]))
    return {object_id: len(numbers) for object_id, numbers in counts.items()}


def _auto_preferred_side(graph: dict[str, Any], target: str,
                         target_pad_numbers: list[str]) -> str | None:
    pads = [pad for pad in graph.get("objects", {}).get("pads", [])
            if str(pad.get("footprint_id")) == target and
            (not target_pad_numbers or str(pad.get("number")) in target_pad_numbers)]
    points = [pad.get("local_position") for pad in pads]
    points = [point for point in points if isinstance(point, dict) and
              isinstance(point.get("x_mm"), (int, float)) and
              isinstance(point.get("y_mm"), (int, float))]
    if not points:
        return None
    x = sum(float(point["x_mm"]) for point in points) / len(points)
    y = sum(float(point["y_mm"]) for point in points) / len(points)
    if abs(x) < 0.25 and abs(y) < 0.25:
        return None
    if abs(x) >= abs(y):
        return "left" if x < 0 else "right"
    return "above" if y < 0 else "below"


def _infer_graph_placement_constraints(
        graph: dict[str, Any], constraints: dict[str, dict[str, Any]],
        declared: set[str] = frozenset()) -> int:
    """Add low-confidence, soft service/side preferences from raw PCB connectivity.

    ``declared`` footprints (series parts and branches of a declared signal path) already have
    their one-sided constraint and are never inferred toward another neighbour.

    Netlist-only inference is intentionally never hard.  It supplies a useful default when a
    semantic handoff has functional connectivity but no explicit PCB guidance, while preserving
    the option for explicit/user/datasheet constraints to win by identity and strength.
    """
    footprints = {str(item.get("object_id")): item
                  for item in graph.get("objects", {}).get("footprints", [])
                  if isinstance(item, dict) and item.get("object_id")}
    nets = {int(item.get("code", 0)): item for item in graph.get("objects", {}).get("nets", [])
            if isinstance(item, dict)}
    by_net: dict[int, set[str]] = defaultdict(set)
    pads_by_fp_net: dict[tuple[str, int], list[str]] = defaultdict(list)
    for pad in graph.get("objects", {}).get("pads", []):
        if not isinstance(pad, dict):
            continue
        net = int(pad.get("net", 0) or 0)
        footprint_id = str(pad.get("footprint_id", ""))
        if net <= 0 or footprint_id not in footprints:
            continue
        name = nets.get(net, {}).get("name", "") or pad.get("net_name", "")
        if is_rail_net_name(name):
            continue
        by_net[net].add(footprint_id)
        pads_by_fp_net[(footprint_id, net)].append(str(pad.get("number", "")))
    eligible_nets = {net for net, members in by_net.items()
                     if len(members) <= AUTO_SERVICE_MAX_NET_FANOUT}
    adjacency: dict[str, set[str]] = defaultdict(set)
    degree: dict[str, int] = defaultdict(int)
    for net, members in by_net.items():
        if net not in eligible_nets:
            continue
        for left in members:
            degree[left] += 1
            adjacency[left].update(right for right in members if right != left)
    pad_counts = footprint_pad_counts(graph)
    targets = [object_id for object_id in footprints if pad_counts.get(object_id, 0) > 2]
    if not targets:
        return 0
    # Every multi-pad object is a possible service target.  A single global U1 choice misses
    # designs with a regulator, MCU and radio module; degree and reference only order the
    # deterministic traversal and do not make a semantic claim.
    targets.sort(key=lambda item: (-degree[item], str(footprints[item].get("reference", item))))
    existing_pairs = {(item.get("source_object_id"), item.get("target_object_id"))
                      for item in constraints.values() if isinstance(item, dict)}
    inferred_pairs: set[tuple[str, str]] = set()
    inferred = 0
    for target in targets:
        for source in sorted(adjacency.get(target, set())):
            if source == target or (source, target) in existing_pairs or \
                    (target, source) in existing_pairs or (source, target) in inferred_pairs:
                continue
            if pad_counts.get(source, 0) > 2 or source in declared:
                continue
            common_nets = sorted(net for net, members in by_net.items()
                                 if net in eligible_nets and
                                 target in members and source in members)
            source_pads = sorted({number for net in common_nets
                                  for number in pads_by_fp_net[(source, net)]})
            target_pads = sorted({number for net in common_nets
                                  for number in pads_by_fp_net[(target, net)]})
            identifier = re.sub(r"[^A-Za-z0-9_.:-]+", "_",
                                f"auto.graph.{source}.{target}").strip("._:")
            evidence = [{"source_ref": "auto.graph_inference", "provenance": "ai_inference",
                         "confidence": "low", "reason": "netlist_and_pad_geometry"}]
            if source_pads and target_pads:
                constraints[f"{identifier}.service"] = {
                    "kind": "relative_placement", "constraint_id": f"{identifier}.service",
                    "relation": "served_pad_proximity", "source_object_id": source,
                    "target_object_id": target, "strength": "soft",
                    "target_distance_mm": 4.0, "max_distance_mm": 4.0,
                    "weight": 2.0,
                    "served_pad_group": target_pads, "source_pad_group": source_pads,
                    "evidence_refs": evidence,
                }
            else:
                constraints[f"{identifier}.proximity"] = {
                    "kind": "proximity", "constraint_id": f"{identifier}.proximity",
                    "source_object_id": source, "target_object_id": target,
                    "strength": "soft", "target_distance_mm": 4.0,
                    "weight": 2.0,
                    "evidence_refs": evidence,
                }
            inferred += 1
            inferred_pairs.add((source, target))
            side = _auto_preferred_side(graph, target, target_pads)
            if side is not None:
                constraints[f"{identifier}.side"] = {
                    "kind": "relative_placement", "constraint_id": f"{identifier}.side",
                    "relation": "preferred_side_of", "source_object_id": source,
                    "target_object_id": target, "preferred_side": side, "strength": "soft",
                    "minimum_gap_mm": 0.5, "weight": 1.0, "evidence_refs": evidence,
                }
    return inferred


def compile_semantic_placement_constraints(
    graph: dict[str, Any], semantic_manifest: dict[str, Any] | None = None,
    pcb_guidance: dict[str, Any] | None = None,
    object_refs: dict[str, Any] | None = None,
    footprint_assignment: dict[str, Any] | None = None,
    component_roles: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile semantic artifacts into deterministic planner-native constraints.

    A connector record of ``component_roles`` compiles to a hard ``edge_anchor`` with a single
    rotation derived from the mating face and access intent the record states.  Each series
    element of a ``pcb_guidance.v3`` signal path compiles to one soft ``served_pad_proximity``
    toward the end its ``placement`` names (driver or host for ``near_driver``, the first
    receiver for ``near_receiver``).

    A semantic manifest relation without a numeric PCB distance is still useful as a soft
    proximity objective.  It must not become a hard geometry gate merely because it was persisted
    in a manifest.  Explicit caller constraints remain the place for user-confirmed hard intent.
    """
    footprints = {
        str(item.get("object_id")): item
        for item in graph.get("objects", {}).get("footprints", [])
        if isinstance(item, dict) and item.get("object_id")
    }
    by_reference: dict[str, list[str]] = defaultdict(list)
    for object_id, footprint in footprints.items():
        by_reference[str(footprint.get("reference", "")).casefold()].append(object_id)
    references = _collect_references((semantic_manifest, pcb_guidance, object_refs,
                                      footprint_assignment, component_roles))
    constraints: dict[str, dict[str, Any]] = {}
    diagnostics: list[dict[str, Any]] = []

    def resolve(object_ref: Any, owner: str) -> str | None:
        if isinstance(object_ref, str) and object_ref in footprints:
            return object_ref
        reference = references.get(str(object_ref)) if isinstance(object_ref, str) else None
        reference = reference or _reference(object_ref)
        matches = by_reference.get((reference or "").casefold(), [])
        if len(matches) != 1:
            diagnostics.append({"owner": owner, "reason": "footprint_binding_unresolved",
                                "object_ref": object_ref, "reference": reference,
                                "match_count": len(matches)})
            return None
        return matches[0]

    def add(constraint: dict[str, Any], owner: str) -> None:
        identifier = str(constraint.get("constraint_id", ""))
        if not identifier:
            diagnostics.append({"owner": owner, "reason": "constraint_id_missing"})
            return
        existing = constraints.get(identifier)
        if existing is None:
            constraints[identifier] = constraint
            return
        # derive-blocks attaches each manifest relation to its block's service_relations, so
        # the same relation compiles twice under one id.  Weight and evidence are not part of
        # the relation's identity: keep the strongest weight and both evidence trails.  Any
        # other difference (geometry, pad groups, strength) is a real conflict.
        conflicting = sorted(key for key in existing.keys() | constraint.keys()
                             if key not in _MERGEABLE_CONSTRAINT_KEYS and
                             existing.get(key) != constraint.get(key))
        if conflicting:
            diagnostics.append({"owner": owner, "reason": "duplicate_constraint_id",
                                "constraint_id": identifier,
                                "conflicting_fields": conflicting})
            return
        weights = [value for value in (existing.get("weight"), constraint.get("weight"))
                   if isinstance(value, (int, float))]
        if weights:
            existing["weight"] = max(weights)
        evidence = list(existing.get("evidence_refs") or [])
        for item in constraint.get("evidence_refs") or []:
            if item not in evidence:
                evidence.append(item)
        if evidence:
            existing["evidence_refs"] = evidence

    def add_service(source_ref: Any, target_ref: Any, relation: dict[str, Any], owner: str,
                    strength: str = "soft") -> None:
        source = resolve(source_ref, owner)
        target = resolve(target_ref, owner)
        if not source or not target or source == target:
            if source == target and source:
                diagnostics.append({"owner": owner, "reason": "service_self_relation"})
            return
        hints = _net_hints(relation)
        source_names = {
            _normalize_net_name(pad.get("net_name"))
            for pad in graph.get("objects", {}).get("pads", [])
            if str(pad.get("footprint_id")) == source and
            _normalize_net_name(pad.get("net_name"))
        }
        target_names = {
            _normalize_net_name(pad.get("net_name"))
            for pad in graph.get("objects", {}).get("pads", [])
            if str(pad.get("footprint_id")) == target and
            _normalize_net_name(pad.get("net_name"))
        }
        common = source_names & target_names
        # If the only shared electrical evidence is GND and the semantic relation did not
        # explicitly request it, omit the relation entirely.  Falling back to body proximity here
        # would merely reintroduce the same plane bias under a different constraint kind.
        if common and not hints and all(_is_plane_net_name(name) for name in common):
            return
        source_group, target_group = _pad_groups(graph, source, target, relation)
        maximum_distance = relation.get("maximum_distance_mm")
        target_distance = relation.get("target_distance_mm")
        if (isinstance(maximum_distance, (int, float)) and
                math.isfinite(float(maximum_distance)) and maximum_distance >= 0):
            target_distance = maximum_distance
        elif (isinstance(target_distance, (int, float)) and
              math.isfinite(float(target_distance)) and target_distance > 0):
            target_distance = target_distance
        else:
            # Semantic service relations commonly carry no physical distance.  Zero in an
            # imported relation means "unspecified", not an impossible exact pad coincidence;
            # use a soft upper bound and let clearance/HPWL refine it further.
            target_distance = DEFAULT_SERVICE_MAX_DISTANCE_MM
        kind = str(relation.get("kind", "service_proximity"))
        minimum_distance = relation.get("minimum_distance_mm")
        if (not isinstance(minimum_distance, (int, float)) or
                not math.isfinite(float(minimum_distance)) or minimum_distance < 0):
            minimum_distance = None
        identifier = _safe_id(str(relation.get("relation_id") or owner))
        evidence = _evidence(owner, relation)
        if source_group and target_group:
            add({
                "kind": "relative_placement", "constraint_id": f"semantic.{identifier}",
                "relation": "served_pad_proximity", "source_object_id": source,
                "target_object_id": target, "strength": strength,
                "target_distance_mm": float(target_distance),
                "minimum_distance_mm": (float(minimum_distance)
                                         if minimum_distance is not None else None),
                "max_distance_mm": float(target_distance),
                "weight": _weight(kind, relation.get("confidence")),
                "served_pad_group": target_group, "source_pad_group": source_group,
                "evidence_refs": evidence,
            }, owner)
        else:
            add({
                "kind": "proximity", "constraint_id": f"semantic.{identifier}",
                "source_object_id": source, "target_object_id": target,
                "strength": strength, "target_distance_mm": float(target_distance),
                "minimum_distance_mm": (float(minimum_distance)
                                         if minimum_distance is not None else None),
                "max_distance_mm": float(target_distance),
                "weight": _weight(kind, relation.get("confidence")),
                "evidence_refs": evidence,
            }, owner)

    manifest_items = _items(semantic_manifest)
    for block in manifest_items:
        if not isinstance(block.get("member_object_refs"), list):
            continue
        members = [resolve(member, str(block.get("block_id", "functional_block")))
                   for member in block.get("member_object_refs", [])]
        members = list(dict.fromkeys(item for item in members if item))
        if len(members) >= 2:
            block_id = _safe_id(str(block.get("block_id", "block")))
            block_constraint = {"kind": "functional_block",
                                "constraint_id": f"semantic.block.{block_id}",
                                "block_id": block_id, "members": members,
                                "weight": _weight(str(block.get("kind", "functional_block")),
                                                   block.get("confidence")),
                                "spacing_mm": 0.5}
            anchor_ref = block.get("anchor_object_ref")
            # A subfunction inherits its parent's anchor without listing it as a member.
            if anchor_ref is not None and block.get("block_level") != "subfunction":
                anchor = resolve(anchor_ref, f"semantic_manifest:{block_id}:anchor")
                if anchor and anchor not in members:
                    diagnostics.append({"owner": f"semantic_manifest:{block_id}:anchor",
                                         "reason": "functional_block_anchor_not_member",
                                         "anchor_object_ref": anchor_ref})
                elif anchor:
                    block_constraint["anchor_object_id"] = anchor
            add(block_constraint, f"semantic_manifest:{block_id}")
        for relation_index, relation in enumerate(block.get("service_relations", [])):
            if not isinstance(relation, dict):
                continue
            target = relation.get("served_object_ref") or relation.get("protected_object_ref")
            providers = relation.get("provider_object_refs", [])
            if not target or not isinstance(providers, list):
                diagnostics.append({"owner": block.get("block_id"),
                                    "reason": "service_relation_binding_incomplete",
                                    "relation": relation.get("kind")})
                continue
            for provider_index, provider in enumerate(providers):
                owner = f"semantic_manifest:{block.get('block_id', 'block')}:service:{relation_index}:{provider_index}"
                relation_id = relation.get("relation_id")
                if relation_id and len(providers) > 1:
                    relation_id = f"{relation_id}.{provider_index}"
                relation_copy = {**relation,
                                 "relation_id": relation_id or owner}
                add_service(provider, target, relation_copy, owner)

    for relation in manifest_items:
        if relation.get("kind") != "decoupling_service":
            continue
        provider, consumer = relation.get("provider"), relation.get("consumer")
        add_service((provider or {}).get("component_ref") if isinstance(provider, dict) else None,
                    (consumer or {}).get("component_ref") if isinstance(consumer, dict) else None,
                    relation, f"semantic_manifest:{relation.get('relation_id', 'decoupling')}")

    guidance_items = _items(pcb_guidance)
    envelope_by_ref: dict[str, dict[str, Any]] = {}
    for item in guidance_items:
        if item.get("kind") == "envelope":
            binding_ref = _object_ref(item.get("binding"))
            if binding_ref:
                envelope_by_ref.setdefault(binding_ref, {})[str(item.get("role"))] = item

    for reference, record in sorted(role_records(component_roles).items()):
        if record.get("role") != "connector":
            continue
        owner = f"component_roles:{reference}"
        source = resolve(record.get("object_ref_id"), owner)
        if not source:
            continue
        compiled, problems = compile_connector_anchor(
            record, footprints[source], graph.get("board", {}).get("outline_bbox"),
            [{"semantic_owner": owner, "sources": record.get("sources")}],
            f"component_roles.{_safe_id(reference)}.connector_edge_anchor")
        for constraint in compiled:
            add(constraint, owner)
        diagnostics.extend({"owner": owner, **problem} for problem in problems)

    for item in guidance_items:
        kind = item.get("kind")
        owner = f"pcb_guidance:{item.get('guidance_id', 'item')}"
        if kind == "human_accessible_control":
            binding_ref = _object_ref(item.get("binding"))
            source = resolve(binding_ref, owner)
            access_side = item.get("access_side") or item.get("preferred_side")
            if source and access_side in {"left", "right", "top", "bottom"}:
                add({"kind": "relative_placement",
                     "constraint_id": f"guidance.{_safe_id(str(item.get('guidance_id')))}.edge_access",
                     "relation": "edge_access", "source_object_id": source,
                     "strength": _strength(item.get("strength"), "soft"),
                     "access_side": access_side,
                     "clearance_depth_mm": float(item.get("clearance_depth_mm", 2.0)),
                     "clearance_width_mm": float(item.get("clearance_width_mm", 2.0)),
                     "weight": _weight("edge_access"),
                     "evidence_refs": _evidence(owner, item)}, owner)
            elif source:
                diagnostics.append({"owner": owner, "reason": "edge_access_side_unbound",
                                    "severity": "warning"})
        elif kind == "relative_placement":
            source_ref = _object_ref(item.get("subject"))
            target_ref = _object_ref(item.get("reference_object"))
            source, target = resolve(source_ref, owner), resolve(target_ref, owner)
            if not source or not target or source == target:
                continue
            minimum = item.get("minimum_distance_mm")
            minimum = float(minimum) if isinstance(minimum, (int, float)) else 0.0
            maximum = item.get("maximum_distance_mm")
            maximum = float(maximum) if isinstance(maximum, (int, float)) else None
            base = {"kind": "relative_placement", "constraint_id": None,
                    "relation": None, "source_object_id": source,
                    "target_object_id": target, "strength": _strength(item.get("strength")),
                    "minimum_gap_mm": minimum, "weight": _weight("relative_placement"),
                    "evidence_refs": _evidence(owner, item)}
            for relation in item.get("relations", []):
                if relation not in {"left_of", "right_of", "above", "below"}:
                    continue
                constraint = {**base,
                              "constraint_id":
                              f"guidance.{_safe_id(str(item.get('guidance_id')))}.{relation}",
                              "relation": relation}
                if maximum is not None:
                    constraint["max_distance_mm"] = maximum
                add(constraint, owner)
            alignment = item.get("align")
            if alignment in {"horizontal_center", "vertical_center"}:
                relation = "align_y" if alignment == "horizontal_center" else "align_x"
                add({**base, "constraint_id":
                    f"guidance.{_safe_id(str(item.get('guidance_id')))}.{relation}",
                    "relation": relation, "target_distance_mm": 0.0,
                    "weight": _weight("relative_alignment")}, owner)
            if item.get("served_pin_or_pad_group"):
                add_service(source_ref, target_ref,
                            {**item, "kind": "service_proximity",
                             "relation_id": f"{item.get('guidance_id', 'item')}.service"},
                            owner, _strength(item.get("strength")))
        elif kind == "service_proximity":
            provider, consumer = item.get("provider"), item.get("consumer")
            add_service(_object_ref(provider), _object_ref(consumer), item, owner,
                        _strength(item.get("strength")))
        elif kind == "edge_antenna_module":
            # Guidance normally publishes the three envelope items separately.  Compile the
            # anchor only when the local line and exact role geometry are present; otherwise the
            # item remains a diagnostic instead of becoming an invented board-edge rule.
            binding_ref = _object_ref(item.get("binding"))
            body = envelope_by_ref.get(binding_ref or "", {}).get("physical")
            keepout = envelope_by_ref.get(binding_ref or "", {}).get("keepout")
            feature = item.get("anchor_feature")
            # ``pcb_guidance`` names this field ``edge_anchor_feature`` and stores a
            # semantic feature name.  A hard geometric anchor is only compilable when a later
            # producer supplies the exact local line; never guess an offset from a courtyard.
            if feature is None:
                feature = item.get("edge_anchor_feature")
            body_geometry = _constraint_geometry(body)
            keepout_geometry = _constraint_geometry(keepout)
            rotations = item.get("allowed_rotations_deg")
            rotation = rotations[0] if isinstance(rotations, list) and len(rotations) == 1 else None
            feature_valid = (isinstance(feature, dict) and feature.get("type") == "local_line"
                             and feature.get("axis") in {"x", "y"}
                             and isinstance(feature.get("offset_mm"), (int, float))
                             and math.isfinite(float(feature["offset_mm"])))
            rotation_valid = (isinstance(rotation, (int, float)) and
                              math.isfinite(float(rotation)) and
                              abs(float(rotation) / 90.0 - round(float(rotation) / 90.0)) <= 1e-9)
            if (binding_ref and isinstance(body, dict) and isinstance(keepout, dict) and
                    isinstance(body_geometry, dict) and isinstance(keepout_geometry, dict) and
                    feature_valid and rotation_valid and
                    item.get("preferred_board_edge") in {"left", "right", "top", "bottom"} and
                    item.get("body_inside_board") is True and item.get("pads_inside_board") is True):
                side = item["preferred_board_edge"]
                bound_object = resolve(binding_ref, owner)
                if not bound_object:
                    continue
                add({"kind": "antenna_edge_anchor", "constraint_id":
                     f"guidance.{_safe_id(str(item.get('guidance_id')))}.antenna_anchor",
                     "object_id": bound_object,
                     "board_side": side, "rotation_deg": float(rotation),
                     "anchor_feature": feature, "body_inside_board": True,
                     "pads_inside_board": True, "antenna_region_relation": "outside_board",
                     "free_axis": "x" if side in {"top", "bottom"} else "y",
                     "strength": "hard", "evidence_refs": _evidence(owner, item),
                     "antenna_keepout": keepout_geometry,
                     "antenna_region": keepout_geometry,
                     "body_envelope": body_geometry}, owner)
            else:
                diagnostics.append({"owner": owner, "reason": "antenna_geometry_not_compilable"})

    # A declared series part sits at the end its placement names: one constraint toward that
    # end replaces the symmetric netlist inference that pulled it toward both.  A pull-up or
    # pull-down branch sits by the receiver.
    declared: set[str] = set()
    for path in (pcb_guidance or {}).get("signal_paths") or []:
        origin = path.get("driver") if path.get("direction") == "unidirectional" else path.get("host")
        receivers = path.get("receivers") or []
        ends = {"near_driver": origin, "near_receiver": receivers[0] if receivers else None}
        owner = f"pcb_guidance:signal_path:{path.get('path_id')}"
        parts = [(element["ref"], ends.get(element.get("placement")), element)
                 for element in path.get("series_elements") or []]
        parts += [(branch["ref"], ends["near_receiver"], branch)
                  for branch in path.get("branches") or []
                  if branch.get("role") in {"pull_up", "pull_down"}]
        for reference, end, element in parts:
            source = resolve({"reference": reference}, owner)
            anchor_reference, _, anchor_pin = str(end or "").rpartition(".")
            target = resolve({"reference": anchor_reference}, owner) if anchor_reference else None
            if not source or not target or source == target:
                continue
            declared.add(source)
            if "placement" in element:
                facing_driver = element.get("placement") == "near_driver"
                source_pads = sorted(str(pad.get("number")) for pad in graph.get("objects", {}).get("pads", [])
                                     if str(pad.get("footprint_id")) == source and
                                     (str(pad.get("number")) == str(element.get("driver_side_pin"))) == facing_driver)
            else:
                source_pads = []
            add({"kind": "relative_placement",
                 "constraint_id": f"signal_path.{_safe_id(str(path.get('path_id')))}.{_safe_id(reference)}",
                 "relation": "served_pad_proximity", "source_object_id": source,
                 "target_object_id": target, "strength": "soft",
                 "target_distance_mm": DEFAULT_SERVICE_MAX_DISTANCE_MM, "minimum_distance_mm": None,
                 "max_distance_mm": DEFAULT_SERVICE_MAX_DISTANCE_MM,
                 "weight": _weight("service_proximity"),
                 "served_pad_group": [anchor_pin], "source_pad_group": source_pads,
                 "evidence_refs": _evidence(owner, path)}, owner)

    # Keep semantic binding fail-closed: raw-net inference is a fallback for an
    # otherwise usable handoff, not a way to hide an unresolved explicit item.
    inferred_constraint_count = 0
    if not any(item.get("reason") == "footprint_binding_unresolved"
               for item in diagnostics if isinstance(item, dict)):
        inferred_constraint_count = _infer_graph_placement_constraints(graph, constraints,
                                                                       declared)

    return {"schema_version": CONSTRAINTS_SCHEMA,
            "constraints": [constraints[key] for key in sorted(constraints)],
            "diagnostics": diagnostics,
            "semantic_item_count": len(manifest_items),
            "manifest_item_count": len(manifest_items),
            "guidance_item_count": len(guidance_items),
            "inferred_constraint_count": inferred_constraint_count}
