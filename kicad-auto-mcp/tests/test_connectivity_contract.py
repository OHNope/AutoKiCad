from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.connectivity import (ConnectivityContractError, schematic_wire_groups,
                                         audit_erc_project_policy,
                                         graph_connectivity_findings,
                                         local_connection_findings, validate_contract,
                                         validate_power_flag_intent)
from kicad_auto_mcp.sch.blocks import _required_pin_key
from kicad_auto_mcp.tools.schematic_label_tools import add_standard_power_symbol, apply_atomic_schematic_patch
from kicad_auto_mcp.sch.connectivity import power_flag_rails
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256


def _valid_manifest() -> dict:
    return {
        "schema_version": "connectivity_contract.v1",
        "ground_net": "GND",
        "power_rails": ["VIN", "+3V3"],
        "functional_blocks": [],
        "required_block_kinds": [],
        "decoupling_capacitors": [
            {"reference": "C1", "rail": "+3V3", "pins": {"rail": "1", "ground": "2"}},
        ],
        "devices": [
            {"kind": "ldo", "reference": "U1", "pins": {
                "IN": {"pin": "1", "net": "VIN"}, "OUT": {"pin": "2", "net": "+3V3"},
                "GND": {"pin": "3", "net": "GND"}, "EN": {"pin": "4", "net": "VIN"},
            }},
            {"kind": "tvs", "reference": "D1", "pins": {
                "CANH": {"pin": "1", "net": "CANH"},
                "CANL": {"pin": "2", "net": "CANL"},
                "GND": {"pin": "3", "net": "GND"},
            }},
            {"kind": "can_interface", "reference": "J1", "pins": {
                "CANH": {"pin": "1", "net": "CANH"},
                "CANL": {"pin": "2", "net": "CANL"},
                "GND": {"pin": "3", "net": "GND"},
            }, "termination": {"reference": "R1", "pins": ["1", "2"],
                                "between": ["CANH", "CANL"]}},
        ],
        "required_pins": [
            {"reference": "U1", "pin": "4", "expected_net": "VIN"},
            {"reference": "J1", "pin": "4", "expected_nc": True},
        ],
        "power_flags": [],
    }


def _topology() -> dict:
    memberships = {
        "VIN": [("U1", "1"), ("U1", "4")],
        "+3V3": [("U1", "2"), ("C1", "1")],
        "GND": [("U1", "3"), ("C1", "2"), ("D1", "3"), ("J1", "3")],
        "CANH": [("D1", "1"), ("J1", "1"), ("R1", "1")],
        "CANL": [("D1", "2"), ("J1", "2"), ("R1", "2")],
    }
    return {"nets": [{"name": name, "nodes": [
        {"reference": reference, "pin": pin} for reference, pin in nodes
    ]} for name, nodes in memberships.items()]}


def test_typed_connectivity_contract_covers_power_decoupling_ldo_tvs_can_and_nc() -> None:
    result = validate_contract(_topology(), _valid_manifest(), {("J1", "4")})

    assert result["success"] is True
    assert result["findings"] == []


def test_contract_schema_states_the_validator_device_kinds() -> None:
    """The schema is what agents read for devices[].kind; it must not drift from the validator."""
    import json

    import jsonschema

    from kicad_auto_mcp.sch.connectivity import DEVICE_KIND_REQUIRED_ROLES
    from kicad_auto_mcp.sch.generation_artifact_schemas import public_schema_dir

    schema = json.loads((public_schema_dir() / "connectivity_contract.v1.schema.json")
                        .read_text(encoding="utf-8"))
    device_schema = {"$defs": schema["$defs"], **schema["$defs"]["device"]}
    for kind, roles in DEVICE_KIND_REQUIRED_ROLES.items():
        assert kind in schema["$defs"]["device"]["description"]
        device = {"kind": kind, "reference": "U9", "pins": {}}
        schema_rejects = not jsonschema.Draft202012Validator(device_schema).is_valid(device)
        findings = validate_contract({"nets": []}, {**_valid_manifest(), "devices": [device]})
        validator_rejects = any(item["code"] in {"missing_device_roles",
                                                 "missing_can_termination_contract"}
                                for item in findings["findings"])
        assert schema_rejects == validator_rejects == True, kind  # noqa: E712
    other = {"kind": "load_switch", "reference": "U9", "pins": {"VIN": {"pin": "1", "net": "VIN"}}}
    assert jsonschema.Draft202012Validator(device_schema).is_valid(other)


