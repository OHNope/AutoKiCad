"""Via tiers: the fabrication profile's standard and pre-approved fine via.

Camera adapter run (2026-10): J1's inner row could not escape with the 0.6/0.3 standard via, and
that was only found while routing.  The placement gate now retries such a field with the profile's
fine via, gives it to exactly the nets that need it, blocks with the user's options when even the
fine via does not fit, and the routed fine via passes KiCad DRC under the written rule.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_patch_macros import plan_fine_via_assignment
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement
from kicad_auto_mcp.pcb.pcb_via_tiers import (assignment_from_text, fine_via_assignment, net_vias_mm,
                                          project_via_tiers, with_fine_via_rule)

from test_pcb_placement_access import HEADER_NETS, _board, _header, _header_partner, _nets


def _header_board(tmp_path: Path, fine: tuple[float, float] | None) -> Path:
    """The 2x8 header whose inner row needs six exits where 0.6/0.3 vias give four."""
    board = _board(tmp_path, _nets(HEADER_NETS) + _header() + _header_partner(),
                   (5, 5, 35, 21.9))
    project = board.with_suffix(".kicad_pro")
    document = json.loads(project.read_text(encoding="utf-8"))
    document["kicad_auto"] = {"via_tiers": {
        "standard": {"diameter_mm": 0.6, "drill_mm": 0.3},
        "fine": {"diameter_mm": fine[0], "drill_mm": fine[1]} if fine else None}}
    project.write_text(json.dumps(document), encoding="utf-8")
    return board


def test_a_field_only_the_fine_via_escapes_gets_it_on_exactly_those_nets(tmp_path: Path) -> None:
    board = _header_board(tmp_path, (0.4, 0.2))

    gate = validate_placement(board, clearance_mm=0.2)
    assert gate["gate"]["passed"] is True
    [field] = gate["fanout_feasibility"]["field_findings"]
    assert (field["blocking"], field["via_tier"]) == (False, "fine")
    assignment = gate["via_tier_assignment"]
    assert assignment["status"] == "pending"
    rows = {row["net_name"]: row for row in assignment["fine_via_nets"]}
    assert set(rows) == {"S4", "S6", "S8", "S10", "S12", "S14"}
    assert rows["S4"]["pads"] == ["J1.4"]
    assert "pin_field_escape_capacity J1" in rows["S4"]["reasons"][0]

    # The op writes the gate's nets, and every router reads exactly those back.
    text, receipt = plan_fine_via_assignment(board, {"clearance_mm": 0.2})
    assert [row["net_name"] for row in receipt["nets"]] == sorted(rows)
    board.with_suffix(".kicad_dru").write_text(text, encoding="utf-8")
    vias = net_vias_mm(board)
    assert len(vias) == 6 and {tuple(via.values()) for via in vias.values()} == {(0.4, 0.2)}
    assert validate_placement(board, clearance_mm=0.2)["via_tier_assignment"]["status"] == "applied"


def test_a_field_the_fine_via_cannot_escape_blocks_with_the_options(tmp_path: Path) -> None:
    gate = validate_placement(_header_board(tmp_path, (0.45, 0.3)), clearance_mm=0.2)
    [field] = gate["fanout_feasibility"]["field_findings"]
    assert gate["gate"]["passed"] is False and field["blocking"] is True
    assert field["user_decision_required"] is True
    assert [item["option"] for item in field["options"]] == [
        "smaller_via", "different_connector", "placement_change"]
    assert field["fine_via"]["configured"] is True and field["fine_via"]["fits"] is False
    assert gate["via_tier_assignment"]["fine_via_nets"] == []

    (tmp_path / "none").mkdir()
    gate = validate_placement(_header_board(tmp_path / "none", None), clearance_mm=0.2)
    [field] = gate["fanout_feasibility"]["field_findings"]
    assert field["blocking"] is True
    assert field["fine_via"]["configured"] is False
    assert "no fine via tier is configured" in field["fine_via"]["message"]


def test_the_routed_fine_via_passes_kicad_drc_under_the_written_rule(tmp_path: Path) -> None:
    from kicad_auto_mcp.core.cli import run_pcb_drc
    from kicad_auto_mcp.pcb.pcb_routing import route_two_pad_signal
    from kicad_auto_mcp.pcb.pcb_routing_engine import binary_path
    from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_pcb_operations

    if binary_path() is None or shutil.which("kicad-cli") is None:
        pytest.skip("needs the routing engine and kicad-cli")
    board = tmp_path / "fine.kicad_pcb"
    pads = (('    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") '
             '(net 1 "/FINE"))\n'),
            ('    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "B.Cu" "B.Mask") '
             '(net 1 "/FINE"))\n'))
    footprints = "".join(
        f'  (footprint "Test:P{index}" (layer "{side}.Cu") (uuid "fp-{index}") (at {x} 10)\n'
        f'    (property "Reference" "P{index}") (property "Value" "X")\n{pad}  )\n'
        for index, (side, x, pad) in enumerate((("F", 5, pads[0]), ("B", 15, pads[1])), 1))
    board.write_text(
        '(kicad_pcb (version 20240108) (generator pcbnew)\n  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) '
        '(37 "F.SilkS" user) (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))\n'
        '  (setup (pad_to_mask_clearance 0))\n  (net 0 "") (net 1 "/FINE")\n'
        + footprints +
        '  (gr_rect (start 0 5) (end 20 15) (stroke (width 0.1) (type default)) (fill none) '
        '(layer "Edge.Cuts") (uuid "edge"))\n)\n', encoding="utf-8")
    board.with_suffix(".kicad_pro").write_text(json.dumps({
        "board": {"design_settings": {"rules": {
            "min_via_annular_width": 0.15, "min_via_diameter": 0.25,
            "min_through_hole_diameter": 0.3, "min_clearance": 0.1, "min_track_width": 0.1,
            "min_copper_edge_clearance": 0.3}}},
        "net_settings": {"classes": [{"name": "Default", "track_width": 0.2, "clearance": 0.2,
                                      "via_diameter": 0.6, "via_drill": 0.3}]},
    }), encoding="utf-8")
    board.with_suffix(".kicad_dru").write_text(with_fine_via_rule("", {
        "via": {"diameter_mm": 0.45, "drill_mm": 0.3},
        "nets": [{"net_name": "/FINE", "pads": ["P1.1"], "reasons": ["test"]}]}),
        encoding="utf-8")

    pad_ids = [pad["object_id"] for pad in read_pcb_graph(board)["objects"]["pads"]]
    route = route_two_pad_signal(board, pad_ids[0], pad_ids[1], 0.2, 0.2, layer="auto",
                                 allow_vias=True, via_size_mm=0.6, via_drill_mm=0.3)
    assert route["success"] is True
    vias = [op["arguments"] for op in route["operations"] if op["op"] == "add_via"]
    assert vias and {(via["size_mm"], via["drill_mm"]) for via in vias} == {(0.45, 0.3)}
    assert route["fine_via"]["nets"][0]["net_name"] == "/FINE"

    apply_pcb_operations(board, route["operations"], dry_run=False, run_drc=False)
    drc = run_pcb_drc(board)
    kinds = {item.get("type") for item in drc.get("violations", [])}
    assert not kinds & {"annular_width", "via_diameter", "drill_out_of_range"}, kinds
    assert drc.get("unconnected_count", 0) == 0


@pytest.mark.kicad
def test_vias_are_not_planned_until_the_fine_via_assignment_is_settled(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_generation import create_workspace
    from kicad_auto_mcp.pcb.pcb_patch_macros import apply_patch_with_macros
    from kicad_auto_mcp.pcb.pcb_routing_engine import binary_path
    from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes
    from kicad_auto_mcp.tools.pcb_workspace_tools import plan_pcb_stitching_vias

    if binary_path() is None:
        pytest.skip("needs the routing engine")
    active = _header_board(tmp_path, (0.4, 0.2))
    workspace = Path(create_workspace(active, tmp_path / "runs", "fine-via")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    assign = [{"op": "assign_fine_vias", "arguments": {"clearance_mm": 0.2}}]

    def plan() -> dict:
        return plan_pcb_negotiated_routes(str(candidate), nets=["S4"], time_budget_ms=20_000)

    # The gate gave S4..S14 the fine via; the rule is not written yet, so no router may plan.
    validate_placement(candidate, clearance_mm=0.2)
    refused = plan()
    assert refused["error_code"] == "fine_via_assignment_pending"
    assert {row["net_name"] for row in refused["fine_via_assignment"]["pending_nets"]} == {
        "S4", "S6", "S8", "S10", "S12", "S14"}
    assert refused["next_action"]["arguments"]["operations"] == assign
    assert plan_pcb_stitching_vias(str(candidate))["error_code"] == "fine_via_assignment_pending"

    apply_patch_with_macros(workspace, assign, dry_run=False, run_drc=False)
    planned = plan()
    assert planned["success"] is True

    # A moved footprint makes the gate's verdict stale until the op re-runs it.
    apply_patch_with_macros(workspace, [{"op": "move_footprint", "target": {"kicad_uuid": "fp-U1"},
                                         "arguments": {"position": [20, 9]}}],
                            dry_run=False, run_drc=False)
    assert plan()["error_code"] == "fine_via_assignment_unverified"
    apply_patch_with_macros(workspace, assign, dry_run=False, run_drc=False)
    assert plan().get("error_code") is None


_FINE = {"via": {"diameter_mm": 0.45, "drill_mm": 0.3},
         "nets": [{"net_name": "S4", "pads": ["J1.4"], "reasons": ["pin_field_escape_capacity J1"]},
                  {"net_name": "Net-(J1-Pad6)", "pads": ["J1.6"], "reasons": ["pad_access_closed"]}]}


def test_the_fine_via_rule_reads_from_kicad_s_rule_when_its_comment_is_lost_or_stale() -> None:
    text = with_fine_via_rule("(version 1)\n", _FINE)
    assert assignment_from_text(text) == _FINE

    # A user re-saving Custom Rules without the comment, or breaking it, loses pads/reasons only.
    record = next(line for line in text.splitlines() if line.startswith("# kicad_auto_fine_via"))
    for edited in (text.replace(record + "\n", ""), text.replace(record, record[:-5])):
        assert assignment_from_text(edited) == {"via": _FINE["via"], "nets": [
            {"net_name": name, "pads": [], "reasons": []} for name in ("S4", "Net-(J1-Pad6)")]}

    # A net the user added to the condition and a via they changed are what KiCad enforces.
    edited = text.replace("A.NetName == 'S4'", "A.NetName == 'S4' || A.NetName == 'S8'") \
        .replace("(opt 0.45mm)", "(opt 0.4mm)").replace("(min 0.45mm)", "(min 0.4mm)")
    read = assignment_from_text(edited)
    assert read["via"] == {"diameter_mm": 0.4, "drill_mm": 0.3}
    assert [row["net_name"] for row in read["nets"]] == ["S4", "S8", "Net-(J1-Pad6)"]
    assert read["nets"][0] == _FINE["nets"][0]


def test_via_tiers_and_the_fine_via_rule_survive_a_kicad_save(tmp_path: Path) -> None:
    """KiCad re-saving the board and project keeps ``kicad_auto`` and the rule's comment."""
    from kicad_auto_mcp.core.cli import KiCadCliError, pcbnew_python

    try:
        python, _ = pcbnew_python()
    except KiCadCliError:
        pytest.skip("needs KiCad's pcbnew Python bindings (set KICAD_AUTO_PYTHON)")
    board = _header_board(tmp_path, (0.45, 0.3))
    tiers = project_via_tiers(board.with_suffix(".kicad_pro"))
    dru = board.with_suffix(".kicad_dru")
    dru.write_text(with_fine_via_rule("(version 1)\n", _FINE), encoding="utf-8")
    rule = dru.read_text(encoding="utf-8")

    # A changed setting makes KiCad rewrite the project rather than leave the file untouched.
    script = ("import sys, pcbnew\nboard = pcbnew.LoadBoard(sys.argv[1])\n"
              "board.GetDesignSettings().m_TrackMinWidth = pcbnew.FromMM(0.123)\n"
              "assert pcbnew.SaveBoard(sys.argv[1], board)\n")
    result = subprocess.run([python, "-c", script, str(board)], capture_output=True, text=True,
                            timeout=120, check=False)
    assert result.returncode == 0, result.stderr
    document = json.loads(board.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert document["board"]["design_settings"]["rules"]["min_track_width"] == 0.123
    assert tiers is not None and project_via_tiers(board.with_suffix(".kicad_pro")) == tiers
    assert dru.read_text(encoding="utf-8") == rule and fine_via_assignment(board) == _FINE
