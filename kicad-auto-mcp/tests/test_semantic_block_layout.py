import json
from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.core.cli import generate_netlist
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.presentation import _symbol_boxes
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.sch.semantic_block_layout import semantic_block_layout_plan
from kicad_auto_mcp.core.hash_utils import file_sha256


def _sha256(path: Path) -> str:
    return file_sha256(path)


def _pin(path: Path, reference: str, number: str) -> list[float]:
    return next(
        item["position"] for item in list_pin_locations(path)
        if item["reference"] == reference and item["number"] == number
    )


def _fixture(tmp_path: Path) -> tuple[Path, Path]:
    schematic = tmp_path / "semantic-layout.kicad_sch"
    create_schematic_file(schematic, "Semantic layout")
    apply_operations(schematic, [
        {"op": "add_symbol", "arguments": {
            "lib_id": "Device:R", "reference": reference, "position": position,
            "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
            "properties": {}, "unit": 1, "angle": 0,
        }}
        for reference, position in (
            ("R1", [50.8, 50.8]),
            ("R2", [50.8, 63.5]),
            ("R3", [101.6, 50.8]),
        )
    ], dry_run=False)
    apply_operations(schematic, [
        {"op": "add_label", "arguments": {
            "text": "LOCAL_A", "position": _pin(schematic, "R1", "2"),
        }},
        {"op": "add_label", "arguments": {
            "text": "LOCAL_A", "position": _pin(schematic, "R2", "1"),
        }},
        {"op": "add_label", "arguments": {
            "text": "USB_D+", "position": _pin(schematic, "R2", "2"),
            "label_type": "global_label",
        }},
        {"op": "add_label", "arguments": {
            "text": "USB_D+", "position": _pin(schematic, "R3", "1"),
            "label_type": "global_label",
        }},
        {"op": "add_no_connect", "arguments": {"position": _pin(schematic, "R1", "1")}},
        {"op": "add_no_connect", "arguments": {"position": _pin(schematic, "R3", "2")}},
    ], dry_run=False)

    graph = read_graph(schematic)
    by_reference = {item["reference"]: item for item in graph["symbols"]}
    semantic_root = tmp_path / "sem"
    semantic_root.mkdir()
    manifest = {
        "schema_version": "semantic_manifest.v1",
        "analysis_id": "sem-layout",
        "items": [
            {
                "block_id": "block.local",
                "kind": "reset_boot",
                "member_object_refs": ["object.r1", "object.r2"],
                "rigid_scope": {
                    "schema_version": "rigid_block_scope.v1",
                    "movable_symbols": [
                        {
                            "object_ref_id": f"object.{reference.lower()}",
                            "uuid": by_reference[reference]["uuid"],
                            "mcp_ref": by_reference[reference]["mcp_ref"],
                        }
                        for reference in ("R1", "R2")
                    ],
                    "owned_wires": [], "owned_labels": [], "owned_junctions": [],
                    "owned_no_connects": [], "owned_texts": [],
                    "boundary_ports": [],
                    "boundary_nets": [{"name": "USB_D+"}],
                    "provenance": {"provider": "test"},
                },
                "confidence": "high",
                "anchor_object_ref": "object.r1",
                "anchor_kind": "user_confirmed",
                "parent_block_id": None,
                "block_level": "top_level",
                "service_relations": [],
            },
            {
                "block_id": "block.remote",
                "kind": "reset_boot",
                "member_object_refs": ["object.r3"],
                "rigid_scope": {
                    "schema_version": "rigid_block_scope.v1",
                    "movable_symbols": [{
                        "object_ref_id": "object.r3",
                        "uuid": by_reference["R3"]["uuid"],
                        "mcp_ref": by_reference["R3"]["mcp_ref"],
                    }],
                    "owned_wires": [], "owned_labels": [], "owned_junctions": [],
                    "owned_no_connects": [], "owned_texts": [],
                    "boundary_ports": [],
                    "boundary_nets": [{"name": "USB_D+"}],
                    "provenance": {"provider": "test"},
                },
                "confidence": "high",
                "anchor_object_ref": "object.r3",
                "anchor_kind": "user_confirmed",
                "parent_block_id": None,
                "block_level": "top_level",
                "service_relations": [],
            },
        ],
    }
    manifest_path = semantic_root / "semantic_manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    object_refs_path = semantic_root / "object_refs.json"
    object_refs_path.write_text(json.dumps({
        "schema_version": "semantic_object_refs.v1",
        "analysis_id": "sem-layout",
        "items": [
            {
                "object_ref_id": f"object.{reference.lower()}",
                "binding_status": "unique",
                "uuid": by_reference[reference]["uuid"],
                "reference": reference,
                "mcp_ref": by_reference[reference]["mcp_ref"],
            }
            for reference in ("R1", "R2", "R3")
        ],
    }), encoding="utf-8")
    handoff = semantic_root / "handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "analysis_id": "sem-layout",
        "state": "ready",
        "project": {
            "schematic_path": schematic.name,
            "schematic_sha256": _sha256(schematic),
            "topology_fingerprint": generate_netlist(schematic)["topology_fingerprint"],
        },
        "artifacts": [
            {
                "kind": "semantic_manifest", "path": manifest_path.name,
                "sha256": _sha256(manifest_path),
                "schema_version": "semantic_manifest.v1",
            },
            {
                "kind": "object_refs", "path": object_refs_path.name,
                "sha256": _sha256(object_refs_path),
                "schema_version": "semantic_object_refs.v1",
            },
        ],
    }), encoding="utf-8")
    return schematic, handoff


