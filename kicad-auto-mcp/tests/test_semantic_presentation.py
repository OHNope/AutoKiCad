import pytest
import json
from pathlib import Path

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.block_geometry import resolve_rigid_block_scope
from kicad_auto_mcp.sch.blocks import scoped_block_operations
from pydantic import TypeAdapter

from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.runtime.mcp_responses import _project_model_response
from kicad_auto_mcp.sch.object_aliases import (
    presentation_operations_need_alias_resolution,
    resolve_presentation_operations,
)
from kicad_auto_mcp.sch.presentation_contracts import PresentationOperation
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.tools.presentation_tools import _compile_semantic_presentation_transaction
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.sch.semantic_presentation import (
    compile_semantic_presentation_contract,
    validate_semantic_presentation_coverage,
)
from kicad_auto_mcp.core.hash_utils import file_sha256


def _handoff(root: Path, members: list[str], rigid_scope: dict | None = None,
             subfunction: bool = False) -> Path:
    manifest = root / "semantic_manifest.json"
    blocks = [{
        "kind": "mcu_minimum_system", "block_id": "block.usb",
        "member_object_refs": [f"object.{member.lower()}" for member in members],
        "anchor_object_ref": f"object.{members[0].lower()}", "anchor_kind": "user_confirmed",
        "user_confirmed": {"reason": "presentation fixture"}, "parent_block_id": None,
        "block_level": "top_level", "service_relations": [],
        **({"rigid_scope": rigid_scope} if rigid_scope else {}),
    }]
    if subfunction:
        blocks.append({
            "kind": "reset_boot", "block_id": "block.usb.boot_reset",
            "member_object_refs": [f"object.{members[-1].lower()}"],
            "anchor_object_ref": f"object.{members[0].lower()}", "anchor_kind": "user_confirmed",
            "user_confirmed": {"reason": "presentation fixture"}, "parent_block_id": "block.usb",
            "block_level": "subfunction", "service_relations": [{"kind": "strap_service"}],
        })
    manifest.write_text(json.dumps({"schema_version": "semantic_manifest.v1", "items": blocks}), encoding="utf-8")
    handoff = root / "handoff.json"
    handoff.write_text(json.dumps({"schema_version": "sch_semantic_analysis_handoff.v1", "artifacts": [{
        "kind": "semantic_manifest", "path": manifest.name, "sha256": file_sha256(manifest),
    }]}), encoding="utf-8")
    return handoff


def _schematic(path: Path) -> None:
    create_schematic_file(path, "Semantic presentation")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {},
        "unit": 1, "angle": 0,
    }}], dry_run=False)


def _add_resistor(path: Path, reference: str, x: float) -> None:
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": [x, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {},
        "unit": 1, "angle": 0,
    }}], dry_run=False)


@pytest.mark.kicad
def test_functional_block_without_presentation_is_a_release_blocker(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)

    coverage = validate_semantic_presentation_coverage(schematic, _handoff(tmp_path, ["R1"]))

    assert coverage["presentation_ok"] is False
    assert coverage["findings"][0]["code"] == "semantic_block_presentation_missing"
    assert coverage["block_coverage"][0]["status"] == "missing"


