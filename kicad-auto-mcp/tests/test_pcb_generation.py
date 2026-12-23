from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from board_fixtures import apply_patch, clean_drc, edge_cuts_rectangle, workspace_candidate
from semantic_fixtures import semantic_documents

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_board_outline_intent import check_workspace_outline_intent, record_intent
from kicad_auto_mcp.pcb.pcb_workspace_tx import mutate_staged, write_board_operations
from kicad_auto_mcp.pcb.response_profiles import pcb_workspace_creation_response
from kicad_auto_mcp.pcb.pcb_generation import (
    create_preboard_workspace_from_semantic_input,
    create_workspace_from_manual_update,
)
from kicad_auto_mcp.core.errors import KicadAutoError, SemanticBindingInvalid
from kicad_auto_mcp.pcb.pcb_semantic_inputs import (
    inspect_manual_update_correspondence,
    inspect_semantic_analysis_handoff,
)
from kicad_auto_mcp.pcb.pcb_lifecycle import inspect_workspace
from kicad_auto_mcp.sch.component_roles import schematic_components
from kicad_auto_mcp.sch.schematic_projection import PROJECTION_FILE, schematic_projection
from kicad_auto_mcp.tools.pcb_capabilities import pcb_generation_capabilities
from kicad_auto_mcp.tools.pcb_workspace_tools import draw_pcb_workspace_board_outline
from kicad_auto_mcp.server import mcp
from kicad_auto_mcp.core.hash_utils import file_sha256


def board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SIG")
      (segment (start 1 1) (end 2 1) (width 0.25) (layer "F.Cu") (net 1) (uuid "20000000-0000-4000-8000-000000000001")))'''


def sha256(path: Path) -> str:
    return file_sha256(path)


@pytest.fixture(autouse=True)
def _same_circuit(monkeypatch) -> None:
    """These tests exercise PCB entry on placeholder schematics KiCad cannot export; projection
    equivalence itself is covered in test_schematic_projection.py."""
    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_semantic_inputs.handoff_circuit_status",
                        lambda *args: {"equivalent": True,
                                       "electrical_fingerprint": "sha256:" + "c" * 64})


def sch_review(root: Path, schematic: Path, *, allowed: bool = True,
               schematic_sha256: str | None = None) -> Path:
    """A published sch_review.v1 in the shape skills/sch-review actually emits."""
    path = root / "sch_review.json"
    digest = schematic_sha256 or file_sha256(schematic)
    path.write_text(json.dumps({
        "schema_version": "sch_review.v1",
        "project": {"review_id": "review-test", "schematic_path": str(schematic)},
        "gate_result": {
            "status": "pass" if allowed else "fail",
            "sch2pcb_allowed": allowed,
            "required_check_coverage": 1.0 if allowed else 0.5,
            "input_hashes": {"schematic": digest},
        },
    }), encoding="utf-8")
    return path


def semantic_handoff(root: Path, schematic: Path, coverage_status: str = "complete") -> Path:
    bundle = root / "semantic"
    bundle.mkdir()
    complete = coverage_status == "complete"
    covered = (["ordinary_net_routing", "semantic_functional_block_placement",
                "pcb_placement.antenna", "pcb_placement.component_roles",
                "pcb_placement.signal_paths"] if complete else ["ordinary_net_routing"])
    documents = semantic_documents("sem-test", coverage={
        "status": coverage_status, "covered_scopes": covered,
        "degraded_scopes": [] if complete else ["semantic_functional_block_placement"],
        "blocked_scopes": [] if complete else ["release_gate"],
        "unresolved_items": [] if complete else ["functional block membership"],
        "readiness": {
            "schematic_ready": complete, "pcb_ready": complete,
            "schematic_blockers": [] if complete else ["functional block membership"],
            "pcb_blockers": [] if complete else ["functional block membership"],
        },
    }, component_roles=[
        # One record per placed part, as the AI would write it.
        {"reference": row["reference"], "object_ref_id": f"object.{row['reference']}",
         "role": "passive", "description": "test part",
         "sources": [{"kind": "ai_judgement", "reasoning": "fixture"}]}
        for row in schematic_components(schematic)],
        # Every fixture part is passive; none sits in series on a signal path.
        non_series_passives=[{"ref": row["reference"], "reason": "other"}
                             for row in schematic_components(schematic)])
    artifacts = []
    for kind, document in documents.items():
        path = bundle / f"{kind}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        artifacts.append({"kind": kind, "path": path.name,
                          "sha256": sha256(path),
                          "schema_version": document["schema_version"]})
    projection = bundle / PROJECTION_FILE
    projection.write_text(json.dumps(schematic_projection(schematic)), encoding="utf-8")
    manifest = bundle / "handoff.json"
    manifest.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "analysis_id": "sem-test",
        "state": "ready" if complete else "partial",
        "project": {"schematic_path": schematic.name,
                    "schematic_sha256": sha256(schematic),
                    "schematic_projection_sha256": sha256(projection)},
        "artifacts": artifacts,
        "coverage": {
            "status": coverage_status,
            "covered_scopes": covered,
            "degraded_scopes": [] if complete else ["semantic_functional_block_placement"],
            "blocked_scopes": [] if complete else ["release_gate"],
            "unresolved_items": [] if complete else ["functional block membership"],
            "readiness": {
                "schematic_ready": complete, "pcb_ready": complete,
                "schematic_blockers": [] if complete else ["functional block membership"],
                "pcb_blockers": [] if complete else ["functional block membership"],
            },
        },
        "input_hashes": {}, "confirmation_state_sha256": "sha256:test",
        "producer": {}, "created_at": "2026-07-14T00:00:00Z",
    }), encoding="utf-8")
    return manifest


def test_schematic_to_board_manifest_names_only_registered_tools() -> None:
    """The manifest names the native plan/apply flow and registered workspace entries or
    tool it names must be a registered MCP tool."""
    entry = pcb_generation_capabilities()["schematic_to_board"]
    assert entry["mode"] == "native_plan_apply"
    assert entry["mcp_tool"] == "plan_pcb_update_from_schematic"
    assert entry["apply_tool"] == "apply_pcb_update_from_schematic"
    named = {value for key, value in entry.items()
             if isinstance(value, str) and ("entry" in key or key.endswith("_tool"))}
    tool_names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert named and named <= tool_names, sorted(named - tool_names)


def _schematic_text(label: str) -> str:
    """A minimal parseable schematic; ``label`` keeps distinct snapshots distinct by hash."""
    return f'(kicad_sch (version 20240108) (generator eeschema) (generator_version "{label}"))\n'


def test_manual_update_requires_semantic_analysis_handoff(tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = tmp_path / "manual.kicad_pcb"
    active.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:R" (layer "F.Cu") (uuid "fp-r1") (at 10 10)
        (property "Reference" "R1") (property "Value" "10k")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "pad-r1-1"))))''', encoding="utf-8")
    topology = {"components": [{"reference": "R1", "value": "10k", "footprint": "Test:R"}],
                "nets": [{"name": "SIG", "nodes": [{"reference": "R1", "pin": "1"}]}]}
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        closure = inspect_manual_update_correspondence(schematic, active)
        created = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "imported",
            sch_review=sch_review(tmp_path, schematic))
    assert closure["correspondence_ok"]
    assert not created["success"] and created["stage"] == "semantic_analysis_required"
    assert not (tmp_path / "runs").exists()


