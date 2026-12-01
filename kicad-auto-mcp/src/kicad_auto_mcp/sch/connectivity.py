from __future__ import annotations

from collections import Counter
import re
from pathlib import Path
from typing import Any, Iterable

from ..core.errors import KicadAutoError
from .power_tree import validate_power_tree
from .schematic import partition_drawing, point_key
from .schematic_drawing import SchematicDrawing
from ..core.geometry import DisjointSet, point_on_segment
from ..core.net_names import is_rail_net_name


CONTRACT_SCHEMA_VERSION = "connectivity_contract.v1"
CRITICAL_BLOCK_KINDS = {"power_rail", "can", "usb", "decoupling", "connector"}
POWER_FLAG_SOURCE_KINDS = frozenset({"external_supply", "passive_conversion_output"})
#: ``devices[].kind`` values the validator knows, with the ``pins`` role keys each must declare.
#: Any other kind is accepted with free role names; ``can_interface`` also needs a termination.
#: connectivity_contract.v1.schema.json states the same table.
DEVICE_KIND_REQUIRED_ROLES = {
    "ldo": frozenset({"IN", "OUT", "GND", "EN"}),
    "tvs": frozenset({"CANH", "CANL", "GND"}),
    "can_interface": frozenset(),
}
CONTRACT_REQUIRED_ARRAYS = (
    "power_rails",
    "functional_blocks",
    "required_block_kinds",
    "devices",
    "decoupling_capacitors",
    "required_pins",
    "power_flags",
)
_SYNTHETIC_UNCONNECTED_NET = re.compile(r"^(?:/)?unconnected-\(.+\)$", re.IGNORECASE)


class ConnectivityContractError(KicadAutoError, ValueError):
    """A caller-correctable contract error with machine-readable diagnostics."""

    def __init__(self, message: str, *, error_code: str, json_pointer: str,
                 conflicting_path: str | None = None, expected: Any = None,
                 actual: Any = None) -> None:
        super().__init__(error_code, message, json_pointer=json_pointer,
                         conflicting_path=conflicting_path, expected=expected, actual=actual)


def _pin_memberships(topology: dict[str, Any]) -> dict[tuple[str, str], list[str]]:
    memberships: dict[tuple[str, str], list[str]] = {}
    for net in topology.get("nets", []):
        name = str(net.get("name") or "").lstrip("/")
        for node in net.get("nodes", []):
            key = (str(node.get("reference") or ""), str(node.get("pin") or ""))
            memberships.setdefault(key, []).append(name)
    return memberships


def validate_contract_shape(manifest: dict[str, Any]) -> None:
    """Fail before graph evaluation when the public v1 top-level schema is incomplete."""
    missing = [
        key for key in ("schema_version", "ground_net", *CONTRACT_REQUIRED_ARRAYS)
        if key not in manifest
    ]
    if missing:
        key = missing[0]
        raise ConnectivityContractError(
            f"connectivity contract is missing required property {key}",
            error_code="connectivity_contract_required_property_missing",
            json_pointer="",
            conflicting_path=f"/{key}",
            expected=f"required property {key}",
            actual=missing,
        )
    for key in CONTRACT_REQUIRED_ARRAYS:
        if not isinstance(manifest[key], list):
            raise ConnectivityContractError(
                f"{key} must be an array",
                error_code="connectivity_contract_property_not_array",
                json_pointer=f"/{key}",
                expected="array",
                actual=type(manifest[key]).__name__,
            )
    if not isinstance(manifest["ground_net"], str) or not manifest["ground_net"].strip():
        raise ConnectivityContractError(
            "ground_net must be a non-empty string",
            error_code="ground_net_invalid",
            json_pointer="/ground_net",
            expected="non-empty string",
            actual=manifest["ground_net"],
        )
    local = manifest.get("local_connection_requirements")
    if local is not None and not isinstance(local, list):
        raise ConnectivityContractError(
            "local_connection_requirements must be an array",
            error_code="local_connection_requirements_not_array",
            json_pointer="/local_connection_requirements",
            expected="array",
            actual=type(local).__name__,
        )


def _is_synthetic_unconnected_net(name: str) -> bool:
    """Return true for KiCad's generated net name for an otherwise unconnected pin."""
    return bool(_SYNTHETIC_UNCONNECTED_NET.fullmatch(str(name).strip()))


def _pin_key(item: dict[str, Any], *, label: str = "pin") -> tuple[str, str]:
    """Normalize flat legacy pin keys and UUID-backed pin mcp_refs."""
    target = item.get("mcp_ref", item)
    if not isinstance(target, dict):
        raise ValueError(f"{label} must be an object")
    if target.get("kind") not in {None, "pin"}:
        raise ValueError(f"{label} mcp_ref must have kind=pin")
    locator = target.get("locator", target)
    if not isinstance(locator, dict):
        raise ValueError(f"{label} locator must be an object")
    reference = str(locator.get("reference") or "").strip()
    pin = str(locator.get("pin_number") or locator.get("pin") or "").strip()
    if not reference or not pin:
        raise ValueError(f"{label} requires locator.reference and locator.pin_number")
    return reference, pin


_CONNECTOR_REFERENCE = re.compile(r"^[JP]\d")


