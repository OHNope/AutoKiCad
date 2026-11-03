from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from kicad_auto_mcp.pcb.pcb_semantic_constraints import compile_semantic_placement_constraints


def _graph() -> dict:
    footprints = [
        {"object_id": "footprint:u1", "reference": "U1"},
        {"object_id": "footprint:c4", "reference": "C4"},
        {"object_id": "footprint:c5", "reference": "C5"},
        {"object_id": "footprint:sw1", "reference": "SW1"},
    ]
    pads = [
        {"object_id": "pad:u1-nc", "footprint_id": "footprint:u1", "number": "1", "net": 0},
        {"object_id": "pad:u1-3v3", "footprint_id": "footprint:u1", "number": "2",
         "net": 1, "net_name": "+3.3V"},
        {"object_id": "pad:u1-en", "footprint_id": "footprint:u1", "number": "3",
         "net": 2, "net_name": "EN"},
        {"object_id": "pad:c4-3v3", "footprint_id": "footprint:c4", "number": "1",
         "net": 1, "net_name": "/+3.3V"},
        {"object_id": "pad:c5-3v3", "footprint_id": "footprint:c5", "number": "1",
         "net": 1, "net_name": "+3.3V"},
        {"object_id": "pad:sw1-en", "footprint_id": "footprint:sw1", "number": "1",
         "net": 2, "net_name": "EN"},
    ]
    return {"objects": {"footprints": footprints, "pads": pads,
                          "nets": [{"code": 1, "name": "+3.3V"},
                                   {"code": 2, "name": "EN"}]}}


def _bindings() -> dict:
    return {"items": [
        {"object_ref_id": "object.u1", "reference": "U1"},
        {"object_ref_id": "object.c4", "reference": "C4"},
        {"object_ref_id": "object.c5", "reference": "C5"},
        {"object_ref_id": "object.sw1", "reference": "SW1"},
    ]}


def test_semantic_services_compile_to_functional_and_pad_constraints() -> None:
    result = compile_semantic_placement_constraints(
        _graph(),
        {"items": [{
            "block_id": "mcu-system", "kind": "mcu_minimum_system",
            "member_object_refs": ["object.u1", "object.c4", "object.c5", "object.sw1"],
            "anchor_object_ref": "object.u1",
            "service_relations": [
                {"relation_id": "decoupling", "kind": "decoupling_service",
                 "provider_object_refs": ["object.c4", "object.c5"],
                 "served_object_ref": "object.u1", "rail": "+3.3V"},
                {"relation_id": "reset", "kind": "reset_service",
                 "provider_object_refs": ["object.sw1"], "served_object_ref": "object.u1",
                 "net": "EN"},
            ],
        }]},
        object_refs=_bindings(),
    )

    assert not result["diagnostics"]
    assert result["manifest_item_count"] == 1
    constraints = result["constraints"]
    assert any(item["kind"] == "functional_block" and
               set(item["members"]) == {"footprint:u1", "footprint:c4", "footprint:c5", "footprint:sw1"}
               for item in constraints)
    block = next(item for item in constraints if item["kind"] == "functional_block")
    assert block["anchor_object_id"] == "footprint:u1"
    services = [item for item in constraints if item["kind"] == "relative_placement"
                and item["relation"] == "served_pad_proximity"]
    assert any(item["source_pad_group"] == ["1"] and item["served_pad_group"] == ["2"]
               for item in services)
    assert any(item["source_pad_group"] == ["1"] and item["served_pad_group"] == ["3"]
               for item in services)


def _gnd_only_graph() -> tuple[dict, dict]:
    graph = {"objects": {
        "footprints": [
            {"object_id": "footprint:u1", "reference": "U1"},
            {"object_id": "footprint:sw1", "reference": "SW1"},
        ],
        "pads": [
            {"object_id": "pad:u1-gnd", "footprint_id": "footprint:u1", "number": "1",
             "net": 1, "net_name": "GND"},
            {"object_id": "pad:sw1-gnd", "footprint_id": "footprint:sw1", "number": "1",
             "net": 1, "net_name": "GND"},
        ],
        "nets": [{"code": 1, "name": "GND"}],
    }}
    bindings = {"items": [
        {"object_ref_id": "object.u1", "reference": "U1"},
        {"object_ref_id": "object.sw1", "reference": "SW1"},
    ]}
    return graph, bindings


@pytest.mark.parametrize("net", [None, "GND"])
def test_unspecified_gnd_service_is_not_compiled_as_local_geometry(net: str | None) -> None:
    graph, bindings = _gnd_only_graph()
    relation = {
        "relation_id": "gnd-service", "kind": "control_service",
        "provider_object_refs": ["object.sw1"], "served_object_ref": "object.u1",
    }
    if net is not None:
        relation["net"] = net
    result = compile_semantic_placement_constraints(
        graph,
        {"items": [{
            "block_id": "gnd-only", "kind": "control",
            "member_object_refs": ["object.u1", "object.sw1"],
            "service_relations": [relation],
        }]},
        object_refs=bindings,
    )

    services = [item for item in result["constraints"]
                if item.get("constraint_id") == "semantic.gnd-service"]
    if net is None:
        assert services == []
        return
    # An explicit net opts the GND service in as a pad-proximity constraint.
    assert services[0]["relation"] == "served_pad_proximity"
    assert services[0]["source_pad_group"] == ["1"]
    assert services[0]["served_pad_group"] == ["1"]