@pytest.mark.kicad
def test_title_only_block_returns_uuid_bound_coverage_receipt(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    operations = scoped_block_operations(schematic, "block.usb", "USB", ["R1"],
                                          style="title_only")["operations"]
    apply_operations(schematic, operations, dry_run=False)

    coverage = validate_semantic_presentation_coverage(schematic, _handoff(tmp_path, ["R1"]))

    assert coverage["presentation_ok"] is True
    block = coverage["block_coverage"][0]
    assert block["mode"] == "title_only"
    assert block["objects"]["group"]
    assert len(block["objects"]["titles"]) == 1


@pytest.mark.kicad
def test_rigid_handoff_and_native_group_report_exact_uuid_coverage(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    pin = next(item["position"] for item in list_pin_locations(schematic)
               if item["reference"] == "R1" and item["number"] == "1")
    apply_operations(schematic, [{"op": "add_label", "arguments": {
        "text": "BOUNDARY", "position": pin, "label_type": "global_label",
    }}], dry_run=False)
    scope = resolve_rigid_block_scope(schematic, ["R1"], block_id="block.usb")
    apply_operations(schematic, scoped_block_operations(
        schematic, "block.usb", "USB", ["R1"], style="group_only",
    )["operations"], dry_run=False)
    coverage = validate_semantic_presentation_coverage(schematic, _handoff(tmp_path, ["R1"], scope))
    assert coverage["presentation_ok"] is True
    assert coverage["block_coverage"][0]["coverage_mismatch"] == {"missing": [], "unowned": []}

    graph = read_graph(schematic)
    group = next(item for item in graph["groups"] if item["name"] == "block.usb")
    apply_operations(schematic, [{"op": "replace_group_members", "target": {"uuid": group["uuid"]},
                                  "arguments": {"expected_members": group["members"],
                                                "members": [graph["symbols"][0]["uuid"]]}}],
                     dry_run=False)
    mismatch = validate_semantic_presentation_coverage(schematic, _handoff(tmp_path, ["R1"], scope))
    assert mismatch["presentation_ok"] is False
    assert mismatch["block_coverage"][0]["coverage_mismatch"]["missing"]


@pytest.mark.kicad
def test_subfunction_is_covered_by_its_parent_group_without_a_peer_frame(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    _add_resistor(schematic, "R2", 76.2)
    apply_operations(schematic, scoped_block_operations(
        schematic, "block.usb", "USB", ["R1", "R2"], style="frame",
    )["operations"], dry_run=False)

    coverage = validate_semantic_presentation_coverage(
        schematic, _handoff(tmp_path, ["R1", "R2"], subfunction=True),
    )

    assert coverage["presentation_ok"] is True
    child = next(item for item in coverage["block_coverage"] if item["block_id"] == "block.usb.boot_reset")
    assert child["mode"] == "subfunction"
    assert child["parent_block_id"] == "block.usb"
    assert child["objects"]["parent_group"]
    assert coverage["required_block_count"] == 1
    assert coverage["covered_block_count"] == 1


@pytest.mark.kicad
def test_subfunction_wired_to_its_parent_anchor_is_not_a_boundary_conflict(
        tmp_path: Path) -> None:
    # 2026-10-20: coverage re-resolved a subfunction scope without its parent and called the
    # direct wire to the anchor a boundary conflict, although derive-blocks had accepted it.
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    _add_resistor(schematic, "R2", 76.2)
    pins = {(item["reference"], item["number"]): item["position"]
            for item in list_pin_locations(schematic)}
    apply_operations(schematic, [{"op": "add_wire", "arguments": {
        "start": pins[("R1", "2")], "end": pins[("R2", "1")]}}], dry_run=False)
    scope = resolve_rigid_block_scope(schematic, ["R1", "R2"], block_id="block.usb")
    apply_operations(schematic, scoped_block_operations(
        schematic, "block.usb", "USB", ["R1", "R2"], style="frame",
    )["operations"], dry_run=False)

    coverage = validate_semantic_presentation_coverage(
        schematic, _handoff(tmp_path, ["R1", "R2"], scope, subfunction=True))

    assert coverage["presentation_ok"] is True, coverage["findings"]


@pytest.mark.kicad
def test_three_domain_typed_top_level_blocks_are_all_required(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    _add_resistor(schematic, "R2", 76.2)
    _add_resistor(schematic, "R3", 101.6)
    blocks = [
        ("block.power", "power_regulator", "R1"),
        ("block.mcu", "mcu_minimum_system", "R2"),
        ("block.usb", "usb_c_sink_native_usb", "R3"),
    ]
    for block_id, _, reference in blocks:
        apply_operations(schematic, scoped_block_operations(
            schematic, block_id, block_id, [reference], style="group_only",
        )["operations"], dry_run=False)
    handoff = _handoff(tmp_path, ["R1"])
    manifest_path = tmp_path / "semantic_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["items"] = []
    for block_id, kind, reference in blocks:
        manifest["items"].append({
            "kind": kind,
            "block_id": block_id,
            "member_object_refs": [f"object.{reference.lower()}"],
            "rigid_scope": resolve_rigid_block_scope(
                schematic, [reference], block_id=block_id,
            ),
            "anchor_object_ref": f"object.{reference.lower()}",
            "anchor_kind": "user_confirmed",
            "user_confirmed": {"reason": "presentation fixture"},
            "parent_block_id": None,
            "block_level": "top_level",
            "service_relations": [],
        })
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    handoff_data = json.loads(handoff.read_text())
    handoff_data["artifacts"][0]["sha256"] = (
        file_sha256(manifest_path)
    )
    handoff.write_text(json.dumps(handoff_data), encoding="utf-8")

    coverage = validate_semantic_presentation_coverage(schematic, handoff)

    assert coverage["required_block_count"] == 3
    assert coverage["covered_block_count"] == 3
    assert coverage["presentation_ok"] is True


@pytest.mark.kicad
def test_invalid_top_level_anchor_never_silently_passes_with_zero_required_blocks(
        tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    handoff = _handoff(tmp_path, ["R1"])
    manifest_path = tmp_path / "semantic_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["items"][0]["anchor_object_ref"] = ""
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    handoff_data = json.loads(handoff.read_text())
    handoff_data["artifacts"][0]["sha256"] = (
        file_sha256(manifest_path)
    )
    handoff.write_text(json.dumps(handoff_data), encoding="utf-8")

    coverage = validate_semantic_presentation_coverage(schematic, handoff)

    assert coverage["required_block_count"] == 0
    assert coverage["presentation_ok"] is False
    assert {item["code"] for item in coverage["findings"]} == {
        "invalid_semantic_block_anchor",
        "semantic_presentation_required_blocks_not_derived",
    }


def test_semantic_presentation_contract_compiles_parent_group_and_child_merge() -> None:
    def scope(*members: str) -> dict:
        return {
            "schema_version": "rigid_block_scope.v2",
            "movable_symbols": [
                {"object_ref_id": member, "uuid": f"uuid-{member}", "mcp_ref": {}}
                for member in members
            ],
            "owned_wires": [], "owned_labels": [], "owned_junctions": [],
            "owned_no_connects": [], "owned_texts": [],
            "boundary_ports": [], "boundary_nets": [], "shared_rail_wires": [], "provenance": {},
        }

    manifest = {"items": [
        {"block_id": "block.mcu", "block_level": "top_level", "parent_block_id": None,
         "anchor_object_ref": "object.u1", "member_object_refs": ["object.u1", "object.r1"],
         "rigid_scope": scope("object.u1", "object.r1")},
        {"block_id": "block.mcu.boot", "block_level": "subfunction",
         "parent_block_id": "block.mcu", "anchor_object_ref": "object.u1",
         "member_object_refs": ["object.u1", "object.r1"],
         "rigid_scope": scope("object.u1", "object.r1")},
    ]}

    compiled = compile_semantic_presentation_contract(manifest)

    assert compiled["valid"] is True
    assert compiled["top_level_groups"][0]["members"] == [
        "uuid-object.r1", "uuid-object.u1",
    ]
    assert compiled["subfunctions"][0]["merge_policy"] == "merge_into_parent"


def test_semantic_presentation_contract_rejects_late_validation_failures() -> None:
    manifest = {"items": [{
        "block_id": "block.child", "block_level": "subfunction",
        "parent_block_id": "block.parent", "anchor_object_ref": "object.child",
        "member_object_refs": ["object.child"],
        "rigid_scope": {
            "schema_version": "rigid_block_scope.v2",
            "movable_symbols": [{"object_ref_id": "object.other", "uuid": "uuid-other"}],
        },
    }]}

    compiled = compile_semantic_presentation_contract(manifest)

    assert compiled["valid"] is False
    assert any("exactly equal" in error for error in compiled["errors"])
    assert any("parent does not exist" in error for error in compiled["errors"])


@pytest.mark.kicad
def test_compiler_returns_one_exact_group_transaction_and_stable_plan_id(
        tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    # A remote symbol proves the frame fits the frozen semantic scope rather than re-deriving
    # a larger region from incidental schematic connectivity or page geometry.
    _add_resistor(schematic, "R2", 250.0)
    symbol = read_graph(schematic)["symbols"][0]
    manifest_path = tmp_path / "compiled-manifest.json"
    manifest_path.write_text(json.dumps({
        "schema_version": "semantic_manifest.v1",
        "items": [{
            "block_id": "block.main", "block_level": "top_level",
            "parent_block_id": None, "anchor_object_ref": "object.r1",
            "member_object_refs": ["object.r1"],
            "rigid_scope": {
                "schema_version": "rigid_block_scope.v2",
                "movable_symbols": [{"object_ref_id": "object.r1", "uuid": symbol["uuid"]}],
                "owned_wires": [], "owned_labels": [], "owned_junctions": [],
                "owned_no_connects": [], "owned_texts": [], "shared_rail_wires": [],
            },
        }],
    }), encoding="utf-8")
    handoff = tmp_path / "compiled-handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "artifacts": [{
            "kind": "semantic_manifest", "path": manifest_path.name,
            "sha256": file_sha256(manifest_path),
        }],
    }), encoding="utf-8")

    first = _compile_semantic_presentation_transaction(schematic, handoff)
    second = _compile_semantic_presentation_transaction(schematic, handoff)

    operations = first["transaction"]["operations"]
    assert [operation["op"] for operation in operations] == [
        "add_rectangle", "add_text", "add_group",
    ]
    frame_uuid = operations[0]["arguments"]["uuid"]
    title_uuid = operations[1]["arguments"]["uuid"]
    assert operations[0]["arguments"]["end"][0] < 100
    assert operations[2]["arguments"] == {
        "name": "block.main",
        "members": [
            {frame_uuid: "frame:block.main", title_uuid: "title:block.main"}.get(item, item)
            for item in sorted([symbol["uuid"], frame_uuid, title_uuid])
        ],
    }
    assert first["plan_id"] and first["plan_id"] == second["plan_id"]
    assert first["coverage_preview"][0]["status"] == "planned"

    apply_operations(schematic, operations, dry_run=False)
    graph = read_graph(schematic)
    assert len(graph["rectangles"]) == 1
    assert {item["uuid"] for item in graph["texts"]} >= {title_uuid}


@pytest.mark.kicad
def test_compact_mcp_transaction_groups_its_new_frame_and_title(tmp_path: Path) -> None:
    """Regression: the compact MCP projection drops UUIDs absent from the snapshot, so the new
    frame/title must be grouped through transaction-local handles, not pre-assigned UUIDs."""
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    symbol = read_graph(schematic)["symbols"][0]
    manifest_path = tmp_path / "frame-manifest.json"
    manifest_path.write_text(json.dumps({
        "schema_version": "semantic_manifest.v1",
        "items": [{
            "block_id": "block.main", "block_level": "top_level", "parent_block_id": None,
            "anchor_object_ref": "object.r1", "member_object_refs": ["object.r1"],
            "rigid_scope": {
                "schema_version": "rigid_block_scope.v2",
                "movable_symbols": [{"object_ref_id": "object.r1", "uuid": symbol["uuid"]}],
                "owned_wires": [], "owned_labels": [], "owned_junctions": [],
                "owned_no_connects": [], "owned_texts": [], "shared_rail_wires": [],
            },
        }],
    }), encoding="utf-8")
    handoff = tmp_path / "frame-handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "artifacts": [{
            "kind": "semantic_manifest", "path": manifest_path.name,
            "sha256": file_sha256(manifest_path),
        }],
    }), encoding="utf-8")

    plan = _compile_semantic_presentation_transaction(schematic, handoff)
    # What an MCP caller actually receives and sends back to apply_presentation_transaction.
    compact = _project_model_response({"success": True, **plan})["transaction"]["operations"]
    operations = [
        TypeAdapter(PresentationOperation).validate_python(item).model_dump(exclude_none=True)
        for item in compact
    ]
    assert presentation_operations_need_alias_resolution(operations)
    apply_operations(schematic, resolve_presentation_operations(operations, schematic), dry_run=False)

    graph = read_graph(schematic)
    group = graph["groups"][0]
    graphics = {item["uuid"] for item in [*graph["rectangles"], *graph["texts"]]}
    assert len(graphics) == 2 and graphics.issubset(set(group["members"]))
    # Compile and the compact apply bind the same reproducible graphic UUIDs.
    assert graphics == {plan["transaction"]["operations"][index]["arguments"]["uuid"]
                        for index in (0, 1)}
    coverage = validate_semantic_presentation_coverage(schematic, handoff)
    assert not [item for item in coverage["findings"]
                if item["code"] == "semantic_block_group_incomplete"]