def test_explicit_nc_accepts_only_kicad_synthetic_unconnected_membership() -> None:
    topology = _topology()
    topology["nets"].append({
        "name": "unconnected-(J1-Pad4)",
        "nodes": [{"reference": "J1", "pin": "4"}],
    })

    result = validate_contract(topology, _valid_manifest(), {("J1", "4")})

    assert result["success"] is True
    assert result["findings"] == []


def test_repeated_signal_pin_on_one_net_blocks_until_one_pin_declares_why() -> None:
    """Stamp-P4 brings GPIO35 out on pads 36 and 48; both were wired to BOOT (rec5 board)."""
    topology = _topology()
    topology["nets"] += [
        {"name": "BOOT", "nodes": [{"reference": "U2", "pin": "36"}, {"reference": "U2", "pin": "48"}]},
        {"name": "USB_DP", "nodes": [{"reference": "J2", "pin": "A6"}, {"reference": "J2", "pin": "B6"}]},
    ]

    def pin(reference: str, number: str, name: str, y: float, lib_id: str) -> dict:
        return {"reference": reference, "number": number, "name": name, "type": "bidirectional",
                "position": [0.0, y], "unit": 1, "lib_id": lib_id}

    pins = [pin("U2", "36", "G35_BOOT_RMII_TXD1", 7.62, "StampP4:Stamp-P4"),
            pin("U2", "48", "G35_BOOT_RMII_TXD1", -5.08, "StampP4:Stamp-P4"),
            # A receptacle's two D+ contacts serve the two plug orientations: both stay wired.
            pin("J2", "A6", "D+", 0.0, "Connector:USB_C_Receptacle_USB2.0_16P"),
            pin("J2", "B6", "D+", 2.54, "Connector:USB_C_Receptacle_USB2.0_16P")]

    blocked = validate_contract(topology, _valid_manifest(), {("J1", "4")}, symbol_pins=pins)
    assert [(item["code"], item["pins"], item["blocking"]) for item in blocked["findings"]] == [
        ("repeated_signal_pin_undeclared", ["36", "48"], True)]
    # A block-scoped manifest has no required_pins to declare with, so it passes no pins.
    assert validate_contract(topology, _valid_manifest(), {("J1", "4")})["success"] is True

    manifest = _valid_manifest()
    manifest["required_pins"].append({"reference": "U2", "pin": "48", "expected_net": "BOOT",
                                      "repeated_pin_reason": "datasheet: wire both pads"})
    assert validate_contract(topology, manifest, {("J1", "4")}, symbol_pins=pins)["success"] is True


def test_connectivity_contract_fails_closed_on_swapped_or_merged_membership() -> None:
    topology = _topology()
    canh = next(net for net in topology["nets"] if net["name"] == "CANH")
    canh["nodes"].append({"reference": "C1", "pin": "2"})

    result = validate_contract(topology, _valid_manifest(), {("J1", "4")})

    assert result["success"] is False
    assert result["counts"]["pin_net_contract_mismatch"] >= 1


def test_connectivity_contract_rejects_missing_required_top_level_array() -> None:
    manifest = _valid_manifest()
    manifest.pop("devices")

    with pytest.raises(
        ConnectivityContractError,
        match="missing required property devices",
    ) as raised:
        validate_contract({"nets": []}, manifest)

    assert raised.value.code == "connectivity_contract_required_property_missing"
    assert raised.value.reason["conflicting_path"] == "/devices"


