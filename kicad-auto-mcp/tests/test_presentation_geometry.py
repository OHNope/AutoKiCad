import pytest
"""Frame fitting and advisory lint use the real library graphics, not the pin span."""

import json
from pathlib import Path

from pydantic import TypeAdapter

from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.runtime.mcp_responses import _project_model_response
from kicad_auto_mcp.sch.object_aliases import (presentation_operations_need_alias_resolution,
                                           resolve_presentation_operations)
from kicad_auto_mcp.sch.presentation_contracts import PresentationOperation
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.presentation import lint_schematic_presentation
from kicad_auto_mcp.tools.presentation_tools import _compile_semantic_presentation_transaction
from kicad_auto_mcp.sch.schematic import load, read_graph
from kicad_auto_mcp.sch.symbol_geometry import placed_symbol_geometry

SYMBOL_UUID = "11111111-1111-4111-8111-111111111111"
FRAME_UUID = "22222222-2222-4222-8222-222222222222"
TITLE_UUID = "33333333-3333-4333-8333-333333333333"
GROUP_UUID = "44444444-4444-4444-8444-444444444444"

# A card-socket-like body: 15.24 mm tall, both pins on the horizontal centre line.
_TALL = '''(symbol "Test:Tall" (pin_names (offset 1.016)) (in_bom yes) (on_board yes)
  (property "Reference" "J" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (property "Value" "Tall" (at 0 0 0) (effects (font (size 1.27 1.27))))
  (symbol "Tall_0_1" (rectangle (start -5.08 7.62) (end 5.08 -7.62)
    (stroke (width 0.254) (type default)) (fill (type background))))
  (symbol "Tall_1_1"
    (pin passive line (at -7.62 0 0) (length 2.54) (name "DATA" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27)))))
    (pin passive line (at 7.62 0 180) (length 2.54) (name "~" (effects (font (size 1.27 1.27))))
      (number "2" (effects (font (size 1.27 1.27)))))))'''


def _schematic(path: Path, extra: str = "", value_at: str = "50.8 63.5") -> None:
    path.write_text(f'''(kicad_sch (version 20250114) (generator "test") (uuid "55555555-5555-4555-8555-555555555555")
  (paper "A4")
  (lib_symbols {_TALL})
  (symbol (lib_id "Test:Tall") (at 50.8 50.8 0) (unit 1) (in_bom yes) (on_board yes)
    (uuid "{SYMBOL_UUID}")
    (property "Reference" "J1" (at 50.8 40.64 0) (effects (font (size 1.27 1.27))))
    (property "Value" "Tall" (at {value_at} 0) (effects (font (size 1.27 1.27))))
    (pin "1" (uuid "66666666-6666-4666-8666-666666666661"))
    (pin "2" (uuid "66666666-6666-4666-8666-666666666662")))
  {extra}
  (sheet_instances (path "/" (page "1"))))''', encoding="utf-8")


def _handoff(root: Path) -> Path:
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": "semantic_manifest.v1", "items": [{
        "block_id": "block.j1", "block_level": "top_level", "parent_block_id": None,
        "anchor_object_ref": "object.j1", "member_object_refs": ["object.j1"],
        "rigid_scope": {"schema_version": "rigid_block_scope.v2",
                        "movable_symbols": [{"object_ref_id": "object.j1", "uuid": SYMBOL_UUID}],
                        "owned_wires": [], "owned_labels": [], "owned_junctions": [],
                        "owned_no_connects": [], "owned_texts": [], "shared_rail_wires": []},
    }]}), encoding="utf-8")
    handoff = root / "handoff.json"
    handoff.write_text(json.dumps({"schema_version": "sch_semantic_analysis_handoff.v1", "artifacts": [{
        "kind": "semantic_manifest", "path": manifest.name, "sha256": file_sha256(manifest),
    }]}), encoding="utf-8")
    return handoff


