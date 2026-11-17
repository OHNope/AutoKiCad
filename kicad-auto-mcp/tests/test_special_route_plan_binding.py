from __future__ import annotations

import asyncio
from pathlib import Path

from unittest.mock import patch

from board_fixtures import CLEAN_DRC, clean_drc, skew_window
from kicad_auto_mcp import server
from kicad_auto_mcp.app.pcb_plans import store_plan
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_object_refs import resolve_special_profile_pad_refs
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_special


def test_special_quality_selects_requested_pair_not_first(monkeypatch, tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb import pcb_special_routing as special
    board = tmp_path / "pair.kicad_pcb"
    board.write_text(_board())
    selected = "diff_pair:D_P/D_N"
    monkeypatch.setattr(special, "evaluate_differential_pairs", lambda *args: {
        "success": True, "metrics": {"pair_count": 2, "blocking_finding_count": 1},
        "pairs": [{"pair_id": "diff_pair:OTHER+/OTHER-", "status": "violation"},
                  {"pair_id": selected, "status": "ok", "geometry": {
                      "routed": {"positive_length_mm": 10, "negative_length_mm": 10}}}],
        "review_items": [
            {"evidence": {"pair_id": "diff_pair:OTHER+/OTHER-"}, "blocking_level": "blocks_release"},
            {"evidence": {"pair_id": selected}, "blocking_level": "blocks_release"}],
    })
    result = special._special_diff_quality(board, {"kind": "differential_pair"},
                                          [["pad:4ed99cb2-ef08-5fe7-a389-a472db6d7e6b", "pad:5e05ea21-cd41-58a4-9bf9-7faa03ceaf98"], ["pad:30b1504c-c906-53ac-af6f-2e9f96db42fb", "pad:ddac7380-3c2e-5ae6-88c3-f11be0f31fc4"]])
    assert result["pair_id"] == selected
    assert result["lengths"] == {"positive": 10, "negative": 10}
    assert result["pair_count"] == 1
    assert result["blocking_finding_count"] == 1


def _board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "D_P") (net 2 "D_N")
      (footprint "Test:Pair" (layer "F.Cu") (uuid "ffdf3474-84a7-5b3a-8b83-54534921c585")
        (property "Reference" "J1") (property "Value" "Pair")
        (pad "1" smd rect (at 5 4.5) (size 0.3 0.3) (layers "F.Cu")
             (net 1 "D_P") (uuid "4ed99cb2-ef08-5fe7-a389-a472db6d7e6b"))
        (pad "2" smd rect (at 15 4.5) (size 0.3 0.3) (layers "F.Cu")
             (net 1 "D_P") (uuid "5e05ea21-cd41-58a4-9bf9-7faa03ceaf98"))
        (pad "3" smd rect (at 5 5.5) (size 0.3 0.3) (layers "F.Cu")
             (net 2 "D_N") (uuid "30b1504c-c906-53ac-af6f-2e9f96db42fb"))
        (pad "4" smd rect (at 15 5.5) (size 0.3 0.3) (layers "F.Cu")
             (net 2 "D_N") (uuid "ddac7380-3c2e-5ae6-88c3-f11be0f31fc4")))
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def test_special_route_tools_publish_plan_binding_fields() -> None:
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    applier = tools["route_pcb_workspace_special"].inputSchema["properties"]
    profile_properties = tools["plan_pcb_special_routes"].inputSchema["$defs"][
        "SpecialRoutingProfile"
    ]["properties"]
    assert "topology" in profile_properties
    assert "plan_id" in applier and "expected_plan_sha256" not in applier
    assert "profile" not in applier and "net_pad_groups" not in applier


def test_special_profile_pair_node_aliases_are_resolved_once_into_the_plan(tmp_path: Path) -> None:
    board = tmp_path / "aliases.kicad_pcb"
    board.write_text(_board(), encoding="utf-8")
    profile = {
        "schema_version": "special_routing_profile.v2", "profile_id": "usb",
        "kind": "differential_pair", "evidence_refs": [{"source": "fixture"}],
        "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1, "skew": skew_window(0.1),
        "pair_nodes": [["J1.1", "J1.3"], ["J1.2", "J1.4"]],
        "pair_legs": [[0, 1]],
    }

    canonical, resolution = resolve_special_profile_pad_refs(board, profile)

    assert canonical["pair_nodes"] == [
        {"positive_pad_id": "pad:4ed99cb2-ef08-5fe7-a389-a472db6d7e6b", "negative_pad_id": "pad:30b1504c-c906-53ac-af6f-2e9f96db42fb"},
        {"positive_pad_id": "pad:5e05ea21-cd41-58a4-9bf9-7faa03ceaf98", "negative_pad_id": "pad:ddac7380-3c2e-5ae6-88c3-f11be0f31fc4"},
    ]
    resolved_by_input = {item["input"]: item["resolved_pad_id"] for item in resolution}
    assert resolved_by_input["J1.1"] == "pad:4ed99cb2-ef08-5fe7-a389-a472db6d7e6b"
    assert resolved_by_input["J1.4"] == "pad:ddac7380-3c2e-5ae6-88c3-f11be0f31fc4"