def test_manual_update_blocks_when_semantic_handoff_is_not_pcb_ready(tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = tmp_path / "manual.kicad_pcb"
    active.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:R" (layer "F.Cu") (uuid "fp-r1") (at 10 10)
        (property "Reference" "R1") (property "Value" "10k")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "pad-r1-1"))))''', encoding="utf-8")
    topology = {"components": [{"reference": "R1", "value": "10k", "footprint": "Test:R"}],
                "nets": [{"name": "SIG", "nodes": [{"reference": "R1", "pin": "1"}]}]}
    handoff = semantic_handoff(tmp_path, schematic, "partial")
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        created = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "imported", semantic_analysis_handoff=handoff,
            sch_review=sch_review(tmp_path, schematic),
        )
    assert created["success"] is False
    assert created["state"] == "blocked"
    assert created["stage"] == "pcb_readiness"
    assert created["semantic_analysis"]["analysis_id"] == "sem-test"
    assert created["semantic_analysis"]["readiness"]["pcb_ready"] is False


def outline_blocked_handoff(root: Path, schematic: Path) -> Path:
    """A handoff whose only open item is the PCB-only ``pcb.mechanical.board_outline``."""
    handoff = semantic_handoff(root, schematic)
    open_items = ["pcb.mechanical.board_outline"]
    coverage_path = handoff.parent / "coverage.json"
    manifest = json.loads(handoff.read_text(encoding="utf-8"))
    for document in (manifest["coverage"], json.loads(coverage_path.read_text(encoding="utf-8"))):
        document.update({"status": "partial", "unresolved_items": open_items})
        document["readiness"].update({"pcb_ready": False, "pcb_blockers": open_items})
        if "schema_version" in document:
            coverage_path.write_text(json.dumps(document), encoding="utf-8")
    manifest["state"] = "partial"
    next(item for item in manifest["artifacts"] if item["kind"] == "coverage")["sha256"] = \
        sha256(coverage_path)
    handoff.write_text(json.dumps(manifest), encoding="utf-8")
    return handoff


def test_board_outline_blocker_is_resolved_once_the_board_has_a_closed_outline(
        tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    handoff = outline_blocked_handoff(tmp_path, schematic)
    open_items = ["pcb.mechanical.board_outline"]
    header = board().rsplit(")", 1)[0]
    unframed, framed = tmp_path / "unframed.kicad_pcb", tmp_path / "framed.kicad_pcb"
    unframed.write_text(board(), encoding="utf-8")
    framed.write_text(f"{header}\n{edge_cuts_rectangle(20, 10)})", encoding="utf-8")

    blocked = inspect_semantic_analysis_handoff(schematic, handoff, board=unframed)["readiness"]
    resolved = inspect_semantic_analysis_handoff(schematic, handoff, board=framed)["readiness"]
    assert blocked["pcb_ready"] is False and blocked["pcb_blockers"] == open_items
    assert resolved["pcb_ready"] is True and resolved["pcb_blockers"] == []
    assert [entry["item"] for entry in resolved["resolved_by_board"]] == open_items
    assert resolved["resolved_by_board"][0]["evidence"]["edge_cuts"] == "exact"


def test_manual_update_rejects_stale_semantic_artifact_hash(tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = tmp_path / "manual.kicad_pcb"
    active.write_text('(kicad_pcb (version 20240108) (generator pcbnew) '
                      '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)))', encoding="utf-8")
    handoff = semantic_handoff(tmp_path, schematic)
    (handoff.parent / "semantic_manifest.json").write_text(
        '{"schema_version":"semantic_manifest.v1","items":["changed"]}', encoding="utf-8",
    )
    with pytest.raises(SemanticBindingInvalid, match="semantic_manifest is stale: hash mismatch"):
        create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", semantic_analysis_handoff=handoff,
            sch_review=sch_review(tmp_path, schematic),
        )


def test_partial_handoff_allows_absent_confirmation_state_when_requested(tmp_path: Path) -> None:
    """An imported board has no generation pipeline, so no confirmation state to bind."""
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("semantic-core"), encoding="utf-8")
    handoff = semantic_handoff(tmp_path, schematic, coverage_status="partial")
    document = json.loads(handoff.read_text(encoding="utf-8"))
    del document["confirmation_state_sha256"]
    handoff.write_text(json.dumps(document), encoding="utf-8")

    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist", return_value={
        "topology_fingerprint": "sha256:test", "topology": {"components": [], "nets": []},
    }):
        # Default is fail closed: a partial handoff without confirmation state is rejected.
        with pytest.raises(ValueError, match="does not bind confirmation state"):
            inspect_semantic_analysis_handoff(schematic, handoff)
        # An imported board opts in: the empty confirmation state is allowed and recorded.
        result = inspect_semantic_analysis_handoff(
            schematic, handoff, require_confirmation_state=False)
    assert result["confirmation_state"]["status"] == "absent"


def test_semantic_core_plus_final_binding_receipt_closes_presentation_freshness(
        tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("semantic-core"), encoding="utf-8")
    handoff = semantic_handoff(tmp_path, schematic)
    schematic.write_text(_schematic_text("final-presentation"), encoding="utf-8")
    receipt = tmp_path / "final_object_binding_receipt.json"
    receipt.write_text(json.dumps({
        "schema_version": "object_binding_receipt.v1",
        "analysis_id": "sem-test",
        "semantic_handoff_sha256": sha256(handoff),
        "schematic_sha256": sha256(schematic),
        "bindings": [],
        "created_at": "2026-07-28T00:00:00Z",
    }), encoding="utf-8")

    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist", return_value={
        "topology_fingerprint": "sha256:test", "topology": {"components": [], "nets": []},
    }):
        result = inspect_semantic_analysis_handoff(schematic, handoff, receipt)

    assert result["freshness_basis"] == "semantic_core_plus_final_object_binding_receipt"
    assert result["final_object_binding_receipt"] == {
        "path": str(receipt), "sha256": sha256(receipt),
    }


def test_semantic_handoff_rejects_invalid_block_contract_before_pcb_entry(tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("semantic-core"), encoding="utf-8")
    handoff = semantic_handoff(tmp_path, schematic)
    manifest_path = handoff.parent / "semantic_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["items"] = [{
        "block_id": "block.bad", "kind": "mcu_minimum_system",
        "member_object_refs": ["object.member"],
        "anchor_object_ref": "object.anchor", "anchor_kind": "mcu",
        "parent_block_id": None, "block_level": "top_level", "service_relations": [],
        "confidence": "high", "rigid_scope": {
            "schema_version": "rigid_block_scope.v2",
            "movable_symbols": [{"uuid": "uuid-member", "mcp_ref": {},
                                 "object_ref_id": "object.member"}],
            "owned_power_symbols": [], "owned_wires": [], "owned_labels": [],
            "owned_junctions": [], "owned_no_connects": [], "owned_texts": [],
            "boundary_ports": [], "boundary_nets": [], "shared_rail_wires": [],
            "provenance": {"resolver": "test", "schematic_sha256": "sha256:" + "0" * 64},
        },
    }]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    handoff_document = json.loads(handoff.read_text(encoding="utf-8"))
    artifact = next(item for item in handoff_document["artifacts"]
                    if item["kind"] == "semantic_manifest")
    artifact["sha256"] = sha256(manifest_path)
    handoff.write_text(json.dumps(handoff_document), encoding="utf-8")

    with pytest.raises(ValueError, match="anchor_object_ref must be a block member"):
        inspect_semantic_analysis_handoff(schematic, handoff)


def test_manual_update_correspondence_blocks_net_mismatch(tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = tmp_path / "manual.kicad_pcb"
    active.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "WRONG")
      (footprint "Test:R" (layer "F.Cu") (uuid "fp-r1") (at 10 10)
        (property "Reference" "R1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "WRONG") (uuid "pad-r1-1"))))''', encoding="utf-8")
    topology = {"components": [{"reference": "R1", "footprint": "Test:R"}],
                "nets": [{"name": "SIG", "nodes": [{"reference": "R1", "pin": "1"}]}]}
    handoff = semantic_handoff(tmp_path, schematic)
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        result = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", semantic_analysis_handoff=handoff,
            sch_review=sch_review(tmp_path, schematic),
        )
    assert not result["success"] and result["state"] == "blocked"
    assert result["correspondence"]["blockers"] == ["net_mismatches"]
    assert not (tmp_path / "runs").exists()


