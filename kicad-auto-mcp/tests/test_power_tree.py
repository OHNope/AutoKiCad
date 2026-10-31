from __future__ import annotations

import json
from pathlib import Path

import jsonschema

from kicad_auto_mcp.sch.power_tree import validate_power_tree
from kicad_auto_mcp.sch.connectivity import validate_contract


ROOT = Path(__file__).resolve().parents[2]


def _tree() -> dict:
    return {
        "schema_version": "power_tree.v1",
        "status": "confirmed",
        "ground_net": "GND",
        "rails": [
            {
                "rail_id": "rail.sensor_3v3",
                "net": "+3V3_SENSOR",
                "nominal_voltage": 3.3,
                "direction": "mixed",
                "source_pins": [{"reference": "U1", "pin": "2", "role": "power_out"}],
                "sink_pins": [{"reference": "LPS1", "pin": "1", "role": "power_in"}],
                "decoupling": [{"reference": "C5", "power_pin": "1", "ground_pin": "2"}],
                "evidence_refs": ["source.lps25hb.module"],
            },
            {
                "rail_id": "rail.mcu_3v3",
                "net": "+3V3_MCU",
                "nominal_voltage": 3.3,
                "direction": "mixed",
                "source_pins": [{"reference": "U1", "pin": "3", "role": "power_out"}],
                "sink_pins": [{"reference": "MCU1", "pin": "1", "role": "power_in"}],
                "decoupling": [{"reference": "C6", "power_pin": "1", "ground_pin": "2"}],
                "evidence_refs": ["source.mcu.module"],
            },
        ],
        "forbidden_bridges": [{
            "from_rail_id": "rail.sensor_3v3",
            "to_rail_id": "rail.mcu_3v3",
            "reason": "same nominal voltage does not imply one supply domain",
            "evidence_refs": ["user.confirmed.rail_domains"],
        }],
    }


def _topology() -> dict:
    return {"nets": [
        {"name": "+3V3_SENSOR", "nodes": [
            {"reference": "U1", "pin": "2"}, {"reference": "LPS1", "pin": "1"},
            {"reference": "C5", "pin": "1"},
        ]},
        {"name": "+3V3_MCU", "nodes": [
            {"reference": "U1", "pin": "3"}, {"reference": "MCU1", "pin": "1"},
            {"reference": "C6", "pin": "1"},
        ]},
        {"name": "GND", "nodes": [
            {"reference": "C5", "pin": "2"}, {"reference": "C6", "pin": "2"},
        ]},
    ]}


def test_power_tree_schema_and_topology_accept_independent_same_voltage_rails() -> None:
    schema = json.loads((ROOT / "docs/contracts/pcb-generation/schemas/power_tree.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(_tree())
    assert validate_power_tree(
        _tree(), topology=_topology(),
        pin_types={("U1", "2"): "power_out", ("U1", "3"): "power_out",
                   ("LPS1", "1"): "power_in", ("MCU1", "1"): "power_in"},
    ) == []


def test_power_tree_rejects_merged_nets_and_wrong_output_direction() -> None:
    tree = _tree()
    tree["rails"][1]["net"] = "+3V3_SENSOR"
    findings = validate_power_tree(tree)
    assert any(item["code"] == "power_tree_duplicate_net" for item in findings)

    tree = _tree()
    tree["rails"][0]["source_pins"][0] = {
        "reference": "LPS1", "pin": "1", "role": "power_out",
    }
    findings = validate_power_tree(
        tree, topology=_topology(), pin_types={("LPS1", "1"): "bidirectional"},
    )
    assert any(item["code"] == "power_tree_source_pin_type_mismatch" for item in findings)


def test_connectivity_gate_consumes_power_tree_and_fails_on_merged_domains() -> None:
    manifest = {
        "schema_version": "connectivity_contract.v1",
        "ground_net": "GND",
        "power_rails": ["+3V3_SENSOR", "+3V3_MCU"],
        "functional_blocks": [], "required_block_kinds": [], "devices": [],
        "decoupling_capacitors": [], "required_pins": [], "power_flags": [],
        "power_tree": _tree(),
    }
    result = validate_contract(
        _topology(), manifest,
        pin_types={("U1", "2"): "power_out", ("U1", "3"): "power_out",
                   ("LPS1", "1"): "power_in", ("MCU1", "1"): "power_in"},
    )
    assert result["success"] is True

    manifest["power_tree"]["rails"][1]["net"] = "+3V3_SENSOR"
    result = validate_contract(_topology(), manifest)
    assert result["success"] is False
    assert result["counts"]["power_tree_duplicate_net"] == 1


def test_power_tree_requires_explicit_policy_for_multiple_output_drivers() -> None:
    tree = _tree()
    tree["rails"][0]["source_pins"].append(
        {"reference": "LPS1", "pin": "1", "role": "power_out"}
    )
    findings = validate_power_tree(tree)
    assert any(item["code"] == "power_tree_multiple_sources" for item in findings)
