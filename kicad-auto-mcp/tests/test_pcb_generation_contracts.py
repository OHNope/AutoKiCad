"""PCB generation contracts: power implementation planning, connectivity adjudication scope,
artifact slice reads, bounded pilot and special-route preflight, and workspace binding freshness."""

from __future__ import annotations

from pathlib import Path

from kicad_auto_mcp.pcb.pcb_artifacts import read_artifact_slices
from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_generation_artifact_slices
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_lifecycle import inspect_workspace
from kicad_auto_mcp.pcb.pcb_power_implementation import plan_power_implementation
from kicad_auto_mcp.pcb.pcb_routing_gates import adjudicate_connectivity, recommend_pilot_budget
from kicad_auto_mcp.pcb.pcb_special_routing import preflight_special_route
from kicad_auto_mcp.pcb.response_profiles import persist_json_artifact


def _power_tree() -> dict:
    return {
        "schema_version": "power_tree.v1", "status": "confirmed", "ground_net": "GND",
        "forbidden_bridges": [],
        "rails": [{
            "rail_id": "rail-3v3", "net": "+3V3", "direction": "mixed",
            "source_pins": [{"reference": "U1", "pin": "1", "role": "power_out"}],
            "sink_pins": [{"reference": "C1", "pin": "1", "role": "power_in"}],
            "evidence_refs": [{"source": "schematic"}],
        }],
    }


def _power_graph() -> dict:
    return {
        "source": {"sha256": "sha256:" + "a" * 64},
        "board": {"outline_bbox": {"min_x_mm": 0, "min_y_mm": 0,
                                     "max_x_mm": 20, "max_y_mm": 10}},
        "objects": {"pads": [
            {"reference": "U1", "number": "1", "object_id": "pad:u1-1",
             "net": 1, "net_name": "+3V3", "position": {"x_mm": 2, "y_mm": 2}},
            {"reference": "C1", "number": "1", "object_id": "pad:c1-1",
             "net": 1, "net_name": "+3V3", "position": {"x_mm": 8, "y_mm": 2}},
        ]},
    }


def test_power_planner_emits_physical_rail_carrier_and_paths() -> None:
    result = plan_power_implementation(_power_tree(), _power_graph())

    assert result["success"] is True
    rail = result["rails"][0]
    assert rail["mode"] == "track"
    assert rail["paths"][0]["carrier"] == "track"
    assert rail["validation_requirements"]


def test_connectivity_adjudication_keeps_plane_open_out_of_signal_gate() -> None:
    opens = [{"net_name": "GND", "net_role": "plane_candidate"}]
    result = adjudicate_connectivity(
        opens, scope="signal", drc_unconnected_nets=["GND"], drc_available=True,
    )

    assert result["evidence"]["connectivity"].status == "verified"
    assert result["evidence"]["drc_cross_check"].status == "verified"
    assert result["selected_scope_open_count"] == 0
    assert result["out_of_scope_plane_open"]


def test_artifact_batch_read_returns_slice_local_error(tmp_path: Path) -> None:
    artifact = persist_json_artifact(tmp_path, "batch-test", {
        "schema_version": "batch-test.v1", "items": [{"id": 1, "name": "one"}],
    })
    result = read_artifact_slices(tmp_path, [
        {"artifact_id": artifact["artifact_id"], "json_pointer": "/items",
         "fields": ["id"]},
        {"artifact_id": artifact["artifact_id"], "json_pointer": "/items",
         "fields": ["missing"]},
    ])

    assert result["success"] is False
    assert result["slices"][0]["success"] is True
    assert result["slices"][1]["success"] is False

    # A top-level artifact_id is every query's default (2026-10-31: it used to be ignored).
    shared = read_pcb_generation_artifact_slices(
        str(tmp_path), [{"json_pointer": "/items", "fields": ["id"]}],
        artifact_id=artifact["artifact_id"])
    assert shared["slices"][0]["success"] is True


def test_pilot_budget_and_special_preflight_are_bounded(tmp_path: Path) -> None:
    budget = recommend_pilot_budget(_power_graph(), 6)
    assert budget["adaptive_retry"]["max_attempts"] == 1

    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (generator pcbnew)"
                     " (general (thickness 1.6))"
                     " (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal))"
                     " (setup (pad_to_mask_clearance 0)) (net 0 \"\"))",
                     encoding="utf-8")
    profile = {"schema_version": "special_routing_profile.v1", "profile_id": "p",
               "kind": "high_current", "evidence_refs": [{"source": "test"}]}
    result = preflight_special_route(board, profile, [["pad:missing"]])
    assert result["status"] == "endpoint_contract_failed"
    assert result["failure_signature"].startswith("sha256:")
    repeated = preflight_special_route(board, profile, [["pad:missing"]])
    assert repeated["status"] == "retry_stopped"
    assert repeated["stop_required"] is True


def test_workspace_binding_freshness_covers_template_semantic_and_scope(tmp_path: Path) -> None:
    board = tmp_path / "active.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (generator pcbnew)"
                     " (general (thickness 1.6))"
                     " (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal))"
                     " (setup (pad_to_mask_clearance 0)) (net 0 \"\"))",
                     encoding="utf-8")
    template = tmp_path / "template-manifest.json"
    semantic = tmp_path / "semantic-handoff.json"
    template.write_text('{"scope_type":"board"}\n', encoding="utf-8")
    semantic.write_text('{"schema_version":"semantic_analysis_handoff.v1"}\n', encoding="utf-8")
    workspace = Path(create_workspace(
        board, tmp_path / "runs", "bound", template_manifest_path=template,
        semantic_handoff_path=semantic,
    )["workspace"])

    fresh = inspect_workspace(workspace)
    assert fresh["freshness"]["input_closure"] is True
    assert fresh["state"] == "candidate_ready"

    template.write_text('{"scope_type":"preboard"}\n', encoding="utf-8")
    stale = inspect_workspace(workspace)
    assert stale["freshness"]["input_closure"] is False
    assert "workspace_binding:template_manifest" in stale["freshness"]["closure_issues"]
