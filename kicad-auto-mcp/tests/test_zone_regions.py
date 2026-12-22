"""Same-net same-layer zones split by region and never overlap."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from board_fixtures import create_zones


_EDGE = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
  (gr_rect (start 0 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e"))
)'''


def test_same_net_same_layer_zones_split_by_region_but_never_overlap(tmp_path: Path) -> None:
    active = tmp_path / "zones.kicad_pcb"
    active.write_text(_EDGE, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "zones")["workspace"])
    left = [[0, 0], [10, 0], [10, 10], [0, 10]]
    right = [[10, 0], [20, 0], [20, 10], [10, 10]]
    receipt = create_zones(workspace, [
        {"net_name": "GND", "layer": "B.Cu", "outline": left, "pad_connection": "solid"},
        {"net_name": "GND", "layer": "B.Cu", "outline": right, "pad_connection": "thermal"},
    ], fill=False, dry_run=True, run_drc=False)
    assert [z["pad_connection"] for z in receipt.detail["zones"]] == ["solid", "thermal"]
    with pytest.raises(ValueError, match="duplicate zone .*overlap"):
        create_zones(workspace, [
            {"net_name": "GND", "layer": "B.Cu", "outline": left},
            {"net_name": "GND", "layer": "B.Cu", "outline": [[5, 0], [15, 0], [15, 10], [5, 10]]},
        ], fill=False, dry_run=True, run_drc=False)
    # Against a zone already on the candidate: the adjacent region is fine, an overlap is not.
    create_zones(workspace, [{"net_name": "GND", "layer": "B.Cu", "outline": left}],
                           fill=False, dry_run=False, run_drc=False)
    create_zones(workspace, [{"net_name": "GND", "layer": "B.Cu", "outline": right}],
                           fill=False, dry_run=True, run_drc=False)
    with pytest.raises(ValueError, match="already has a zone .* overlaps"):
        create_zones(workspace, [{"net_name": "GND", "layer": "B.Cu", "outline": left}],
                               fill=False, dry_run=True, run_drc=False)