def test_manual_update_accepts_repeated_physical_pads_on_same_net(tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = tmp_path / "manual.kicad_pcb"
    active.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "GND")
      (footprint "Test:Shield" (layer "F.Cu") (uuid "fp-j1") (at 10 10)
        (property "Reference" "J1")
        (pad "SH" thru_hole circle (at -1 0) (size 1 1) (drill 0.5)
          (layers "*.Cu" "*.Mask") (net 1 "GND") (uuid "pad-sh-1"))
        (pad "SH" thru_hole circle (at 1 0) (size 1 1) (drill 0.5)
          (layers "*.Cu" "*.Mask") (net 1 "GND") (uuid "pad-sh-2"))))''', encoding="utf-8")
    topology = {"components": [{"reference": "J1", "footprint": "Test:Shield"}],
                "nets": [{"name": "GND", "nodes": [{"reference": "J1", "pin": "SH"}]}]}
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        result = inspect_manual_update_correspondence(schematic, active)
    assert result["correspondence_ok"]
    assert result["details"]["ambiguous_pads"] == []


def test_manual_update_workspace_becomes_stale_when_schematic_changes(tmp_path: Path) -> None:
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("snapshot-a"), encoding="utf-8")
    active = tmp_path / "manual.kicad_pcb"
    active.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:R" (layer "F.Cu") (uuid "fp-r1") (at 10 10)
        (property "Reference" "R1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "pad-r1-1"))))''', encoding="utf-8")
    topology = {"components": [{"reference": "R1", "footprint": "Test:R"}],
                "nets": [{"name": "SIG", "nodes": [{"reference": "R1", "pin": "1"}]}]}
    handoff = semantic_handoff(tmp_path, schematic)
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        created = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", semantic_analysis_handoff=handoff,
            sch_review=sch_review(tmp_path, schematic),
        )
    # An electrical change: a presentation-only edit keeps the workspace fresh.
    schematic.write_text((Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch")
                         .read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(KicadAutoError, match=r"\(schematic"):
        apply_patch(Path(created["workspace"]), [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}])


def test_add_remove_track_and_via_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "candidate.kicad_pcb"
    path.write_text(board(), encoding="utf-8")
    with clean_drc():
        result = write_board_operations(path, [
            {"op": "remove_track", "target": {"object_id": "segment:20000000-0000-4000-8000-000000000001"}},
            {"op": "add_track", "arguments": {"start": [2, 2], "end": [8, 2], "width_mm": 0.25, "layer": "F.Cu", "net": 1, "uuid": "20000000-0000-4000-8000-000000000002"}},
            {"op": "add_via", "arguments": {"at": [8, 2], "size_mm": 0.8, "drill_mm": 0.4, "layers": ["F.Cu", "B.Cu"], "net": 1, "uuid": "20000000-0000-4000-8000-000000000003"}},
        ])
    assert [item["operation"] for item in result] == ["remove_track", "add_track", "add_via"]
    graph = read_pcb_graph(path)
    assert [item["kicad_uuid"] for item in graph["objects"]["tracks"]] == ["20000000-0000-4000-8000-000000000002"]
    assert [item["kicad_uuid"] for item in graph["objects"]["vias"]] == ["20000000-0000-4000-8000-000000000003"]


def test_rejects_unsafe_or_unsupported_operations(tmp_path: Path) -> None:
    path = tmp_path / "candidate.kicad_pcb"
    path.write_text(board(), encoding="utf-8")
    with pytest.raises(ValueError, match="fingerprint-only deletion"):
        write_board_operations(path, [{"op": "remove_track", "target": {"object_id": "segment:fp-deadbeef"}}])
    with pytest.raises(ValueError, match="unsupported PCB operation"):
        write_board_operations(path, [{"op": "replace_footprint", "arguments": {}}])
    with pytest.raises(ValueError, match="zone removal requires an exact target"):
        write_board_operations(path, [{"op": "update_zone", "arguments": {}}])


def test_adds_closed_edge_cuts_outline_and_reads_bounds(tmp_path: Path) -> None:
    path = tmp_path / "candidate.kicad_pcb"
    path.write_text(board(), encoding="utf-8")
    with clean_drc():
        result = write_board_operations(path, [{"op": "add_board_outline", "arguments": {
            "outline": [[0, 0], [20, 0], [20, 10], [0, 10]], "width_mm": 0.05,
            "uuids": ["edge-1", "edge-2", "edge-3", "edge-4"],
        }}])
    assert result[0]["edge_count"] == 4
    graph = read_pcb_graph(path)
    assert graph["board"]["outline_bbox"] == {
        "min_x_mm": 0.0, "min_y_mm": 0.0, "max_x_mm": 20.0, "max_y_mm": 10.0,
    }
    assert [edge["kicad_uuid"] for edge in graph["objects"]["board_edges"]] == [
        "edge-1", "edge-2", "edge-3", "edge-4",
    ]


def test_adds_gnd_zone_and_invokes_native_fill(tmp_path: Path) -> None:
    path = tmp_path / "candidate.kicad_pcb"
    path.write_text(board().replace('(net 0 "") (net 1 "SIG")',
                                    '(net 0 "") (net 1 "SIG") (net 2 "GND")'), encoding="utf-8")
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", return_value={
            "success": True, "provider": "kicad-ipc", "zone_count": 1,
            "filled_zone_count": 1, "filled_polygon_count": 1,
          }) as native_fill,
          clean_drc()):
        result, _graph = mutate_staged(path, path, [
            {"op": "add_zone", "arguments": {
                "net": 2, "net_name": "GND", "layer": "B.Cu",
                "outline": [[0, 0], [20, 0], [20, 10], [0, 10]], "uuid": "zone-gnd",
            }},
            {"op": "fill_zones"},
        ], None)
    native_fill.assert_called_once_with(path)
    assert result[-1]["zone_fill"]["filled_zone_count"] == 1
    zone = read_pcb_graph(path)["objects"]["zones"][0]
    assert (zone["kicad_uuid"], zone["net_name"], zone["layer"]) == ("zone-gnd", "GND", "B.Cu")