def test_ground_net_power_rail_conflict_has_actionable_json_pointers() -> None:
    manifest = _valid_manifest()
    manifest["power_rails"].append("GND")

    with pytest.raises(ConnectivityContractError) as raised:
        validate_contract(_topology(), manifest, {("J1", "4")})

    reason = raised.value.reason
    assert raised.value.code == "ground_net_power_rail_conflict"
    assert reason["json_pointer"] == "/ground_net"
    assert reason["conflicting_path"] == "/power_rails/2"


def test_functional_block_pin_set_assertions_are_scoped_and_required() -> None:
    manifest = _valid_manifest()
    manifest.update({
        "required_block_kinds": ["can", "connector"],
        "functional_blocks": [{
            "block_id": "can0", "kind": "can",
            "member_references": ["D1", "J1", "R1"],
            "assertions": [{"kind": "pin_set", "net": "CANH", "exact_scoped": True,
                            "pins": [{"reference": "D1", "pin": "1"},
                                     {"reference": "J1", "pin": "1"},
                                     {"reference": "R1", "pin": "1"}]}],
        }],
    })

    result = validate_contract(_topology(), manifest, {("J1", "4")})

    assert result["success"] is False
    assert result["functional_block_results"] == [
        {"block_id": "can0", "kind": "can", "status": "pass", "finding_count": 0},
    ]
    assert result["counts"]["required_block_kind_not_passed"] == 1


def test_pwr_flag_allows_external_connector_without_real_power_output() -> None:
    topology = {"nets": [{"name": "VIN", "nodes": [
        {"reference": "J1", "pin": "1"}, {"reference": "#FLG01", "pin": "1"},
    ]}]}
    intent = {"rail": "VIN", "source_kind": "external_supply",
              "source_objects": [{"reference": "J1", "pin": "1"}],
              "reason": "External connector supplies VIN and has no power-output pin."}

    findings = validate_power_flag_intent(
        topology, {("J1", "1"): "passive", ("#FLG01", "1"): "power_out"},
        intent, flag_reference="#FLG01",
    )

    assert findings == []


def test_pwr_flag_is_rejected_on_ldo_output_even_if_claimed_external() -> None:
    topology = {"nets": [{"name": "+3V3", "nodes": [
        {"reference": "U1", "pin": "2"}, {"reference": "#FLG01", "pin": "1"},
    ]}]}
    intent = {"rail": "+3V3", "source_kind": "external_supply",
              "source_objects": [{"reference": "U1", "pin": "2"}],
              "reason": "Incorrect declaration used to prove the electrical-type guard."}

    findings = validate_power_flag_intent(
        topology, {("U1", "2"): "power_out", ("#FLG01", "1"): "power_out"},
        intent, flag_reference="#FLG01",
    )

    codes = {item["code"] for item in findings}
    assert "pwr_flag_redundant_real_power_output" in codes
    assert "pwr_flag_source_is_power_output" in codes


def _buck_topology() -> tuple[dict, dict]:
    topology = {"nets": [
        {"name": "SW", "nodes": [{"reference": "U3", "pin": "3"}, {"reference": "L1", "pin": "1"}]},
        {"name": "VCORE", "nodes": [{"reference": "L1", "pin": "2"}, {"reference": "U1", "pin": "26"},
                                    {"reference": "#FLG04", "pin": "1"}]},
        {"name": "NC_GATE", "nodes": [{"reference": "Q1", "pin": "1"}]},
        {"name": "VSW", "nodes": [{"reference": "Q1", "pin": "3"}, {"reference": "J3", "pin": "4"},
                                  {"reference": "#FLG05", "pin": "1"}]},
    ]}
    pin_types = {("U3", "3"): "power_out", ("L1", "1"): "passive", ("L1", "2"): "passive",
                 ("U1", "26"): "power_in", ("#FLG04", "1"): "power_out",
                 ("Q1", "1"): "input", ("Q1", "3"): "passive", ("J3", "4"): "power_in",
                 ("#FLG05", "1"): "power_out"}
    return topology, pin_types


