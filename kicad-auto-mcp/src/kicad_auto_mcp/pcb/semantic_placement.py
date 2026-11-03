"""Compile and validate datasheet-backed schematic-to-PCB placement semantics."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..sch.component_roles import component_role_closure
from ..sch.signal_paths import signal_path_closure, signal_path_gap_text
from ..sch.power_tree import validate_power_tree
from ..core.hash_utils import component_binding_key, same_mpn


PLACEMENT_SCOPE_PREFIX = "pcb_placement."
AUTHORITATIVE_PROVENANCE = {"datasheet", "source", "user_confirmed", "organization_profile"}
ANTENNA_SCOPE = "pcb_placement.antenna"
#: Closure of the AI-authored ``component_roles.v1`` records over every placed component.
ROLES_SCOPE = "pcb_placement.component_roles"
#: Two-sided closure of the declared ``signal_paths`` (``sch.signal_paths``).
SIGNAL_PATHS_SCOPE = "pcb_placement.signal_paths"
#: Scopes closed by a program check rather than by guidance items.
CHECKED_SCOPES = {ROLES_SCOPE, SIGNAL_PATHS_SCOPE}
GUIDANCE_SCHEMA = "pcb_guidance.v3"
SCHEMATIC_CONSTRAINT_AUTHORITIES = {"must", "preferred", "candidate"}


def _split_schematic_constraints(item: dict[str, Any]) -> dict[str, Any]:
    """Separate source-backed schematic-closeable checks from PCB deferred checks.

    Datasheet placement records historically put both kinds of requirement in one
    ``deferred_pcb_checks`` list.  Keep the input immutable and move only checks whose
    wording explicitly describes a flow-through/direct connectivity requirement.  Callers
    may also provide already-structured ``schematic_constraints``; those are preserved.
    """
    result = deepcopy(item)
    raw_constraints = result.get("schematic_constraints", [])
    constraints = deepcopy(raw_constraints) if isinstance(raw_constraints, list) else []
    deferred = result.get("deferred_pcb_checks", [])
    if not isinstance(deferred, list):
        deferred = []
    remaining: list[Any] = []
    flow_terms = (
        "flow-through", "flow through", "direct-connectivity", "direct connectivity",
        "direct connection", "direct routing", "inline path", "in-line path",
    )
    for check in deferred:
        text = str(check).casefold()
        if not any(term in text for term in flow_terms):
            remaining.append(check)
            continue
        guidance_id = str(result.get("guidance_id") or "guidance.unknown")
        object_refs: list[str] = []
        for key in ("binding", "provider", "subject", "reference_object", "consumer"):
            binding = result.get(key)
            if isinstance(binding, dict):
                object_ref = binding.get("object_ref_id")
                if isinstance(object_ref, str) and object_ref and object_ref not in object_refs:
                    object_refs.append(object_ref)
        constraint_id = f"constraint.{guidance_id.removeprefix('guidance.')}.flow_through"
        if any(isinstance(value, dict) and value.get("constraint_id") == constraint_id
               for value in constraints):
            suffix = 2
            while any(isinstance(value, dict) and value.get("constraint_id") ==
                      f"{constraint_id}.{suffix}" for value in constraints):
                suffix += 1
            constraint_id = f"{constraint_id}.{suffix}"
        constraints.append({
            "constraint_id": constraint_id,
            "kind": "flow_through",
            "scope": "schematic.connectivity.flow_through",
            "authority": result.get("authority", "candidate"),
            "rule_id": "schematic.flow_through.same_net",
            "object_refs": object_refs,
            "evidence_refs": deepcopy(result.get("evidence_refs", [])),
            "requirement": str(check),
        })
    result["deferred_pcb_checks"] = remaining
    if constraints:
        result["schematic_constraints"] = constraints
    elif "schematic_constraints" in result:
        result.pop("schematic_constraints", None)
    return result


def _items(document: dict[str, Any]) -> list[dict[str, Any]]:
    value = document.get("items", [])
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _binding_errors(binding: Any, object_map: dict[str, dict[str, Any]],
                    footprint_map: dict[str, dict[str, Any]], label: str) -> list[str]:
    """Exact-MPN binding closure against the object refs and the footprint assignment."""
    if not isinstance(binding, dict):
        return [f"{label}: binding must be an object"]
    errors: list[str] = []
    for field in ("object_ref_id", "reference", "symbol_lib_id", "footprint_lib_id", "exact_mpn"):
        if not isinstance(binding.get(field), str) or not binding[field]:
            errors.append(f"{label}: binding.{field} is missing")
    if not binding.get("symbol_uuid") and not binding.get("mcp_ref"):
        errors.append(f"{label}: binding requires symbol_uuid or mcp_ref")
    if binding.get("binding_status") != "unique":
        errors.append(f"{label}: object binding is not unique")
    if binding.get("variant_status") != "exact":
        errors.append(f"{label}: exact MPN variant is not established")
    object_ref_id = binding.get("object_ref_id")
    bound = object_map.get(object_ref_id)
    if bound is None:
        errors.append(f"{label}: unresolved object ref {object_ref_id}")
        return errors
    if bound.get("binding_status") != "unique":
        errors.append(f"{label}: object ref {object_ref_id} is {bound.get('binding_status', 'unresolved')}")
    actual_reference = bound.get("reference")
    if actual_reference and actual_reference != binding.get("reference"):
        errors.append(f"{label}: reference does not match object binding")
    actual_uuid = bound.get("uuid")
    if actual_uuid and binding.get("symbol_uuid") and actual_uuid != binding["symbol_uuid"]:
        errors.append(f"{label}: symbol UUID does not match object binding")
    if bound.get("mcp_ref") and binding.get("mcp_ref") and bound["mcp_ref"] != binding["mcp_ref"]:
        errors.append(f"{label}: mcp_ref does not match object binding")
    assignment = footprint_map.get(object_ref_id)
    if assignment is None:
        errors.append(f"{label}: footprint assignment is missing")
    else:
        mpn = assignment.get("exact_mpn")
        symbol_lib_id = assignment.get("symbol_lib_id")
        footprint = assignment.get("selected_footprint")
        if not same_mpn(mpn, binding.get("exact_mpn")):
            errors.append(f"{label}: exact MPN conflicts with footprint assignment")
        if symbol_lib_id and symbol_lib_id != binding.get("symbol_lib_id"):
            errors.append(f"{label}: symbol library ID conflicts with footprint assignment")
        if footprint != binding.get("footprint_lib_id"):
            errors.append(f"{label}: footprint ID conflicts with footprint assignment")
        if assignment.get("status") in {"tentative", "blocked"}:
            errors.append(f"{label}: footprint assignment is not authoritative")
    if (isinstance(binding.get("exact_mpn"), str)
            and isinstance(binding.get("symbol_lib_id"), str)
            and isinstance(binding.get("footprint_lib_id"), str)):
        expected_key = component_binding_key(
            binding["exact_mpn"], binding["symbol_lib_id"], binding["footprint_lib_id"],
        )
        if binding.get("binding_key") != expected_key:
            errors.append(f"{label}: component binding key is missing or stale")
    return errors


def footprint_assignment_drift(footprint_assignment: dict[str, Any],
                               components: list[dict[str, Any]]) -> list[str]:
    """Assignment rows whose footprint or MPN no longer matches the schematic symbol.

    The handoff hash binds the schematic file, but a footprint changed on the symbol after the
    assignment was compiled leaves the assignment silently stale unless it is compared here.
    """
    by_reference = {row["reference"]: row for row in components}
    messages: list[str] = []
    for item in _items(footprint_assignment):
        reference = item.get("reference")
        if not isinstance(reference, str) or not reference:
            continue
        row = by_reference.get(reference)
        if row is None:
            messages.append(f"footprint_assignment: {reference} is not a symbol of the schematic")
            continue
        assigned = item.get("selected_footprint") or item.get("footprint_lib_id")
        if assigned and row["footprint_lib_id"] and assigned != row["footprint_lib_id"]:
            messages.append(f"footprint_assignment: {reference} is stale: assigned {assigned}, "
                            f"schematic footprint is {row['footprint_lib_id']}")
        mpn = item.get("exact_mpn")
        if mpn and row["exact_mpn"] and not same_mpn(mpn, row["exact_mpn"]):
            messages.append(f"footprint_assignment: {reference} is stale: assigned MPN {mpn}, "
                            f"schematic MPN is {row['exact_mpn']}")
    return messages


def validate_pcb_guidance(document: dict[str, Any], object_refs: dict[str, Any],
                          source_refs: dict[str, Any], footprint_assignment: dict[str, Any],
                          schematic_components: list[dict[str, Any]],
                          component_roles: dict[str, Any] | None,
                          *, signal_intent: dict[str, Any] | None,
                          nets: list[dict[str, Any]], power_nets: set[str] | None,
                          ) -> dict[str, Any]:
    """Validate authority, exact binding, reference closure, and placement scope gates.

    ``signal_intent``, ``nets`` and ``power_nets`` feed :func:`signal_path_closure`: a path that
    does not resolve or contradicts the intent is an error, and ``pcb_placement.signal_paths`` is
    ``complete`` exactly when the closure passes (anything unknown keeps it open).

    ``schematic_components`` (``component_roles.schematic_components``) are every placed
    component: a stale footprint-assignment row is an error, and ``component_roles`` must close
    over all of them.  The ``pcb_placement.component_roles`` scope is ``complete`` exactly when
    that closure holds, and every record with ``onboard_antenna=true`` needs its
    ``edge_antenna_module`` item before ``pcb_placement.antenna`` may be ``complete``.
    """
    errors: list[str] = []
    blocking_reasons: list[str] = []
    blocked_scopes: set[str] = set()
    if document.get("schema_version") != GUIDANCE_SCHEMA:
        return {"errors": [f"pcb_guidance.json must use {GUIDANCE_SCHEMA}"], "blocking_reasons": [],
                "blocked_scopes": ["pcb_placement.all"]}
    if document.get("recovery_pipeline") != "sch_semantic_analysis":
        errors.append("pcb_guidance.json must identify the shared sch_semantic_analysis recovery pipeline")
    source_map = {item.get("source_id"): item for item in _items(source_refs)
                  if isinstance(item.get("source_id"), str)}
    if document.get("power_tree") is not None:
        power_tree_findings = validate_power_tree(document.get("power_tree"))
        errors.extend(
            f"pcb_guidance.json: {item['json_pointer']}: {item['message']}"
            for item in power_tree_findings
        )
        if any(item.get("blocking") for item in power_tree_findings):
            blocking_reasons.append("pcb_guidance.json: power_tree is incomplete or contradicted")
        power_tree_document = document.get("power_tree")
        for rail in (power_tree_document.get("rails", [])
                     if isinstance(power_tree_document, dict) else []):
            for evidence_ref in (rail.get("evidence_refs", [])
                                 if isinstance(rail, dict) else []):
                if isinstance(evidence_ref, str) and evidence_ref.startswith("source.") \
                        and evidence_ref not in source_map:
                    blocking_reasons.append(
                        f"pcb_guidance.json: unresolved power_tree source ref {evidence_ref}"
                    )
        for bridge in (power_tree_document.get("forbidden_bridges", [])
                       if isinstance(power_tree_document, dict) else []):
            for evidence_ref in (bridge.get("evidence_refs", [])
                                 if isinstance(bridge, dict) else []):
                if isinstance(evidence_ref, str) and evidence_ref.startswith("source.") \
                        and evidence_ref not in source_map:
                    blocking_reasons.append(
                        f"pcb_guidance.json: unresolved power_tree source ref {evidence_ref}"
                    )
    object_map = {item.get("object_ref_id"): item for item in _items(object_refs)
                  if isinstance(item.get("object_ref_id"), str)}
    footprint_map = {item.get("object_ref_id"): item for item in _items(footprint_assignment)
                     if isinstance(item.get("object_ref_id"), str)}
    errors.extend(footprint_assignment_drift(footprint_assignment, schematic_components))
    roles = component_role_closure(component_roles,
                                   [row["reference"] for row in schematic_components],
                                   set(source_map))
    errors.extend(roles["errors"])
    signal_paths = signal_path_closure(document, signal_intent, component_roles, nets, power_nets)
    errors.extend(f"pcb_guidance.json: {item['subject']}: {item['message']}"
                  + (f" (return to {item['return_to']})" if item.get("return_to") else "")
                  for key in ("errors", "conflicts") for item in signal_paths[key])
    ids: set[str] = set()
    item_scopes: dict[str, str] = {}
    item_kinds: dict[str, str] = {}
    antenna_items: dict[str, str] = {}

    for index, item in enumerate(_items(document)):
        label = f"pcb_guidance.json: items[{index}]"
        guidance_id = item.get("guidance_id")
        scope = item.get("scope")
        kind = item.get("kind")
        if kind not in {"edge_antenna_module", "human_accessible_control", "relative_placement",
                        "service_proximity", "envelope"}:
            errors.append(f"{label}: unsupported guidance kind {kind!r}")
        deferred = item.get("deferred_pcb_checks")
        schematic_constraints = item.get("schematic_constraints", [])
        if not isinstance(deferred, list) or any(
                not isinstance(check, str) or not check for check in deferred):
            errors.append(f"{label}: deferred_pcb_checks must be a string array")
        if not isinstance(schematic_constraints, list):
            errors.append(f"{label}: schematic_constraints must be an array")
            schematic_constraints = []
        if not deferred and not schematic_constraints:
            errors.append(f"{label}: at least one schematic or PCB constraint is required")
        constraint_ids: set[str] = set()
        constraint_blocked = False
        for constraint_index, constraint in enumerate(schematic_constraints):
            constraint_label = f"{label}: schematic_constraints[{constraint_index}]"
            if not isinstance(constraint, dict):
                errors.append(f"{constraint_label} must be an object")
                continue
            constraint_id = constraint.get("constraint_id")
            if (not isinstance(constraint_id, str) or not constraint_id or
                    constraint_id in constraint_ids):
                errors.append(f"{constraint_label}: invalid or duplicate constraint_id")
            else:
                constraint_ids.add(constraint_id)
            if not isinstance(constraint.get("kind"), str) or not constraint["kind"]:
                errors.append(f"{constraint_label}: kind is required")
            scope_value = constraint.get("scope")
            if not isinstance(scope_value, str) or not scope_value.startswith("schematic."):
                errors.append(f"{constraint_label}: scope must start with schematic.")
            authority_value = constraint.get("authority")
            if authority_value not in SCHEMATIC_CONSTRAINT_AUTHORITIES:
                errors.append(f"{constraint_label}: invalid authority")
            if not isinstance(constraint.get("rule_id"), str) or not constraint["rule_id"]:
                errors.append(f"{constraint_label}: rule_id is required")
            if not isinstance(constraint.get("requirement"), str) or not constraint["requirement"]:
                errors.append(f"{constraint_label}: requirement is required")
            refs = constraint.get("object_refs")
            if (not isinstance(refs, list) or not refs or
                    any(not isinstance(ref, str) or not ref.startswith("object.") for ref in refs) or
                    len(set(refs)) != len(refs)):
                errors.append(f"{constraint_label}: object_refs must be unique object refs")
            evidences = constraint.get("evidence_refs")
            if not isinstance(evidences, list) or not evidences:
                blocking_reasons.append(f"{constraint_label}: evidence_refs must be non-empty")
            else:
                for evidence in evidences:
                    if not isinstance(evidence, dict):
                        blocking_reasons.append(f"{constraint_label}: evidence entry must be an object")
                        continue
                    source_ref = evidence.get("source_ref")
                    source = source_map.get(source_ref)
                    if source is None:
                        blocking_reasons.append(f"{constraint_label}: unresolved source ref {source_ref}")
                        constraint_blocked = True
                    else:
                        recorded_hash = source.get("sha256")
                        current_hash = source.get("current_sha256") or recorded_hash
                        if (source.get("freshness") == "stale" or source.get("status") == "stale"
                                or recorded_hash != evidence.get("source_sha256")
                                or current_hash != recorded_hash):
                            blocking_reasons.append(
                                f"{constraint_label}: stale evidence hash for {source_ref}"
                            )
                            constraint_blocked = True
                    if (not isinstance(evidence.get("source_page"), int)
                            or evidence["source_page"] < 1):
                        blocking_reasons.append(f"{constraint_label}: evidence source_page is invalid")
                        constraint_blocked = True
                    if evidence.get("provenance") not in AUTHORITATIVE_PROVENANCE:
                        blocking_reasons.append(f"{constraint_label}: evidence is not authoritative")
                        constraint_blocked = True
                    if evidence.get("confidence") != "high":
                        blocking_reasons.append(f"{constraint_label}: schematic must requires high-confidence evidence")
                        constraint_blocked = True
            if authority_value == "must" and constraint.get("kind") == "flow_through" and not refs:
                blocking_reasons.append(f"{constraint_label}: flow-through must requires an object binding")
                constraint_blocked = True
        if constraint_blocked:
            blocked_scopes.add(scope if isinstance(scope, str) else "pcb_placement.unknown")
        if not isinstance(guidance_id, str) or not guidance_id or guidance_id in ids:
            errors.append(f"{label}: invalid or duplicate guidance_id")
        else:
            ids.add(guidance_id)
            if isinstance(scope, str):
                item_scopes[guidance_id] = scope
            if isinstance(kind, str):
                item_kinds[guidance_id] = kind
        if not isinstance(scope, str) or not scope.startswith(PLACEMENT_SCOPE_PREFIX):
            errors.append(f"{label}: invalid placement scope")
            scope = "pcb_placement.unknown"
        authority = item.get("authority")
        evidences = item.get("evidence_refs")
        if not isinstance(evidences, list) or not evidences:
            blocking_reasons.append(f"{label}: evidence_refs must be non-empty")
            blocked_scopes.add(scope)
            evidences = []
        evidence_authoritative = True
        for evidence in evidences:
            if not isinstance(evidence, dict):
                blocking_reasons.append(f"{label}: evidence entry must be an object")
                evidence_authoritative = False
                continue
            source_ref = evidence.get("source_ref")
            source = source_map.get(source_ref)
            if source is None:
                blocking_reasons.append(f"{label}: unresolved source ref {source_ref}")
                evidence_authoritative = False
                continue
            recorded_hash = source.get("sha256")
            current_hash = source.get("current_sha256") or recorded_hash
            if (source.get("freshness") == "stale" or source.get("status") == "stale" or
                    recorded_hash != evidence.get("source_sha256") or current_hash != recorded_hash):
                blocking_reasons.append(f"{label}: stale evidence hash for {source_ref}")
                evidence_authoritative = False
            if evidence.get("provenance") not in AUTHORITATIVE_PROVENANCE:
                evidence_authoritative = False
            if not isinstance(evidence.get("source_page"), int) or evidence["source_page"] < 1:
                evidence_authoritative = False
        nested_must = any(
            isinstance(restriction, dict) and restriction.get("strength") == "must"
            for restriction in item.get("keepout_restrictions", [])
        ) or (isinstance(item.get("antenna_region_outside_board"), dict) and
              item["antenna_region_outside_board"].get("strength") == "must")
        hard_semantics = authority == "must" or item.get("strength") == "hard" or nested_must
        if hard_semantics and not evidence_authoritative:
            blocking_reasons.append(f"{label}: PCB must requires fresh source/datasheet/user-confirmed evidence")
            blocked_scopes.add(scope)
        if hard_semantics and authority == "candidate":
            blocking_reasons.append(f"{label}: candidate guidance cannot publish hard/must placement semantics")
            blocked_scopes.add(scope)
        if authority != "candidate" and not evidence_authoritative:
            blocked_scopes.add(scope)

        if kind == "edge_antenna_module":
            required = ("antenna_variant", "antenna_type", "antenna_local_side",
                        "preferred_board_edge", "edge_anchor_feature", "allowed_rotations_deg",
                        "along_edge_freedom", "body_inside_board", "pads_inside_board",
                        "antenna_region_outside_board", "keepout_restrictions", "envelope_roles")
            missing_fields = [field for field in required if field not in item]
            if missing_fields:
                errors.append(f"{label}: missing antenna fields {', '.join(missing_fields)}")
            if item.get("pads_inside_board") is not True:
                blocking_reasons.append(f"{label}: antenna module pads_inside_board must be true")
                blocked_scopes.add(scope)
            envelope_roles = item.get("envelope_roles")
            if (not isinstance(envelope_roles, list)
                    or set(envelope_roles) != {"physical", "land_pattern", "keepout"}):
                errors.append(f"{label}: envelope_roles must contain physical, land_pattern, and keepout")
            reference = (item.get("binding") or {}).get("reference") \
                if isinstance(item.get("binding"), dict) else None
            if isinstance(reference, str) and isinstance(guidance_id, str):
                antenna_items[reference] = guidance_id
        elif kind == "relative_placement":
            relations = item.get("relations")
            if (not isinstance(relations, list) or not relations or
                    any(value not in {"left_of", "right_of", "above", "below"}
                        for value in relations)):
                errors.append(f"{label}: relative placement requires directional relations")
            for field in ("preferred_side_of", "align", "edge_access",
                          "served_pin_or_pad_group", "strength",
                          "minimum_distance_mm", "maximum_distance_mm"):
                if field not in item:
                    errors.append(f"{label}: relative placement is missing {field}")
        elif kind == "envelope":
            if item.get("role") not in {"physical", "land_pattern", "keepout"}:
                errors.append(f"{label}: invalid envelope role")
            if item.get("coordinate_system") != "footprint_local":
                errors.append(f"{label}: envelope must use footprint_local coordinates")

        bindings: list[Any] = []
        for key in ("binding", "subject", "reference_object", "provider", "consumer"):
            if key in item:
                bindings.append(item[key])
        for binding in bindings:
            binding_issues = _binding_errors(binding, object_map, footprint_map, label)
            blocking_reasons.extend(binding_issues)
            if binding_issues:
                blocked_scopes.add(scope)
        minimum, maximum = item.get("minimum_distance_mm"), item.get("maximum_distance_mm")
        if isinstance(minimum, (int, float)) and isinstance(maximum, (int, float)) and minimum > maximum:
            blocking_reasons.append(f"{label}: minimum_distance_mm exceeds maximum_distance_mm")
            blocked_scopes.add(scope)

    scopes = document.get("placement_scopes")
    if not isinstance(scopes, list):
        errors.append("pcb_guidance.json placement_scopes must be an array")
        scopes = []
    seen_scopes: set[str] = set()
    effective_status: dict[str, str] = {}
    for index, entry in enumerate(scopes):
        label = f"pcb_guidance.json: placement_scopes[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{label} must be an object")
            continue
        scope_id = entry.get("scope_id")
        if not isinstance(scope_id, str) or not scope_id.startswith(PLACEMENT_SCOPE_PREFIX) or scope_id in seen_scopes:
            errors.append(f"{label}: invalid or duplicate scope_id")
            continue
        seen_scopes.add(scope_id)
        status = entry.get("status")
        if status not in {"complete", "partial", "blocked", "not_applicable"}:
            errors.append(f"{label}: invalid placement scope status")
        guidance_ids = entry.get("guidance_ids", [])
        if not isinstance(guidance_ids, list):
            errors.append(f"{label}: guidance_ids must be an array")
            guidance_ids = []
        if status == "complete" and not guidance_ids and scope_id not in CHECKED_SCOPES:
            errors.append(f"{label}: complete placement scope requires guidance items")
        if scope_id == ANTENNA_SCOPE:
            uncovered = sorted(reference for reference in roles["antennas"]
                               if antenna_items.get(reference) not in guidance_ids)
            if status == "not_applicable" and roles["antennas"]:
                errors.append(f"{label}: antenna scope cannot be not_applicable: component roles "
                              "declare an onboard antenna on " + ", ".join(roles["antennas"]))
            if status == "complete" and uncovered:
                errors.append(f"{label}: complete antenna scope has no edge_antenna_module item "
                              "for " + ", ".join(uncovered))
        for guidance_id in guidance_ids:
            if guidance_id not in ids or item_scopes.get(guidance_id) != scope_id:
                errors.append(f"{label}: unresolved or cross-scope guidance id {guidance_id}")
                blocked_scopes.add(scope_id)
        if scope_id == ROLES_SCOPE:
            if guidance_ids:
                errors.append(f"{label}: the component roles scope carries no guidance items")
            if status in {"complete", "not_applicable"} and not roles["closed"]:
                errors.append(f"{label}: component roles are not closed: "
                              + _roles_gap_text(roles))
            elif status not in {"complete", "not_applicable"} and roles["closed"]:
                errors.append(f"{label}: component roles are closed, so the scope is complete")
        if scope_id == SIGNAL_PATHS_SCOPE:
            if guidance_ids:
                errors.append(f"{label}: the signal paths scope carries no guidance items")
            if status in {"complete", "not_applicable"} and not signal_paths["closed"]:
                errors.append(f"{label}: signal paths are not closed: "
                              + signal_path_gap_text(signal_paths))
            elif status != "complete" and signal_paths["closed"]:
                errors.append(f"{label}: signal paths are closed, so the scope is complete")
        if scope_id in blocked_scopes and status in {"complete", "not_applicable"}:
            errors.append(f"{label}: scope cannot be {status} while its guidance is blocked")
            status = "blocked"
        effective_status[scope_id] = status
    # An analysis that has not recovered placement yet has no roles scope: it is simply open.
    effective_status.setdefault(ROLES_SCOPE, "partial")
    effective_status.setdefault(SIGNAL_PATHS_SCOPE, "partial")
    for scope in item_scopes.values():
        if scope not in seen_scopes:
            errors.append(f"pcb_guidance.json: missing coverage entry for {scope}")
            blocked_scopes.add(scope)
            effective_status[scope] = "blocked"
    return {"errors": errors, "blocking_reasons": blocking_reasons,
            "blocked_scopes": sorted(blocked_scopes),
            "scope_status": effective_status,
            "component_roles": {key: roles[key] for key in
                                ("closed", "missing", "questions", "connectors", "antennas")},
            "signal_paths": signal_paths}


def _roles_gap_text(roles: dict[str, Any]) -> str:
    parts = []
    if roles["missing"]:
        parts.append("no record for " + ", ".join(roles["missing"]))
    if roles["questions"]:
        parts.append("waiting for the user on "
                     + ", ".join(item["reference"] for item in roles["questions"]))
    if roles["errors"]:
        parts.append(f"{len(roles['errors'])} invalid record(s)")
    return "; ".join(parts)


def validate_placement_coverage(validation: dict[str, Any], coverage: dict[str, Any],
                                ready: bool = False) -> list[str]:
    """Check that handoff coverage never opens a partial or blocked placement scope."""
    errors: list[str] = []
    covered = coverage.get("covered_scopes", [])
    blocked = coverage.get("blocked_scopes", [])
    for scope, status in validation.get("scope_status", {}).items():
        if scope in covered and status not in {"complete", "not_applicable"}:
            errors.append(f"semantic coverage incorrectly opens incomplete placement scope: {scope}")
        if status == "blocked" and scope not in blocked:
            errors.append(f"semantic coverage omits blocked placement scope: {scope}")
    if ready and "pcb_placement.antenna" not in validation.get("scope_status", {}):
        errors.append("ready semantic_analysis_handoff requires antenna placement scope coverage")
    for scope in (ROLES_SCOPE, SIGNAL_PATHS_SCOPE):
        if ready and validation.get("scope_status", {}).get(scope) != "complete":
            errors.append(f"ready semantic_analysis_handoff requires a complete {scope} scope")
    if ready and validation.get("blocked_scopes"):
        errors.append("ready semantic_analysis_handoff contains blocked placement guidance")
    return errors


def _provenance_evidence(provenance: dict[str, Any], sources_by_hash: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    source_hash = provenance.get("source_hash")
    source = sources_by_hash.get(source_hash)
    page = provenance.get("pdf_page")
    if source is None or not isinstance(page, int):
        return None
    return {
        "source_ref": source["source_id"], "source_sha256": source_hash,
        "source_page": page, "section": provenance.get("section") or "unspecified",
        "confidence": "high", "provenance": "datasheet",
    }


def _authority(strength: Any, evidence: dict[str, Any] | None) -> str:
    if evidence is None:
        return "candidate"
    return "must" if strength == "must" else "preferred"


def recover_pcb_placement_semantics(analysis_id: str, components: list[dict[str, Any]],
                                    placement_requirements: dict[str, dict[str, Any]],
                                    source_refs: dict[str, Any],
                                    relative_placements: list[dict[str, Any]] | None,
                                    component_roles: dict[str, Any] | None,
                                    references: list[str],
                                    *, signal_declaration: dict[str, Any],
                                    signal_intent: dict[str, Any] | None,
                                    nets: list[dict[str, Any]], power_nets: set[str] | None,
                                    ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Recover placement semantics identically for imported and generated schematics.

    The result is a complete ``pcb_guidance.v3``: ``signal_declaration`` carries the AI's
    ``signal_paths``, ``non_series_passives`` and ``special_net_classification`` (differential
    pairs), and ``pcb_placement.signal_paths`` is closed by :func:`signal_path_closure` against
    ``signal_intent`` and the analysed ``nets``; its open items become the scope's gaps.

    Callers supply graph-rebound components, exact-MPN datasheet placement extractions, the
    AI-authored ``component_roles.v1`` records and every placed reference.  Which parts carry an
    onboard antenna comes only from those records: each one needs its exact-MPN binding and fresh
    datasheet placement evidence, or the antenna scope stays blocked.  The function deliberately
    has no schematic-origin switch.
    """
    sources_by_hash = {item["sha256"]: item for item in _items(source_refs) if item.get("sha256")}
    roles = component_role_closure(component_roles, references,
                                   {item.get("source_id") for item in _items(source_refs)})
    by_reference = {str((component.get("binding") or {}).get("reference")): component
                    for component in components if isinstance(component, dict)}
    items: list[dict[str, Any]] = []
    antenna_ids: list[str] = []
    antenna_gaps: list[str] = []
    for reference in roles["antennas"]:
        component = by_reference.get(reference)
        binding = deepcopy((component or {}).get("binding") or {})
        mpn = binding.get("exact_mpn")
        if not mpn:
            antenna_gaps.append(f"{reference}: onboard antenna, but no exact-MPN binding to take "
                                "datasheet antenna placement from")
            continue
        requirement = placement_requirements.get(mpn)
        if not isinstance(requirement, dict) or requirement.get("antenna_type") not in {
                "onboard_pcb", "onboard_chip", "integrated"}:
            antenna_gaps.append(f"{reference}: no datasheet antenna placement evidence for {mpn}")
            continue
        provenance = requirement.get("provenance") if isinstance(requirement.get("provenance"), dict) else {}
        evidence = _provenance_evidence(provenance, sources_by_hash)
        if binding.get("binding_status") != "unique" or binding.get("variant_status") != "exact":
            antenna_gaps.append(f"{reference}: object binding or variant is ambiguous")
        if evidence is None:
            antenna_gaps.append(f"{reference}: placement evidence is missing or stale")
            continue
        if (binding.get("symbol_lib_id") and binding.get("footprint_lib_id") and
                binding.get("exact_mpn")):
            binding["binding_key"] = component_binding_key(
                binding["exact_mpn"], binding["symbol_lib_id"], binding["footprint_lib_id"],
            )
        guidance_id = f"guidance.{reference.lower()}.edge_antenna"
        board_edge = requirement.get("preferred_board_edge")
        edge_anchor = requirement.get("board_edge_anchor_feature")
        containment = requirement.get("board_containment") or {}
        if not requirement.get("antenna_side"):
            antenna_gaps.append(f"{reference}: antenna local side is unknown")
        if not isinstance(edge_anchor, dict) or not edge_anchor.get("feature"):
            antenna_gaps.append(f"{reference}: board-edge anchor feature is unknown")
        if containment.get("pads_must_be_inside_board") is not True:
            antenna_gaps.append(f"{reference}: pad containment is not authoritative")
        allowed = requirement.get("allowed_rotations_deg") or requirement.get("required_rotations_deg") or [0, 90, 180, 270]
        restrictions = []
        for clearance in requirement.get("clearance_requirements", []):
            restrictions.append({
                "role": "keepout", "restriction": clearance.get("requirement", "source-defined keepout"),
                "strength": _authority(clearance.get("guidance_strength"), _provenance_evidence(
                    clearance.get("provenance", {}), sources_by_hash)),
            })
        items.append({
            "guidance_id": guidance_id, "kind": "edge_antenna_module", "scope": ANTENNA_SCOPE,
            "authority": _authority(requirement.get("guidance_strength"), evidence),
            "binding": binding, "antenna_variant": mpn,
            "antenna_type": requirement["antenna_type"],
            "antenna_local_side": requirement.get("antenna_side") or "unknown",
            "preferred_board_edge": (board_edge.get("board_edge") if isinstance(board_edge, dict) else None) or "any",
            "edge_anchor_feature": {
                "feature": edge_anchor.get("feature", "antenna_feed_point") if isinstance(edge_anchor, dict) else "antenna_feed_point",
                "relation": "as_close_as_possible_to_edge",
            },
            "allowed_rotations_deg": allowed, "along_edge_freedom": "free",
            "body_inside_board": containment.get("body_must_be_inside_board"),
            "pads_inside_board": containment.get("pads_must_be_inside_board") is True,
            "antenna_region_outside_board": {
                "strength": _authority((board_edge or {}).get("guidance_strength") if isinstance(board_edge, dict) else None, evidence)
            },
            "keepout_restrictions": restrictions,
            "envelope_roles": ["physical", "land_pattern", "keepout"],
            "evidence_refs": [evidence],
            "deferred_pcb_checks": ["board_edge_geometry", "anchor_to_edge_distance", "rotation",
                                    "body_containment", "pad_containment", "antenna_overhang", "keepout_geometry"],
        })
        antenna_ids.append(guidance_id)
        for field, role in (("physical_body_region", "physical"),
                            ("land_pattern_region", "land_pattern"),
                            ("antenna_keepout_region", "keepout")):
            region = requirement.get(field)
            if not isinstance(region, dict):
                antenna_gaps.append(f"{reference}: missing {role} envelope")
                continue
            region_evidence = _provenance_evidence(region.get("provenance", {}), sources_by_hash)
            if region.get("status") != "known" or region.get("geometry") is None \
                    or region_evidence is None:
                antenna_gaps.append(f"{reference}: {role} envelope is not authoritative")
                continue
            envelope_id = f"guidance.{reference.lower()}.envelope.{role}"
            items.append({
                "guidance_id": envelope_id, "kind": "envelope", "scope": ANTENNA_SCOPE,
                "authority": _authority(region.get("guidance_strength"), region_evidence),
                "binding": deepcopy(binding), "role": role, "coordinate_system": "footprint_local",
                "geometry": deepcopy(region.get("geometry")),
                "evidence_refs": [region_evidence],
                "deferred_pcb_checks": ["transform_to_board", "envelope_clearance", "board_geometry"],
            })
            antenna_ids.append(envelope_id)
    for relation in relative_placements or []:
        if isinstance(relation, dict):
            items.append(_split_schematic_constraints(relation))
    if antenna_gaps:
        antenna_scope = {"scope_id": ANTENNA_SCOPE, "status": "blocked",
                         "guidance_ids": antenna_ids, "gaps": antenna_gaps}
    elif roles["antennas"]:
        antenna_scope = {"scope_id": ANTENNA_SCOPE, "status": "complete",
                         "guidance_ids": antenna_ids, "gaps": []}
    else:
        antenna_scope = {"scope_id": ANTENNA_SCOPE, "status": "not_applicable",
                         "guidance_ids": [], "gaps": [],
                         "justification": "no component role record declares an onboard antenna"}
    role_gaps = (roles["errors"] + [f"{reference}: no component role record"
                                    for reference in roles["missing"]]
                 + [f"{item['reference']}: needs the user: {item['question']}"
                    for item in roles["questions"]])
    roles_scope = {"scope_id": ROLES_SCOPE, "status": "complete" if roles["closed"] else "partial",
                   "guidance_ids": [], "gaps": role_gaps}
    guidance = {"schema_version": GUIDANCE_SCHEMA, "analysis_id": analysis_id,
                "recovery_pipeline": "sch_semantic_analysis", "items": items,
                "placement_scopes": [],
                "signal_paths": deepcopy(signal_declaration.get("signal_paths") or []),
                "non_series_passives": deepcopy(signal_declaration.get("non_series_passives") or []),
                "special_net_classification": deepcopy(
                    signal_declaration.get("special_net_classification") or [])}
    closure = signal_path_closure(guidance, signal_intent, component_roles, nets, power_nets)
    signal_gaps = [f"{item['subject']}: {item['message']}"
                   + (f" (return to {item['return_to']})" if item.get("return_to") else "")
                   for key in ("errors", "conflicts", "unknown") for item in closure[key]]
    signal_scope = {"scope_id": SIGNAL_PATHS_SCOPE,
                    "status": ("complete" if closure["closed"]
                               else "blocked" if closure["status"] == "fail" else "partial"),
                    "guidance_ids": [], "gaps": signal_gaps}
    placement_scopes = [antenna_scope, roles_scope, signal_scope]
    guidance["placement_scopes"] = placement_scopes
    closed = [scope["scope_id"] for scope in placement_scopes
              if scope["status"] in {"complete", "not_applicable"}]
    coverage = {
        "schema_version": "coverage.v2", "analysis_id": analysis_id,
        "status": "complete" if len(closed) == len(placement_scopes) else "partial",
        "covered_scopes": closed,
        "degraded_scopes": [scope["scope_id"] for scope in placement_scopes
                            if scope["status"] == "partial"],
        "blocked_scopes": [scope["scope_id"] for scope in placement_scopes
                           if scope["status"] == "blocked"],
        "unresolved_items": antenna_gaps + role_gaps + signal_gaps,
        "placement_scopes": deepcopy(placement_scopes),
    }
    return guidance, coverage