def test_rejects_invalid_board_and_zone_polygons(tmp_path: Path) -> None:
    path = tmp_path / "candidate.kicad_pcb"
    path.write_text(board(), encoding="utf-8")
    with pytest.raises(ValueError, match="at least three distinct points"):
        write_board_operations(path, [{"op": "add_board_outline", "arguments": {
            "outline": [[0, 0], [1, 0]],
        }}])
    with pytest.raises(ValueError, match="non-zero area"):
        write_board_operations(path, [{"op": "add_zone", "arguments": {
            "net": 1, "layer": "F.Cu", "outline": [[0, 0], [1, 0], [2, 0]],
        }}])
    with pytest.raises(ValueError, match="must not self-intersect"):
        write_board_operations(path, [{"op": "add_board_outline", "arguments": {
            "outline": [[0, 0], [3, 3], [0, 3], [2, 0]],
        }}])


def test_allows_implicit_unconnected_net_zero(tmp_path: Path) -> None:
    path = tmp_path / "empty.kicad_pcb"
    path.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal)))''', encoding="utf-8")
    result = write_board_operations(path, [{"op": "add_track", "arguments": {
        "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 0,
    }}])
    assert result[0]["operation"] == "add_track"


def test_reads_and_mutates_kicad10_named_nets(tmp_path: Path) -> None:
    path = tmp_path / "modern.kicad_pcb"
    path.write_text('''(kicad_pcb (version 20260206) (generator "pcbnew")
      (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
      (footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 1 1)
        (property "Reference" "R1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "SIG") (uuid "fafbee8c-8210-5299-9251-e6b085b332a2"))))''',
                    encoding="utf-8")
    graph = read_pcb_graph(path)
    assert graph["objects"]["nets"] == [{"object_id": "net:1", "code": 1, "name": "SIG"}]
    assert graph["objects"]["pads"][0]["net_name"] == "SIG"
    with clean_drc():
        write_board_operations(path, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}])
    assert read_pcb_graph(path)["objects"]["tracks"][0]["net_name"] == "SIG"
    assert '(net "SIG")' in path.read_text(encoding="utf-8")