def test_pwr_flag_allows_converter_output_behind_inductor() -> None:
    topology, pin_types = _buck_topology()
    intent = {"rail": "VCORE", "source_kind": "passive_conversion_output",
              "source_objects": [{"reference": "L1", "pin": "2"}],
              "reason": "Buck SW (power_out) reaches VCORE only through L1."}

    assert validate_power_flag_intent(topology, pin_types, intent, flag_reference="#FLG04") == []


def test_pwr_flag_conversion_rejects_bridge_without_driven_upstream() -> None:
    topology, pin_types = _buck_topology()
    intent = {"rail": "VSW", "source_kind": "passive_conversion_output",
              "source_objects": [{"reference": "Q1", "pin": "3"}],
              "reason": "Switch whose upstream net has no real driver."}

    findings = validate_power_flag_intent(topology, pin_types, intent, flag_reference="#FLG05")

    assert [item["code"] for item in findings] == ["pwr_flag_conversion_upstream_undriven"]
    # KiCad netlists omit the virtual flag, so an upstream rail driven only by its own
    # PWR_FLAG is passed in explicitly.
    topology["nets"].append({"name": "+3V3", "nodes": [{"reference": "Q1", "pin": "2"}]})
    assert validate_power_flag_intent(topology, pin_types, intent, flag_reference="#FLG05",
                                      flagged_rails=["+3V3"]) == []


def test_missing_power_flag_candidate_maps_only_the_undriven_pin_net() -> None:
    from kicad_auto_mcp.sch.power_flag_erc import missing_power_flag_candidates

    topology, pin_types = _buck_topology()
    topology["nets"].append({"name": "BOOT", "nodes": [{"reference": "U1", "pin": "66"}]})
    topology["nets"][1]["nodes"].pop()  # no flag on VCORE yet
    pins = [{"reference": ref, "number": pin, "type": kind, "uuid": f"{ref}-{pin}",
             "mcp_ref": {"kind": "pin", "locator": {"reference": ref, "pin_number": pin}}}
            for (ref, pin), kind in [*pin_types.items(), (("U1", "66"), "bidirectional")]]
    erc = {"report": {"sheets": [{"path": "/", "violations": [{
        "type": "power_pin_not_driven", "severity": "error",
        "description": "Input Power pin not driven by any Output Power pins",
        "items": [{"uuid": "U1-26"}],
    }]}]}}

    candidates = missing_power_flag_candidates(erc, topology, pins, {"symbols": []}, {})

    assert [item["rail"] for item in candidates] == ["VCORE"]
    assert candidates[0]["source_kind"] == "passive_conversion_output"
    assert candidates[0]["candidate_source_objects"] == [
        {"mcp_ref": {"kind": "pin", "locator": {"reference": "L1", "pin_number": "2"}}},
    ]


def test_power_flag_rail_falls_back_to_graph_when_kicad_netlist_omits_virtual_symbol() -> None:
    graph = {
        "symbols": [{"reference": "#FLG01", "lib_id": "power:PWR_FLAG"}],
        "wires": [{"start": [10.16, 10.16], "end": [12.7, 10.16]}],
        "labels": [{"text": "VBUS_USB", "position": [12.7, 10.16]}],
    }
    pins = [{"reference": "#FLG01", "number": "1", "position": [10.16, 10.16]}]

    assert power_flag_rails(graph, pins) == {"#FLG01": "VBUS_USB"}


def test_power_flag_rail_falls_back_to_standard_power_symbol() -> None:
    graph = {
        "symbols": [
            {"reference": "#FLG01", "lib_id": "power:PWR_FLAG"},
            {"reference": "#PWR01", "lib_id": "power:GND"},
        ],
        "wires": [],
        "labels": [],
    }
    pins = [
        {"reference": "#FLG01", "number": "1", "position": [10.16, 10.16]},
        {"reference": "#PWR01", "number": "1", "position": [10.16, 10.16]},
    ]

    assert power_flag_rails(graph, pins) == {"#FLG01": "GND"}


