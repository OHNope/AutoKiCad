"""Hard board rules come from the project Board Setup, not from the caller's memory.

Regression set for a real run (sc035hgs camera adapter): the router kept copper 0.275 mm
from Edge.Cuts because it used its 0.2 mm built-in edge margin while Board Setup demanded
0.5 mm, and a VSSOP's own 0.15 mm pad gap surfaced as ordinary clearance errors.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.core.drc_normalization import footprint_intrinsic_pad_gap
from kicad_auto_mcp.pcb.pcb_board_constraints import resolve_board_routing_constraints
from kicad_auto_mcp.pcb.pcb_generation import _resolve_project_netclass_clearance
from kicad_auto_mcp.pcb.pcb_workspace_tx import design_rules_freshness
from kicad_auto_mcp.pcb.pcb_review_helpers import drc_violation_digest
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_design_rules import resolve_net_clearances

from board_fixtures import (FOUR_LAYER_COPPER, outline_graph, power_board, project_document, role_graph,
                            with_project)


def _board_file(tmp_path: Path, text: str) -> Path:
    board = tmp_path / "board.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    return board


def _board_with_rules(tmp_path: Path, rules: dict) -> Path:
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    board.with_suffix(".kicad_pro").write_text(
        json.dumps({"board": {"design_settings": {"rules": rules}}}), encoding="utf-8")
    return board


def test_edge_margin_floor_comes_from_board_setup(tmp_path: Path) -> None:
    board = _board_with_rules(tmp_path, {"min_copper_edge_clearance": 0.5})
    assert resolve_board_routing_constraints(outline_graph(), board=board)[1] == pytest.approx(0.5)
    assert resolve_board_routing_constraints(outline_graph(), 0.6, board=board)[1] == pytest.approx(0.6)
    with pytest.raises(ValueError, match="Board Setup min_copper_edge_clearance 0.5"):
        resolve_board_routing_constraints(outline_graph(), 0.3, board=board)
    # A project floor below the tool default never weakens the default.
    (tmp_path / "weak").mkdir()
    weak = _board_with_rules(tmp_path / "weak", {"min_copper_edge_clearance": 0.1})
    assert resolve_board_routing_constraints(outline_graph(), board=weak)[1] == pytest.approx(0.2)


def test_netclass_clearance_is_applied_and_caller_can_only_tighten(tmp_path: Path) -> None:
    project = project_document(
        classes=[{"name": "Default", "clearance": 0.2},
                 {"name": "HV", "clearance": 0.5}],
        assignments={"+3V3": "HV"},
    )
    board = with_project(_board_file(tmp_path, power_board()), project)
    resolved = resolve_net_clearances(board, 0.2, None)
    assert resolved["net_clearances_mm"] == {"1": 0.5}
    assert resolved["source"] == "project_netclass_per_net"
    relaxed = resolve_net_clearances(board, 0.2, {"1": 0.3})
    assert relaxed["net_clearances_mm"] == {"1": 0.5}
    tightened = resolve_net_clearances(board, 0.2, {"1": 0.8, "2": 0.4})
    assert tightened["net_clearances_mm"] == {"1": 0.8, "2": 0.4}
    assert tightened["caller_tightened_count"] == 2


def test_netclass_clearance_binds_a_net_without_pads(tmp_path: Path) -> None:
    # A copper-only net (a guard trace with no pad yet) is still in its netclass.
    board = with_project(_board_file(tmp_path, """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6)) (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 7 "GUARD")
      (segment (start 0 0) (end 5 0) (width 0.2) (layer "F.Cu") (net 7) (uuid "guard")))"""),
        project_document(classes=[{"name": "Default", "clearance": 0.2},
                                  {"name": "HV", "clearance": 0.5}],
                         assignments={"GUARD": "HV"}))
    assert resolve_net_clearances(board, 0.2, None)["net_clearances_mm"] == {"7": 0.5}


def test_layout_clearance_reads_kicad10_top_level_net_settings(tmp_path: Path) -> None:
    (tmp_path / "candidate.kicad_pro").write_text(json.dumps({
        "board": {"design_settings": {}},
        "net_settings": {"classes": [{"name": "Default", "clearance": 0.15}]},
    }), encoding="utf-8")
    assert _resolve_project_netclass_clearance(tmp_path) == (0.15, "project_netclass")


def _workspace(tmp_path: Path, source_doc: dict) -> tuple[Path, dict]:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    active = project_dir / "board.kicad_pcb"
    active.write_text("(kicad_pcb)", encoding="utf-8")
    source = active.with_suffix(".kicad_pro")
    source.write_text(json.dumps(source_doc, indent=2), encoding="utf-8")
    root = tmp_path / "ws"
    root.mkdir()
    entry_doc = json.loads(json.dumps(source_doc))
    entry_doc.setdefault("meta", {})["filename"] = "entry.kicad_pro"
    (root / "entry.kicad_pro").write_text(json.dumps(entry_doc, sort_keys=True), encoding="utf-8")
    manifest = {
        "active_board": {"path": str(active)},
        "entry_board": {"path": "entry.kicad_pcb"},
        "design_rules": {"files": [{"suffix": ".kicad_pro", "source_path": str(source),
                                    "sha256": file_sha256(source)}]},
    }
    return root, manifest


def test_kicad_resave_of_the_same_rules_keeps_the_workspace_fresh(tmp_path: Path) -> None:
    doc = {"meta": {"filename": "board.kicad_pro", "version": 3},
           "board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0.5}}}}
    root, manifest = _workspace(tmp_path, doc)
    source = Path(manifest["design_rules"]["files"][0]["source_path"])
    source.write_text(json.dumps(doc, indent=4), encoding="utf-8")  # KiCad-style rewrite
    assert design_rules_freshness(manifest) == [".kicad_pro"]
    assert design_rules_freshness(manifest, root) == []

    doc["board"]["design_settings"]["rules"]["min_copper_edge_clearance"] = 0.3
    source.write_text(json.dumps(doc), encoding="utf-8")
    assert design_rules_freshness(manifest, root) == [".kicad_pro"]


def test_a_new_custom_rules_file_makes_the_workspace_stale(tmp_path: Path) -> None:
    root, manifest = _workspace(tmp_path, {"meta": {"filename": "board.kicad_pro"}})
    Path(manifest["active_board"]["path"]).with_suffix(".kicad_dru").write_text(
        "(version 1)\n", encoding="utf-8")
    assert design_rules_freshness(manifest, root) == [".kicad_dru:added"]


def _clearance(first: str, second: str) -> dict:
    return {"type": "clearance", "severity": "error",
            "description": "Clearance violation ( clearance 0.2000 mm; actual 0.1500 mm)",
            "items": [{"uuid": first, "pos": {"x": 0, "y": 0}},
                      {"uuid": second, "pos": {"x": 0.5, "y": 0}}]}


OWNERS = {"u4-1": {"reference": "U4", "pad": "1"}, "u4-2": {"reference": "U4", "pad": "2"},
          "u5-2": {"reference": "U5", "pad": "2"}}


def test_same_footprint_pad_clearance_is_classified_as_a_rule_decision() -> None:
    """Placed by uuid ownership, never by reading KiCad's English description."""
    item = _clearance("u4-1", "u4-2")
    cause = footprint_intrinsic_pad_gap(item, OWNERS)
    assert cause is not None and cause["kind"] == "footprint_intrinsic_pad_gap"
    assert (cause["reference"], cause["pads"]) == ("U4", ["1", "2"])
    assert drc_violation_digest(item, None, OWNERS)["root_cause"]["reference"] == "U4"

    assert footprint_intrinsic_pad_gap(_clearance("u4-1", "u5-2"), OWNERS) is None
    assert footprint_intrinsic_pad_gap(_clearance("u4-1", "track-uuid"), OWNERS) is None


