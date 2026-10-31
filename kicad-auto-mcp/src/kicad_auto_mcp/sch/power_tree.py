"""Validation for explicit, direction-aware power-tree intent.

Power net names are not enough to describe a power tree: two rails may have the same
nominal voltage while remaining electrically independent, and a pin named ``3V3`` may
be a supply input rather than a regulator output.  This module keeps that distinction
small and transportable across schematic and PCB handoffs.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any


SOURCE_ROLES = {"power_out", "external_supply", "user_confirmed_source"}
SINK_ROLES = {"power_in", "power_sink", "passive_load", "user_confirmed_sink"}
DIRECTIONS = {"source", "sink", "mixed", "unknown"}
STATUSES = {"confirmed", "partial", "blocked"}


def _finding(code: str, path: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "rule_id": "power_tree", "blocking": True,
            "json_pointer": path, "message": message, **extra}


def _pin_key(value: Any, path: str, findings: list[dict[str, Any]]) -> tuple[str, str] | None:
    if not isinstance(value, dict):
        findings.append(_finding("power_tree_pin_invalid", path,
                                 "power-tree endpoint must be an object"))
        return None
    reference, pin = value.get("reference"), value.get("pin")
    if not isinstance(reference, str) or not reference.strip() or not isinstance(pin, str) or not pin.strip():
        findings.append(_finding("power_tree_pin_invalid", path,
                                 "power-tree endpoint requires non-empty reference and pin"))
        return None
    return reference.strip(), pin.strip()


def _memberships(topology: dict[str, Any] | None) -> dict[tuple[str, str], set[str]]:
    result: dict[tuple[str, str], set[str]] = defaultdict(set)
    for net in (topology or {}).get("nets", []):
        if not isinstance(net, dict):
            continue
        name = str(net.get("name") or "").lstrip("/")
        for node in net.get("nodes", []):
            if isinstance(node, dict):
                result[(str(node.get("reference") or ""), str(node.get("pin") or ""))].add(name)
    return result


def _check_pin_net(
    findings: list[dict[str, Any]], memberships: dict[tuple[str, str], set[str]] | None,
    key: tuple[str, str] | None, rail_net: str, path: str,
) -> None:
    if key is None or memberships is None:
        return
    actual = memberships.get(key, set())
    if not actual:
        findings.append(_finding("power_tree_pin_missing_from_topology", path,
                                 f"{key[0]}.{key[1]} is not present in the authoritative topology",
                                 reference=key[0], pin=key[1], expected_net=rail_net))
    elif rail_net.lstrip("/") not in actual:
        findings.append(_finding("power_tree_pin_net_mismatch", path,
                                 f"{key[0]}.{key[1]} is not on declared rail {rail_net}",
                                 reference=key[0], pin=key[1], expected_net=rail_net,
                                 actual_nets=sorted(actual)))


def _check_pin_type(
    findings: list[dict[str, Any]], pin_types: dict[tuple[str, str], str] | None,
    key: tuple[str, str] | None, role: str, path: str,
) -> None:
    if key is None or not pin_types:
        return
    actual = str(pin_types.get(key) or "").casefold()
    if role == "power_out" and actual and actual != "power_out":
        findings.append(_finding("power_tree_source_pin_type_mismatch", path,
                                 f"{key[0]}.{key[1]} is declared power_out but KiCad reports {actual}",
                                 reference=key[0], pin=key[1], expected_pin_type="power_out",
                                 actual_pin_type=actual))
    if role == "power_in" and actual == "power_out":
        findings.append(_finding("power_tree_sink_pin_is_power_output", path,
                                 f"{key[0]}.{key[1]} is declared power_in but KiCad reports power_out",
                                 reference=key[0], pin=key[1], actual_pin_type=actual))


def validate_power_tree(
    document: Any, *, topology: dict[str, Any] | None = None,
    pin_types: dict[tuple[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Return blocking findings for malformed or contradicted power-tree intent.

    ``topology`` and ``pin_types`` are optional so the same validator can run on a
    semantic handoff before a schematic is reopened, and again at the connectivity gate
    against KiCad's authoritative graph.
    """
    findings: list[dict[str, Any]] = []
    if not isinstance(document, dict):
        return [_finding("power_tree_not_object", "/power_tree",
                         "power_tree must be an object")]
    if document.get("schema_version") != "power_tree.v1":
        findings.append(_finding("power_tree_schema_version_invalid", "/power_tree/schema_version",
                                 "power_tree must use power_tree.v1"))
    if document.get("status") not in STATUSES:
        findings.append(_finding("power_tree_status_invalid", "/power_tree/status",
                                 "power_tree status must be confirmed, partial, or blocked"))
    ground_net = document.get("ground_net")
    if not isinstance(ground_net, str) or not ground_net.strip():
        findings.append(_finding("power_tree_ground_invalid", "/power_tree/ground_net",
                                 "power_tree ground_net must be a non-empty string"))
    bridges = document.get("forbidden_bridges")
    if not isinstance(bridges, list):
        findings.append(_finding("power_tree_bridges_invalid", "/power_tree/forbidden_bridges",
                                 "forbidden_bridges must be an array"))
        bridges = []
    rails = document.get("rails")
    if not isinstance(rails, list) or not rails:
        return findings + [_finding("power_tree_rails_invalid", "/power_tree/rails",
                                   "power_tree rails must be a non-empty array")]

    by_id: dict[str, dict[str, Any]] = {}
    by_net: dict[str, str] = {}
    memberships = _memberships(topology) if topology is not None else None
    for index, rail in enumerate(rails):
        path = f"/power_tree/rails/{index}"
        if not isinstance(rail, dict):
            findings.append(_finding("power_tree_rail_invalid", path, "rail must be an object"))
            continue
        rail_id, net = rail.get("rail_id"), rail.get("net")
        if not isinstance(rail_id, str) or not rail_id.strip():
            findings.append(_finding("power_tree_rail_id_invalid", f"{path}/rail_id",
                                     "rail_id must be a non-empty string"))
            continue
        rail_id = rail_id.strip()
        if rail_id in by_id:
            findings.append(_finding("power_tree_duplicate_rail_id", f"{path}/rail_id",
                                     f"duplicate rail_id {rail_id}"))
        by_id[rail_id] = rail
        if not isinstance(net, str) or not net.strip():
            findings.append(_finding("power_tree_net_invalid", f"{path}/net",
                                     "rail net must be a non-empty string"))
            continue
        net = net.strip().lstrip("/")
        if net == str(ground_net or "").strip().lstrip("/"):
            findings.append(_finding("power_tree_ground_declared_as_rail", f"{path}/net",
                                     f"rail {rail_id} reuses the declared ground net"))
        if net in by_net:
            findings.append(_finding("power_tree_duplicate_net", f"{path}/net",
                                     f"rails {by_net[net]} and {rail_id} reuse one net; independent rails must have distinct KiCad nets",
                                     net=net, conflicting_rail_id=by_net[net]))
        by_net[net] = rail_id
        if rail.get("direction") not in DIRECTIONS:
            findings.append(_finding("power_tree_direction_invalid", f"{path}/direction",
                                     "direction must be source, sink, mixed, or unknown"))
        if not isinstance(rail.get("evidence_refs"), list) or not rail["evidence_refs"]:
            findings.append(_finding("power_tree_evidence_missing", f"{path}/evidence_refs",
                                     "each rail needs at least one evidence reference"))
        budget = rail.get("power_budget")
        if budget is not None:
            budget_path = f"{path}/power_budget"
            if not isinstance(budget, dict):
                findings.append(_finding("power_tree_budget_invalid", budget_path,
                                         "power_budget must be an object when supplied"))
            else:
                for key in ("continuous_current_a", "worst_case_length_mm",
                            "max_voltage_drop_mv", "temperature_rise_c"):
                    value = budget.get(key)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                        findings.append(_finding("power_tree_budget_invalid", f"{budget_path}/{key}",
                                                 f"power_budget.{key} must be a positive number"))
                if budget.get("current_basis") not in {"validated_load", "source_limit", "estimated", "user_confirmed"}:
                    findings.append(_finding("power_tree_budget_invalid", f"{budget_path}/current_basis",
                                             "power_budget.current_basis is invalid"))
                refs = budget.get("evidence_refs")
                if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref.strip() for ref in refs):
                    findings.append(_finding("power_tree_budget_invalid", f"{budget_path}/evidence_refs",
                                             "power_budget.evidence_refs must be a non-empty string array"))
        direction = rail.get("direction")
        source_pins = rail.get("source_pins", [])
        sink_pins = rail.get("sink_pins", [])
        if not isinstance(source_pins, list) or not isinstance(sink_pins, list):
            findings.append(_finding("power_tree_endpoint_array_invalid", path,
                                     "source_pins and sink_pins must be arrays"))
            source_pins, sink_pins = [], []
        if direction == "unknown":
            findings.append(_finding("power_direction_unknown", f"{path}/direction",
                                     f"rail {rail_id} has unresolved source/sink direction"))
        if direction in {"source", "mixed"} and not source_pins:
            findings.append(_finding("power_tree_source_missing", f"{path}/source_pins",
                                     f"rail {rail_id} declares {direction} but has no source pin"))
        if direction in {"sink", "mixed"} and not sink_pins:
            findings.append(_finding("power_tree_sink_missing", f"{path}/sink_pins",
                                     f"rail {rail_id} declares {direction} but has no sink pin"))
        source_policy = rail.get("source_policy", "single_source")
        if source_policy not in {"single_source", "parallel_allowed", "or_ing"}:
            findings.append(_finding("power_tree_source_policy_invalid", f"{path}/source_policy",
                                     "source_policy must be single_source, parallel_allowed, or or_ing"))
        source_drivers = [entry for entry in source_pins
                          if isinstance(entry, dict) and entry.get("role") in SOURCE_ROLES]
        if len(source_drivers) > 1 and source_policy == "single_source":
            findings.append(_finding("power_tree_multiple_sources", f"{path}/source_pins",
                                     f"rail {rail_id} has multiple source drivers without an explicit source policy",
                                     source_count=len(source_drivers)))
        for role, entries, allowed in (("source", source_pins, SOURCE_ROLES),
                                       ("sink", sink_pins, SINK_ROLES)):
            for pin_index, entry in enumerate(entries):
                entry_path = f"{path}/{'source_pins' if role == 'source' else 'sink_pins'}/{pin_index}"
                key = _pin_key(entry, entry_path, findings)
                declared_role = entry.get("role") if isinstance(entry, dict) else None
                if declared_role not in allowed:
                    findings.append(_finding("power_tree_pin_role_invalid", f"{entry_path}/role",
                                             f"{role} endpoint role is not allowed", role=declared_role))
                _check_pin_net(findings, memberships, key, net, entry_path)
                _check_pin_type(findings, pin_types, key, str(declared_role or ""), entry_path)
        decoupling = rail.get("decoupling", [])
        if not isinstance(decoupling, list):
            findings.append(_finding("power_tree_decoupling_invalid", f"{path}/decoupling",
                                     "decoupling must be an array"))
            decoupling = []
        for cap_index, cap in enumerate(decoupling):
            cap_path = f"{path}/decoupling/{cap_index}"
            if not isinstance(cap, dict):
                findings.append(_finding("power_tree_decoupling_invalid", cap_path,
                                         "decoupling entry must be an object"))
                continue
            reference = cap.get("reference")
            if not isinstance(reference, str) or not reference.strip():
                findings.append(_finding("power_tree_decoupling_reference_invalid",
                                         f"{cap_path}/reference", "decoupling reference is required"))
            power_key = _pin_key({"reference": reference, "pin": cap.get("power_pin")},
                                 f"{cap_path}/power_pin", findings)
            ground_key = _pin_key({"reference": reference, "pin": cap.get("ground_pin")},
                                  f"{cap_path}/ground_pin", findings)
            _check_pin_net(findings, memberships, power_key, net, f"{cap_path}/power_pin")
            ground_net = str(document.get("ground_net") or "").lstrip("/")
            if ground_net:
                _check_pin_net(findings, memberships, ground_key, ground_net,
                               f"{cap_path}/ground_pin")

    for index, bridge in enumerate(bridges):
        path = f"/power_tree/forbidden_bridges/{index}"
        if not isinstance(bridge, dict):
            findings.append(_finding("power_tree_bridge_invalid", path, "forbidden bridge must be an object"))
            continue
        left, right = bridge.get("from_rail_id"), bridge.get("to_rail_id")
        if left not in by_id or right not in by_id:
            findings.append(_finding("power_tree_bridge_unknown_rail", path,
                                     "forbidden bridge must reference declared rail IDs"))
        if left == right and left:
            findings.append(_finding("power_tree_bridge_self_reference", path,
                                     "forbidden bridge must connect two different rails"))
        if not isinstance(bridge.get("reason"), str) or not bridge["reason"].strip():
            findings.append(_finding("power_tree_bridge_reason_missing", f"{path}/reason",
                                     "forbidden bridge needs a reason"))
        if not isinstance(bridge.get("evidence_refs"), list) or not bridge["evidence_refs"]:
            findings.append(_finding("power_tree_bridge_evidence_missing", f"{path}/evidence_refs",
                                     "forbidden bridge needs evidence"))

    return findings


__all__ = ["validate_power_tree", "SOURCE_ROLES", "SINK_ROLES"]