def _stored_pair_plan(tmp_path: Path, name: str) -> tuple[Path, Path, str]:
    """A workspace on the pair board and one stored differential-pair plan routing D_P."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", name)["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    plan = {
        "success": True, "status": "routed",
        "schema_version": "pcb_special_route_plan.v1", "kind": "differential_pair",
        "profile": {"schema_version": "special_routing_profile.v1", "profile_id": "pair",
                    "kind": "differential_pair", "evidence_refs": [{"source": "fixture"}],
                    "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1, "skew": skew_window(0.1)},
        "context": {"board_hash": file_sha256(candidate),
                    "design_rules_sha256": design_rules_fingerprint(candidate)},
        "net_pad_groups": [["pad:4ed99cb2-ef08-5fe7-a389-a472db6d7e6b", "pad:5e05ea21-cd41-58a4-9bf9-7faa03ceaf98"], ["pad:30b1504c-c906-53ac-af6f-2e9f96db42fb", "pad:ddac7380-3c2e-5ae6-88c3-f11be0f31fc4"]],
        "operations": [{"op": "add_track", "arguments": {
            "start": [5, 4.5], "end": [15, 4.5], "width_mm": 0.2, "layer": "F.Cu", "net": 1}}],
    }
    return workspace, candidate, store_plan(candidate, "plan_pcb_special_routes", plan).plan_id


def test_special_route_replays_the_stored_plan_without_resolving(monkeypatch,
                                                                 tmp_path: Path) -> None:
    workspace, _candidate, plan_id = _stored_pair_plan(tmp_path, "special-replay")
    monkeypatch.setattr(
        "kicad_auto_mcp.pcb.pcb_special_routing.plan_special_routes",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("special planner re-ran")),
    )
    with clean_drc():
        result = route_pcb_workspace_special(str(workspace), plan_id, response_profile="full")
    assert (result["status"], result["plan_id"]) == ("previewed", plan_id)
    assert result["effects"]["operations"] == {"add_track": 1}


def _unchanged(workspace: Path, candidate: Path, call) -> dict:
    board, manifest = candidate.read_bytes(), (workspace / "workspace.json").read_bytes()
    result = call()
    assert candidate.read_bytes() == board
    assert (workspace / "workspace.json").read_bytes() == manifest
    assert not (workspace / "patch-0001.json").exists()
    return result


def test_special_route_drc_rejection_restores_candidate(tmp_path: Path) -> None:
    workspace, candidate, plan_id = _stored_pair_plan(tmp_path, "special-drc")
    error = {"type": "clearance", "severity": "error", "description": "new copper",
             "items": [{"uuid": "trk"}, {"uuid": "5e05ea21-cd41-58a4-9bf9-7faa03ceaf98"}]}

    def drc(board: Path, **_kwargs: object) -> dict:
        found = [error] if "(segment" in Path(board).read_text(encoding="utf-8") else []
        return {**CLEAN_DRC, "clean": not found,
                "report": {"violations": found, "unconnected_items": []}}

    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=drc):
        result = _unchanged(workspace, candidate, lambda: route_pcb_workspace_special(
            str(workspace), plan_id, dry_run=False))
    assert (result["status"], result["error_code"]) == ("rejected", "validation_rejected")
    assert result["reason"]["check"] == "drc"


def test_special_route_connectivity_rejection_restores_candidate(monkeypatch,
                                                                 tmp_path: Path) -> None:
    workspace, candidate, plan_id = _stored_pair_plan(tmp_path, "special-connectivity")
    monkeypatch.setattr(
        "kicad_auto_mcp.pcb.pcb_special_routing.check_pad_connectivity_many",
        lambda board, pairs, **kwargs: [{"connected": False} for _ in pairs],
    )
    with clean_drc():
        result = _unchanged(workspace, candidate, lambda: route_pcb_workspace_special(
            str(workspace), plan_id, dry_run=False))
    assert result["status"] == "rejected" and result["reason"]["check"] == "connectivity"
