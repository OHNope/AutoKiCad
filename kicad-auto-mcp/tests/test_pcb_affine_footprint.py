"""Native affine footprint poses and the legacy normalization boundary."""
from pathlib import Path

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.pcb.pcb_board import apply_board_operations, read_pcb_graph


UUID = "11111111-1111-4111-8111-111111111111"
MODERN = f'''(kicad_pcb (version 20261031)
 (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
 (footprint "Test:R" (layer "F.Cu") (uuid "{UUID}")
  (transform (translate 10 20) (rotate 90) (scale 1 1))
  (property "Reference" "R1" (at 0 1 0) (layer "F.SilkS"))
  (pad "1" smd rect (at 1 2 0) (size 1 2) (layers "F.Cu"))
  (zone (layer "F.Cu") (keepout (tracks not_allowed))
   (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))))'''


def test_native_pose_pad_angle_and_local_keepout(tmp_path: Path):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(MODERN)
    graph = read_pcb_graph(board)
    fp = graph["objects"]["footprints"][0]
    pad = graph["objects"]["pads"][0]
    assert fp["position"] == {"x_mm": 10.0, "y_mm": 20.0}
    assert fp["rotation_deg"] == 90
    assert pad["position"] == pytest.approx({"x_mm": 12.0, "y_mm": 19.0})
    assert pad["rotation_deg"] == 0 and pad["local_rotation_deg"] == -90
    keepout = fp["footprint_keepouts"][0]
    assert keepout["outline"][1] == {"x_mm": 1.0, "y_mm": 0.0}
    assert keepout["placed_outline"][1] == pytest.approx({"x_mm": 10.0, "y_mm": 19.0})


def test_native_pose_mutation_keeps_one_transform_and_moves_geometry(tmp_path: Path):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(MODERN)
    _, result = apply_board_operations(board, [{"op": "place_footprint",
        "target": {"kicad_uuid": UUID},
        "arguments": {"position": [30, 40], "rotation_deg": 180}}])
    assert result.count("(transform ") == 1
    board.write_text(result)
    graph = read_pcb_graph(board)
    assert graph["objects"]["footprints"][0]["position"] == {"x_mm": 30.0, "y_mm": 40.0}
    assert graph["objects"]["pads"][0]["position"] == pytest.approx({"x_mm": 29.0, "y_mm": 38.0})
    assert graph["objects"]["pads"][0]["rotation_deg"] == 90


def test_nonunit_scale_is_refused(tmp_path: Path):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(MODERN.replace("(scale 1 1)", "(scale 2 1)"))
    with pytest.raises(KicadAutoError, match="scaled footprint"):
        read_pcb_graph(board)


def test_flip_preserves_one_affine_pose_and_mirrors_local_pad(tmp_path: Path):
    board = tmp_path / "board.kicad_pcb"
    text = MODERN[:MODERN.index('  (zone')] + "))"
    board.write_text(text)
    _, result = apply_board_operations(board, [{"op": "set_footprint_side",
        "target": {"kicad_uuid": UUID}, "arguments": {"side": "back"}}])
    assert result.count("(transform ") == 1
    board.write_text(result)
    graph = read_pcb_graph(board)
    fp, pad = graph["objects"]["footprints"][0], graph["objects"]["pads"][0]
    assert fp["layer"] == "B.Cu" and fp["rotation_deg"] == 270
    assert pad["position"] == pytest.approx({"x_mm": 12.0, "y_mm": 21.0})


def test_legacy_write_uses_native_normalization_without_mutating_source(tmp_path: Path, monkeypatch):
    board = tmp_path / "legacy.kicad_pcb"
    legacy = MODERN.replace("20261031", "20260206").replace(
        "(transform (translate 10 20) (rotate 90) (scale 1 1))", "(at 10 20 90)")
    board.write_text(legacy)
    seen = []
    def normalize(path):
        seen.append(path)
        return MODERN.encode()
    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_board.resave_pcb_native", normalize)
    _, result = apply_board_operations(board, [{"op": "move_footprint",
        "target": {"kicad_uuid": UUID}, "arguments": {"position": [30, 40]}}])
    assert seen == [board] and board.read_text() == legacy
    assert "(transform " in result and "(at 30" not in result


def test_net_intent_is_bound_before_native_renumbering(tmp_path: Path, monkeypatch):
    source = tmp_path / "nets.kicad_pcb"
    source.write_text('''(kicad_pcb (version 20260206)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "Z") (net 2 "A") (net 3 "GND")
      (segment (start 1 1) (end 2 1) (width 0.2) (layer "F.Cu") (net 2))
      (segment (start 1 2) (end 2 2) (width 0.2) (layer "F.Cu") (net 1)))''')
    # KiCad drops the unused GND declaration and the remaining names sort A, Z.
    normalized = '''(kicad_pcb (version 20261031)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (segment (start 1 1) (end 2 1) (width 0.2) (layer "F.Cu") (net "A"))
      (segment (start 1 2) (end 2 2) (width 0.2) (layer "F.Cu") (net "Z")))'''
    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_board.resave_pcb_native",
                        lambda _: normalized.encode())
    operations = [
        {"op": "add_track", "arguments": {"net": 1, "start": [3, 3],
            "end": [4, 3], "width_mm": 0.2, "layer": "F.Cu"}},
        {"op": "add_zone", "arguments": {"net": 3, "net_name": "GND",
            "layer": "B.Cu", "outline": [[0, 0], [10, 0], [10, 10], [0, 10]]}},
        {"op": "add_track", "arguments": {"net": 0, "start": [3, 4],
            "end": [4, 4], "width_mm": 0.2, "layer": "F.Cu"}},
    ]
    _, serialized = apply_board_operations(source, operations)
    output = tmp_path / "output.kicad_pcb"
    output.write_text(serialized)
    graph = read_pcb_graph(output)
    tracks = graph["objects"]["tracks"]
    assert tracks[-2]["net_name"] == "Z" and tracks[-1]["net"] == 0
    assert graph["objects"]["zones"][0]["net_name"] == "GND"
    assert "GND" in [net["name"] for net in graph["objects"]["nets"]]
    with pytest.raises(ValueError, match="unknown net"):
        apply_board_operations(source, [{"op": "add_zone", "arguments": {"net_name": "UNKNOWN"}}])
    with pytest.raises(ValueError, match="different nets"):
        apply_board_operations(source, [{"op": "add_zone", "arguments": {"net": 1, "net_name": "A"}}])
