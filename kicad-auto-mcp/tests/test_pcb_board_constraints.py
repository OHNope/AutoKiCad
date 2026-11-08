from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board_constraints import (
    board_routing_constraints,
    resolve_board_routing_constraints,
)
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_board import strip_board_copper
from kicad_auto_mcp.tools.pcb_route_execution_tools import route_pcb_workspace_signal
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_signal_route
from board_fixtures import clean_drc, outline_graph



def test_board_constraints_allow_missing_outline_and_cannot_relax_edge_margin() -> None:
    constraints, edge = resolve_board_routing_constraints(outline_graph())
    assert constraints["schema_version"] == "pcb_board_constraints.v1"
    assert constraints["outline_status"] == "exact"
    assert edge == pytest.approx(0.2)
    assert resolve_board_routing_constraints(outline_graph(), 0.3)[1] == pytest.approx(0.3)
    with pytest.raises(ValueError, match="would relax"):
        resolve_board_routing_constraints(outline_graph(), 0.1)
    missing, missing_edge = resolve_board_routing_constraints(outline_graph(outline=False))
    assert missing["outline_status"] == "missing"
    assert missing_edge == pytest.approx(0.2)
    assert resolve_board_routing_constraints(outline_graph(outline=False), 0.3)[1] == pytest.approx(0.3)


def test_workspace_persists_hash_bound_board_constraints(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(
        '''(kicad_pcb (version 20240108) (generator pcbnew)
          (general (thickness 1.6))
          (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
          (setup (pad_to_mask_clearance 0))
          (net 0 "") (net 1 "SIG")
          (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
          (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
          (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))
          (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type solid)) (layer "Edge.Cuts")))''',
        encoding="utf-8",
    )
    workspace = Path(create_workspace(active, tmp_path / "runs", "constraints")['workspace'])
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    binding = manifest["board_constraints"]
    artifact = workspace / binding["path"]
    document = json.loads(artifact.read_text(encoding="utf-8"))
    assert binding["constraints_sha256"] == document["sha256"]
    assert binding["outline_status"] == "exact"
    assert document["schema_version"] == "pcb_board_constraints.v1"


def test_workspace_routes_without_outline_using_preboard_search_window(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(
        '''(kicad_pcb (version 20240108) (generator pcbnew)
          (general (thickness 1.6))
          (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
          (setup (pad_to_mask_clearance 0))
          (net 0 "") (net 1 "SIG")
          (footprint "Test:P1" (layer "F.Cu") (uuid "f0e385e5-5c19-58c1-8556-108ef67956ce") (at 2 5)
            (property "Reference" "J1") (property "Value" "P1")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
              (net 1 "SIG") (uuid "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1")))
          (footprint "Test:P2" (layer "F.Cu") (uuid "9cd2a7d9-40d4-5a8b-b71d-3545ec4fbd0e") (at 18 5)
            (property "Reference" "J2") (property "Value" "P2")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
              (net 1 "SIG") (uuid "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"))))''',
        encoding="utf-8",
    )
    workspace = Path(create_workspace(
        active, tmp_path / "runs", "preboard-route",
        candidate_transform=lambda candidate: strip_board_copper(
            candidate, strip_copper=True, strip_outline=True),
    )["workspace"])
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert manifest["board_constraints"]["outline_status"] == "missing"

    planned = plan_pcb_signal_route(str(workspace / manifest["candidate_board"]["path"]),
                                    "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea",
                                    rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
    with clean_drc():
        result = route_pcb_workspace_signal(str(workspace), planned["plan"]["plan_id"])

    assert planned["success"] is True
    assert result["status"] == "previewed"


def test_board_constraint_fingerprint_changes_with_keepout_geometry() -> None:
    first = board_routing_constraints(outline_graph())
    second_graph = outline_graph()
    second_graph["objects"]["keepouts"] = [{
        "object_id": "keepout:antenna",
        "role": "antenna_keepout",
        "status": "exact",
        "geometry": [{"x_mm": 1.0, "y_mm": 1.0}, {"x_mm": 2.0, "y_mm": 1.0}, {"x_mm": 1.0, "y_mm": 2.0}],
    }]
    second = board_routing_constraints(second_graph)
    assert first["sha256"] != second["sha256"]

    antenna = board_routing_constraints(outline_graph(), [{
        "kind": "antenna_edge_anchor",
        "object_id": "footprint:radio",
        "antenna_region_relation": "outside_board",
        "antenna_keepout": {"geometry": {"polygons": []}},
    }])
    assert antenna["placement_constraints"][0]["kind"] == "antenna_edge_anchor"
    assert antenna["sha256"] != first["sha256"]
