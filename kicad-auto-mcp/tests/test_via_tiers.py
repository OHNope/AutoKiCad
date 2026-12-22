"""Via tiers: the fabrication profile's standard and pre-approved fine via.

Camera adapter run (2026-10): J1's inner row could not escape with the 0.6/0.3 standard via, and
that was only found while routing.  The placement gate now retries such a field with the profile's
fine via, gives it to exactly the nets that need it, blocks with the user's options when even the
fine via does not fit, and the fine via passes KiCad DRC under the written rule.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from board_fixtures import apply_patch
from kicad_auto_mcp.pcb.pcb_fine_via_confirmations import fine_via_confirmations
from kicad_auto_mcp.tools.pcb_displacement_tools import confirm_pcb_fine_via_use
from kicad_auto_mcp.pcb.pcb_placement_validation import validate_placement
from kicad_auto_mcp.pcb.pcb_via_tiers import (assignment_from_text, net_vias_mm, with_fine_via_rule)

from test_pcb_placement_access import HEADER_NETS, _board, _header, _header_partner, _nets, footprint_id
from kicad_auto_mcp.core.kicad_install import kicad_available


def _header_board(tmp_path: Path, fine: tuple[float, float] | None) -> Path:
    """The 2x8 header whose inner row needs six exits where 0.6/0.3 vias give four."""
    board = _board(tmp_path, _nets(HEADER_NETS) + _header() + _header_partner(),
                   (5, 5, 35, 21.9))
    project = board.with_suffix(".kicad_pro")
    document = json.loads(project.read_text(encoding="utf-8"))
    document["board"]["design_settings"]["rules"]["min_clearance"] = 0.1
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


def test_the_fine_via_passes_kicad_drc_under_the_written_rule(tmp_path: Path) -> None:
    from kicad_auto_mcp.core.cli import run_pcb_drc
    from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations

    if not kicad_available():
        pytest.skip("needs kicad-cli")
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
        "nets": [{"net_name": "/FINE", "pads": ["P1.1"], "source": "gate_required", "reasons": ["test"]}]}),
        encoding="utf-8")

    write_board_operations(board, [
        {"op": "add_track", "arguments": {"start": [5, 10], "end": [10, 10], "width_mm": 0.2,
                                          "layer": "F.Cu", "net_name": "/FINE"}},
        {"op": "add_via", "arguments": {"at": [10, 10], "size_mm": 0.45, "drill_mm": 0.3,
                                        "layers": ["F.Cu", "B.Cu"], "net_name": "/FINE"}},
        {"op": "add_track", "arguments": {"start": [10, 10], "end": [15, 10], "width_mm": 0.2,
                                          "layer": "B.Cu", "net_name": "/FINE"}}])
    drc = run_pcb_drc(board)
    kinds = {item.get("type") for item in drc.get("violations", [])}
    assert not kinds & {"annular_width", "via_diameter", "drill_out_of_range"}, kinds
    assert drc.get("unconnected_count", 0) == 0


def _fine_vias_by_net(board: Path) -> dict[str, dict[str, float]]:
    """Look up router via settings by net name because writes can renumber nets."""
    graph = read_pcb_graph(board)
    names = {str(net["code"]): net["name"] for net in graph["objects"]["nets"]}
    return {names[code]: via for code, via in (net_vias_mm(board, graph) or {}).items()}


@pytest.mark.kicad
def test_vias_are_not_drawn_until_the_fine_via_assignment_is_settled(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_generation import create_workspace
    from kicad_auto_mcp.tools.pcb_workspace_tools import (apply_pcb_workspace_patch,
                                                          plan_pcb_stitching_vias)

    active = _header_board(tmp_path, (0.4, 0.2))
    workspace = Path(create_workspace(active, tmp_path / "runs", "fine-via")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    assign = [{"op": "assign_fine_vias", "arguments": {"clearance_mm": 0.2}}]

    def draw() -> dict:
        return apply_pcb_workspace_patch(str(workspace), [{"op": "add_via", "arguments": {
            "net_name": "S4", "at": [3, 3], "size_mm": 0.4, "drill_mm": 0.2,
            "layers": ["F.Cu", "B.Cu"]}}])

    # The gate gave S4..S14 the fine via; the rule is not written yet, so no via may be drawn.
    validate_placement(candidate, clearance_mm=0.2)
    refused = draw()
    assert refused["error_code"] == "fine_via_assignment_pending"
    assert {row["net_name"] for row in refused["reason"]["fine_via_assignment"]["pending_nets"]} == {
        "S4", "S6", "S8", "S10", "S12", "S14"}
    assert refused["recovery_action"]["arguments"]["operations"] == assign
    assert plan_pcb_stitching_vias(str(candidate))["error_code"] == "fine_via_assignment_pending"

    apply_patch(workspace, assign, dry_run=False, run_drc=False)
    assert draw().get("error_code") is None

    # A moved footprint makes the gate's verdict stale until the op re-runs it.
    apply_patch(workspace, [{"op": "move_footprint", "target": {"kicad_uuid": footprint_id("U1")},
                                         "arguments": {"position": [20, 9]}}],
                            dry_run=False, run_drc=False)
    assert draw()["error_code"] == "fine_via_assignment_unverified"
    apply_patch(workspace, assign, dry_run=False, run_drc=False)
    assert draw().get("error_code") is None

    # A rule writer settles against its pending rules, including on a preview.
    local = [{"op": "add_local_clearance_rule", "arguments": {
        "footprint": "U1", "clearance_mm": 0.2, "scope": {"nets": ["S4"]}}}]
    ledger = workspace / ".kicad-auto/routing-evidence/via-tier-gate.json"
    before = ledger.read_bytes()
    apply_patch(workspace, local, dry_run=True, run_drc=False)
    assert ledger.read_bytes() == before
    apply_patch(workspace, local, dry_run=False, run_drc=False)
    assert draw().get("error_code") is None
    assert _fine_vias_by_net(candidate)["S4"] == {"size_mm": 0.4, "drill_mm": 0.2}

    reason = "  Use fine vias on S1.  "
    confirmation = confirm_pcb_fine_via_use(str(candidate), reason, nets=["S1"])
    [record] = fine_via_confirmations(candidate)
    assert record["reason"] == reason and record["status"] == "accepted"
    assert draw()["error_code"] == "fine_via_assignment_unverified"
    applied = apply_patch(workspace, [confirmation["apply_operation"]], dry_run=False, run_drc=False)
    [receipt] = applied.detail["macro_receipts"]
    assert [row["net_name"] for row in receipt["user_elected"]] == ["S1"]
    assert _fine_vias_by_net(candidate)["S1"] == {"size_mm": 0.4, "drill_mm": 0.2}
    assert draw().get("error_code") is None

    # Flipping the asymmetric header mirrors its numbered pads in the footprint frame.
    apply_patch(workspace, [{"op": "set_footprint_side", "target": {"kicad_uuid": footprint_id("J1")},
                             "arguments": {"side": "front"}}], dry_run=False, run_drc=False)
    [record] = fine_via_confirmations(candidate)
    assert record["status"] == "invalidated" and "J1.pad_geometry_sha256" in record["changed"]
    applied = apply_patch(workspace, assign, dry_run=False, run_drc=False)
    [receipt] = applied.detail["macro_receipts"]
    assert "S1" in receipt["removed_nets"]
    assert "S1" not in _fine_vias_by_net(candidate)


_FINE = {"via": {"diameter_mm": 0.45, "drill_mm": 0.3},
         "nets": [{"net_name": "S4", "pads": ["J1.4"], "source": "gate_required", "reasons": ["pin_field_escape_capacity J1"]},
                  {"net_name": "Net-(J1-Pad6)", "pads": ["J1.6"], "source": "gate_required", "reasons": ["pad_access_closed"]}]}


def test_the_fine_via_rule_reads_from_kicad_s_rule_when_its_comment_is_lost_or_stale() -> None:
    text = with_fine_via_rule("(version 1)\n", _FINE)
    assert assignment_from_text(text) == _FINE

    # A user re-saving Custom Rules without the comment, or breaking it, loses pads/reasons only.
    record = next(line for line in text.splitlines() if line.startswith("# kicad_auto_fine_via"))
    for edited in (text.replace(record + "\n", ""), text.replace(record, record[:-5])):
        assert assignment_from_text(edited) == {"via": _FINE["via"], "nets": [
            {"net_name": name, "pads": [], "reasons": [], "source": "unrecorded"} for name in ("S4", "Net-(J1-Pad6)")]}

    # A net the user added to the condition and a via they changed are what KiCad enforces.
    edited = text.replace("A.NetName == 'S4'", "A.NetName == 'S4' || A.NetName == 'S8'") \
        .replace("(opt 0.45mm)", "(opt 0.4mm)").replace("(min 0.45mm)", "(min 0.4mm)")
    read = assignment_from_text(edited)
    assert read["via"] == {"diameter_mm": 0.4, "drill_mm": 0.3}
    assert [row["net_name"] for row in read["nets"]] == ["S4", "S8", "Net-(J1-Pad6)"]
    assert read["nets"][0] == _FINE["nets"][0]