def test_generic_power_symbol_api_refuses_pwr_flag() -> None:
    with pytest.raises(KicadAutoError) as refused:
        add_standard_power_symbol("unused.kicad_sch", "PWR_FLAG", [0, 0])

    assert refused.value.code == "pwr_flag_policy_required"


def test_project_erc_global_ignore_and_exclusions_are_blocking() -> None:
    findings = audit_erc_project_policy({
        "erc_severities": {"pin_not_connected": "ignore", "shorting_items": "error"},
        "erc_exclusions": ["legacy exclusion"],
    })

    assert {item["code"] for item in findings} == {
        "global_erc_rule_ignored", "project_erc_exclusions_forbidden",
    }


def test_pre_erc_graph_checks_detect_named_rail_merge_and_short_capacitor(monkeypatch) -> None:
    graph = {
        "wires": [{"start": [0, 0], "end": [10, 0]}],
        "labels": [{"text": "GND", "position": [0, 0]},
                   {"text": "+3V3", "position": [10, 0]}],
        "symbols": [{"reference": "C1", "lib_id": "Device:C",
                     "mcp_ref": {"kind": "symbol"}}],
    }
    pins = [{"reference": "C1", "number": "1", "position": [2, 0]},
            {"reference": "C1", "number": "2", "position": [8, 0]}]
    monkeypatch.setattr("kicad_auto_mcp.sch.connectivity.read_graph", lambda path: graph)
    monkeypatch.setattr("kicad_auto_mcp.sch.connectivity.list_pin_locations", lambda path: pins)

    result = graph_connectivity_findings(Path("demo.kicad_sch"))

    assert result["counts"] == {
        "multiple_net_names": 1, "rail_merge": 1, "capacitor_pins_same_net": 1,
    }


@pytest.mark.kicad
def test_atomic_patch_rejects_stale_snapshot_and_unstable_targets(tmp_path: Path) -> None:
    schematic = tmp_path / "atomic.kicad_sch"
    create_schematic_file(schematic, "Atomic")

    with pytest.raises(KicadAutoError) as stale:
        apply_atomic_schematic_patch(
            str(schematic), [], "sha256:" + "0" * 64, "request-stale", dry_run=False,
        )
    assert stale.value.code == "stale_snapshot"
    assert schematic.exists()

    snapshot = file_sha256(schematic)
    with pytest.raises(KicadAutoError) as unstable:
        apply_atomic_schematic_patch(
            str(schematic), [{"op": "delete_symbol", "target": {
                "position": [25.4, 25.4],
            }}], snapshot, "request-target", dry_run=True,
        )
    assert unstable.value.code == "stable_target_required"
    assert unstable.value.reason["checks"]["invalid_targets"][0]["op"] == "delete_symbol"

    # A locator is a stable identity, so it clears the target guard and is
    # rejected later by object resolution instead.
    with pytest.raises(ValueError):
        apply_atomic_schematic_patch(
            str(schematic), [{"op": "delete_symbol", "target": {
                "locator": {"reference": "U1"},
            }}], snapshot, "request-locator", dry_run=True,
        )


@pytest.mark.kicad
def test_atomic_patch_returns_snapshot_receipt_request_ids_and_changed_refs(tmp_path: Path) -> None:
    schematic = tmp_path / "atomic-success.kicad_sch"
    create_schematic_file(schematic, "Atomic success")
    before = file_sha256(schematic)

    result = apply_atomic_schematic_patch(
        str(schematic), [{"op": "add_text", "arguments": {
            "text": "reviewed", "position": [25.4, 25.4],
        }}], before, "request-success", dry_run=False,
    )

    assert result["success"] is True
    assert result["request_id"] == "request-success"
    assert result["operation_id"].startswith("op-")
    assert result["snapshot"]["before"] == before
    assert result["snapshot"]["after"] == file_sha256(schematic) != before
    assert result["counts"]["changed_refs"] == 1
    assert result["checks"]["reread_counts"]["texts"] == 1


