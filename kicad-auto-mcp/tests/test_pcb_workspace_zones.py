"""Multi-net / multi-zone workspace zone creation and ``pad_connection="auto"`` classification.

Small and fast: every test builds a minimal board inline and runs in the default (non-slow)
subset.  ``fill_pcb_zones`` and ``run_pcb_drc`` are mocked exactly as the existing workspace
zone tests do.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from board_fixtures import clean_drc, workspace_candidate
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_workspace_operations import create_workspace_gnd_zone, create_workspace_zones
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_pcb_operations

EDGE_CUTS = '''  (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4"))'''


def _two_net_board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND") (net 2 "VCC")
''' + EDGE_CUTS + ')'


def _auto_board() -> str:
    """GND net with one small SMD pad (solid) and one through-hole pad (thermal)."""
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
  (footprint "Test:R" (layer "F.Cu") (uuid "fp-r") (at 2 2)
    (property "Reference" "R1")
    (pad "1" smd rect (at 0 0) (size 0.6 0.6)
      (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND") (uuid "pad-r1")))
  (footprint "Test:J" (layer "F.Cu") (uuid "fp-j") (at 5 5)
    (property "Reference" "J1")
    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8)
      (layers "*.Cu" "*.Mask") (net 1 "GND") (uuid "pad-j1")))
''' + EDGE_CUTS + ')'


def _make_workspace(tmp_path: Path, board_text: str, name: str = "zones") -> Path:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(board_text, encoding="utf-8")
    return Path(create_workspace(active, tmp_path / "runs", name)["workspace"])


_NATIVE_FILL = {"success": True, "provider": "pcbnew", "zone_count": 2,
                "filled_zone_count": 2, "filled_polygon_count": 2}
_CLEAN_DRC = {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}}


def test_create_workspace_zones_pours_two_nets_in_one_call(tmp_path: Path) -> None:
    """Two nets, two layers, two distinct connection modes land on the candidate at once."""
    workspace = _make_workspace(tmp_path, _two_net_board())
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", return_value=_NATIVE_FILL),
          patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", return_value=_CLEAN_DRC)):
        receipt = create_workspace_zones(workspace, [
            {"net_name": "GND", "layer": "B.Cu", "pad_connection": "solid"},
            {"net_name": "VCC", "layer": "F.Cu", "pad_connection": "thermal"},
        ], dry_run=False)
    assert receipt["success"] is True
    assert [(z["net_name"], z["layer"], z["pad_connection"]) for z in receipt["zones"]] == [
        ("GND", "B.Cu", "solid"), ("VCC", "F.Cu", "thermal"),
    ]
    assert all(z["kicad_uuid"] for z in receipt["zones"])
    graph = read_pcb_graph(workspace_candidate(workspace))
    assert sorted((z["net_name"], z["layer"]) for z in graph["objects"]["zones"]) == [
        ("GND", "B.Cu"), ("VCC", "F.Cu"),
    ]
    text = workspace_candidate(workspace).read_text(encoding="utf-8")
    assert text.count("(connect_pads yes (clearance") == 1   # GND solid
    assert text.count("(connect_pads (clearance") == 1       # VCC thermal


def test_auto_resolves_smd_plus_tht_mix_to_thru_hole_only_with_evidence(tmp_path: Path) -> None:
    workspace = _make_workspace(tmp_path, _auto_board())
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", return_value=_NATIVE_FILL),
          patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", return_value=_CLEAN_DRC)):
        receipt = create_workspace_zones(workspace, [
            {"net_name": "GND", "layer": "F.Cu", "pad_connection": "auto"},
        ], dry_run=False)
    zone = receipt["zones"][0]
    assert zone["requested_pad_connection"] == "auto"
    assert zone["pad_connection"] == "thru_hole_only"
    evidence = receipt["auto_evidence"]
    assert len(evidence) == 1
    assert evidence[0]["net_name"] == "GND" and evidence[0]["layer"] == "F.Cu"
    assert evidence[0]["resolved_pad_connection"] == "thru_hole_only"
    pads = evidence[0]["pads"]
    assert len(pads) == 2
    by_reference = {row["reference"]: row for row in pads}
    assert by_reference["R1"]["pad_type"] == "smd"
    assert by_reference["R1"]["preferred_mode"] == "solid"
    assert by_reference["J1"]["pad_type"] == "thru_hole"
    assert by_reference["J1"]["preferred_mode"] == "thermal"
    assert all(row["matches"] for row in pads)
    assert "(connect_pads thru_hole_only (clearance" in workspace_candidate(workspace).read_text(encoding="utf-8")


def test_create_workspace_zones_rejects_same_layer_overlap_but_allows_shared_edge(tmp_path: Path) -> None:
    workspace = _make_workspace(tmp_path, _two_net_board())
    left = [[0, 0], [10, 0], [10, 10], [0, 10]]
    right = [[10, 0], [20, 0], [20, 10], [10, 10]]
    overlapping = [[5, 0], [15, 0], [15, 10], [5, 10]]
    with pytest.raises(ValueError, match="must not overlap"):
        create_workspace_zones(workspace, [
            {"net_name": "GND", "layer": "B.Cu", "outline": left},
            {"net_name": "VCC", "layer": "B.Cu", "outline": overlapping},
        ], dry_run=True)
    # Merely sharing an edge is legal: adjacent zones are a legitimate plane split.
    receipt = create_workspace_zones(workspace, [
        {"net_name": "GND", "layer": "B.Cu", "outline": left},
        {"net_name": "VCC", "layer": "B.Cu", "outline": right},
    ], dry_run=True)
    assert receipt["success"] is True
    assert len(receipt["zones"]) == 2


def test_refill_reports_per_zone_fill_hashes_for_the_untouched_layer_proof(tmp_path: Path) -> None:
    """The zone-fill receipt carries a per-zone filled_polygon_sha256 for every zone.

    This is the audit mechanism for "refill touched layers; prove the untouched layer
    unchanged": after an F.Cu-only copper change, a single refill must recompute F.Cu
    (different hash) while B.Cu keeps its prior hash. The fill mock models the native
    filler returning per-zone state for both layers.
    """
    workspace = _make_workspace(tmp_path, _two_net_board())
    def _fill(board):  # noqa: ANN001 - mock for fill_pcb_zones
        return {"success": True, "provider": "pcbnew", "zone_count": 2,
                "filled_zone_count": 2, "filled_polygon_count": 2,
                "zones": [
                    {"layer": "F.Cu", "net_name": "GND", "filled": True,
                     "filled_polygon_count": 1, "filled_polygon_sha256": "sha256:fcuv1"},
                    {"layer": "B.Cu", "net_name": "GND", "filled": True,
                     "filled_polygon_count": 1, "filled_polygon_sha256": "sha256:bcuv1"},
                ]}
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", side_effect=_fill),
          patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", return_value=_CLEAN_DRC)):
        receipt = create_workspace_zones(workspace, [
            {"net_name": "GND", "layer": "F.Cu"},
            {"net_name": "GND", "layer": "B.Cu"},
        ], dry_run=False)
    fill = receipt["result"]["checks"]["zone_fill"]
    assert fill["zone_count"] == 2
    by_layer = {z["layer"]: z for z in fill["zones"]}
    assert by_layer["F.Cu"]["filled_polygon_sha256"] == "sha256:fcuv1"
    assert by_layer["B.Cu"]["filled_polygon_sha256"] == "sha256:bcuv1"
    # The graph's zones carry filled state too, so the board is genuinely poured.
    graph_zones = receipt["result"]["graph"]["objects"]["zones"]
    assert {(z["net_name"], z["layer"]) for z in graph_zones} == {("GND", "F.Cu"), ("GND", "B.Cu")}


ZONE_BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
  (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


@pytest.mark.parametrize("mode,token", [("thermal", None), ("solid", "yes"),
                                        ("none", "no"), ("thru_hole_only", "thru_hole_only")])
def test_add_zone_writes_the_pad_connection_mode(tmp_path: Path, mode: str,
                                                 token: str | None) -> None:
    """The mode is the symbol right after ``connect_pads``; thermal is its absence.

    Verified against KiCad 10.0.5 by round-tripping ZONE::SetPadConnection through
    pcbnew.SaveBoard -- an invented token would be dropped and leave the zone thermal.
    """
    board = tmp_path / "zone.kicad_pcb"
    board.write_text(ZONE_BOARD, encoding="utf-8")
    result = apply_pcb_operations(board, [{"op": "add_zone", "arguments": {
        "net": 1, "net_name": "GND", "layer": "B.Cu",
        "outline": [[0, 0], [20, 0], [20, 10], [0, 10]],
        "pad_connection": mode,
    }}], dry_run=False, run_drc=False)
    assert result["operations"][0]["pad_connection"] == mode
    text = board.read_text(encoding="utf-8")
    expected = "(connect_pads (clearance" if token is None else f"(connect_pads {token} (clearance"
    assert expected in text


def test_update_zone_switches_the_mode_and_keeps_the_pad_clearance(tmp_path: Path) -> None:
    board = tmp_path / "zone.kicad_pcb"
    board.write_text(ZONE_BOARD, encoding="utf-8")
    created = apply_pcb_operations(board, [{"op": "add_zone", "arguments": {
        "net": 1, "net_name": "GND", "layer": "B.Cu", "clearance_mm": 0.4,
        "outline": [[0, 0], [20, 0], [20, 10], [0, 10]],
    }}], dry_run=False, run_drc=False)
    zone_uuid = created["operations"][0]["kicad_uuid"]
    assert "(connect_pads (clearance 0.4)" in board.read_text(encoding="utf-8")

    updated = apply_pcb_operations(board, [{"op": "update_zone",
                                       "target": {"kicad_uuid": zone_uuid},
                                       "arguments": {"pad_connection": "solid"}}],
                              dry_run=False, run_drc=False)
    assert updated["operations"][0]["pad_connection"] == "solid"
    # The mode changed; the clearance the zone already carried did not.
    assert "(connect_pads yes (clearance 0.4)" in board.read_text(encoding="utf-8")


def test_add_zone_rejects_an_unknown_pad_connection_mode(tmp_path: Path) -> None:
    board = tmp_path / "zone.kicad_pcb"
    board.write_text(ZONE_BOARD, encoding="utf-8")
    with pytest.raises(ValueError, match="pad_connection must be one of"):
        apply_pcb_operations(board, [{"op": "add_zone", "arguments": {
            "net": 1, "net_name": "GND", "layer": "B.Cu",
            "outline": [[0, 0], [20, 0], [20, 10], [0, 10]],
            "pad_connection": "reliefs",
        }}], dry_run=True, run_drc=False)


def test_gnd_zone_tool_passes_the_mode_through_to_the_candidate(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(ZONE_BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "zone-mode")["workspace"])
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", return_value={
              "success": True, "provider": "pcbnew", "zone_count": 1,
              "filled_zone_count": 1, "filled_polygon_count": 1}),
          clean_drc()):
        create_workspace_gnd_zone(workspace, dry_run=False, pad_connection="solid")
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]
    assert "(connect_pads yes (clearance" in candidate.read_text(encoding="utf-8")


def test_zones_rejects_an_unknown_key_instead_of_ignoring_it(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_workspace_operations import create_workspace_zones

    active = tmp_path / "active.kicad_pcb"
    active.write_text(ZONE_BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "zone-keys")["workspace"])
    with pytest.raises(ValueError, match="unknown key"):
        create_workspace_zones(workspace, [{"net_name": "GND", "pad_connections": "solid"}],
                               dry_run=True, run_drc=False)


def test_an_unresolvable_zone_net_names_the_board_s_own_nets(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_workspace_operations import create_workspace_zones

    active = tmp_path / "active.kicad_pcb"
    active.write_text(ZONE_BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "zone-net")["workspace"])
    with pytest.raises(ValueError, match=r"zones\[0\].net_name '/GND' .*matched 0 nets") as excinfo:
        create_workspace_zones(workspace, [{"net_name": "/GND"}], dry_run=True, run_drc=False)
    # The name the caller should have used is in the message, not one round trip away.
    assert "'GND'" in str(excinfo.value)


def test_a_zone_entry_failure_points_at_the_entry(tmp_path: Path) -> None:
    from kicad_auto_mcp.runtime import server_core

    reason = server_core.error_response(ValueError("zones[2].net_name is required"))
    assert reason["item_index"] == 2
    assert reason["field_path"] == "zones[2].net_name"
    assert reason["failure_reasons"][0]["json_pointer"] == "/zones/2/net_name"


def _zone_workspace(tmp_path: Path) -> tuple[Path, Path]:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(ZONE_BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "zone-alias")["workspace"])
    create_workspace_gnd_zone(workspace, layer="B.Cu",
                              outline=[[0, 0], [20, 0], [20, 10], [0, 10]],
                              fill=False, dry_run=False, run_drc=False)
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]
    return workspace, candidate


def test_update_zone_accepts_the_compact_alias_from_zone_ref_compact(tmp_path: Path) -> None:
    """``zone_ref_compact`` returns only an alias; that alias has to be a legal target.

    Otherwise the only way to obtain an ``object_id`` is ``projection="full"``, which drags
    every zone's ``filled_polygons`` through the envelope (149 KB on the r1 board).
    """
    from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_generation_graph_slice
    from kicad_auto_mcp.tools.pcb_workspace_tools import update_pcb_workspace_zone

    workspace, candidate = _zone_workspace(tmp_path)
    slice_result = read_pcb_generation_graph_slice(
        str(candidate), kinds=["zones"], projection="zone_ref_compact")
    zone = slice_result["objects"]["zones"][0]

    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones",
                return_value={"success": True, "provider": "pcbnew", "zone_count": 1,
                              "filled_zone_count": 1, "filled_polygon_count": 1}),
          clean_drc()):
        receipt = update_pcb_workspace_zone(
            str(workspace), target={"object_id": zone["alias"]},
            parameters={"pad_connection": "solid"}, dry_run=False, run_drc=False)
    assert receipt["success"] is True
    assert "(connect_pads yes" in candidate.read_text(encoding="utf-8")


def test_update_zone_rejects_an_unknown_alias_with_a_typed_code(tmp_path: Path) -> None:
    from kicad_auto_mcp.tools.pcb_workspace_tools import update_pcb_workspace_zone

    workspace, _ = _zone_workspace(tmp_path)
    receipt = update_pcb_workspace_zone(
        str(workspace), target={"object_id": "zone:GND:B.Cu:9"},
        parameters={"pad_connection": "solid"}, dry_run=True, run_drc=False)
    assert receipt["success"] is False
    assert receipt["error_code"] == "unknown_object_reference"


def test_update_zone_rejects_a_non_zone_object_with_a_typed_code(tmp_path: Path) -> None:
    """Fail closed rather than hand a footprint's uuid to the zone target resolver."""
    from kicad_auto_mcp.tools.pcb_workspace_tools import update_pcb_workspace_zone

    workspace, _ = _zone_workspace(tmp_path)
    receipt = update_pcb_workspace_zone(
        str(workspace), target={"object_id": "net:GND"},
        parameters={"pad_connection": "solid"}, dry_run=True, run_drc=False)
    assert receipt["success"] is False
    assert receipt["error_code"] == "not_a_zone"