def test_empty_semantic_handoff_infers_soft_graph_service_constraints() -> None:
    result = compile_semantic_placement_constraints(_graph())

    assert result["diagnostics"] == []
    assert result["inferred_constraint_count"] == 1
    services = [item for item in result["constraints"]
                if item.get("relation") == "served_pad_proximity"]
    assert {item["source_object_id"] for item in services} == {"footprint:sw1"}
    assert all(item["strength"] == "soft" and item["max_distance_mm"] == 4.0
               for item in services)


def test_exact_antenna_guidance_compiles_separate_body_and_keepout() -> None:
    polygon = [[{"x_mm": -9.0, "y_mm": -6.0}, {"x_mm": 9.0, "y_mm": -6.0},
                {"x_mm": 9.0, "y_mm": 13.0}, {"x_mm": -9.0, "y_mm": 13.0}]]
    keepout = [[{"x_mm": -24.0, "y_mm": -27.75}, {"x_mm": 24.0, "y_mm": -27.75},
                {"x_mm": 24.0, "y_mm": -6.75}, {"x_mm": -24.0, "y_mm": -6.75}]]
    guidance = {"items": [
        {"guidance_id": "u1-antenna", "kind": "edge_antenna_module",
         "binding": {"object_ref_id": "object.u1", "reference": "U1"},
         "preferred_board_edge": "top", "allowed_rotations_deg": [0],
         "anchor_feature": {"type": "local_line", "axis": "y", "offset_mm": -6.75},
         "body_inside_board": True, "pads_inside_board": True,
         "evidence_refs": [{"source_ref": "datasheet:p1"}]},
        {"guidance_id": "u1-body", "kind": "envelope",
         "binding": {"object_ref_id": "object.u1", "reference": "U1"},
         "role": "physical", "geometry": {"polygons": polygon}},
        {"guidance_id": "u1-keepout", "kind": "envelope",
         "binding": {"object_ref_id": "object.u1", "reference": "U1"},
         "role": "keepout", "geometry": {"polygons": keepout}},
    ]}

    result = compile_semantic_placement_constraints(
        _graph(), pcb_guidance=guidance, object_refs=_bindings(),
    )

    assert not result["diagnostics"]
    anchor = next(item for item in result["constraints"]
                  if item["kind"] == "antenna_edge_anchor")
    assert anchor["body_envelope"]["geometry"]["polygons"] == polygon
    assert anchor["antenna_keepout"]["geometry"]["polygons"] == keepout
    assert anchor["antenna_region"] == anchor["antenna_keepout"]
    schema = json.loads((Path(__file__).parents[2] /
                         "docs/contracts/pcb-generation/schemas/placement_constraints.v1.schema.json"
                         ).read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(result)


def test_unresolved_semantic_binding_is_reported_instead_of_dropped() -> None:
    result = compile_semantic_placement_constraints(
        _graph(),
        {"items": [{
            "block_id": "missing", "kind": "functional_block",
            "member_object_refs": ["object.u1", "object.not_on_board"],
        }]},
        object_refs=_bindings(),
    )

    assert result["constraints"] == []
    assert any(item["reason"] == "footprint_binding_unresolved"
               for item in result["diagnostics"])


def test_object_ids_resolve_only_through_their_bindings() -> None:
    # After re-annotation object.c4 is bound to C5; its spelling must never win, and an
    # unbound id is unresolved even when its name looks like a reference on the board.
    bindings = {"items": [
        {"object_ref_id": "object.u1", "reference": "U1"},
        {"object_ref_id": "object.c4", "reference": "C5"},
    ]}
    result = compile_semantic_placement_constraints(
        _graph(),
        {"items": [{
            "block_id": "decoupling", "kind": "functional_block",
            "member_object_refs": ["object.u1", "object.c4"],
            "anchor_object_ref": "object.u1",
        }, {
            "block_id": "reset", "kind": "functional_block",
            "member_object_refs": ["object.u1", "object.sw1"],
        }]},
        object_refs=bindings,
    )

    block = next(item for item in result["constraints"] if item["kind"] == "functional_block")
    assert set(block["members"]) == {"footprint:u1", "footprint:c5"}
    assert [item["object_ref"] for item in result["diagnostics"]
            if item["reason"] == "footprint_binding_unresolved"] == ["object.sw1"]


def _decoupling_twice(block_relation_extra: dict) -> dict:
    """derive-blocks shape: one manifest relation also attached to its block's service_relations."""
    return {"items": [
        {"block_id": "block.u1", "kind": "mcu", "anchor_object_ref": "object.u1",
         "member_object_refs": ["object.u1", "object.c4"],
         "relation_refs": ["relation.decouple.c4"],
         "service_relations": [{
             "relation_id": "relation.decouple.c4", "kind": "decoupling_service",
             "provider_object_refs": ["object.c4"], "served_object_ref": "object.u1",
             "rail": "+3.3V", **block_relation_extra}]},
        {"relation_id": "relation.decouple.c4", "kind": "decoupling_service",
         "provider": {"component_ref": "object.c4"}, "consumer": {"component_ref": "object.u1"},
         "rail": "+3.3V", "confidence": "medium",
         "evidence_refs": ["source.datasheet.u1"]},
    ]}


def test_relation_compiled_from_block_and_manifest_merges_into_one_constraint() -> None:
    result = compile_semantic_placement_constraints(
        _graph(), _decoupling_twice({}), object_refs=_bindings())

    assert result["diagnostics"] == []
    merged = [item for item in result["constraints"]
              if item["constraint_id"] == "semantic.relation.decouple.c4"]
    assert len(merged) == 1
    # The block copy has no confidence (20.0); the manifest copy is medium (15.0).
    assert merged[0]["weight"] == 20.0
    owners = {ref["semantic_owner"] for ref in merged[0]["evidence_refs"]}
    assert owners == {"semantic_manifest:block.u1:service:0:0",
                      "semantic_manifest:relation.decouple.c4"}
    assert {"source_ref": "source.datasheet.u1",
            "semantic_owner": "semantic_manifest:relation.decouple.c4"} in merged[0]["evidence_refs"]


def test_same_constraint_id_with_different_geometry_stays_critical() -> None:
    result = compile_semantic_placement_constraints(
        _graph(), _decoupling_twice({"maximum_distance_mm": 2.0}), object_refs=_bindings())

    [diagnostic] = result["diagnostics"]
    assert diagnostic["reason"] == "duplicate_constraint_id"
    assert diagnostic["constraint_id"] == "semantic.relation.decouple.c4"
    assert diagnostic["conflicting_fields"] == ["max_distance_mm", "target_distance_mm"]


def test_subfunction_inherits_its_parent_anchor_without_listing_it() -> None:
    # rec6 run: derive-blocks publishes a subfunction's anchor (the parent's) outside its members.
    result = compile_semantic_placement_constraints(
        _graph(),
        {"items": [{
            "block_id": "block.u1.decoupling", "kind": "decoupling", "block_level": "subfunction",
            "parent_block_id": "block.u1", "anchor_object_ref": "object.u1",
            "member_object_refs": ["object.c4", "object.c5"],
        }]},
        object_refs=_bindings(),
    )

    assert not [item for item in result["diagnostics"]
                if item["reason"] == "functional_block_anchor_not_member"]
    block = next(item for item in result["constraints"] if item["kind"] == "functional_block")
    assert set(block["members"]) == {"footprint:c4", "footprint:c5"}


def test_declared_series_part_is_pulled_only_toward_its_placement_end() -> None:
    # U1.27 -> R1 -> J2.5: without the declaration the netlist inference pulls R1 toward both
    # multi-pad neighbours.
    pads = [("u1", "27", 1, "SD_CLK_SRC"), ("u1", "29", 3, "SD_DAT0"), ("u1", "30", 4, "STATUS"),
            ("j2", "5", 2, "SD_CLK"), ("j2", "7", 3, "SD_DAT0"), ("j2", "8", 5, "SD_CD"),
            ("r1", "1", 2, "SD_CLK"), ("r1", "2", 1, "SD_CLK_SRC")]
    graph = {"objects": {
        "footprints": [{"object_id": f"footprint:{ref}", "reference": ref.upper()}
                       for ref in ("u1", "j2", "r1")],
        "pads": [{"object_id": f"pad:{ref}-{number}", "footprint_id": f"footprint:{ref}",
                  "number": number, "net": net, "net_name": name}
                 for ref, number, net, name in pads],
        "nets": [{"code": net, "name": name} for _, _, net, name in pads]}}
    guidance = {"signal_paths": [{
        "path_id": "sd_clk", "class": "clock", "direction": "unidirectional", "driver": "U1.27",
        "receivers": ["J2.5"], "branches": [], "evidence_refs": ["prompt#microsd"],
        "series_elements": [{"ref": "R1", "driver_side_pin": "2", "role": "source_termination",
                             "placement": "near_driver"}]}]}

    result = compile_semantic_placement_constraints(graph, pcb_guidance=guidance)

    pulls = [item for item in result["constraints"]
             if item.get("source_object_id") == "footprint:r1"]
    assert [(item["relation"], item["target_object_id"], item["strength"],
             item["served_pad_group"], item["source_pad_group"]) for item in pulls] == [
        ("served_pad_proximity", "footprint:u1", "soft", ["27"], ["2"])]
