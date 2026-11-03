from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import jsonschema

from kicad_auto_mcp.pcb.semantic_placement import (
    recover_pcb_placement_semantics,
    validate_pcb_guidance,
    validate_placement_coverage,
)


ROOT = Path(__file__).resolve().parents[2]
REFERENCE = ROOT / "skills" / "sch-semantic-analysis" / "references"
SOURCE_HASH = "sha256:" + "1" * 64
USER_HASH = "sha256:" + "2" * 64
# The circuit the example's signal paths run on: U1.27 -> R1 -> J2.5 (SD_CLK), U1.29 <-> J2.7
# (SD_DAT0, pulled up by R5), and R9 limiting a status LED.
EXAMPLE_NETS = [
    {"name": "SD_CLK_SRC", "pins": ["R1.2", "U1.27"]},
    {"name": "SD_CLK", "pins": ["J2.5", "R1.1"]},
    {"name": "SD_DAT0", "pins": ["J2.7", "R5.1", "U1.29"]},
    {"name": "+3V3", "pins": ["R5.2"]},
    {"name": "STATUS", "pins": ["R9.1", "U1.30"]},
    {"name": "LED_A", "pins": ["D1.1", "R9.2"]},
]
EXAMPLE_INTENT = {"schema_version": "signal_intent.v1", "analysis_id": "sem-example", "interfaces": [{
    "interface_id": "microsd", "host_refs": ["U1"], "device_refs": ["J2"],
    "signals": [
        {"signal": "SD_CLK", "class": "clock", "direction": "unidirectional",
         "driver_side": "host", "match_group": "sdio",
         "series_parts": [{"ref": "R1", "role": "source_termination", "placement": "near_driver"}]},
        {"signal": "SD_DAT0", "class": "data", "direction": "bidirectional",
         "driver_side": "host", "match_group": "sdio", "series_parts": []}],
    "match_groups": [{"group_id": "sdio", "reference_signal": "SD_CLK", "window_mm": 1.27,
                      "evidence_refs": ["example-layout-guide#sdio"]}],
    "evidence_refs": ["prompt#microsd"]}]}
NO_SIGNALS = {"signal_intent": {"schema_version": "signal_intent.v1", "analysis_id": "sem",
                                "interfaces": []},
              "nets": [], "power_nets": set()}


def example_bundle():
    guidance = json.loads((REFERENCE / "examples" / "pcb_guidance.json").read_text())
    object_refs = {"items": []}
    footprints = {"items": []}
    bindings = {}
    for item in guidance["items"]:
        for key in ("binding", "subject", "reference_object"):
            binding = item.get(key)
            if binding:
                bindings[binding["object_ref_id"]] = binding
    for binding in bindings.values():
        object_refs["items"].append({
            "object_ref_id": binding["object_ref_id"], "binding_status": "unique",
            "uuid": binding["symbol_uuid"], "reference": binding["reference"],
        })
        footprints["items"].append({
            "object_ref_id": binding["object_ref_id"], "exact_mpn": binding["exact_mpn"],
            "selected_footprint": binding["footprint_lib_id"], "status": "assigned",
        })
    sources = {"items": [
        {"source_id": "source.example_rf.datasheet", "sha256": SOURCE_HASH},
        {"source_id": "source.user.requirements", "sha256": USER_HASH},
    ]}
    return guidance, object_refs, sources, footprints


def _rows_and_roles():
    """Placed components U1/SW1/SW2 with their role records; U1 carries the onboard antenna."""
    judged = [{"kind": "ai_judgement", "reasoning": "example"}]
    roles = {"schema_version": "component_roles.v1", "analysis_id": "sem-example", "items": [
        {"reference": "U1", "object_ref_id": "object.U1", "role": "module",
         "description": "RF module", "sources": judged, "onboard_antenna": True,
         "antenna_side": "-y"},
        *({"reference": ref, "object_ref_id": f"object.{ref}", "role": "switch",
           "description": "push button", "sources": judged} for ref in ("SW1", "SW2"))]}
    return [{"reference": ref} for ref in ("SW1", "SW2", "U1")], roles


def validate(guidance, objects, sources, footprints):
    rows, roles = _rows_and_roles()
    return validate_pcb_guidance(guidance, objects, sources, footprints, rows, roles,
                                 signal_intent=EXAMPLE_INTENT, nets=EXAMPLE_NETS,
                                 power_nets={"+3V3", "GND"})