# --- plane intent and power rails -------------------------------------------------------------

from kicad_auto_mcp.tools.pcb_fabrication_tools import _copper_layer_types, _patch_layer_types, _profile_layers
from kicad_auto_mcp.pcb.pcb_layer_roles import PlaneLayerReservedError, resolve_routing_layers
from kicad_auto_mcp.pcb.pcb_layer_roles import classify_pcb_net_rows
from kicad_auto_mcp.pcb.pcb_routing_policy import require_sized_power_rails



def _rail_graph() -> dict:
    graph = role_graph(FOUR_LAYER_COPPER, {"F.Cu": "signal", "In1.Cu": "power", "In2.Cu": "power",
                               "B.Cu": "signal"},
                        zones=[{"layers": ["In1.Cu"], "net": 2, "net_name": "GND"},
                               {"layers": ["In2.Cu"], "net": 3, "net_name": "+3V3"}])
    graph["objects"]["nets"].append({"code": 4, "name": "/1V8_DOVDD"})
    graph["objects"]["pads"] += [
        {"object_id": "pad:U1.5", "net": 4, "net_name": "/1V8_DOVDD", "pin_type": "power_out"},
        {"object_id": "pad:U2.3", "net": 4, "net_name": "/1V8_DOVDD", "pin_type": "power_in"},
    ]
    return graph