@pytest.mark.kicad
def test_compiler_expands_logical_members_to_their_rigid_electrical_closure(
        tmp_path: Path) -> None:
    schematic = tmp_path / "closure.kicad_sch"
    _schematic(schematic)
    pins = {(item["reference"], item["number"]): item["position"]
            for item in list_pin_locations(schematic)}
    signal_stub = [pins[("R1", "2")][0] + 2.54, pins[("R1", "2")][1]]
    apply_operations(schematic, [
        {"op": "add_symbol", "arguments": {
            "lib_id": "power:GND", "reference": "#PWR01", "position": pins[("R1", "1")],
            "value": "GND", "footprint": "", "properties": {}, "unit": 1, "angle": 0,
        }},
        {"op": "add_wire", "arguments": {"start": pins[("R1", "2")], "end": signal_stub}},
        {"op": "add_label", "arguments": {"text": "LOCAL_SIGNAL", "position": signal_stub}},
    ], dry_run=False)
    graph = read_graph(schematic)
    r1 = next(item for item in graph["symbols"] if item["reference"] == "R1")
    manifest_path = tmp_path / "closure-manifest.json"
    manifest_path.write_text(json.dumps({
        "schema_version": "semantic_manifest.v1",
        "items": [{
            "block_id": "block.main", "block_level": "top_level", "parent_block_id": None,
            "anchor_object_ref": "object.r1", "member_object_refs": ["object.r1"],
            "rigid_scope": {
                "schema_version": "rigid_block_scope.v2",
                "movable_symbols": [{"object_ref_id": "object.r1", "uuid": r1["uuid"]}],
                "owned_wires": [], "owned_labels": [], "owned_junctions": [],
                "owned_no_connects": [], "owned_texts": [], "shared_rail_wires": [],
            },
        }],
    }), encoding="utf-8")
    handoff = tmp_path / "closure-handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "artifacts": [{
            "kind": "semantic_manifest", "path": manifest_path.name,
            "sha256": file_sha256(manifest_path),
        }],
    }), encoding="utf-8")

    plan = _compile_semantic_presentation_transaction(schematic, handoff)
    apply_operations(schematic, plan["transaction"]["operations"], dry_run=False)

    group = read_graph(schematic)["groups"][0]
    expected_scope = resolve_rigid_block_scope(schematic, ["R1"], block_id="block.main")
    expected_uuids = {
        entry["uuid"] for entry in expected_scope["movable_symbols"]
    }.union(*[
        set(expected_scope["selectors"][kind])
        for kind in ("wires", "labels", "junctions", "no_connects", "texts", "rectangles")
    ])
    assert expected_uuids.issubset(set(group["members"]))
    assert validate_semantic_presentation_coverage(schematic, handoff)["presentation_ok"] is True


