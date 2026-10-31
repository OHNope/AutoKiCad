from __future__ import annotations

import json
import asyncio
from pathlib import Path

from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_special_routing import (
    route_workspace_special,
)
from kicad_auto_mcp.pcb.response_profiles import persist_json_artifact
from kicad_auto_mcp.pcb.pcb_object_refs import resolve_special_profile_pad_refs
from kicad_auto_mcp import server
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.core.hash_utils import file_sha256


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
                                          [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]])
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
      (footprint "Test:Pair" (layer "F.Cu") (uuid "fp-pair")
        (property "Reference" "J1") (property "Value" "Pair")
        (pad "1" smd rect (at 5 4.5) (size 0.3 0.3) (layers "F.Cu")
             (net 1 "D_P") (uuid "pos-a"))
        (pad "2" smd rect (at 15 4.5) (size 0.3 0.3) (layers "F.Cu")
             (net 1 "D_P") (uuid "pos-b"))
        (pad "3" smd rect (at 5 5.5) (size 0.3 0.3) (layers "F.Cu")
             (net 2 "D_N") (uuid "neg-a"))
        (pad "4" smd rect (at 15 5.5) (size 0.3 0.3) (layers "F.Cu")
             (net 2 "D_N") (uuid "neg-b")))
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
    assert "plan_id" in applier and "expected_plan_sha256" in applier
    assert "profile" not in applier and "net_pad_groups" not in applier


def test_special_profile_pair_node_aliases_are_resolved_once_into_the_plan(tmp_path: Path) -> None:
    board = tmp_path / "aliases.kicad_pcb"
    board.write_text(_board(), encoding="utf-8")
    profile = {
        "schema_version": "special_routing_profile.v2", "profile_id": "usb",
        "kind": "differential_pair", "evidence_refs": [{"source": "fixture"}],
        "target_spacing_mm": 0.5, "spacing_tolerance_mm": 0.1, "max_skew_mm": 0.1,
        "pair_nodes": [["J1.1", "J1.3"], ["J1.2", "J1.4"]],
        "pair_legs": [[0, 1]],
    }

    canonical, resolution = resolve_special_profile_pad_refs(board, profile)

    assert canonical["pair_nodes"] == [
        {"positive_pad_id": "pad:pos-a", "negative_pad_id": "pad:neg-a"},
        {"positive_pad_id": "pad:pos-b", "negative_pad_id": "pad:neg-b"},
    ]
    resolved_by_input = {item["input"]: item["resolved_pad_id"] for item in resolution}
    assert resolved_by_input["J1.1"] == "pad:pos-a"
    assert resolved_by_input["J1.4"] == "pad:neg-b"


def test_special_route_replays_hash_bound_plan_without_resolving(monkeypatch, tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "special-replay")["workspace"])
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    candidate = workspace / manifest["candidate_board"]["path"]
    board_hash = file_sha256(candidate)
    profile = {
        "schema_version": "special_routing_profile.v1",
        "profile_id": "pair",
        "kind": "differential_pair",
        "evidence_refs": [{"source": "fixture"}],
        "target_spacing_mm": 0.5,
        "spacing_tolerance_mm": 0.1,
        "max_skew_mm": 0.1,
    }
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = {
        "success": True,
        "schema_version": "pcb_special_route_plan.v1",
        "kind": "differential_pair",
        "profile": profile,
        "context": {"board_hash": board_hash,
                    "design_rules_sha256": design_rules_fingerprint(candidate)},
        "net_pad_groups": groups,
        "operations": [{"op": "add_track", "arguments": {
            "start": [5, 4.5], "end": [15, 4.5], "width_mm": 0.2,
            "layer": "F.Cu", "net": 1,
        }}],
    }
    reference = persist_json_artifact(workspace, "pcb-special-route-plan", plan)

    monkeypatch.setattr(
        "kicad_auto_mcp.pcb.pcb_special_routing.plan_special_routes",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("special planner re-ran")),
    )
    monkeypatch.setattr(
        "kicad_auto_mcp.pcb.pcb_workspace_tx.apply_workspace_patch",
        lambda *args, **kwargs: {"success": True, "dry_run": True, "manifest": {}},
    )

    result = route_workspace_special(
        workspace, reference["artifact_id"], reference["sha256"], dry_run=True,
    )

    assert result["success"] is True
    assert result["plan_artifact"]["artifact_id"] == reference["artifact_id"]
    assert result["plan"]["operations"] == plan["operations"]