def manual_update_board(root: Path) -> tuple[Path, Path, dict]:
    schematic = root / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = root / "manual.kicad_pcb"
    active.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:R" (layer "F.Cu") (uuid "fp-r1") (at 10 10)
        (property "Reference" "R1") (property "Value" "10k")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "pad-r1-1"))))''', encoding="utf-8")
    topology = {"components": [{"reference": "R1", "value": "10k", "footprint": "Test:R"}],
                "nets": [{"name": "SIG", "nodes": [{"reference": "R1", "pin": "1"}]}]}
    return schematic, active, topology


def test_manual_update_requires_a_published_sch_review(tmp_path: Path) -> None:
    """The adapter contract's sch2pcb gate had no enforcement point before this."""
    schematic, active, _ = manual_update_board(tmp_path)
    handoff = semantic_handoff(tmp_path, schematic)
    result = create_workspace_from_manual_update(
        active, schematic, tmp_path / "runs", semantic_analysis_handoff=handoff)
    assert not result["success"] and result["stage"] == "sch_review_required"
    assert not (tmp_path / "runs").exists()


def test_manual_update_rejects_a_failing_or_foreign_sch_review(tmp_path: Path) -> None:
    schematic, active, _ = manual_update_board(tmp_path)
    handoff = semantic_handoff(tmp_path, schematic)
    refused = create_workspace_from_manual_update(
        active, schematic, tmp_path / "runs", semantic_analysis_handoff=handoff,
        sch_review=sch_review(tmp_path, schematic, allowed=False))
    assert refused["stage"] == "sch_review_gate"
    assert "sch2pcb_allowed" in refused["sch_review"]["reason"]

    other = create_workspace_from_manual_update(
        active, schematic, tmp_path / "runs", semantic_analysis_handoff=handoff,
        sch_review=sch_review(tmp_path, schematic, schematic_sha256="sha256:" + "f" * 64))
    assert other["stage"] == "sch_review_gate"
    assert "different schematic revision" in other["sch_review"]["reason"]
    assert not (tmp_path / "runs").exists()


def test_manual_update_binds_the_review_for_later_freshness(tmp_path: Path) -> None:
    schematic, active, topology = manual_update_board(tmp_path)
    handoff = semantic_handoff(tmp_path, schematic)
    review = sch_review(tmp_path, schematic)
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        created = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "bound", semantic_analysis_handoff=handoff,
            sch_review=review)
    assert created["success"]
    closure = created["manifest"]["input_closure"]
    assert closure["sch_review_id"] == "review-test"
    # The manual entry compiles placement constraints at entry, like the preboard entry did alone.
    assert created["manifest"]["placement_constraints"]["path"] == "placement-constraints.json"
    assert (Path(created["workspace"]) / "placement-constraints.json").is_file()
    assert closure["sch_review_sha256"] == sha256(review)

    workspace = Path(created["workspace"])
    assert inspect_workspace(workspace)["freshness"]["input_closure"]
    review.write_text(review.read_text().replace('"review-test"', '"review-other"'),
                      encoding="utf-8")
    status = inspect_workspace(workspace)
    assert not status["resumable"] and "sch_review" in status["freshness"]["closure_issues"]
    with pytest.raises(KicadAutoError, match=r"\(sch_review\)"):
        apply_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}])


def test_manual_update_binds_final_object_receipt_for_later_freshness(tmp_path: Path) -> None:
    schematic, active, topology = manual_update_board(tmp_path)
    handoff = semantic_handoff(tmp_path, schematic)
    schematic.write_text(_schematic_text("final presentation"), encoding="utf-8")
    receipt = tmp_path / "final_object_binding_receipt.json"
    receipt.write_text(json.dumps({
        "schema_version": "object_binding_receipt.v1", "analysis_id": "sem-test",
        "semantic_handoff_sha256": sha256(handoff),
        "schematic_sha256": sha256(schematic),
        "bindings": [],
        "created_at": "2026-07-28T00:00:00Z",
    }), encoding="utf-8")
    review = sch_review(tmp_path, schematic)
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist", return_value={
        "topology": topology, "topology_fingerprint": "sha256:test",
    }):
        created = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "receipt-bound",
            semantic_analysis_handoff=handoff, sch_review=review,
            final_object_binding_receipt=receipt,
        )
    assert created["success"]
    workspace = Path(created["workspace"])
    assert inspect_workspace(workspace)["resumable"]

    receipt.write_text(receipt.read_text().replace('"sem-test"', '"sem-stale"'),
                       encoding="utf-8")
    status = inspect_workspace(workspace)
    assert not status["resumable"]
    assert "final_object_binding_receipt" in status["freshness"]["closure_issues"]
    with pytest.raises(KicadAutoError, match=r"\(final_object_binding_receipt\)"):
        apply_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25,
            "layer": "F.Cu", "net": 1,
        }}])


def test_manual_update_admits_a_presentation_only_edit_without_a_receipt(
        tmp_path: Path, monkeypatch) -> None:
    """A presentation-only edit after analysis used to demand bind-final plus a rebind."""
    schematic, active, topology = manual_update_board(tmp_path)
    handoff = semantic_handoff(tmp_path, schematic)
    schematic.write_text(_schematic_text("frame snapped"), encoding="utf-8")
    monkeypatch.setattr("kicad_auto_mcp.pcb.pcb_semantic_inputs.handoff_circuit_status",
                        lambda *args: {"equivalent": True, "basis": "field_projection",
                                       "diff": {"equivalent": True, "changed_layers": []},
                                       "electrical_fingerprint": "sha256:" + "c" * 64})
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist", return_value={
        "topology": topology, "topology_fingerprint": "sha256:test",
    }):
        created = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "presentation-edit",
            semantic_analysis_handoff=handoff, sch_review=sch_review(tmp_path, schematic))
    assert created["success"], created
    semantic = created["input_closure"]["semantic_analysis_handoff"]
    assert semantic["freshness_basis"] == "field_projection"
    assert semantic["final_object_binding_receipt"] is None


def test_preboard_workspace_compact_response_returns_receipts_not_inlined_artifacts(
        tmp_path: Path) -> None:
    schematic = tmp_path / "compact-preboard.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = tmp_path / "compact-preboard.kicad_pcb"
    active.write_text(board(), encoding="utf-8")
    handoff = semantic_handoff(tmp_path, schematic, "partial")
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist", return_value={
        "topology": {"components": [], "nets": []},
        "topology_fingerprint": "sha256:test",
    }):
        full = create_preboard_workspace_from_semantic_input(
            active, schematic, tmp_path / "runs", "compact-entry",
            semantic_analysis_handoff=handoff,
        )

    assert full["success"]
    # A partial semantic handoff binds without a board outline and opens preboard layout.
    assert "pcb.preboard_global_layout" in full["input_closure"]["allowed_scopes"]
    assert full["manifest"]["input_closure"]["semantic_status"] == "partial"

    compact = pcb_workspace_creation_response(full, "compact")

    assert compact["success"] and compact["state"] == full["state"]
    assert compact["entry_kind"] == "preboard_relative_placement"
    # The constraints stay on disk under a hash the caller can re-read, rather than inline.
    constraints = compact["placement_constraints"]
    assert constraints["constraint_count"] == len(full["placement_constraints"]["constraints"])
    # The model-facing ref is alias plus workspace-relative location: no sha256, no absolute path.
    assert constraints["artifact"]["workspace_relative_path"] == "placement-constraints.json"
    assert constraints["artifact"]["artifact_id"] == "artifact:placement-constraints.json"
    assert not {"sha256", "path"} & set(constraints["artifact"])
    assert "constraints" not in constraints
    closure_ref = compact["input_closure"]["artifact"]
    # The manifest records the closure as bookkeeping, not as an artifact ref; the compact
    # envelope still owes the caller a usable pointer to input_closure.json rather than {}.
    assert closure_ref["workspace_relative_path"] == "input_closure.json"
    assert closure_ref["artifact_id"] == "artifact:input_closure.json"
    assert not {"schematic_sha256", "schematic_path", "board_sha256"} & set(closure_ref)
    assert "semantic_analysis_handoff" not in compact["input_closure"]
    assert len(json.dumps(compact)) < len(json.dumps(full)) / 3

    # A blocked entry keeps its full detail: there, the detail is the answer.
    blocked = pcb_workspace_creation_response(
        {"success": False, "state": "blocked", "stage": "placement_constraints"}, "compact")
    assert blocked["stage"] == "placement_constraints"


def test_a_seeded_entry_carries_an_in_progress_candidate_to_a_newer_handoff(tmp_path: Path) -> None:
    # sc035hgs C-109J: a schema tightening invalidated the bound handoff mid-run; the only way on
    # was a new workspace and a hand replay of patches 1-9.
    schematic, active, topology = manual_update_board(tmp_path)
    review = sch_review(tmp_path, schematic)
    old_handoff = semantic_handoff(tmp_path, schematic)
    newer = tmp_path / "newer"
    newer.mkdir()
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        old = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "old", semantic_analysis_handoff=old_handoff,
            sch_review=review)
        seed = Path(old["workspace"])
        apply_patch(seed, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}],
            dry_run=False, run_drc=False)
        old_handoff.write_text(old_handoff.read_text().replace('"sem-test"', '"sem-old"'),
                               encoding="utf-8")
        assert not inspect_workspace(seed)["resumable"]
        before = {path.name: sha256(path) for path in seed.iterdir() if path.is_file()}

        seeded = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "seeded",
            semantic_analysis_handoff=semantic_handoff(newer, schematic), sch_review=review,
            seed_workspace=seed)
        assert seeded["success"], seeded
        workspace = Path(seeded["workspace"])
        assert sha256(workspace / "candidate.kicad_pcb") == sha256(seed / "candidate.kicad_pcb")
        assert sha256(workspace / "entry.kicad_pcb") != sha256(workspace / "candidate.kicad_pcb")
        record = seeded["input_closure"]["seed_workspace"]
        assert record["generation_id"] == "old" and record["patch_count"] == 1
        assert record["circuit_match"] == "schematic_sha256" and record["pcb_review_required"]
        assert inspect_workspace(workspace)["resumable"]
        assert {path.name: sha256(path) for path in seed.iterdir() if path.is_file()} == before

        # A seed whose candidate was edited outside a transaction is not a workspace state.
        (seed / "candidate.kicad_pcb").write_text(
            (seed / "candidate.kicad_pcb").read_text() + "\n", encoding="utf-8")
        refused = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "refused",
            semantic_analysis_handoff=semantic_handoff(tmp_path / "runs", schematic),
            sch_review=review, seed_workspace=seed)
    assert refused["stage"] == "seed_workspace"
    assert refused["seed"]["reason"] == "seed_candidate_changed_outside_a_transaction"


def _mounting_hole(index: int, x: float, y: float, locked: bool = False) -> str:
    lock = " (locked yes)" if locked else ""
    return (f'(footprint "Test:MH" (layer "F.Cu"){lock} '
            f'(uuid "4{index}000000-0000-4000-8000-000000000000") (at {x} {y})'
            f' (property "Reference" "H{index}")'
            f' (pad "" np_thru_hole circle (at 0 0) (size 4 4) (drill 4) (layers "*.Cu" "*.Mask")'
            f' (uuid "5{index}000000-0000-4000-8000-000000000000")))')


def test_a_reset_entry_restarts_placement_and_the_outline_draw_pins_the_holes(
        tmp_path: Path) -> None:
    # sc035hgs C-109J rerun: restarting from the old board took remove_net_copper x26,
    # remove_zone x6 and remove_board_edge x8 by hand, then H1-H4 placed 4 mm from each edge.
    schematic = tmp_path / "manual.kicad_sch"
    schematic.write_text(_schematic_text("placeholder"), encoding="utf-8")
    active = tmp_path / "manual.kicad_pcb"
    holes = "\n".join(_mounting_hole(index, 10 * index, 30, locked=index == 1)
                      for index in range(1, 5))
    active.write_text(f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:R" (layer "F.Cu") (uuid "30000000-0000-4000-8000-000000000001") (at 10 10)
        (property "Reference" "R1") (property "Value" "10k")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")
          (net 1 "SIG") (uuid "31000000-0000-4000-8000-000000000001")))
      {holes}
      (segment (start 1 1) (end 2 1) (width 0.25) (layer "F.Cu") (net 1)
        (uuid "20000000-0000-4000-8000-000000000001"))
    {edge_cuts_rectangle(80, 80)})''', encoding="utf-8")
    topology = {"components": [{"reference": "R1", "value": "10k", "footprint": "Test:R"},
                               *({"reference": f"H{index}", "footprint": "Test:MH"}
                                 for index in range(1, 5))],
                "nets": [{"name": "SIG", "nodes": [{"reference": "R1", "pin": "1"}]}]}
    handoff = outline_blocked_handoff(tmp_path, schematic)
    review = sch_review(tmp_path, schematic)
    reset = {"copper": True, "outline": True}
    with patch("kicad_auto_mcp.pcb.pcb_semantic_inputs.generate_netlist",
               return_value={"topology": topology, "topology_fingerprint": "sha256:test"}):
        # The active board's 80 x 80 outline would close the outline blocker; the reset
        # candidate has none, so readiness judged on it stays blocked without a decision.
        blocked = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "blocked", semantic_analysis_handoff=handoff,
            sch_review=review, reset=reset)
        assert blocked["stage"] == "pcb_readiness", blocked
        assert not list(tmp_path.glob(".manual.kicad_pcb.reset-*"))
        corners = ("top_left", "top_right", "bottom_left", "bottom_right")
        record_intent(active, "fixed", 72, 72, "user_specified", mounting_holes=[
            {"reference": f"H{index}", "corner": corner, "inset_mm": [4, 4], "drill_mm": 4}
            for index, corner in enumerate(corners, start=1)])
        created = create_workspace_from_manual_update(
            active, schematic, tmp_path / "runs", "reset", semantic_analysis_handoff=handoff,
            sch_review=review, reset=reset)
    assert created["success"], created
    assert created["input_closure"]["resolved_by_board"][0]["evidence"] == {
        "board_outline_intent": "fixed", "size_mm": [72.0, 72.0]}
    workspace = Path(created["workspace"])
    graph = read_pcb_graph(workspace_candidate(workspace))
    assert graph["objects"]["tracks"] == [] and graph["objects"]["board_edges"] == []
    assert len(graph["objects"]["footprints"]) == 5

    drawn = draw_pcb_workspace_board_outline(
        str(workspace), [[0, 0], [72, 0], [72, 72], [0, 72]], dry_run=False, run_drc=False)
    assert drawn["status"] == "committed", drawn
    footprints = {item["reference"]: item for item in
                  read_pcb_graph(workspace_candidate(workspace))["objects"]["footprints"]}
    expected = {"H1": (4, 4), "H2": (68, 4), "H3": (4, 68), "H4": (68, 68)}
    for reference, (x, y) in expected.items():
        assert footprints[reference]["locked"], reference
        assert (footprints[reference]["position"]["x_mm"],
                footprints[reference]["position"]["y_mm"]) == pytest.approx((x, y))
    assert check_workspace_outline_intent(workspace)["verdict"]["status"] == "pass"

    moved = footprints["H2"]
    target = {"object_id": moved["object_id"], "kicad_uuid": moved["kicad_uuid"]}
    apply_patch(workspace, [
        {"op": "set_footprint_locked", "target": target, "arguments": {"locked": False}},
        {"op": "move_footprint", "target": target, "arguments": {"position": [60, 4]}}],
        dry_run=False, run_drc=False)
    verdict = check_workspace_outline_intent(workspace)["verdict"]
    assert verdict["status"] == "mounting_hole_mismatch"
    assert [hole["reference"] for hole in verdict["mounting_holes"]
            if hole["status"] == "misplaced"] == ["H2"]