def test_regulator_output_pin_classifies_a_hierarchical_rail_as_power() -> None:
    rows = {row["net_name"]: row for row in classify_pcb_net_rows(_rail_graph())[0]}
    # A voltage-prefixed name is a rail by name alone.
    assert rows["/1V8_DOVDD"]["classification"] == "plane"
    assert rows["/1V8_DOVDD"]["power_evidence"] == "name_pattern"
    assert rows["SIG"]["classification"] == "signal"
    # A rail no name rule recognises is still power when a regulator output pin drives it.
    unspelled = json.loads(json.dumps(_rail_graph()).replace("/1V8_DOVDD", "/CAM_CORE"))
    rows = {row["net_name"]: row for row in classify_pcb_net_rows(unspelled)[0]}
    assert rows["/CAM_CORE"]["classification"] == "plane"
    assert rows["/CAM_CORE"]["power_evidence"] == "power_out_pin"


def test_a_poured_plane_only_accepts_its_own_nets() -> None:
    graph = _rail_graph()
    rail = ["pad:U1.5", "pad:U2.3"]
    # Both are power roles, but In2 is poured +3V3: the 1V8 rail stays on signal layers.
    assert resolve_routing_layers(graph, rail, None)["selected_layers"] == ["F.Cu", "B.Cu"]
    with pytest.raises(PlaneLayerReservedError):
        resolve_routing_layers(graph, rail, ["F.Cu", "In2.Cu"])
    assert resolve_routing_layers(graph, ["pad:+3V3.1", "pad:+3V3.2"], None)["selected_layers"] \
        == ["F.Cu", "In2.Cu", "B.Cu"]


def test_unbudgeted_power_rail_is_refused_before_routing(tmp_path: Path) -> None:
    graph = _rail_graph()
    project = tmp_path / "board.kicad_pro"
    project.write_text(json.dumps({"net_settings": {"classes": [{"name": "Default"}]}}),
                       encoding="utf-8")
    rules = {"project_path": str(project)}
    with pytest.raises(ValueError, match="needs_power_budget: power rails /1V8_DOVDD"):
        require_sized_power_rails(graph, [["pad:U1.5", "pad:U2.3"]], rules, None)
    require_sized_power_rails(graph, [["pad:U1.5", "pad:U2.3"]], rules, {"4": 0.4})
    # The router resolves names and globs as well as codes; so does this gate.
    require_sized_power_rails(graph, [["pad:U1.5", "pad:U2.3"]], rules, {"/1V8_*": 0.4})
    require_sized_power_rails(graph, [["pad:GND.1", "pad:GND.2"]], rules, None)
    project.write_text(json.dumps({"net_settings": {
        "classes": [{"name": "Default"}, {"name": "PWR_1V8", "track_width": 0.4}],
        "netclass_patterns": [{"pattern": "/1V8_DOVDD", "netclass": "PWR_1V8"}]}}),
        encoding="utf-8")
    require_sized_power_rails(graph, [["pad:U1.5", "pad:U2.3"]], rules, None)