def _inside(frame: dict, box: tuple) -> bool:
    return (frame["start"][0] <= box[0] and frame["start"][1] <= box[1]
            and box[2] <= frame["end"][0] and box[3] <= frame["end"][1])


def test_symbol_geometry_reads_library_body_not_pin_span(tmp_path: Path) -> None:
    path = tmp_path / "tall.kicad_sch"
    _schematic(path)
    (symbol,) = placed_symbol_geometry(load(path))
    assert symbol["body"] == (45.72, 43.18, 55.88, 58.42)
    assert symbol["pins_box"] == (43.18, 50.8, 58.42, 50.8)
    assert [item["text"] for item in symbol["pin_names"]] == ["DATA"]
    assert {item["name"] for item in symbol["fields"]} == {"Reference", "Value"}


def test_compiled_frame_contains_body_taller_than_its_pins(tmp_path: Path) -> None:
    path = tmp_path / "tall.kicad_sch"
    _schematic(path)
    plan = _compile_semantic_presentation_transaction(path, _handoff(tmp_path))
    frame = next(item["arguments"] for item in plan["transaction"]["operations"]
                 if item["op"] == "add_rectangle")
    (symbol,) = placed_symbol_geometry(load(path))
    for box in [symbol["body"], *(item["box"] for item in symbol["fields"])]:
        assert _inside(frame, box)
    title = next(item["arguments"] for item in plan["transaction"]["operations"] if item["op"] == "add_text")
    # The title band sits above every content box.
    assert title["position"][1] < min(box[1] for box in
                                      [symbol["body"], *(item["box"] for item in symbol["fields"])])

    apply_operations(path, plan["transaction"]["operations"], dry_run=False)
    lint = lint_schematic_presentation(path)
    assert "frame_crosses_symbol" not in lint["counts"]
    assert "frame_crosses_text" not in lint["counts"]


def test_compile_refits_an_existing_frame_that_clips_the_body(tmp_path: Path) -> None:
    path = tmp_path / "clipped.kicad_sch"
    # The pin-span frame of the old fitter: its top edge crosses the body at y=43.18.
    _schematic(path, extra=f'''
  (rectangle (start 40.64 45.72) (end 60.96 66.04) (stroke (width 0) (type default)) (fill (type none))
    (uuid "{FRAME_UUID}"))
  (text "BLOCK / J1" (exclude_from_sim no) (at 41.91 48.26 0)
    (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "{TITLE_UUID}"))
  (group "block.j1" (uuid "{GROUP_UUID}") (members "{SYMBOL_UUID}" "{FRAME_UUID}" "{TITLE_UUID}"))''')
    before = lint_schematic_presentation(path)
    assert before["counts"]["frame_crosses_symbol"] == 1
    assert not any(item["blocking"] for item in before["findings"])

    plan = _compile_semantic_presentation_transaction(path, _handoff(tmp_path))
    operations = plan["transaction"]["operations"]
    assert plan["frame_refits"] == ["block.j1"]
    assert [item["op"] for item in operations] == ["set_graphic_geometry", "set_graphic_geometry"]
    # What an MCP caller receives (UUIDs projected to aliases) and sends back.
    compact = _project_model_response({"success": True, **plan})["transaction"]["operations"]
    sent = [TypeAdapter(PresentationOperation).validate_python(item).model_dump(exclude_none=True)
            for item in compact]
    assert presentation_operations_need_alias_resolution(sent)
    assert resolve_presentation_operations(sent, path) == operations
    apply_operations(path, operations, dry_run=False)

    graph = read_graph(path)
    (frame,) = graph["rectangles"]
    (symbol,) = placed_symbol_geometry(load(path))
    assert _inside(frame, symbol["body"])
    assert graph["groups"][0]["members"] == [SYMBOL_UUID, FRAME_UUID, TITLE_UUID]
    after = lint_schematic_presentation(path)
    assert "frame_crosses_symbol" not in after["counts"]
    # A second compile keeps the now-fitting frame.
    assert _compile_semantic_presentation_transaction(
        path, _handoff(tmp_path))["transaction"]["operations"] == []