def test_structured_pin_mcp_refs_are_accepted_for_no_connect_requests() -> None:
    assert _required_pin_key({"mcp_ref": {
        "kind": "pin", "uuid": "pin-uuid", "locator": {"reference": "U1", "pin_number": "7"},
    }}) == ("U1", "7")
    assert _required_pin_key({"reference": "U1", "pin": "7"}) == ("U1", "7")


def test_critical_local_connection_requires_a_wire_or_explicit_waiver(monkeypatch) -> None:
    pins = [
        {"reference": "U1", "number": "1", "position": [0.0, 0.0]},
        {"reference": "R1", "number": "1", "position": [10.0, 0.0]},
    ]
    requirement = [{"id": "boot-rc", "kind": "button_rc", "net": "BOOT",
                    "connectivity_mode": "direct_local_wires",
                    "pins": [{"reference": "U1", "pin_number": "1"},
                             {"mcp_ref": {"kind": "pin", "locator": {"reference": "R1", "pin_number": "1"}}}]}]
    monkeypatch.setattr("kicad_auto_mcp.sch.connectivity.list_pin_locations", lambda path: pins)
    monkeypatch.setattr("kicad_auto_mcp.sch.connectivity.read_graph", lambda path: {"wires": []})

    missing = local_connection_findings(Path("demo.kicad_sch"), requirement)

    assert missing["success"] is False
    assert missing["counts"] == {"critical_local_connection_missing": 1}
    monkeypatch.setattr("kicad_auto_mcp.sch.connectivity.read_graph", lambda path: {
        "wires": [{"start": [0.0, 0.0], "end": [10.0, 0.0]}],
    })
    connected = local_connection_findings(Path("demo.kicad_sch"), requirement)

    assert connected["success"] is True


def test_local_connection_same_named_net_accepts_pin_anchored_labels(monkeypatch) -> None:
    pins = [
        {"reference": "U1", "number": "1", "position": [0.0, 0.0]},
        {"reference": "R1", "number": "1", "position": [10.0, 0.0]},
    ]
    topology = {"nets": [{"name": "BOOT", "nodes": [
        {"reference": "U1", "pin": "1"}, {"reference": "R1", "pin": "1"},
    ]}]}
    requirement = [{
        "id": "boot-labels", "net": "BOOT", "connectivity_mode": "same_named_net",
        "pins": [{"reference": "U1", "pin": "1"}, {"reference": "R1", "pin": "1"}],
    }]
    monkeypatch.setattr("kicad_auto_mcp.sch.connectivity.list_pin_locations", lambda path: pins)
    monkeypatch.setattr("kicad_auto_mcp.sch.connectivity.read_graph", lambda path: {"wires": []})

    result = local_connection_findings(Path("demo.kicad_sch"), requirement, topology)

    assert result["success"] is True


def _wire(start: list[float], end: list[float]) -> dict:
    return {"start": start, "end": end}


@pytest.mark.parametrize(("wires", "junctions", "joined"), [
    # A wire ending on another wire's interior is a T: KiCad joins it.
    ([_wire([0, 0], [10, 0]), _wire([5, 0], [5, 5])], [], True),
    # Wires that merely cross are separate nets until a junction sits on the crossing.
    ([_wire([0, 0], [10, 0]), _wire([5, -5], [5, 5])], [], False),
    ([_wire([0, 0], [10, 0]), _wire([5, -5], [5, 5])], [{"position": [5, 0]}], True),
    # Diagonal wires join points on them exactly like axis-aligned ones.
    ([_wire([0, 0], [4, 4]), _wire([2, 2], [2, 5])], [], True),
])
def test_schematic_wire_groups_follow_kicad_junction_rules(wires, junctions, joined) -> None:
    """Every schematic connectivity check shares these rules; copies once disagreed on T-joins."""
    graph = {"wires": wires, "labels": [], "junctions": junctions, "no_connects": []}
    pins = [{"position": [0, 0]}, {"position": list(wires[1]["end"])}]
    groups = schematic_wire_groups(graph, pins)
    assert groups.connected((0.0, 0.0), tuple(float(v) for v in wires[1]["end"])) is joined
