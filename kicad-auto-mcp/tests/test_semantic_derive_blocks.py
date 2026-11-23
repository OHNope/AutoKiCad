"""semantic_bundle.py derive-blocks: the supported producer of semantic rigid scopes."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.sch.block_geometry import resolve_rigid_block_scope
from kicad_auto_mcp.sch.schematic_projection import diff_schematic_projections, schematic_projection
from kicad_auto_mcp.sch.semantic_presentation import settle_shared_free_graphics
import kicad_auto_mcp.tools.presentation_tools as presentation_tools

SCRIPT = (Path(__file__).resolve().parents[2] / "skills" / "sch-semantic-analysis" / "scripts"
          / "semantic_bundle.py")
SPEC = importlib.util.spec_from_file_location("semantic_bundle_derive", SCRIPT)
semantic_bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(semantic_bundle)


def _pin(path: Path, reference: str, number: str) -> list[float]:
    return next(item["position"] for item in list_pin_locations(path)
                if item["reference"] == reference and item["number"] == number)


def _generated_staging(tmp_path: Path, mode: str = "generated",
                       extra_symbols: tuple[tuple[str, str, list[float], str], ...] = ()) -> Path:
    """Two Stage 4 blocks: block.r1 (R1, R2, a GND symbol, a global label) and block.r3.

    ``extra_symbols`` adds ``(lib_id, reference, position, block_id)`` symbols with no wiring.
    """
    schematic = tmp_path / "board.kicad_sch"
    create_schematic_file(schematic, "Derive")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "unit": 1, "angle": 0,
        "properties": {"kicad_auto_layout_block_id": block_id},
    }} for reference, position, block_id in (
        ("R1", [50.8, 50.8], "block.r1"), ("R2", [63.5, 50.8], "block.r1"),
        ("R3", [101.6, 50.8], "block.r3"))], dry_run=False)
    apply_operations(schematic, [
        {"op": "add_wire", "arguments": {"start": _pin(schematic, "R1", "2"),
                                         "end": _pin(schematic, "R2", "1")}},
        {"op": "add_symbol", "arguments": {
            "lib_id": "power:GND", "reference": "#PWR01", "position": _pin(schematic, "R2", "2"),
            "value": "GND", "footprint": "", "properties": {}, "unit": 1, "angle": 0}},
        {"op": "add_label", "arguments": {"text": "SENSE", "label_type": "global_label",
                                          "position": _pin(schematic, "R1", "1")}},
        {"op": "add_label", "arguments": {"text": "SENSE", "label_type": "global_label",
                                          "position": _pin(schematic, "R3", "1")}},
    ], dry_run=False)
    if extra_symbols:
        apply_operations(schematic, [{"op": "add_symbol", "arguments": {
            "lib_id": lib_id, "reference": reference, "position": position, "value": reference,
            "footprint": "MountingHole:MountingHole_3.2mm_M3", "unit": 1, "angle": 0,
            "properties": {"kicad_auto_layout_block_id": block_id},
        }} for lib_id, reference, position, block_id in extra_symbols], dry_run=False)
    return _init_staging(tmp_path, schematic, mode)


def _init_staging(tmp_path: Path, schematic: Path, mode: str = "generated") -> Path:
    semantic_bundle.init(SimpleNamespace(
        project_root=str(tmp_path), schematic=schematic.name, analysis_id="sem-derive",
        mode=mode, confirmation_state_sha256=None))
    staging = tmp_path / ".kicad-auto/semantic-staging/sem-derive"
    coverage = semantic_bundle.load(staging / "coverage.json")
    gaps = ["semantic.functional_blocks", "semantic.interfaces", "semantic.service_relations"]
    coverage.update({"degraded_scopes": gaps, "unresolved_items": gaps,
                     "readiness": {"schematic_ready": False, "pcb_ready": False,
                                   "schematic_blockers": gaps, "pcb_blockers": gaps}})
    semantic_bundle.write(staging / "coverage.json", coverage)
    # The AI-written interface intent init leaves out; no interfaces declared.
    semantic_bundle.write(staging / "signal_intent.json", {
        "schema_version": "signal_intent.v1", "analysis_id": "sem-derive", "interfaces": []})
    return staging


INTENT = {"schema_version": "semantic_block_intent.v1", "blocks": [
    {"block_id": "block.r1", "kind": "external_interface", "anchor_kind": "ic"},
    {"block_id": "block.r3", "kind": "storage_interface", "anchor_kind": "ic"},
]}


@pytest.mark.kicad
def test_derive_blocks_compiles_stage4_partition_into_valid_rigid_scopes(tmp_path: Path) -> None:
    staging = _generated_staging(tmp_path)

    report = semantic_bundle.derive_blocks(staging, INTENT)

    blocks = {item["block_id"]: item for item in
              semantic_bundle.load(staging / "semantic_manifest.json")["items"]}
    sensor = blocks["block.r1"]
    assert sensor["member_object_refs"] == ["object.R1", "object.R2"]
    assert sensor["anchor_object_ref"] == "object.R1"
    scope = sensor["rigid_scope"]
    # Members alone are movable symbols; the GND symbol is owned closure, never a member.
    assert [entry["object_ref_id"] for entry in scope["movable_symbols"]] == [
        "object.R1", "object.R2"]
    assert [entry["reference"] for entry in scope["owned_power_symbols"]] == ["#PWR01"]
    assert len(scope["owned_wires"]) == 1
    assert [net["name"] for net in scope["boundary_nets"]] == ["SENSE"]
    assert scope["provenance"]["member_source"] == "stage4_placement_intent"
    assert report["readiness"]["schematic_ready"] is True
    _, errors = semantic_bundle.validate_staging(staging)
    assert errors == []


@pytest.mark.kicad
def test_derive_blocks_refuses_members_that_contradict_stage4(tmp_path: Path) -> None:
    staging = _generated_staging(tmp_path)
    before = (staging / "semantic_manifest.json").read_bytes()
    intent = {**INTENT, "blocks": [{**INTENT["blocks"][0], "member_object_refs": ["object.R1"]},
                                   INTENT["blocks"][1]]}

    with pytest.raises(ValueError, match="differ from the Stage 4 partition"):
        semantic_bundle.derive_blocks(staging, intent)
    assert (staging / "semantic_manifest.json").read_bytes() == before


def test_subfunction_inherits_the_parent_anchor_without_listing_it(tmp_path: Path) -> None:
    staging = _generated_staging(tmp_path)
    intent = {**INTENT, "blocks": [*INTENT["blocks"], {
        "block_id": "block.r1.pull", "kind": "reset_boot", "anchor_kind": "ic",
        "block_level": "subfunction", "parent_block_id": "block.r1",
        "member_object_refs": ["object.R2"]}]}

    semantic_bundle.derive_blocks(staging, intent)

    blocks = {item["block_id"]: item for item in
              semantic_bundle.load(staging / "semantic_manifest.json")["items"]}
    child = blocks["block.r1.pull"]
    assert child["anchor_object_ref"] == "object.R1"
    assert child["member_object_refs"] == ["object.R2"]
    _, errors = semantic_bundle.validate_staging(staging)
    assert errors == []


def test_clock_and_level_translator_blocks_derive_and_reset_boot_stays_a_subfunction(
        tmp_path: Path) -> None:
    # sc035hgs 2026-11-17: an oscillator and two discrete MOSFET I2C shifters had no fitting
    # kind, and the review flagged a top-level reset_boot block.
    staging = _generated_staging(tmp_path)
    intent = {"schema_version": "semantic_block_intent.v1", "blocks": [
        {"block_id": "block.r1", "kind": "level_translator", "anchor_kind": "discrete_transistor"},
        {"block_id": "block.r3", "kind": "clock_source", "anchor_kind": "ic"},
    ]}
    before = (staging / "semantic_manifest.json").read_bytes()
    top_level_reset = {**intent, "blocks": [
        {**intent["blocks"][0], "kind": "reset_boot", "anchor_kind": "ic"}, intent["blocks"][1]]}

    with pytest.raises(ValueError, match="block_level"):
        semantic_bundle.derive_blocks(staging, top_level_reset)
    assert (staging / "semantic_manifest.json").read_bytes() == before

    semantic_bundle.derive_blocks(staging, intent)
    blocks = {item["block_id"]: item for item in
              semantic_bundle.load(staging / "semantic_manifest.json")["items"]}
    assert blocks["block.r1"]["kind"] == "level_translator"
    assert blocks["block.r3"]["kind"] == "clock_source"
    _, errors = semantic_bundle.validate_staging(staging)
    assert errors == []


def test_pinless_mechanical_symbols_need_no_functional_block(tmp_path: Path) -> None:
    # nose-camera 2026-10-15: batch_add_schematic_symbols tagged mounting holes with
    # kicad_auto_layout_block_id "mounting_holes", and derive-blocks demanded a block for them.
    staging = _generated_staging(tmp_path, extra_symbols=(
        ("Mechanical:MountingHole", "H1", [127.0, 101.6], "mounting_holes"),))

    report = semantic_bundle.derive_blocks(staging, INTENT)

    assert report["mechanical_references"] == ["H1"]
    assert {block["block_id"] for block in report["blocks"]} == {"block.r1", "block.r3"}


def test_imported_run_reports_unclaimed_stage4_blocks_instead_of_failing(tmp_path: Path) -> None:
    staging = _generated_staging(tmp_path, mode="imported")
    intent = {**INTENT, "blocks": [
        {**INTENT["blocks"][0], "member_object_refs": ["object.R1", "object.R2", "object.R3"]}]}

    report = semantic_bundle.derive_blocks(staging, intent)

    # Listed members win over the leftover partition; block.r3 is reported, not required.
    assert report["unclaimed_stage4_blocks"] == ["block.r3"]
    assert report["blocks"][0]["member_count"] == 3
    assert report["blocks"][0]["member_source"] == "block_intent"


def test_a_text_inside_two_top_level_blocks_goes_to_the_nearer_one() -> None:
    # 2026-10-31 4-layer run: "LIPO INPUT" landed in two top-level blocks and validate refused.
    fixture = Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch"
    graph = read_graph(fixture)
    text = graph["texts"][0]
    symbols = sorted(graph["symbols"], key=lambda item: (
        (item["position"][0] - text["position"][0]) ** 2
        + (item["position"][1] - text["position"][1]) ** 2))
    near, far = (item for item in symbols if not item.get("is_power_symbol"))
    scopes = {block: {"movable_symbols": [{"uuid": symbol["uuid"]}],
                      "owned_texts": [{"uuid": text["uuid"]}], "owned_rectangles": []}
              for block, symbol in (("block.far", far), ("block.near", near))}
    removed = settle_shared_free_graphics(fixture, scopes)
    assert removed == {text["uuid"]: ["block.far"]}
    assert scopes["block.near"]["owned_texts"] and not scopes["block.far"]["owned_texts"]


@pytest.mark.kicad
def test_move_schematic_block_takes_its_members_from_the_stage4_block_id(
        tmp_path: Path, monkeypatch) -> None:
    """2026-11-02: block_id alone was refused with "members required"."""
    schematic = _generated_staging(tmp_path).parents[2] / "board.kicad_sch"
    monkeypatch.setattr(presentation_tools, "_require_presentation_phase", lambda *args: {})

    moved = presentation_tools.move_schematic_block(str(schematic), block_id="block.r1", delta=[0.0, 25.4])

    assert moved["checks"]["rigid_block_scope"]["block_id"] == "block.r1"
    assert moved["checks"]["rigid_block_scope"]["members_count"] == 2


@pytest.mark.kicad
def test_a_rail_wire_shared_by_two_blocks_derives_and_splits_when_one_moves(
        tmp_path: Path, monkeypatch) -> None:
    """C-109J rerun: C21-C23 hung on one DOVDD wire with its power symbol, and derive-blocks
    refused the per-part blocks with "direct wire to a symbol outside the block"."""
    schematic = tmp_path / "board.kicad_sch"
    create_schematic_file(schematic, "Shared rail")
    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:C", "reference": reference, "position": position, "value": "100n",
        "footprint": "Capacitor_SMD:C_0603_1608Metric", "unit": 1, "angle": 0,
        "properties": {"kicad_auto_layout_block_id": block_id},
    }} for reference, position, block_id in (("C1", [50.8, 63.5], "block.c1"),
                                             ("C2", [76.2, 63.5], "block.c2"))], dry_run=False)
    c1, c2 = _pin(schematic, "C1", "1"), _pin(schematic, "C2", "1")
    bus_y, tee = c1[1] - 5.08, [63.5, c1[1] - 5.08]
    apply_operations(schematic, [
        {"op": "add_wire", "arguments": {"start": c1, "end": [c1[0], bus_y]}},
        {"op": "add_wire", "arguments": {"start": [c1[0], bus_y], "end": [c2[0], bus_y]}},
        {"op": "add_wire", "arguments": {"start": [c2[0], bus_y], "end": c2}},
        {"op": "add_wire", "arguments": {"start": tee, "end": [tee[0], bus_y - 2.54]}},
        {"op": "add_junction", "arguments": {"position": tee}},
        {"op": "add_symbol", "arguments": {
            "lib_id": "power:+3V3", "reference": "#PWR01", "position": [tee[0], bus_y - 2.54],
            "value": "+3V3", "footprint": "", "properties": {}, "unit": 1, "angle": 0}},
        *({"op": "add_symbol", "arguments": {
            "lib_id": "power:GND", "reference": reference, "position": _pin(schematic, owner, "2"),
            "value": "GND", "footprint": "", "properties": {}, "unit": 1, "angle": 0}}
          for reference, owner in (("#PWR02", "C1"), ("#PWR03", "C2"))),
    ], dry_run=False)
    staging = _init_staging(tmp_path, schematic)

    semantic_bundle.derive_blocks(staging, INTENT | {"blocks": [
        {"block_id": "block.c1", "kind": "external_interface", "anchor_kind": "ic"},
        {"block_id": "block.c2", "kind": "storage_interface", "anchor_kind": "ic"}]})

    scopes = {item["block_id"]: item["rigid_scope"] for item in
              semantic_bundle.load(staging / "semantic_manifest.json")["items"]}
    rails = {block_id: scope["shared_rail_wires"] for block_id, scope in scopes.items()}
    assert [(rail["net_name"], rail["member_pins"]) for rail in rails["block.c1"]] == [
        ("+3V3", [{"reference": "C1", "pin": "1"}])]
    assert [(rail["net_name"], rail["member_pins"]) for rail in rails["block.c2"]] == [
        ("+3V3", [{"reference": "C2", "pin": "1"}])]
    assert rails["block.c1"][0]["wire_uuids"] == rails["block.c2"][0]["wire_uuids"]
    assert not scopes["block.c1"]["owned_wires"]
    assert [(port["reference"], port["role"]) for port in scopes["block.c1"]["boundary_ports"]] == [
        ("C1", "rail")]
    _, errors = semantic_bundle.validate_staging(staging)
    assert errors == []

    monkeypatch.setattr(presentation_tools, "_require_presentation_phase", lambda *args: {})
    before = schematic_projection(schematic)
    preview = presentation_tools.move_schematic_block(str(schematic), block_id="block.c1",
                                                      delta=[0.0, 25.4])
    presentation_tools.move_schematic_block(str(schematic), plan_id=preview["plan_id"],
                                            dry_run=False)

    after = schematic_projection(schematic)
    assert diff_schematic_projections(before, after, "semantic_handoff")["fresh"] is True
    graph = read_graph(schematic)
    c1_moved = _pin(schematic, "C1", "1")
    assert c1_moved == pytest.approx([c1[0], c1[1] + 25.4])
    # C1 carries its own +3V3 on a stub; the original rail now serves C2 alone.
    own = [item for item in graph["symbols"] if item["value"] == "+3V3"]
    assert len(own) == 2
    assert not any(c1 in (wire["start"], wire["end"]) for wire in graph["wires"])
    assert not graph["junctions"]
    moved = resolve_rigid_block_scope(schematic, ["C1"], block_id="block.c1")
    assert moved["shared_rail_wires"] == [] and moved["conflicts"] == []


def test_a_service_relation_without_its_provider_and_served_object_is_refused(
        tmp_path: Path) -> None:
    # PCB generation compiles every service relation into a placement constraint between the
    # providers and the served object; one with neither end must fail here, not at the board.
    intent = {**INTENT, "blocks": [{**INTENT["blocks"][0], "service_relations": [
        {"kind": "power_input", "rail": "3V3", "downstream_endpoint": "object.R3"}]},
        INTENT["blocks"][1]]}

    with pytest.raises(ValueError, match="service_relations/0"):
        semantic_bundle.derive_blocks(tmp_path, intent)
