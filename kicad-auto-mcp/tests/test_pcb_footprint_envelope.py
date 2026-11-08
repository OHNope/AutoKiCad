"""The placement envelope covers pads and silk that a library courtyard leaves out.

Regression for the SC035HGS camera adapter: Camera_Sub:FFC_24P_0P5's courtyard (+-5.6 x +-1.85)
excludes its 2 x 2.5 mm mounting pads at x = +-7.44, the pad-distance pass parked SW1 0.01 mm
from J2 pad 25, and the placement gate called it legal.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import jsonschema
import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_displacement import plan_pad_distance_refinement
from kicad_auto_mcp.pcb.pcb_footprint_envelope import envelope_area_mm2
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement


FFC = '''(footprint "Camera_Sub:FFC_24P_0P5" (layer "F.Cu") (uuid "0a789533-312f-5a39-87ee-73c12f69f7f3") (at 20 20)
    (property "Reference" "J2")
    (fp_rect (start -5.6 -1.85) (end 5.6 1.85) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -1 0.5) (size 0.6 1) (layers "F.Cu") (net 1 "SIG") (uuid "bf7618da-e54b-5092-9a0b-72942f8cb911"))
    (pad "2" smd rect (at 1 0.5) (size 0.6 1) (layers "F.Cu") (net 0 "") (uuid "34efc3f6-bf45-5efa-b7d7-819a47ec2b5c"))
    (pad "25" smd rect (at 7.44 0) (size 2 2.5) (layers "F.Cu") (net 0 "") (uuid "ffd6e646-1262-5338-ad94-39d0dd23ec94"))
    (pad "26" smd rect (at -7.44 0) (size 2 2.5) (layers "F.Cu") (net 0 "") (uuid "e430d5e2-2ca0-5b6c-975c-664bbfddffc7")))'''


def switch(x: float, *, uuid: str = "fp-sw1", reference: str = "SW1") -> str:
    footprint_uuid = str(uuid5(NAMESPACE_URL, "kicad-auto-test:" + uuid))
    pad_1 = str(uuid5(NAMESPACE_URL, "kicad-auto-test:pad-" + uuid + "-1"))
    pad_2 = str(uuid5(NAMESPACE_URL, "kicad-auto-test:pad-" + uuid + "-2"))
    return f'''(footprint "Camera_Sub:SW" (layer "F.Cu") (uuid "{footprint_uuid}") (at {x} 20)
    (property "Reference" "{reference}")
    (fp_rect (start -2.6 -1.4) (end 2.6 1.4) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -1.8 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "{pad_1}"))
    (pad "2" smd rect (at 1.8 0) (size 1 1) (layers "F.Cu") (net 0 "") (uuid "{pad_2}")))'''


# Courtyard +-1.28 x +-0.41 under pads reaching y = +-0.46: protrudes 0.05 mm, overlaps the rest.
C0603 = '''(footprint "Camera_Sub:C0603" (layer "F.Cu") (uuid "0e1bd0d6-1b16-5d43-a6db-4b932fac80c3") (at 10 32)
    (property "Reference" "C1")
    (fp_rect (start -1.28 -0.41) (end 1.28 0.41) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.75 0) (size 0.96 0.92) (layers "F.Cu") (net 0 "") (uuid "53e09656-c254-5dba-ac2e-8ca66de8797e"))
    (pad "2" smd rect (at 0.75 0) (size 0.96 0.92) (layers "F.Cu") (net 0 "") (uuid "9827fcf1-0ccf-58a9-a9f3-f1e69565ec2f")))'''


def silked(x: float, *, uuid: str, reference: str) -> str:
    """A part whose silk bar sits 0.5 mm outside its own courtyard, like the Camera_Sub 0402s."""
    return f'''(footprint "Camera_Sub:SILKED" (layer "F.Cu") (uuid "{uuid}") (at {x} 8)
    (property "Reference" "{reference}")
    (fp_rect (start -1 -0.5) (end 1 0.5) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
    (fp_line (start -1 -1) (end 1 -1) (stroke (width 0.1) (type solid)) (layer "F.SilkS"))
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 0 "") (uuid "pad-{uuid}-1")))'''


def plain(x: float, y: float, *, uuid: str, reference: str) -> str:
    return f'''(footprint "Test:PLAIN" (layer "F.Cu") (uuid "{uuid}") (at {x} {y})
    (property "Reference" "{reference}")
    (fp_rect (start -1 -0.5) (end 1 0.5) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 0 "") (uuid "pad-{uuid}-1")))'''


SOT23_5_PADS = (("1", -1.5751, -0.95), ("2", -1.5751, 0), ("3", -1.5751, 0.95),
                ("4", 1.5751, 0.95), ("5", 1.5751, -0.95))


def sot23_5(y: float, *, uuid: str, reference: str, fab: bool = False) -> str:
    """Camera_Sub:SOT23-5 (Allegro import): courtyard on the pad box, the body only as silk.

    The courtyard is +-1.2 mm along the body axis while the 2.9 mm body reaches +-1.45 mm; the
    only body outline is four silk lines at +-0.875 x +-1.525.  ``fab`` adds the F.Fab body a
    KiCad library would carry.
    """
    silk = " ".join(
        f'(fp_line (start {a}) (end {b}) (stroke (width 0.1016) (type default)) (layer "F.SilkS"))'
        for a, b in (("-0.875 -1.525", "-0.875 1.525"), ("-0.875 1.525", "0.875 1.525"),
                     ("0.875 -1.525", "-0.875 -1.525"), ("0.875 1.525", "0.875 -1.525")))
    body = ('(fp_rect (start -0.8 -1.45) (end 0.8 1.45) (stroke (width 0.1) (type default)) '
            '(fill none) (layer "F.Fab"))') if fab else ""
    pads = " ".join(f'(pad "{number}" smd oval (at {x} {y_pad} 90) (size 0.5 1) '
                    f'(layers "F.Cu" "F.Paste" "F.Mask") (net 0 "") (uuid "pad-{uuid}-{number}"))'
                    for number, x, y_pad in SOT23_5_PADS)
    return f'''(footprint "Camera_Sub:SOT23-5" (layer "F.Cu") (uuid "{uuid}") (at 30 {y})
    (property "Reference" "{reference}")
    {silk} {body}
    (fp_rect (start -2.0749 1.1999) (end 2.0749 -1.1999) (stroke (width 0.1) (type default)) (fill no) (layer "F.CrtYd"))
    {pads})'''


def board(*footprints: str) -> str:
    body = "\n  ".join(footprints)
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "SIG")
  {body}
  (gr_line (start 0 0) (end 60 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 60 0) (end 60 40) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 60 40) (end 0 40) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 0 40) (end 0 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts")))'''


def _write(tmp_path: Path, text: str, name: str = "board.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _footprints(path: Path) -> dict[str, dict]:
    return {item["reference"]: item for item in read_pcb_graph(path)["objects"]["footprints"]}


def _pair(result: dict, first: str, second: str) -> list[dict]:
    return [item for item in result["envelope_collisions"]
            if {item["first"]["reference"], item["second"]["reference"]} == {first, second}]


def test_courtyard_that_excludes_its_own_pads_is_extended_by_them(tmp_path: Path) -> None:
    path = _write(tmp_path, board(FFC, switch(40), C0603, plain(50, 32, uuid="fp-p", reference="P1")))
    graph = read_pcb_graph(path)
    footprints = {item["reference"]: item for item in graph["objects"]["footprints"]}

    j2 = footprints["J2"]["placement_envelope"]
    assert j2["source"] == "courtyard"            # KiCad's own outline is still named
    assert j2["envelope_source"] == "courtyard+pads"
    assert j2["polygon_roles"] == ["courtyard", "pad:25", "pad:26"]
    assert j2["base_local_bbox"] == {"min_x_mm": -5.6, "min_y_mm": -1.85,
                                     "max_x_mm": 5.6, "max_y_mm": 1.85}
    assert j2["local_bbox"]["max_x_mm"] == pytest.approx(8.44)
    assert footprints["J2"]["bbox"]["max_x_mm"] == pytest.approx(28.44)
    [diagnostic] = j2["diagnostics"]
    assert diagnostic["code"] == "courtyard_smaller_than_pads"
    assert diagnostic["pad_numbers"] == ["25", "26"]
    assert diagnostic["max_protrusion_mm"] == pytest.approx(2.84)

    # A pad that overlaps the courtyard it protrudes from is counted once.
    c1 = footprints["C1"]["placement_envelope"]
    assert c1["envelope_source"] == "courtyard+pads"
    assert c1["diagnostics"][0]["max_protrusion_mm"] == pytest.approx(0.05)
    assert envelope_area_mm2(c1) == pytest.approx(2.56 * 0.82 + 2 * 2 * 0.96 * 0.05)

    # A courtyard that covers its pads is exactly what it was.
    p1 = footprints["P1"]["placement_envelope"]
    assert (p1["envelope_source"], p1["polygon_roles"], p1["diagnostics"]) == \
        ("courtyard", ["courtyard"], [])
    assert "base_local_bbox" not in p1

    schema_path = (Path(__file__).parents[2] /
                   "docs/contracts/pcb-generation/schemas/pcb_graph.v1.schema.json")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(json.loads(json.dumps(graph)))


def test_gate_blocks_a_part_beside_an_excluded_pad_and_says_kicad_would_not(tmp_path: Path) -> None:
    # SW1's courtyard starts at 28.45; J2 pad 25 ends at 28.44.  The courtyards are 4.85 mm apart.
    result = validate_placement(_write(tmp_path, board(FFC, switch(31.05))), clearance_mm=0.2)

    assert result["gate"]["passed"] is False
    [finding] = _pair(result, "J2", "SW1")
    assert finding["envelope_basis"] == "pad_extension"
    assert finding["kicad_courtyard_overlap"] is False
    assert finding["exact_separation_mm"] == pytest.approx(0.01)
    assert finding["shortfall_mm"] == pytest.approx(0.39)
    roles = {finding["witness"]["first_polygon_role"], finding["witness"]["second_polygon_role"]}
    assert roles == {"pad:25", "courtyard"}
    assert result["gate"]["envelope_collision_basis_counts"]["pad_extension"] == 1
    assert result["gate"]["kicad_courtyard_overlap_count"] == 0
    [library] = [item for item in result["envelope_diagnostics"]
                 if item["library_id"] == "Camera_Sub:FFC_24P_0P5"]
    assert library["references"] == ["J2"]
    assert library["diagnostics"][0]["code"] == "courtyard_smaller_than_pads"


def test_overlapping_courtyards_keep_kicad_semantics(tmp_path: Path) -> None:
    result = validate_placement(_write(tmp_path, board(FFC, switch(24))), clearance_mm=0.2)

    [finding] = _pair(result, "J2", "SW1")
    assert finding["kind"] == "envelope_overlap"
    assert finding["envelope_basis"] == "base_envelope"
    assert finding["kicad_courtyard_overlap"] is True


def test_silk_past_the_courtyard_blocks_by_default_and_is_informative_when_excluded(
        tmp_path: Path) -> None:
    # S2's courtyard ends at y = 6.8 and S1's starts at 7.5, but S1's silk bar reaches up to 6.95.
    path = _write(tmp_path, board(silked(20, uuid="fp-s1", reference="S1"),
                                  plain(20, 6.3, uuid="fp-s2", reference="S2")))
    assert _footprints(path)["S1"]["placement_envelope"]["envelope_source"] == "courtyard+silk"

    strict = validate_placement(path, clearance_mm=0.1)
    assert strict["gate"]["passed"] is False
    [finding] = _pair(strict, "S1", "S2")
    assert finding["envelope_basis"] == "silk_extension"
    assert finding["kicad_courtyard_overlap"] is False
    assert "silk_extended_envelope" in strict["checks"]

    relaxed = validate_placement(path, clearance_mm=0.1, include_silk_extent=False)
    assert relaxed["gate"]["passed"] is True
    assert relaxed["scope"]["include_silk_extent"] is False
    [informative] = relaxed["silk_clearance_findings"]
    assert informative["kind"] == "silk_clearance" and informative["blocking"] is False
    assert relaxed["gate"]["silk_clearance_informative_count"] == 1
    assert relaxed["envelope_diagnostics"][0]["diagnostics"][0]["enforced"] is False


def test_pad_distance_pass_cannot_park_a_part_on_an_excluded_pad(tmp_path: Path) -> None:
    # SIG pulls SW1 left toward J2.  Measured against the courtyard alone, the 5 mm trust region
    # lets SW1 reach x = 31, where its courtyard covers the last 0.04 mm of mounting pad 25.
    path = _write(tmp_path, board(FFC.replace('(at 20 20)', '(at 20 20) (locked yes)', 1),
                                  switch(36)))
    plan = plan_pad_distance_refinement(path, clearance_mm=0.2, trust_region_mm=5.0,
                                        grid_mm=0.25, max_candidates_per_footprint=2000,
                                        max_rounds=1)
    assert plan["status"] == "planned"
    assert plan["constraints"]["include_silk_extent"] is True

    # Measured on the copper itself, not through any envelope: SW1's courtyard keeps the pair
    # clearance from pad 25 (x 26.44..28.44, y 18.75..21.25).
    [moved] = [item for item in plan["moved_footprints"] if item["reference"] == "SW1"]
    x, y, _ = moved["to"]
    gap = math.hypot(max(0.0, (x - 2.6) - 28.44, 26.44 - (x + 2.6)),
                     max(0.0, (y - 1.4) - 21.25, 18.75 - (y + 1.4)))
    assert gap >= 0.4 - 1e-6

    applied = tmp_path / "applied.kicad_pcb"
    shutil.copy(path, applied)
    write_board_operations(applied, plan["operations"])
    assert validate_placement(applied, clearance_mm=0.2)["gate"]["envelope_collision_count"] == 0


def test_sot23_bodies_touching_at_2p9_mm_pitch_fail_the_gate(tmp_path: Path) -> None:
    # JLCPCB rejected the SC035HGS PCBA order: U2/U3 sat long-axis-in-line at 2.9 mm, so their
    # 2.9 mm bodies touched, while KiCad DRC, the courtyard gate and pcb-review all passed.
    pair = [sot23_5(20, uuid="fp-u2", reference="U2"), sot23_5(22.9, uuid="fp-u3", reference="U3")]
    path = _write(tmp_path, board(*pair))
    envelope = _footprints(path)["U2"]["placement_envelope"]
    assert envelope["envelope_source"] == "courtyard+silk"
    assert {item["code"] for item in envelope["diagnostics"]} == {
        "courtyard_smaller_than_silk", "courtyard_hugs_pads"}

    with_silk = validate_placement(path, clearance_mm=0.127)
    assert with_silk["gate"]["passed"] is False
    [finding] = _pair(with_silk, "U2", "U3")
    assert finding["envelope_basis"] == "silk_extension"
    assert finding["kicad_courtyard_overlap"] is False

    # Without silk and without a fab body nothing but the pads is left: the gate passes, but
    # it says the courtyard hugs the pads, i.e. that it cannot see the bodies.
    bare = validate_placement(path, clearance_mm=0.127, include_silk_extent=False)
    assert bare["gate"]["passed"] is True
    assert bare["gate"]["envelope_diagnostic_counts"]["courtyard_hugs_pads"] == 2
    [library] = bare["envelope_diagnostics"]
    hug = next(item for item in library["diagnostics"] if item["code"] == "courtyard_hugs_pads")
    assert hug["enforced"] is False and hug["max_margin_mm"] == pytest.approx(-0.0001)


def test_fab_body_past_the_courtyard_is_part_of_the_envelope(tmp_path: Path) -> None:
    path = _write(tmp_path, board(sot23_5(20, uuid="fp-u2", reference="U2", fab=True),
                                  sot23_5(22.9, uuid="fp-u3", reference="U3", fab=True)))
    envelope = _footprints(path)["U2"]["placement_envelope"]
    assert envelope["envelope_source"] == "courtyard+fab+silk"
    assert "fab_body" in envelope["polygon_roles"]
    fab = next(item for item in envelope["diagnostics"] if item["code"] == "courtyard_smaller_than_fab")
    assert fab["max_protrusion_mm"] == pytest.approx(0.2501)

    # Dropping silk never lets the bodies touch: the fab body alone fails the pair.
    result = validate_placement(path, clearance_mm=0.127, include_silk_extent=False)
    assert result["gate"]["passed"] is False
    [finding] = _pair(result, "U2", "U3")
    assert finding["envelope_basis"] == "fab_extension"
    assert finding["exact_separation_mm"] == pytest.approx(0.0)
    assert result["gate"]["envelope_collision_basis_counts"]["fab_extension"] == 1

    schema_path = (Path(__file__).parents[2] /
                   "docs/contracts/pcb-generation/schemas/pcb_graph.v1.schema.json")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(json.loads(json.dumps(read_pcb_graph(path))))