def repeated_signal_pin_groups(
    pins: list[dict[str, Any]], net_of: dict[tuple[str, str], str],
) -> list[dict[str, Any]]:
    """Same-name bidirectional pins of one placed symbol unit that resolve to one net.

    A module that brings one GPIO out on two pads gives both pads that GPIO's name.  The module
    already joins them, so wiring both only makes the board route copper between them; one
    connection is the design unless the datasheet asks for every pin (current sharing).
    Connector contacts are skipped: a USB-C receptacle's two D+ contacts serve the two plug
    orientations and must both be wired.  Stacked pins share one endpoint and cannot be split in
    the schematic.  ``net_of`` maps ``(reference, pin)`` to its net name.

    Only bidirectional pins off supply rails count.  Symbols in the wild type supply,
    switching-node and filament pins as input or output (VIN, SW, PHASE, F1), and every one of
    those must be wired; a GPIO brought out twice is bidirectional.
    """
    by_name: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    for pin in pins:
        name = str(pin.get("name") or "").strip()
        reference = str(pin.get("reference") or "")
        if (pin.get("type") != "bidirectional" or name in {"", "~"}
                or _CONNECTOR_REFERENCE.match(reference)
                or str(pin.get("lib_id") or "").startswith("Connector")):
            continue
        by_name.setdefault((reference, int(pin.get("unit") or 0), name), []).append(pin)
    groups: list[dict[str, Any]] = []
    for (reference, _, name), members in by_name.items():
        positions = Counter(point_key(pin["position"]) for pin in members)
        by_net: dict[str, list[dict[str, Any]]] = {}
        for pin in members:
            net = net_of.get((reference, str(pin["number"])))
            if (net and not _is_synthetic_unconnected_net(net) and not is_rail_net_name(net)
                    and positions[point_key(pin["position"])] == 1):
                by_net.setdefault(net, []).append(pin)
        groups.extend({"reference": reference, "pin_name": name, "net": net,
                       "pins": [str(pin["number"]) for pin in on_net],
                       "pin_refs": [pin["mcp_ref"] for pin in on_net if pin.get("mcp_ref")]}
                      for net, on_net in by_net.items() if len(on_net) > 1)
    return groups


def contract_expected_nc_pins(manifest: dict[str, Any]) -> set[tuple[str, str]]:
    """``(reference, pin)`` of every contract ``required_pins`` item declared ``expected_nc``."""
    return {_pin_key(item, label="required pin") for item in manifest.get("required_pins", [])
            if isinstance(item, dict) and item.get("expected_nc") is True}


def _assert_pin(
    findings: list[dict[str, Any]], memberships: dict[tuple[str, str], list[str]],
    reference: str, pin: str, expected_net: str, *, role: str, rule_id: str,
) -> None:
    actual = memberships.get((reference, pin), [])
    if actual != [expected_net.lstrip("/")]:
        findings.append({
            "code": "pin_net_contract_mismatch", "rule_id": rule_id, "blocking": True,
            "reference": reference, "pin": pin, "role": role,
            "expected_net": expected_net.lstrip("/"), "actual_nets": actual,
        })


def _functional_block_results(
    findings: list[dict[str, Any]], memberships: dict[tuple[str, str], list[str]],
    manifest: dict[str, Any],
) -> list[dict[str, Any]]:
    """Evaluate bounded rail/pin-set assertions after each authored functional block."""
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    blocks = manifest.get("functional_blocks", [])
    if not isinstance(blocks, list):
        raise ValueError("functional_blocks must be an array")
    for block in blocks:
        block_id = str(block.get("block_id") or "").strip()
        kind = str(block.get("kind") or "").strip()
        if not block_id or block_id in seen_ids:
            raise ValueError("functional block IDs must be non-empty and unique")
        if kind not in CRITICAL_BLOCK_KINDS:
            raise ValueError(f"unsupported functional block kind: {kind}")
        seen_ids.add(block_id)
        before = len(findings)
        assertions = block.get("assertions", [])
        if not isinstance(assertions, list) or not assertions:
            findings.append({"code": "missing_block_assertions", "rule_id": block_id,
                             "blocking": True, "block_id": block_id, "kind": kind})
        for index, assertion in enumerate(assertions):
            if assertion.get("kind") != "pin_set":
                raise ValueError(f"{block_id} assertions[{index}] kind must be pin_set")
            net = str(assertion.get("net") or "").lstrip("/")
            pins = assertion.get("pins", [])
            if not net or not isinstance(pins, list) or not pins:
                raise ValueError(f"{block_id} assertions[{index}] requires net and pins")
            expected = {_pin_key(pin, label=f"{block_id} assertion pin") for pin in pins}
            actual = {pin for pin, nets in memberships.items() if net in nets}
            for reference, pin in sorted(expected - actual):
                findings.append({
                    "code": "block_pin_set_missing", "rule_id": block_id, "blocking": True,
                    "block_id": block_id, "net": net, "reference": reference, "pin": pin,
                })
            if assertion.get("exact_scoped") is True:
                scope = {str(item) for item in block.get("member_references", [])}
                if not scope:
                    raise ValueError(f"{block_id} exact_scoped assertion requires member_references")
                actual_scoped = {pin for pin in actual if pin[0] in scope}
                for reference, pin in sorted(actual_scoped - expected):
                    findings.append({
                        "code": "block_pin_set_unexpected", "rule_id": block_id,
                        "blocking": True, "block_id": block_id, "net": net,
                        "reference": reference, "pin": pin,
                    })
        block_findings = findings[before:]
        results.append({
            "block_id": block_id, "kind": kind,
            "status": "pass" if not block_findings else "fail",
            "finding_count": len(block_findings),
        })
    required_kinds = {str(item) for item in manifest.get("required_block_kinds", [])}
    unknown = required_kinds - CRITICAL_BLOCK_KINDS
    if unknown:
        raise ValueError(f"unsupported required_block_kinds: {sorted(unknown)}")
    present_passed = {item["kind"] for item in results if item["status"] == "pass"}
    for kind in sorted(required_kinds - present_passed):
        findings.append({"code": "required_block_kind_not_passed", "rule_id": kind,
                         "blocking": True, "kind": kind})
    return results