@pytest.mark.kicad
def test_group_members_reject_reference_only_and_support_uuid_cas_replace_remove(
        tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    _add_resistor(schematic, "R2", 76.2)
    graph = read_graph(schematic)
    r1, r2 = (next(item for item in graph["symbols"] if item["reference"] == ref)
              for ref in ("R1", "R2"))
    before = schematic.read_bytes()

    try:
        apply_operations(schematic, [{"op": "add_group", "arguments": {
            "name": "block.invalid", "members": ["R1"],
        }}], dry_run=False)
    except ValueError as exc:
        assert "reference-only" in str(exc)
    else:
        raise AssertionError("reference-only group member was accepted")
    assert schematic.read_bytes() == before

    apply_operations(schematic, [{"op": "add_group", "arguments": {
        "name": "block.main", "members": [r1["mcp_ref"]],
    }}], dry_run=False)
    group = read_graph(schematic)["groups"][0]
    apply_operations(schematic, [{
        "op": "replace_group_members", "target": {"uuid": group["uuid"]},
        "arguments": {"expected_members": [r1["uuid"]], "members": [r1["uuid"], r2["uuid"]]},
    }], dry_run=False)
    assert set(read_graph(schematic)["groups"][0]["members"]) == {r1["uuid"], r2["uuid"]}

    cas_snapshot = schematic.read_bytes()
    try:
        apply_operations(schematic, [{
            "op": "remove_group", "target": {"uuid": group["uuid"]},
            "arguments": {"expected_members": [r1["uuid"]]},
        }], dry_run=False)
    except ValueError as exc:
        assert "CAS failed" in str(exc)
    else:
        raise AssertionError("stale group CAS was accepted")
    assert schematic.read_bytes() == cas_snapshot

    apply_operations(schematic, [{
        "op": "remove_group", "target": {"uuid": group["uuid"]},
        "arguments": {"expected_members": [r1["uuid"], r2["uuid"]]},
    }], dry_run=False)
    assert read_graph(schematic)["groups"] == []


@pytest.mark.kicad
def test_deleted_symbol_leaves_its_group_and_dangling_members_stay_repairable(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    _schematic(schematic)
    _add_resistor(schematic, "R2", 63.5)
    graph = read_graph(schematic)
    uuids = {item["reference"]: item["uuid"] for item in graph["symbols"]}
    apply_operations(schematic, [{"op": "add_group", "arguments": {
        "name": "block.pair", "members": [uuids["R1"], uuids["R2"]]}}], dry_run=False)

    # sc035hgs J1: deleting a power symbol must not leave its UUID behind in the block group.
    apply_operations(schematic, [{"op": "delete_symbol", "target": {"kind": "symbol", "locator": {"reference": "R2"}}}],
                     dry_run=False)
    group = next(item for item in read_graph(schematic)["groups"] if item["name"] == "block.pair")
    assert group["members"] == [uuids["R1"]]

    # A group written by an older writer may still name deleted objects; the CAS precondition
    # must describe that list so the group can be repaired.
    text = schematic.read_text(encoding="utf-8")
    anchor = text.index(uuids["R1"], text.index("(members"))
    schematic.write_text(text[:anchor] + uuids["R2"] + " " + text[anchor:], encoding="utf-8")
    stale = next(item for item in read_graph(schematic)["groups"] if item["name"] == "block.pair")
    assert uuids["R2"] in stale["members"]
    apply_operations(schematic, [{"op": "replace_group_members", "target": {"uuid": stale["uuid"]},
                                  "arguments": {"expected_members": stale["members"],
                                                "members": [uuids["R1"]]}}], dry_run=False)
    repaired = next(item for item in read_graph(schematic)["groups"] if item["name"] == "block.pair")
    assert repaired["members"] == [uuids["R1"]]
