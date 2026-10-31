"""Assembly body spacing and courtyard sanity, the measurements behind pcb-review's
``pcb.assembly.body_spacing`` / ``pcb.footprint.courtyard_sanity``.

JLCPCB rejected the SC035HGS v0.9.1 PCBA order because Camera_Sub:SOT23-5 bodies touched at
2.9 mm pitch.  The imported footprint's courtyard was the pad box and its body only silk; upstream
bdbdedb redrew it with an F.Fab body and a courtyard around pads and body.  Every variant of that
library must still report the two bodies as touching.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_body_spacing import assembly_body_report
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement


SILK = " ".join(
    f'(fp_line (start {a}) (end {b}) (stroke (width 0.1016) (type default)) (layer "F.SilkS"))'
    for a, b in (("-0.875 -1.525", "-0.875 1.525"), ("-0.875 1.525", "0.875 1.525"),
                 ("0.875 -1.525", "-0.875 -1.525"), ("0.875 1.525", "0.875 -1.525")))
PAD_BOX_COURTYARD = ('(fp_rect (start -2.0749 1.1999) (end 2.0749 -1.1999) (stroke (width 0.1) '
                     '(type default)) (fill no) (layer "F.CrtYd"))')
# Upstream bdbdedb: courtyard = pads U body grown by 0.15 mm; F.Fab = body with a pin-1 chamfer.
REDRAWN_COURTYARD = ('(fp_poly (pts (xy 0.95 -1.35) (xy 2.23 -1.35) (xy 2.23 1.35) (xy 0.95 1.35) '
                     '(xy 0.95 1.6) (xy -0.95 1.6) (xy -0.95 1.35) (xy -2.23 1.35) (xy -2.23 -1.35) '
                     '(xy -0.95 -1.35) (xy -0.95 -1.6) (xy 0.95 -1.6)) (stroke (width 0.05) '
                     '(type solid)) (fill no) (layer "F.CrtYd"))')
REDRAWN_FAB = ('(fp_poly (pts (xy -0.4 -1.45) (xy 0.8 -1.45) (xy 0.8 1.45) (xy -0.8 1.45) '
               '(xy -0.8 -1.05)) (stroke (width 0.1) (type solid)) (fill no) (layer "F.Fab"))')
PADS = " ".join(f'(pad "{n}" smd oval (at {x} {y} 90) (size 0.5 1) (layers "F.Cu" "F.Paste" "F.Mask") '
                f'(net 0 "") (uuid "{{ref}}-p{n}"))'
                for n, x, y in (("1", -1.5751, -0.95), ("2", -1.5751, 0), ("3", -1.5751, 0.95),
                                ("4", 1.5751, 0.95), ("5", 1.5751, -0.95)))


def _board(tmp_path: Path, courtyard: str, fab: str, pitch: float = 2.9) -> Path:
    parts = [f'(footprint "Camera_Sub:SOT23-5" (layer "F.Cu") (uuid "fp-{ref}") (at 30 {y}) '
             f'(property "Reference" "{ref}") (attr smd) {SILK} {courtyard} {fab} '
             f'{PADS.replace("{ref}", ref)})'
             for ref, y in (("U2", 20.0), ("U3", 20.0 + pitch))]
    edges = " ".join(f'(gr_line (start {a}) (end {b}) (stroke (width 0.05) (type solid)) '
                     f'(layer "Edge.Cuts"))'
                     for a, b in (("0 0", "60 0"), ("60 0", "60 40"), ("60 40", "0 40"),
                                  ("0 40", "0 0")))
    path = tmp_path / "board.kicad_pcb"
    path.write_text('(kicad_pcb (version 20240108) (generator pcbnew) '
                    '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
                    f'(net 0 "") {" ".join(parts)} {edges})\n', encoding="utf-8")
    return path


@pytest.mark.parametrize(("courtyard", "fab", "codes", "body", "gap", "gate_basis"), [
    # The imported library: pad-box courtyard, body only on silk.  The placement gate without
    # silk sees pads alone; the review's silk proxy still catches the pair.
    (PAD_BOX_COURTYARD, "", {"courtyard_excludes_silk_outline", "courtyard_hugs_pads"},
     "silk_outline", -0.15, None),
    # An F.Fab body past a pad-only courtyard: the fab body extends the envelope and is the body.
    (PAD_BOX_COURTYARD, REDRAWN_FAB, {"courtyard_excludes_fab_body", "courtyard_hugs_pads"},
     "fab", 0.0, "fab_extension"),
    # Upstream bdbdedb: nothing wrong with the courtyard, which now overlaps like KiCad sees it.
    (REDRAWN_COURTYARD, REDRAWN_FAB, set(), "fab", 0.0, "base_envelope"),
])
def test_touching_sot23_bodies_are_caught_whatever_the_library_draws(
        tmp_path: Path, courtyard: str, fab: str, codes: set[str], body: str, gap: float,
        gate_basis: str | None) -> None:
    path = _board(tmp_path, courtyard, fab)
    report = assembly_body_report(path)
    assert {finding["code"] for row in report["courtyard_findings"]
            for finding in row["findings"]} == codes
    [violation] = report["violations"]
    assert (violation["refs"], violation["gap_mm"], violation["body_sources"]) == \
        (["U2", "U3"], gap, [body, body])

    gate = validate_placement(path, clearance_mm=0.127, include_silk_extent=False)
    if gate_basis is None:
        assert gate["gate"]["passed"] is True
        assert gate["gate"]["envelope_diagnostic_counts"]["courtyard_hugs_pads"] == 2
    else:
        [finding] = gate["envelope_collisions"]
        assert finding["envelope_basis"] == gate_basis
        assert finding["kicad_courtyard_overlap"] is (gate_basis == "base_envelope")


def test_a_gap_equal_to_the_minimum_passes_and_is_reported(tmp_path: Path) -> None:
    report = assembly_body_report(_board(tmp_path, REDRAWN_COURTYARD, REDRAWN_FAB, pitch=3.1))
    assert report["violations"] == []
    assert (report["closest_pairs"][0]["refs"], report["closest_pairs"][0]["gap_mm"]) == \
        (["U2", "U3"], 0.2)
    assert report["body_sources"] == {"fab": ["U2", "U3"]}