@pytest.mark.kicad
def test_semantic_layout_routes_only_repeated_wholly_local_labels(tmp_path: Path) -> None:
    schematic, handoff = _fixture(tmp_path)
    before_topology = generate_netlist(schematic)["topology_fingerprint"]
    before_boundary = sorted(
        (item["text"], item["position"]) for item in read_graph(schematic)["labels"]
        if item["text"] == "USB_D+"
    )

    plan = semantic_block_layout_plan(schematic, handoff)

    assert plan["policy"]["allow_rotation"] is True
    local = next(item for item in plan["blocks"] if item["block_id"] == "block.local")
    assert local["local_nets"] == ["LOCAL_A"]
    assert local["status"] == "compiled"
    assert any(
        item["net"] == "USB_D+" and item["reason"] == "boundary_or_cross_block"
        for item in plan["preserved_nets"]
    )
    assert {operation["op"] for operation in plan["operations"]}.issuperset({
        "delete_label", "transform_symbol", "add_wire",
    })

    apply_operations(schematic, plan["operations"], dry_run=False)

    assert generate_netlist(schematic)["topology_fingerprint"] == before_topology
    after_boundary = sorted(
        (item["text"], item["position"]) for item in read_graph(schematic)["labels"]
        if item["text"] == "USB_D+"
    )
    assert after_boundary == before_boundary
    boxes = {item["reference"]: item["box"] for item in _symbol_boxes(schematic)}
    first, second = boxes["R1"], boxes["R2"]
    assert (
        first[2] <= second[0] or second[2] <= first[0]
        or first[3] <= second[1] or second[3] <= first[1]
    )


@pytest.mark.kicad
def test_reconstruct_only_keeps_symbols_fixed(tmp_path: Path) -> None:
    schematic, handoff = _fixture(tmp_path)

    plan = semantic_block_layout_plan(schematic, handoff, reconstruct_only=True)

    assert plan["policy"]["reconstruct_only"] is True
    assert plan["policy"]["moves_symbols"] is False
    assert "transform_symbol" not in {item["op"] for item in plan["operations"]}
    assert {item["op"] for item in plan["operations"]}.issuperset({
        "delete_label", "add_wire", "add_label",
    })


@pytest.mark.kicad
def test_semantic_layout_is_deterministic_and_block_selectable(tmp_path: Path) -> None:
    schematic, handoff = _fixture(tmp_path)

    first = semantic_block_layout_plan(
        schematic, handoff, block_ids=["block.local"],
    )
    second = semantic_block_layout_plan(
        schematic, handoff, block_ids=["block.local"],
    )

    assert first == second
    assert [item["block_id"] for item in first["blocks"]] == ["block.local"]

    manifest = handoff.parent / "semantic_manifest.json"
    manifest.write_text(manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="semantic_manifest artifact hash mismatch"):
        semantic_block_layout_plan(schematic, handoff, block_ids=["block.local"])