def test_lint_reports_value_over_pin_name_as_advisory(tmp_path: Path) -> None:
    path = tmp_path / "value.kicad_sch"
    # Value text placed inside the body over the "DATA" pin name, as batch placement did for U3.
    _schematic(path, value_at="48.26 50.8")
    lint = lint_schematic_presentation(path)
    overlaps = [item for item in lint["findings"] if item["code"] == "text_overlap"]
    assert any({text["kind"] for text in item["texts"]} == {"field", "pin_name"} for item in overlaps)
    assert lint["presentation_hard_constraints_ok"] and lint["score"] < 100
    assert lint["metrics"]["blocking_count"] == 0


def _resistors(path: Path) -> None:
    from kicad_auto_mcp.sch.authoring import create_schematic_file

    create_schematic_file(path, "Autoplace scope")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": angle,
    }} for reference, position, angle in (("R1", [50.8, 50.8], 0), ("R2", [76.2, 50.8], 0),
                                          ("R3", [101.6, 50.8], 90))], dry_run=False)


def _fields(path: Path) -> dict[tuple[str, str], list]:
    result = {}
    for symbol in load(path)[1:]:
        if isinstance(symbol, list) and symbol and str(symbol[0]) == "symbol":
            reference = next(str(item[2]) for item in symbol
                             if isinstance(item, list) and str(item[0]) == "property" and item[1] == "Reference")
            for item in symbol:
                if isinstance(item, list) and str(item[0]) == "property" and item[1] in {"Reference", "Value"}:
                    at = next(node for node in item if isinstance(node, list) and str(node[0]) == "at")
                    result[(reference, str(item[1]))] = [float(value) for value in at[1:4]]
    return result


@pytest.mark.kicad
def test_autoplace_fields_honours_reference_and_block_scope(tmp_path: Path) -> None:
    import pytest
    from pydantic import TypeAdapter

    path = tmp_path / "autoplace.kicad_sch"
    _resistors(path)
    before = _fields(path)

    apply_operations(path, [{"op": "autoplace_fields", "arguments": {"references": ["R1", "R3"]}}],
                     dry_run=False)
    after = _fields(path)
    assert after[("R2", "Reference")] == before[("R2", "Reference")]
    assert after[("R2", "Value")] == before[("R2", "Value")]
    # A vertical resistor's pins leave top and bottom: its fields go beside the body, horizontal.
    assert after[("R1", "Reference")][0] > 51.816 and after[("R1", "Reference")][2] == 0
    # A 90-degree resistor keeps horizontal text (field angle 90 relative to the symbol), above it.
    assert after[("R3", "Reference")][1] < 49.53 and after[("R3", "Reference")][2] == 90
    lint = lint_schematic_presentation(path)
    assert not [item for item in lint["findings"] if item["code"] == "text_overlap"
                and {"R1", "R3"} & set(item["references"])]

    graph = read_graph(path)
    r2 = next(item for item in graph["symbols"] if item["reference"] == "R2")
    apply_operations(path, [{"op": "add_group", "arguments": {"name": "block.r2", "members": [r2["uuid"]]}}],
                     dry_run=False)
    operation = TypeAdapter(PresentationOperation).validate_python(
        {"op": "autoplace_fields", "arguments": {"block_id": "block.r2"}}).model_dump(exclude_none=True)
    apply_operations(path, [operation], dry_run=False)
    moved = _fields(path)
    assert moved[("R2", "Reference")] != before[("R2", "Reference")]
    assert moved[("R1", "Reference")] == after[("R1", "Reference")]
    with pytest.raises(ValueError, match="unknown references"):
        apply_operations(path, [{"op": "autoplace_fields", "arguments": {"references": ["R9"]}}],
                         dry_run=True)