def validate_power_flag_intent(
    topology: dict[str, Any], pin_types: dict[tuple[str, str], str], intent: dict[str, Any],
    *, flag_reference: str | None = None, flagged_rails: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Allow a PWR_FLAG only on a rail with no real power-output pin of its own.

    The rail must enter from off-board (``external_supply``), or be driven through a passive
    bridge (``passive_conversion_output``): each source pin then belongs to a part whose other
    pin sits on a net that a real power_out pin or an existing flag (``flagged_rails``; KiCad
    netlists omit the virtual flag symbol) already drives, such as a buck inductor after the SW
    pin or a load-switch MOSFET after a supplied rail.
    """
    flagged = {str(name).lstrip("/") for name in flagged_rails}
    findings: list[dict[str, Any]] = []
    memberships = _pin_memberships(topology)
    rail = str(intent.get("rail") or "").lstrip("/")
    reason = str(intent.get("reason") or "").strip()
    source_kind = str(intent.get("source_kind") or "")
    sources = intent.get("source_objects", [])
    rule = "pwr_flag"
    if not rail:
        findings.append({"code": "pwr_flag_missing_rail", "rule_id": rule, "blocking": True})
    if not reason:
        findings.append({"code": "pwr_flag_missing_reason", "rule_id": rule, "blocking": True,
                         "rail": rail})
    if source_kind not in POWER_FLAG_SOURCE_KINDS:
        findings.append({"code": "pwr_flag_source_not_external", "rule_id": rule,
                         "blocking": True, "rail": rail, "source_kind": source_kind})
    if not isinstance(sources, list) or not sources:
        findings.append({"code": "pwr_flag_missing_source_scope", "rule_id": rule,
                         "blocking": True, "rail": rail})
        sources = []
    rail_pins = {pin for pin, nets in memberships.items() if rail and rail in nets}
    real_power_outputs = sorted(
        [list(pin) for pin in rail_pins
         if pin_types.get(pin) == "power_out" and pin[0] != flag_reference]
    )
    if real_power_outputs:
        findings.append({
            "code": "pwr_flag_redundant_real_power_output", "rule_id": rule,
            "blocking": True, "rail": rail, "power_output_pins": real_power_outputs,
        })
    for source in sources:
        pin = _pin_key(source, label="PWR_FLAG source")
        if pin not in rail_pins:
            findings.append({"code": "pwr_flag_source_not_on_rail", "rule_id": rule,
                             "blocking": True, "rail": rail, "source": list(pin)})
        elif pin_types.get(pin) == "power_out":
            findings.append({"code": "pwr_flag_source_is_power_output", "rule_id": rule,
                             "blocking": True, "rail": rail, "source": list(pin)})
        elif source_kind == "passive_conversion_output" and not any(
            other[0] == pin[0] and other != pin and net != rail
            and (net in flagged
                 or _net_has_power_output(memberships, pin_types, net, flag_reference))
            for other, nets in memberships.items()
            for net in nets
        ):
            findings.append({
                "code": "pwr_flag_conversion_upstream_undriven", "rule_id": rule,
                "blocking": True, "rail": rail, "source": list(pin),
                "message": "the bridging part has no other pin on a net driven by a real "
                           "power_out pin or an existing PWR_FLAG",
            })
    return findings


def _net_has_power_output(
    memberships: dict[tuple[str, str], list[str]], pin_types: dict[tuple[str, str], str],
    net: str, flag_reference: str | None,
) -> bool:
    return any(
        net in nets and pin_types.get(pin) == "power_out" and pin[0] != flag_reference
        for pin, nets in memberships.items()
    )


def audit_erc_project_policy(project: dict[str, Any]) -> list[dict[str, Any]]:
    """Reject project-level ERC ignores and exclusions; exceptions belong in scoped waivers."""
    findings: list[dict[str, Any]] = []

    def visit(value: Any, path: list[str]) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                lowered = str(key).casefold()
                child_path = [*path, str(key)]
                if lowered == "erc_severities" and isinstance(child, dict):
                    for rule, severity in child.items():
                        if str(severity).casefold() in {"ignore", "ignored", "off", "disabled"}:
                            findings.append({
                                "code": "global_erc_rule_ignored", "blocking": True,
                                "rule_id": str(rule), "value": severity,
                                "config_path": ".".join(child_path + [str(rule)]),
                            })
                elif lowered == "erc_exclusions" and isinstance(child, list) and child:
                    findings.append({
                        "code": "project_erc_exclusions_forbidden", "blocking": True,
                        "rule_id": "erc_exclusions", "count": len(child),
                        "config_path": ".".join(child_path),
                    })
                visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, [*path, str(index)])

    visit(project, [])
    return findings


def validate_contract(
    topology: dict[str, Any], manifest: dict[str, Any],
    explicit_no_connects: set[tuple[str, str]] | None = None,
    pin_types: dict[tuple[str, str], str] | None = None,
    actual_power_flags: dict[str, str] | None = None,
    require_power_flags_present: bool = True,
    *, symbol_pins: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate a typed design-intent manifest against authoritative net membership.

    ``symbol_pins`` (from ``list_pin_locations``) turns on the whole-sheet
    ``repeated_signal_pin`` gate: a :func:`repeated_signal_pin_groups` group blocks until a
    ``required_pins`` item for one of its pins states ``repeated_pin_reason``.  A block-scoped
    manifest omits it.
    """
    if not isinstance(manifest, dict):
        raise ConnectivityContractError(
            "connectivity contract must be an object",
            error_code="connectivity_contract_not_object",
            json_pointer="",
            expected="object",
            actual=type(manifest).__name__,
        )
    if manifest.get("schema_version") != CONTRACT_SCHEMA_VERSION:
        raise ConnectivityContractError(
            f"schema_version must be {CONTRACT_SCHEMA_VERSION}",
            error_code="connectivity_contract_schema_version_invalid",
            json_pointer="/schema_version",
            expected=CONTRACT_SCHEMA_VERSION,
            actual=manifest.get("schema_version"),
        )
    validate_contract_shape(manifest)
    ground = str(manifest.get("ground_net") or "")
    raw_rails = manifest.get("power_rails", [])
    if not isinstance(raw_rails, list):
        raise ConnectivityContractError(
            "power_rails must be an array",
            error_code="power_rails_not_array",
            json_pointer="/power_rails",
            expected="array",
            actual=type(raw_rails).__name__,
        )
    rails = [str(item) for item in raw_rails]
    if not ground:
        raise ConnectivityContractError(
            "ground_net is required",
            error_code="ground_net_missing",
            json_pointer="/ground_net",
            expected="non-empty net name",
            actual=manifest.get("ground_net"),
        )
    if not rails:
        raise ConnectivityContractError(
            "a non-empty power_rails list is required",
            error_code="power_rails_empty",
            json_pointer="/power_rails",
            expected="non-empty array of power rail net names",
            actual=raw_rails,
        )
    if ground in rails:
        conflict_index = rails.index(ground)
        raise ConnectivityContractError(
            "ground_net and power_rails must be mutually exclusive",
            error_code="ground_net_power_rail_conflict",
            json_pointer="/ground_net",
            conflicting_path=f"/power_rails/{conflict_index}",
            expected="ground net declared only by /ground_net",
            actual=ground,
        )
    first_rail_index: dict[str, int] = {}
    for index, rail in enumerate(rails):
        if rail in first_rail_index:
            original_index = first_rail_index[rail]
            raise ConnectivityContractError(
                "power_rails entries must be unique",
                error_code="duplicate_power_rail",
                json_pointer=f"/power_rails/{original_index}",
                conflicting_path=f"/power_rails/{index}",
                expected="unique power rail net names",
                actual=rail,
            )
        first_rail_index[rail] = index

    findings: list[dict[str, Any]] = []
    memberships = _pin_memberships(topology)
    explicit_no_connects = explicit_no_connects or set()
    pin_types = pin_types or {}
    actual_power_flags = actual_power_flags or {}

    block_results = _functional_block_results(findings, memberships, manifest)

    if manifest.get("power_tree") is not None:
        power_tree_findings = validate_power_tree(
            manifest["power_tree"], topology=topology, pin_types=pin_types,
        )
        findings.extend(power_tree_findings)

    for item in manifest.get("decoupling_capacitors", []):
        reference = str(item["reference"])
        rail = str(item["rail"])
        if rail not in rails:
            findings.append({"code": "unknown_contract_rail", "rule_id": "decoupling",
                             "blocking": True, "reference": reference, "rail": rail})
            continue
        pins = item.get("pins", {})
        _assert_pin(findings, memberships, reference, str(pins["rail"]), rail,
                    role="rail", rule_id="decoupling")
        _assert_pin(findings, memberships, reference, str(pins["ground"]), ground,
                    role="ground", rule_id="decoupling")

    for device in manifest.get("devices", []):
        kind, reference = str(device["kind"]), str(device["reference"])
        pins = device.get("pins", {})
        missing = DEVICE_KIND_REQUIRED_ROLES.get(kind, frozenset()) - set(pins)
        if missing:
            findings.append({"code": "missing_device_roles", "rule_id": kind, "blocking": True,
                             "reference": reference, "missing_roles": sorted(missing)})
        for role, expectation in pins.items():
            _assert_pin(findings, memberships, reference, str(expectation["pin"]),
                        str(expectation["net"]), role=str(role), rule_id=kind)

        if kind == "can_interface":
            termination = device.get("termination")
            if not termination:
                findings.append({"code": "missing_can_termination_contract", "rule_id": kind,
                                 "blocking": True, "reference": reference})
            else:
                term_ref = str(termination["reference"])
                between = [str(net) for net in termination.get("between", [])]
                term_pins = [str(pin) for pin in termination.get("pins", ["1", "2"])]
                if len(between) != 2 or len(term_pins) != 2:
                    raise ValueError("CAN termination requires exactly two nets and two pins")
                _assert_pin(findings, memberships, term_ref, term_pins[0], between[0],
                            role="termination_a", rule_id="can_termination")
                _assert_pin(findings, memberships, term_ref, term_pins[1], between[1],
                            role="termination_b", rule_id="can_termination")

    for item in manifest.get("required_pins", []):
        reference, pin = _pin_key(item, label="required pin")
        if item.get("expected_nc") is True:
            actual = memberships.get((reference, pin), [])
            explicit_nc = (reference, pin) in explicit_no_connects
            meaningful_actual = [
                net for net in actual if not _is_synthetic_unconnected_net(net)
            ]
            if meaningful_actual or not explicit_nc:
                findings.append({"code": "required_pin_nc_mismatch", "rule_id": "required_pin",
                                 "blocking": True, "reference": reference, "pin": pin,
                                 "actual_nets": actual, "explicit_nc": explicit_nc})
        elif "expected_net" in item:
            _assert_pin(findings, memberships, reference, pin, str(item["expected_net"]),
                        role=str(item.get("role") or "required"), rule_id="required_pin")
        else:
            raise ValueError("each required_pins item needs expected_net or expected_nc=true")

    if symbol_pins is not None:
        declared = {_pin_key(item, label="required pin") for item in manifest.get("required_pins", [])
                    if isinstance(item.get("repeated_pin_reason"), str)
                    and item["repeated_pin_reason"].strip()}
        net_of = {key: nets[0] for key, nets in memberships.items() if len(nets) == 1}
        for group in repeated_signal_pin_groups(symbol_pins, net_of):
            if any((group["reference"], pin) in declared for pin in group["pins"]):
                continue
            findings.append({
                "code": "repeated_signal_pin_undeclared", "rule_id": "repeated_signal_pin",
                "blocking": True, "reference": group["reference"], "pins": group["pins"],
                "pin_name": group["pin_name"], "net": group["net"],
                "suggested_correction": (
                    "wire one of these pins and leave the rest to NC closure, or give one of them "
                    "a required_pins item with expected_net and repeated_pin_reason"
                ),
            })

    declared_flags: dict[str, dict[str, Any]] = {}
    for intent in manifest.get("power_flags", []):
        reference = str(intent.get("reference") or "").strip()
        if not reference or reference in declared_flags:
            raise ValueError("power_flags require unique non-empty references")
        declared_flags[reference] = intent
        findings.extend(validate_power_flag_intent(
            topology, pin_types, intent, flag_reference=reference,
            flagged_rails=(rail for ref, rail in actual_power_flags.items()
                           if ref != reference and rail),
        ))
        actual_rail = actual_power_flags.get(reference)
        expected_rail = str(intent.get("rail") or "").lstrip("/")
        if require_power_flags_present and actual_rail != expected_rail:
            findings.append({"code": "pwr_flag_rail_mismatch", "rule_id": "pwr_flag",
                             "blocking": True, "reference": reference,
                             "expected_rail": expected_rail, "actual_rail": actual_rail})
    for reference, rail in sorted(actual_power_flags.items()):
        if reference not in declared_flags:
            findings.append({"code": "undeclared_pwr_flag", "rule_id": "pwr_flag",
                             "blocking": True, "reference": reference, "rail": rail})

    return {
        "success": not findings, "schema_version": "connectivity_contract_validation.v1",
        "contract_schema_version": CONTRACT_SCHEMA_VERSION,
        "findings": findings, "counts": dict(Counter(item["code"] for item in findings)),
        "blocking": bool(findings), "functional_block_results": block_results,
        "critical_blocks_passed": bool(block_results) and all(
            item["status"] == "pass" for item in block_results
        ),
    }


def schematic_wire_groups(graph: dict[str, Any], pins: list[dict[str, Any]]
                          ) -> DisjointSet[tuple[float, float]]:
    """Group the schematic points KiCad joins with wires.

    Every wire joins each key point lying on it: its own ends, another wire's end landing on its
    interior (a T), pins, labels, junctions and no-connect markers.  Wires that merely cross join
    only through a junction, which is itself a key point.  Same-name labels are not merged here;
    callers that want net-level groups union them on top.
    """
    points = {point_key(pin["position"]) for pin in pins}
    points.update(point_key(point) for wire in graph["wires"] for point in (wire["start"], wire["end"]))
    points.update(point_key(item["position"]) for kind in ("labels", "junctions", "no_connects")
                  for item in graph.get(kind, []) if item.get("position"))
    groups = DisjointSet(points)
    for wire in graph["wires"]:
        start, end = point_key(wire["start"]), point_key(wire["end"])
        for point in points:
            if point_on_segment(point, start, end, 1e-6):
                groups.union(start, point)
    return groups


def net_partition(graph: dict[str, Any], pins: list[dict[str, Any]]) -> dict[str, Any]:
    """Group physical pins into nets: wires, same-name labels and same-value power symbols.

    ``signature`` is the comparable net membership: every non-power pin's group with the names
    the group carries.  A layout edit must leave it unchanged.
    """
    groups = schematic_wire_groups(graph, pins)
    names: dict[str, list[tuple[float, float]]] = {}
    for label in graph["labels"]:
        if label.get("position") and "bus_members" not in label:
            names.setdefault(str(label["text"]).lstrip("/"), []).append(point_key(label["position"]))
    power_values = {
        str(symbol["reference"]): str(symbol.get("value") or "")
        for symbol in graph["symbols"]
        if symbol.get("is_power_symbol") and str(symbol.get("lib_id") or "") != "power:PWR_FLAG"
    }
    power_refs = {str(symbol["reference"]) for symbol in graph["symbols"] if symbol.get("is_power_symbol")}
    for pin in pins:
        value = power_values.get(str(pin["reference"]))
        if value:
            names.setdefault(value, []).append(point_key(pin["position"]))
    for positions in names.values():
        for point in positions[1:]:
            groups.union(positions[0], point)
    group_names: dict[tuple[float, float], set[str]] = {}
    for name, positions in names.items():
        for point in positions:
            group_names.setdefault(groups.find(point), set()).add(name)
    # Power lib names (power:GND -> GND) identify a rail even when the Value text differs.
    lib_names = {str(symbol["reference"]): str(symbol.get("lib_id") or "").split(":", 1)[-1]
                 for symbol in graph["symbols"] if symbol.get("is_power_symbol")}
    group_power: dict[tuple[float, float], set[str]] = {}
    for pin in pins:
        if str(pin["reference"]) in lib_names:
            group_power.setdefault(groups.find(point_key(pin["position"])), set()).add(
                lib_names[str(pin["reference"])])
    pin_root: dict[tuple[str, str], tuple[float, float]] = {}
    members: dict[tuple[float, float], list[str]] = {}
    for pin in pins:
        reference = str(pin["reference"])
        if reference in power_refs:
            continue
        root = groups.find(point_key(pin["position"]))
        pin_root[(reference, str(pin["number"]))] = root
        members.setdefault(root, []).append(f"{reference}:{pin['number']}")
    signature = sorted((tuple(sorted(items)), tuple(sorted(group_names.get(root, set()))))
                       for root, items in members.items())
    return {"pin_root": pin_root, "names": group_names, "power": group_power,
            "signature": signature}


def is_ground_net(partition: dict[str, Any], root: Any, ground: str) -> bool:
    return ground in partition["names"].get(root, set()) or ground in partition["power"].get(root, set())


def pin_island(groups: DisjointSet[tuple[float, float]], point: tuple[float, float],
               graph: dict[str, Any], pins: list[dict[str, Any]]) -> dict[str, Any]:
    """The wires, labels, junctions, no-connects and pins physically joined to ``point``."""
    root = groups.find(point)

    def joined(position: Any) -> bool:
        return bool(position) and groups.find(point_key(position)) == root

    return {
        "wires": [wire for wire in graph["wires"] if joined(wire["start"]) or joined(wire["end"])],
        "labels": [item for item in graph["labels"] if joined(item.get("position"))],
        "junctions": [item for item in graph.get("junctions", []) if joined(item.get("position"))],
        "no_connects": [item for item in graph.get("no_connects", []) if joined(item.get("position"))],
        "pins": [pin for pin in pins if joined(pin["position"])],
    }


def marked_no_connect_pins(graph: dict, pins: list[dict]) -> set[tuple[str, str]]:
    points = {(item.get("sheet_path", "/"), point_key(item["position"]))
              for item in graph.get("no_connects", []) if item.get("position")}
    return {(pin["reference"], str(pin["number"])) for pin in pins if pin.get("position")
            and (pin.get("sheet_path", "/"), point_key(pin["position"])) in points}


def power_flag_rails(
    graph: dict[str, Any], pins: list[dict[str, Any]], nets_by_pin: dict | None = None,
) -> dict[str, str]:
    """Resolve PWR_FLAG rails from schematic geometry when KiCad omits them from netlists."""
    paths = {sheet["sheet_path"]: sheet["name_path"] for sheet in graph.get("sheet_instances", [])}
    return {ref: rail for scope, local, local_pins in partition_drawing(graph, pins)
            for ref, rail in _sheet_flag_rails(local, local_pins, paths.get(scope, "/"), nets_by_pin or {}).items()}


def _sheet_flag_rails(graph: dict, pins: list[dict], name_path: str, nets_by_pin: dict) -> dict[str, str]:
    flags = {symbol["reference"] for symbol in graph["symbols"] if symbol.get("lib_id") == "power:PWR_FLAG"}
    if not flags:
        return {}
    wire_groups = schematic_wire_groups(graph, pins)
    find, union = wire_groups.find, wire_groups.union

    labels_by_name: dict[str, list[tuple[float, float]]] = {}
    for label in graph["labels"]:
        if label.get("position") and "bus_members" not in label:
            point = point_key(label["position"])
            labels_by_name.setdefault(str(label["text"]).lstrip("/"), []).append(point)
    # KiCad can omit virtual power symbols from the exported netlist.  Standard power symbols are
    # nevertheless authoritative net names, so include their resolved pin positions in the same
    # geometry groups used by ordinary labels.  Exclude PWR_FLAG itself: it is the consumer of this
    # lookup and must not name its own rail.  KiCad names the net by the symbol's Value, so a
    # project rail drawn with another graphic (Value +3V3_EXT on power:+3V3) stays its own net.
    power_symbols = {
        str(symbol.get("reference") or ""): (str(symbol.get("value") or "").strip()
                                             or str(symbol.get("lib_id") or "").split(":", 1)[1])
        for symbol in graph["symbols"]
        if str(symbol.get("lib_id") or "").startswith("power:")
        and symbol.get("lib_id") != "power:PWR_FLAG"
    }
    for pin in pins:
        rail = power_symbols.get(str(pin.get("reference") or ""))
        if rail and pin.get("position"):
            point = point_key(pin["position"])
            labels_by_name.setdefault(rail.lstrip("/"), []).append(point)
    for positions in labels_by_name.values():
        for point in positions[1:]:
            union(positions[0], point)

    labels_by_group: dict[tuple[float, float], set[str]] = {}
    for name, positions in labels_by_name.items():
        for point in positions:
            labels_by_group.setdefault(find(point), set()).add(name)

    native_names: dict[tuple, set[str]] = {}
    for pin in pins:
        name = nets_by_pin.get((pin["reference"], str(pin["number"])))
        if name:
            native_names.setdefault(find(point_key(pin["position"])), set()).add(name.lstrip("/"))
    global_names = set(power_symbols.values()) | {label["text"] for label in graph["labels"]
                                                   if label.get("label_type") == "global_label"}
    resolved: dict[str, str] = {}
    for reference in flags:
        groups = {
            find(point_key(pin["position"]))
            for pin in pins if str(pin.get("reference") or "") == reference
        }
        names = {name for group in groups for name in native_names.get(group, set())}
        if not names:
            names = {name if name in global_names else (name_path.rstrip("/") + "/" + name).lstrip("/")
                     for group in groups for name in labels_by_group.get(group, set())}
        resolved[reference] = next(iter(names)) if len(names) == 1 else ""
    return resolved


def local_connection_findings(
    path: Path, requirements: list[dict[str, Any]] | None,
    topology: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate explicitly selected named-net membership or direct local-wire geometry."""
    requirements = requirements or []
    if not isinstance(requirements, list):
        raise ValueError("local_connection_requirements must be an array")
    if not requirements:
        return {"success": True, "schema_version": "local_connection_contract_validation.v1",
                "findings": [], "counts": {}, "waived": []}
    drawing = SchematicDrawing.read(path)
    memberships = _pin_memberships(topology or {})
    by_key = {(str(pin["reference"]), str(pin["number"])): pin for pin in drawing.pins}
    wire_groups = {sheet.instance.path: schematic_wire_groups(sheet.graph, sheet.pins)
                   for sheet in drawing.sheets}

    findings: list[dict[str, Any]] = []
    waived: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, requirement in enumerate(requirements):
        if not isinstance(requirement, dict):
            raise ValueError("each local connection requirement must be an object")
        requirement_id = str(requirement.get("id") or requirement.get("net") or f"local-{index}").strip()
        if not requirement_id or requirement_id in seen_ids:
            raise ValueError("local connection requirement IDs must be non-empty and unique")
        seen_ids.add(requirement_id)
        waiver = requirement.get("waiver")
        if waiver is not None:
            if not isinstance(waiver, dict) or not str(waiver.get("reason") or "").strip():
                raise ValueError("local connection waiver requires a non-empty reason")
            waived.append({"id": requirement_id, "reason": str(waiver["reason"])})
            continue
        declared = requirement.get("pins")
        if not isinstance(declared, list) or len(declared) < 2:
            raise ValueError("local connection requirement needs at least two pins or an explicit waiver")
        mode = requirement.get("connectivity_mode")
        if mode not in {"same_named_net", "direct_local_wires"}:
            raise ValueError(
                "local connection requirement connectivity_mode must be "
                "same_named_net or direct_local_wires"
            )
        keys = [_pin_key(item, label=f"local connection {requirement_id}") for item in declared]
        missing = [list(key) for key in keys if key not in by_key]
        if missing:
            findings.append({"code": "local_connection_pin_not_found", "rule_id": requirement_id,
                             "blocking": True, "pins": missing})
            continue
        if mode == "same_named_net":
            actual = [
                [net for net in memberships.get(key, [])
                 if not _is_synthetic_unconnected_net(net)]
                for key in keys
            ]
            common = set(actual[0]).intersection(*map(set, actual[1:])) if actual else set()
            declared_net = str(requirement.get("net") or "").lstrip("/")
            passed = declared_net in common if declared_net else bool(common)
        else:
            groups = {(pin["sheet_path"], wire_groups[pin["sheet_path"]].find(point_key(pin["position"])))
                      for pin in (by_key[key] for key in keys)}
            passed = len(groups) == 1
            actual = None
        if not passed:
            findings.append({"code": "critical_local_connection_missing", "rule_id": requirement_id,
                             "blocking": True, "net": requirement.get("net"),
                             "connectivity_mode": mode,
                             "actual_nets": actual,
                             "kind": requirement.get("kind", "critical_local_net"),
                             "pins": [{"reference": ref, "pin_number": pin} for ref, pin in keys]})
    return {"success": not findings, "schema_version": "local_connection_contract_validation.v1",
            "findings": findings, "counts": dict(Counter(item["code"] for item in findings)),
            "waived": waived}


def mergeable_joint_labels(graph: dict[str, Any], pins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Labels whose anchor is only the touching point of two collinear wires.

    On load the KiCad editor (``SCHEMATIC::CleanUp``) merges two collinear wires that touch at a
    point that is not a junction, and a label is never a junction exit, so the label ends up in
    the middle of one wire.  kicad-cli never applies that merge.  KiCad 10.0.5's GUI then leaves
    such labels unconnected, so Update PCB splits nets that the CLI netlist joins.  A pin or a
    third wire at the point makes it a junction and keeps both wires.
    """
    pin_points = {point_key(pin["position"]) for pin in pins}
    wires = [(point_key(wire["start"]), point_key(wire["end"])) for wire in graph["wires"]
             if wire.get("start") and wire.get("end")]
    found = []
    for label in graph["labels"]:
        if not label.get("position") or "bus_members" in label:
            continue
        anchor = point_key(label["position"])
        if anchor in pin_points:
            continue
        others = [end if start == anchor else start for start, end in wires if anchor in (start, end)]
        if len(others) != 2 or any(point_on_segment(anchor, start, end, 1e-6) and anchor not in (start, end)
                                   for start, end in wires):
            continue
        (ax, ay), (bx, by) = ((other[0] - anchor[0], other[1] - anchor[1]) for other in others)
        if abs(ax * by - ay * bx) <= 1e-9 and ax * bx + ay * by < 0:
            found.append(label)
    return found


def graph_connectivity_findings(path: Path) -> dict[str, Any]:
    """Detect fatal named-net merges, capacitor shorts and labels the KiCad editor disconnects
    before invoking ERC."""
    findings = [dict(item, sheet_path=sheet.instance.path)
                for sheet in SchematicDrawing.read(path).sheets
                for item in sheet_connectivity_findings(sheet.graph, sheet.pins)]
    return {"success": not findings, "schema_version": "schematic_graph_connectivity_checks.v1",
            "findings": findings, "counts": dict(Counter(item["code"] for item in findings))}


def sheet_connectivity_findings(graph: dict, pins: list[dict]) -> list[dict]:
    # The geometry graph below represents scalar wires. KiCad resolves bus member nets.
    graph = {**graph, "labels": [label for label in graph["labels"] if "bus_members" not in label]}
    groups = schematic_wire_groups(graph, pins)
    find, union = groups.find, groups.union
    labels_by_name: dict[str, list[tuple[float, float]]] = {}
    for label in graph["labels"]:
        if label.get("position"):
            labels_by_name.setdefault(str(label["text"]).lstrip("/"), []).append(point_key(label["position"]))
    for positions in labels_by_name.values():
        for point in positions[1:]:
            union(positions[0], point)

    # A hierarchical port can label a differently named local net. KiCad's netlist resolves
    # the name on the other side of the boundary.
    group_labels: dict[tuple[float, float], set[str]] = {}
    for label in graph["labels"]:
        if label.get("position") and label.get("label_type") != "hierarchical_label":
            group = find(point_key(label["position"]))
            group_labels.setdefault(group, set()).add(str(label["text"]).lstrip("/"))
    findings: list[dict[str, Any]] = []
    for names in group_labels.values():
        if len(names) > 1:
            sorted_names = sorted(names)
            findings.append({"code": "multiple_net_names", "severity": "error", "blocking": True,
                             "net_names": sorted_names, "object_refs": []})
            if sum(is_rail_net_name(name) for name in names) >= 2:
                findings.append({"code": "rail_merge", "severity": "error", "blocking": True,
                                 "net_names": sorted_names, "object_refs": []})

    groups_by_component: dict[str, list[tuple[str, tuple[float, float]]]] = {}
    for pin in pins:
        point = point_key(pin["position"])
        groups_by_component.setdefault(str(pin["reference"]), []).append((str(pin["number"]), find(point)))
    for symbol in graph["symbols"]:
        if not str(symbol.get("lib_id") or "").startswith("Device:C"):
            continue
        component_pins = groups_by_component.get(str(symbol["reference"]), [])
        if len(component_pins) >= 2 and len({group for _, group in component_pins}) == 1:
            findings.append({"code": "capacitor_pins_same_net", "severity": "error", "blocking": True,
                             "reference": symbol["reference"], "pins": sorted(pin for pin, _ in component_pins),
                             "object_refs": [symbol["mcp_ref"]]})
    for label in mergeable_joint_labels(graph, pins):
        findings.append({"code": "label_on_collinear_wire_joint", "severity": "error", "blocking": True,
                         "label": label["text"], "position": label["position"],
                         "object_refs": [label["mcp_ref"]],
                         "reason": "the KiCad editor merges the two collinear wires on load and "
                                   "leaves this label unconnected; kicad-cli still connects it",
                         "suggested_action": "end the label on its own wire end, or join the "
                                             "other wire on the pin side of the label"})
    return findings