def _stackup(**roles: str) -> dict:
    rows = [{"name": "F.Cu", "kind": "copper", "thickness_mm": 0.035, "material": "Cu"},
            {"name": "d1", "kind": "prepreg", "thickness_mm": 0.2, "material": "FR4"},
            {"name": "In1.Cu", "kind": "copper", "thickness_mm": 0.015, "material": "Cu"},
            {"name": "d2", "kind": "core", "thickness_mm": 1.0, "material": "FR4"},
            {"name": "In2.Cu", "kind": "copper", "thickness_mm": 0.015, "material": "Cu"},
            {"name": "d3", "kind": "prepreg", "thickness_mm": 0.2, "material": "FR4"},
            {"name": "B.Cu", "kind": "copper", "thickness_mm": 0.035, "material": "Cu"}]
    for row in rows:
        if row["name"] in roles:
            row["plane_role"] = roles[row["name"]]
    return {"stackup": {"layers": rows}}


def test_fabrication_profile_plane_role_retypes_the_kicad_layer() -> None:
    layers = _profile_layers(_stackup(**{"In1.Cu": "ground_plane", "In2.Cu": "power_plane"}))
    assert _copper_layer_types(layers) == {"In1.Cu": "power", "In2.Cu": "power"}
    table = ('(kicad_pcb\n\t(layers\n\t\t(0 "F.Cu" signal)\n\t\t(4 "In1.Cu" signal "GND")\n'
             '\t\t(6 "In2.Cu" signal)\n\t\t(2 "B.Cu" signal)\n\t)\n)')
    patched = _patch_layer_types(table, _copper_layer_types(layers))
    assert '(4 "In1.Cu" power "GND")' in patched and '(6 "In2.Cu" power)' in patched
    assert '(0 "F.Cu" signal)' in patched
    with pytest.raises(ValueError, match="outer copper"):
        _profile_layers(_stackup(**{"F.Cu": "ground_plane"}))


# --- plane fan-out, copper locks, rotated pads, zone-carried power ---------------------------

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_pcb_operations
from kicad_auto_mcp.pcb.pcb_layer_roles import default_four_layer_board_text
from kicad_auto_mcp.pcb.pcb_plane_fanout import plan_plane_fanout
from kicad_auto_mcp.tools.pcb_power_sizing_tools import plan_pcb_power_distribution
from kicad_auto_mcp.pcb.pcb_routing_invariants import find_via_in_pad_violations


def _four_layer_board(tmp_path: Path) -> Path:
    body = '''
  (net 0 "") (net 1 "GND") (net 2 "SIG")
  (footprint "Test:C" (layer "F.Cu") (uuid "fp-c") (at 10 10)
    (property "Reference" "C1") (property "Value" "C")
    (pad "1" smd rect (at -0.8 0) (size 0.9 0.95) (layers "F.Cu") (net 2 "SIG") (uuid "pad-sig"))
    (pad "2" smd rect (at 0.8 0) (size 0.9 0.95) (layers "F.Cu") (net 1 "GND") (uuid "pad-gnd")))
  (zone (net 1) (net_name "GND") (layer "In1.Cu") (uuid "z-gnd") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.25)
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
  (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 20 0) (end 20 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 20 20) (end 0 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 20) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4"))
)'''
    text = default_four_layer_board_text().rstrip()
    assert text.endswith(")")
    board = tmp_path / "four.kicad_pcb"
    board.write_text(text[:-1] + body + "\n", encoding="utf-8")
    return board