def test_special_route_drc_rejection_restores_candidate(monkeypatch, tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "special-drc")['workspace'])
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    candidate = workspace / manifest["candidate_board"]["path"]
    board_hash = file_sha256(candidate)
    profile = {
        "schema_version": "special_routing_profile.v1",
        "profile_id": "pair",
        "kind": "differential_pair",
        "evidence_refs": [{"source": "fixture"}],
        "target_spacing_mm": 0.5,
        "spacing_tolerance_mm": 0.1,
        "max_skew_mm": 0.1,
    }
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = {
        "success": True,
        "schema_version": "pcb_special_route_plan.v1",
        "kind": "differential_pair",
        "profile": profile,
        "context": {"board_hash": board_hash,
                    "design_rules_sha256": design_rules_fingerprint(candidate)},
        "net_pad_groups": groups,
        "operations": [{"op": "add_track", "arguments": {
            "start": [5, 4.5], "end": [15, 4.5], "width_mm": 0.2,
            "layer": "F.Cu", "net": 1,
        }}],
    }
    reference = persist_json_artifact(workspace, "pcb-special-route-plan", plan)
    before_candidate = candidate.read_bytes()
    before_manifest = (workspace / "workspace.json").read_bytes()

    monkeypatch.setattr(
        "kicad_auto_mcp.pcb.pcb_special_routing.plan_special_routes",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("special planner re-ran")),
    )

    def fake_apply(root, operations, dry_run=True, run_drc=True):
        candidate.write_bytes(before_candidate + b"\n")
        patch_path = root / "patch-0001.json"
        patch_path.write_text("{}", encoding="utf-8")
        return {
            "success": True, "dry_run": False,
            "result": {"checks": {"drc": {"success": True, "clean": False}}},
            "drc_delta": {"newly_introduced_identity_count": 1},
            "manifest": {"patches": [{"artifact": {"path": patch_path.name}}]},
        }

    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_workspace_tx.apply_workspace_patch", fake_apply)
    result = route_workspace_special(
        workspace, reference["artifact_id"], reference["sha256"], dry_run=False, run_drc=True,
    )

    assert result["success"] is False
    assert result["status"] == "drc_rejected"
    diagnostics = result["failure_diagnostics"]
    assert diagnostics["failure_kind"] == "drc_gate"
    assert diagnostics["attempts"][0]["label"] == "solver"
    assert diagnostics["attempts"][0]["drc"]["clean"] is False
    assert diagnostics["failure_signature"].startswith("sha256:")
    assert candidate.read_bytes() == before_candidate
    assert (workspace / "workspace.json").read_bytes() == before_manifest
    assert not (workspace / "patch-0001.json").exists()


def test_special_route_connectivity_rejection_restores_candidate(monkeypatch, tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "special-connectivity")['workspace'])
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    candidate = workspace / manifest["candidate_board"]["path"]
    board_hash = file_sha256(candidate)
    profile = {
        "schema_version": "special_routing_profile.v1",
        "profile_id": "pair",
        "kind": "differential_pair",
        "evidence_refs": [{"source": "fixture"}],
        "target_spacing_mm": 0.5,
        "spacing_tolerance_mm": 0.1,
        "max_skew_mm": 0.1,
    }
    groups = [["pad:pos-a", "pad:pos-b"], ["pad:neg-a", "pad:neg-b"]]
    plan = {
        "success": True,
        "schema_version": "pcb_special_route_plan.v1",
        "kind": "differential_pair",
        "profile": profile,
        "context": {"board_hash": board_hash,
                    "design_rules_sha256": design_rules_fingerprint(candidate)},
        "net_pad_groups": groups,
        "operations": [{"op": "add_track", "arguments": {
            "start": [5, 4.5], "end": [15, 4.5], "width_mm": 0.2,
            "layer": "F.Cu", "net": 1,
        }}],
    }
    reference = persist_json_artifact(workspace, "pcb-special-route-plan", plan)
    before_candidate = candidate.read_bytes()
    before_manifest = (workspace / "workspace.json").read_bytes()

    def fake_apply(root, operations, dry_run=True, run_drc=True):
        candidate.write_bytes(before_candidate + b"\n")
        patch_path = root / "patch-0001.json"
        patch_path.write_text("{}", encoding="utf-8")
        return {
            "success": True, "dry_run": False,
            "result": {"checks": {"drc": {"success": True, "clean": True}}},
            "drc_delta": {"newly_introduced_identity_count": 0},
            "manifest": {"patches": [{"artifact": {"path": patch_path.name}}]},
        }

    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_workspace_tx.apply_workspace_patch", fake_apply)
    monkeypatch.setattr(
        "kicad_auto_mcp.pcb.pcb_special_routing.check_pad_connectivity_many",
        lambda board, pairs, **kwargs: [{"connected": False} for _ in pairs],
    )
    result = route_workspace_special(
        workspace, reference["artifact_id"], reference["sha256"], dry_run=False, run_drc=True,
    )

    assert result["success"] is False
    assert result["status"] == "connectivity_rejected"
    assert candidate.read_bytes() == before_candidate
    assert (workspace / "workspace.json").read_bytes() == before_manifest
    assert not (workspace / "patch-0001.json").exists()
