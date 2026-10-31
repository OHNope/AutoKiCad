from __future__ import annotations

import importlib.util
from pathlib import Path

from kicad_auto_mcp.api import SHA256_PATTERN


SCRIPT = Path(__file__).parents[1] / "scripts" / "pcb_graph.py"
SPEC = importlib.util.spec_from_file_location("pcb_graph_test", SCRIPT)
graph_module = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(graph_module)


def test_extracts_objects_and_relations(tmp_path: Path) -> None:
    board = tmp_path / "graph.kicad_pcb"
    board.write_text(
        '''(kicad_pcb (version 20240108) (generator pcbnew)
          (net 0 "") (net 1 "GND")
          (footprint "Test:R" (layer "F.Cu") (uuid "fp-1") (at 10 20 90)
            (property "Reference" "R1") (property "Value" "1k")
            (pad "1" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 1 "GND") (uuid "pad-1")))
          (segment (start 10 21) (end 15 21) (width 0.25) (layer "F.Cu") (net 1) (uuid "seg-1"))
          (via (at 15 21) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-1"))
          (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "zone-1")
            (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
          (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "edge-1")))''',
        encoding="utf-8",
    )
    graph = graph_module.extract(board)
    assert graph["schema_version"] == "pcb_review_graph.v1"
    assert graph["board"]["counts"]["footprints"] == 1
    assert graph["board"]["counts"]["pads"] == 1
    assert graph["board"]["counts"]["tracks"] == 1
    assert graph["board"]["counts"]["vias"] == 1
    assert graph["board"]["counts"]["zones"] == 1
    # Footprint at (10,20) rotated 90 degrees: the pad 1mm along local +x lands 1mm above the
    # origin, because a KiCad angle turns clockwise in the file's y-down coordinates.
    assert graph["objects"]["pads"][0]["position"] == {"x_mm": 10.0, "y_mm": 19.0}
    assert {item["type"] for item in graph["relations"]} == {"belongs_to", "electrical_net"}
    assert SHA256_PATTERN.fullmatch(graph["source"]["sha256"])


def test_kicad_10_name_only_nets_are_resolved(tmp_path: Path) -> None:
    """Board format 20260206 drops numeric net declarations and references nets by name."""
    board = tmp_path / "named_nets.kicad_pcb"
    board.write_text(
        '''(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
          (footprint "Test:R" (layer "F.Cu") (uuid "fp-1") (at 10 20)
            (property "Reference" "R1")
            (pad "1" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net "GND") (uuid "pad-1")))
          (segment (start 11 20) (end 15 20) (width 0.25) (layer "F.Cu") (net "GND") (uuid "seg-1")))''',
        encoding="utf-8",
    )
    graph = graph_module.extract(board)
    assert graph["objects"]["nets"] == [{"object_id": "net:1", "code": 1, "name": "GND"}]
    assert graph["objects"]["pads"][0]["net_code"] == 1
    assert graph["objects"]["tracks"][0]["net"] == 1
    assert graph["unsupported_features"] == []


def test_unreadable_net_reference_is_reported_not_dropped(tmp_path: Path) -> None:
    """A pad whose net cannot be resolved must not silently vanish from net-scoped evidence."""
    board = tmp_path / "unresolved.kicad_pcb"
    board.write_text(
        '''(kicad_pcb (version 20240108) (generator pcbnew)
          (net 0 "") (net 1 "GND")
          (footprint "Test:R" (layer "F.Cu") (uuid "fp-1") (at 10 20)
            (property "Reference" "R1")
            (pad "1" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net "MISSING") (uuid "pad-1"))))''',
        encoding="utf-8",
    )
    graph = graph_module.extract(board)
    assert graph["unsupported_features"][0]["feature"] == "unresolved_net_reference"
    assert graph["unsupported_features"][0]["objects"] == ["pad R1.1"]
