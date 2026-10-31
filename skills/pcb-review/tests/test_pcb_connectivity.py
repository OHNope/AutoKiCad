from __future__ import annotations

import importlib.util
from pathlib import Path


SCRIPTS = Path(__file__).parents[1] / "scripts"


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"pcb_review_{name}_test", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


pcb_graph = load("pcb_graph")
connectivity = load("pcb_connectivity")


def board(copper: str = "") -> str:
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:A" (layer "F.Cu") (uuid "fp-a") (at 2 5)
        (property "Reference" "J1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-a")))
      (footprint "Test:B" (layer "B.Cu") (uuid "fp-b") (at 18 5)
        (property "Reference" "J2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 1 "SIG") (uuid "pad-b")))
      {copper})'''


def analyze(tmp_path: Path, copper: str = "") -> dict:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(board(copper), encoding="utf-8")
    return connectivity.analyze(pcb_graph.extract(path))


def test_disconnected_pad_islands_fail(tmp_path: Path) -> None:
    result = analyze(tmp_path)
    assert result["status"] == "fail"
    assert result["disconnected_nets"][0]["island_count"] == 2


def test_through_via_joins_front_and_back_tracks(tmp_path: Path) -> None:
    copper = '''
      (segment (start 2 5) (end 10 5) (width 0.25) (layer "F.Cu") (net 1) (uuid "seg-f"))
      (via (at 10 5) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-1"))
      (segment (start 10 5) (end 18 5) (width 0.25) (layer "B.Cu") (net 1) (uuid "seg-b"))'''
    result = analyze(tmp_path, copper)
    assert result["status"] == "pass"
    assert result["nets"][0]["island_count"] == 1


def test_zone_net_is_unknown_not_false_failure(tmp_path: Path) -> None:
    copper = '''(zone (net 1) (net_name "SIG") (layer "F.Cu") (uuid "zone-1")
      (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10))))'''
    result = analyze(tmp_path, copper)
    assert result["status"] == "unknown"
    assert result["summary"]["unknown"] == 1


def test_track_copper_overlapping_a_pad_connects_without_centreline_contact(tmp_path: Path) -> None:
    """A 0.5mm track ending 0.2mm short of the pad edge still overlaps that pad's copper."""
    copper = '''
      (segment (start 2.7 5) (end 10 5) (width 0.5) (layer "F.Cu") (net 1) (uuid "seg-f"))
      (via (at 10 5) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1) (uuid "via-1"))
      (segment (start 10 5) (end 17.3 5) (width 0.5) (layer "B.Cu") (net 1) (uuid "seg-b"))'''
    result = analyze(tmp_path, copper)
    assert result["status"] == "pass"
    assert result["nets"][0]["island_count"] == 1


def test_rotated_pad_geometry_decides_contact(tmp_path: Path) -> None:
    """A 90-degree rotated 2x0.4 pad reaches along y, not x."""
    path = tmp_path / "rotated.kicad_pcb"
    path.write_text(board().replace(
        '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-a"))',
        '(pad "1" smd rect (at 0 0 90) (size 2 0.4) (layers "F.Cu") (net 1 "SIG") (uuid "pad-a"))',
    ), encoding="utf-8")
    pads = {item["object_id"]: item for item in pcb_graph.extract(path)["objects"]["pads"]}
    rotated = connectivity._pad_shape(pads["pad:pad-a"])
    extent_x = max(p["x_mm"] for p in rotated["polygon"]) - min(p["x_mm"] for p in rotated["polygon"])
    extent_y = max(p["y_mm"] for p in rotated["polygon"]) - min(p["y_mm"] for p in rotated["polygon"])
    assert (round(extent_x, 6), round(extent_y, 6)) == (0.4, 2.0)


def test_non_plated_hole_is_not_a_conductor(tmp_path: Path) -> None:
    copper = '''
      (footprint "Test:M" (layer "F.Cu") (uuid "fp-m") (at 10 5)
        (property "Reference" "H1")
        (pad "1" np_thru_hole circle (at 0 0) (size 3 3) (layers "*.Cu")
          (net 1 "SIG") (uuid "pad-np")))'''
    result = analyze(tmp_path, copper)
    assert all("pad:pad-np" not in island
               for net in result["nets"] for island in net["islands"])


def test_a_real_failure_is_not_masked_by_an_unknown_net(tmp_path: Path) -> None:
    copper = '''(zone (net 2) (net_name "GND") (layer "F.Cu") (uuid "zone-gnd")
      (polygon (pts (xy 0 0) (xy 20 0) (xy 20 10) (xy 0 10))))
      (footprint "Test:C" (layer "F.Cu") (uuid "fp-c") (at 5 8)
        (property "Reference" "J3")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "GND") (uuid "pad-g1")))
      (footprint "Test:D" (layer "F.Cu") (uuid "fp-d") (at 15 8)
        (property "Reference" "J4")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "GND") (uuid "pad-g2")))'''
    path = tmp_path / "mixed.kicad_pcb"
    path.write_text(board(copper).replace('(net 0 "") (net 1 "SIG")',
                                          '(net 0 "") (net 1 "SIG") (net 2 "GND")'),
                    encoding="utf-8")
    result = connectivity.analyze(pcb_graph.extract(path))
    assert result["summary"] == {"net_count": 2, "pass": 0, "fail": 1, "unknown": 1}
    assert result["status"] == "fail"


def test_a_through_via_joins_inner_layer_copper(tmp_path: Path) -> None:
    # F.Cu pad -> via -> In2.Cu track -> via -> B.Cu pad.  A through via is written with its two
    # end layers only, but it reaches every inner layer in between.
    copper = '''
      (segment (start 2 5) (end 5 5) (width 0.2) (layer "F.Cu") (net 1) (uuid "t1"))
      (via (at 5 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v1"))
      (segment (start 5 5) (end 15 5) (width 0.2) (layer "In2.Cu") (net 1) (uuid "t2"))
      (via (at 15 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v2"))
      (segment (start 15 5) (end 18 5) (width 0.2) (layer "B.Cu") (net 1) (uuid "t3"))'''
    result = analyze(tmp_path, copper)
    net = next(item for item in result["nets"] if item["net_name"] == "SIG")
    assert net["status"] == "pass", net


def test_a_blind_via_does_not_reach_a_layer_outside_its_span(tmp_path: Path) -> None:
    copper = '''
      (segment (start 2 5) (end 5 5) (width 0.2) (layer "F.Cu") (net 1) (uuid "t1"))
      (via blind (at 5 5) (size 0.6) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 1) (uuid "v1"))
      (segment (start 5 5) (end 15 5) (width 0.2) (layer "In2.Cu") (net 1) (uuid "t2"))
      (via (at 15 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v2"))
      (segment (start 15 5) (end 18 5) (width 0.2) (layer "B.Cu") (net 1) (uuid "t3"))'''
    result = analyze(tmp_path, copper)
    net = next(item for item in result["nets"] if item["net_name"] == "SIG")
    assert net["status"] == "fail", net