def test_ready_guidance_has_complete_datasheet_backed_antenna_contract():
    guidance, objects, sources, footprints = example_bundle()
    schema = json.loads((REFERENCE / "schemas" / "pcb_guidance.v3.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(guidance)
    result = validate(guidance, objects, sources, footprints)
    assert result["errors"] == result["blocking_reasons"] == []


def test_external_antenna_variant_does_not_publish_onboard_antenna_guidance():
    component = {"binding": {"object_ref_id": "object.u1", "symbol_uuid": "uuid-u1",
                             "reference": "U1", "exact_mpn": "GENERIC-MODULE-1U",
                             "footprint_lib_id": "RF:GENERIC_1U", "binding_status": "unique",
                             "variant_status": "exact"}}
    roles = {"schema_version": "component_roles.v1", "analysis_id": "sem-imported", "items": [
        {"reference": "U1", "object_ref_id": "object.U1", "role": "module",
         "description": "module with a U.FL connector", "onboard_antenna": False,
         "sources": [{"kind": "ai_judgement", "reasoning": "the 1U variant has no PCB antenna"}]}]}
    guidance, coverage = recover_pcb_placement_semantics(
        "sem-imported", [component], {"GENERIC-MODULE-1U": {"antenna_type": "external_connector"}},
        {"items": []}, [], roles, ["U1"], signal_declaration={}, **NO_SIGNALS,
    )
    assert not [item for item in guidance["items"] if item["kind"] == "edge_antenna_module"]
    assert guidance["placement_scopes"][0]["status"] == "not_applicable"
    assert coverage["covered_scopes"] == ["pcb_placement.antenna", "pcb_placement.component_roles",
                                          "pcb_placement.signal_paths"]


def test_ambiguous_u1_binding_blocks_every_scope_that_uses_u1():
    guidance, objects, sources, footprints = example_bundle()
    next(item for item in objects["items"] if item["object_ref_id"] == "object.u1")["binding_status"] = "ambiguous"
    for scope in guidance["placement_scopes"]:
        scope["status"] = "blocked"
        scope["gaps"] = ["ambiguous U1"]
    result = validate(guidance, objects, sources, footprints)
    assert set(result["blocked_scopes"]) == {"pcb_placement.antenna", "pcb_placement.controls"}


def test_partial_coverage_cannot_open_antenna_and_origin_does_not_change_recovery():
    validation = {"scope_status": {"pcb_placement.antenna": "blocked"},
                  "blocked_scopes": ["pcb_placement.antenna"]}
    coverage = {"covered_scopes": ["pcb_placement.antenna"], "blocked_scopes": ["pcb_placement.antenna"]}
    assert "incorrectly opens incomplete" in validate_placement_coverage(validation, coverage)[0]



def test_flow_through_guidance_splits_schematic_constraint_from_pcb_deferred_checks():
    evidence = {
        "source_ref": "source.usblc6.datasheet", "source_sha256": SOURCE_HASH,
        "source_page": 6, "confidence": "high", "provenance": "datasheet",
    }
    relation = {
        "guidance_id": "guidance.u2.usb.flow", "kind": "service_proximity",
        "scope": "pcb_placement.external_interfaces", "authority": "must",
        "evidence_refs": [evidence],
        "deferred_pcb_checks": [
            "keep USB D+/D- flow-through direct and short",
            "place U2 adjacent to J1 before any branch",
        ],
        "provider": {
            "object_ref_id": "object.U2", "symbol_uuid": "uuid-u2", "reference": "U2",
            "exact_mpn": "USBLC6-2SC6", "footprint_lib_id": "Package:SOT-23-6",
            "binding_status": "unique", "variant_status": "exact",
        },
        "consumer": {
            "object_ref_id": "object.J1", "symbol_uuid": "uuid-j1", "reference": "J1",
            "exact_mpn": "USB-C", "footprint_lib_id": "Connector:USB-C",
            "binding_status": "unique", "variant_status": "exact",
        },
        "served_pin_or_pad_group": ["USB_D+", "USB_D-"], "strength": "hard",
        "minimum_distance_mm": None, "maximum_distance_mm": 3.0,
    }
    guidance, _ = recover_pcb_placement_semantics(
        "sem-flow", [], {}, {"items": [{"source_id": evidence["source_ref"], "sha256": SOURCE_HASH}]},
        [relation], None, [], signal_declaration={}, **NO_SIGNALS,
    )
    schema = json.loads((REFERENCE / "schemas" / "pcb_guidance.v3.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(guidance)
    item = guidance["items"][0]
    assert item["deferred_pcb_checks"] == ["place U2 adjacent to J1 before any branch"]
    constraint = item["schematic_constraints"][0]
    assert constraint["constraint_id"] == "constraint.u2.usb.flow.flow_through"
    assert constraint["rule_id"] == "schematic.flow_through.same_net"
    assert constraint["authority"] == "must"
    assert set(constraint["object_refs"]) == {"object.U2", "object.J1"}


def test_schematic_constraint_evidence_is_source_bound_and_stale_evidence_blocks_scope():
    guidance, objects, sources, footprints = example_bundle()
    antenna = next(item for item in guidance["items"] if item["kind"] == "edge_antenna_module")
    evidence = deepcopy(antenna["evidence_refs"])
    antenna["schematic_constraints"] = [{
        "constraint_id": "constraint.u1.flow_through",
        "kind": "flow_through", "scope": "schematic.connectivity.flow_through",
        "authority": "must", "rule_id": "schematic.flow_through.same_net",
        "object_refs": ["object.u1"], "evidence_refs": evidence,
        "requirement": "retain separate upstream and downstream nets",
    }]
    result = validate(guidance, objects, sources, footprints)
    assert result["errors"] == result["blocking_reasons"] == []

    sources["items"][0]["current_sha256"] = "sha256:" + "9" * 64
    result = validate(guidance, objects, sources, footprints)
    assert "pcb_placement.antenna" in result["blocked_scopes"]
    assert any("stale evidence hash" in reason for reason in result["blocking_reasons"])


def test_power_tree_evidence_is_checked_before_placement_consumes_guidance():
    guidance, objects, sources, footprints = example_bundle()
    guidance["power_tree"] = {
        "schema_version": "power_tree.v1", "status": "confirmed", "ground_net": "GND",
        "rails": [{
            "rail_id": "rail.sensor", "net": "+3V3_SENSOR", "nominal_voltage": 3.3,
            "direction": "sink", "source_pins": [],
            "sink_pins": [{"reference": "S1", "pin": "1", "role": "power_in"}],
            "decoupling": [], "evidence_refs": ["source.missing"],
        }], "forbidden_bridges": [],
    }
    result = validate(guidance, objects, sources, footprints)
    assert any("unresolved power_tree source ref" in reason
               for reason in result["blocking_reasons"])