def test_plane_fanout_drops_a_locked_via_clear_of_foreign_copper(tmp_path: Path) -> None:
    board = _four_layer_board(tmp_path)
    plan = plan_plane_fanout(board, "GND", via_size_mm=0.6, via_drill_mm=0.3, clearance_mm=0.2,
                             min_hole_to_hole_mm=0.25, min_hole_clearance_mm=0.25, edge_clearance_mm=0.5,
                             track_width_mm=0.2)
    assert plan["counts"] == {"planned": 1}
    track, via = plan["operations"]
    assert track["arguments"]["locked"] and via["arguments"]["locked"]
    x, y = via["arguments"]["at"]
    # Clear of the SIG pad (x 8.75..9.65): via edge + clearance.
    assert x - 0.3 >= 9.65 + 0.2 - 1e-6
    assert plan_plane_fanout(board, "SIG", via_size_mm=0.6, via_drill_mm=0.3, clearance_mm=0.2,
                             min_hole_to_hole_mm=0.25, min_hole_clearance_mm=0.25, edge_clearance_mm=0.5,
                             track_width_mm=0.2)["reason"] == "net_has_no_plane_zone"


def test_copper_lock_round_trips_through_the_patch_api(tmp_path: Path) -> None:
    board = _four_layer_board(tmp_path)
    apply_pcb_operations(board, [{"op": "add_track", "arguments": {
        "start": [10.8, 10], "end": [12, 10], "width_mm": 0.2, "layer": "F.Cu", "net": 1,
        "locked": True, "uuid": "t-lock"}}], dry_run=False, run_drc=False)
    assert read_pcb_graph(board)["objects"]["tracks"][0]["locked"] is True
    apply_pcb_operations(board, [{"op": "set_copper_locked", "target": {"kicad_uuid": "t-lock"},
                                  "arguments": {"locked": False}}], dry_run=False, run_drc=False)
    assert "locked" not in read_pcb_graph(board)["objects"]["tracks"][0]


def test_via_in_pad_check_follows_the_pad_rotation() -> None:
    graph = {"board": {"copper_layers": ["F.Cu", "B.Cu"]}, "objects": {
        "pads": [{"object_id": "pad:x", "reference": "U3", "number": "3", "layers": ["F.Cu"],
                  "position": {"x_mm": 140.55, "y_mm": 72.8625},
                  "size": {"x_mm": 1.325, "y_mm": 0.6}, "rotation_deg": 270.0}],
        "vias": [{"object_id": "via:v", "position": {"x_mm": 139.72, "y_mm": 72.64},
                  "size_mm": 0.6, "via_type": "through"}]}}
    assert find_via_in_pad_violations(graph) == []
    graph["objects"]["pads"][0]["rotation_deg"] = 0.0
    assert len(find_via_in_pad_violations(graph)) == 1


def test_zone_carried_power_layer_does_not_widen_the_netclass(tmp_path: Path) -> None:
    board = _four_layer_board(tmp_path)
    plan = plan_pcb_power_distribution(str(board), [{
        "net_name": "GND", "continuous_current_a": 1.8, "max_voltage_drop_mv": 50,
        "worst_case_length_mm": 30, "current_basis": "source_limit", "implementation": "mixed",
        "layers": ["F.Cu", "In1.Cu", "B.Cu"], "evidence_refs": ["test"]}])
    rail = plan["rails"][0]
    assert rail["zone_layers"] == ["In1.Cu"]
    assert rail["netclass_track_width_mm"] == max(
        rail["per_layer"][layer]["required_width_mm"] for layer in ("F.Cu", "B.Cu"))
    assert rail["per_layer"]["In1.Cu"]["required_width_mm"] > rail["netclass_track_width_mm"]
