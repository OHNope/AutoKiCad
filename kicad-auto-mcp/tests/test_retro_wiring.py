"""Point-to-point cover for the Python wiring of the retro routing fields (R1+R2).

Request forwarding (``mode``, ``local_clearance_regions``, ``topology_options``), the compact
enclosure / pin-field failure rows and publication of the candidate's project rules.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_review_policy import review_dependencies
from kicad_auto_mcp.pcb import pcb_lifecycle, pcb_routing_engine
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_lifecycle import (ReviewStaleError, publish_candidate_to_active,
                                          publish_generation_bundle)
from board_fixtures import apply_patch
from board_fixtures import routing_rules
from kicad_auto_mcp.pcb.pcb_route_responses import routing_plan_response
from kicad_auto_mcp.pcb.pcb_routing import route_multi_pad_signal, route_negotiated_signals
from kicad_auto_mcp.pcb.pcb_routing_policy import _power_tree_topology_options

from board_fixtures import (confirm_publication, courtyard_connector_workspace, pad_footprint,
                            workspace_candidate)
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.runtime.server_core import error_response


def _with_rule(tmp_path: Path) -> tuple[Path, Path]:
    workspace = courtyard_connector_workspace(tmp_path)
    apply_patch(workspace, [{"op": "add_local_clearance_rule", "arguments": {
        "footprint": "J2", "clearance_mm": 0.1, "scope": {"nets": ["SIG"]}}}],
        dry_run=False, run_drc=False)
    return workspace, workspace_candidate(workspace)


@pytest.mark.kicad
def test_routing_requests_forward_mode_regions_and_topology_options(
        tmp_path: Path, monkeypatch) -> None:
    _, candidate = _with_rule(tmp_path)
    sent: list[dict] = []
    monkeypatch.setattr(pcb_routing_engine, "call", lambda method, params, *, timeout_s: (
        sent.append(params) or {"success": True, "operations": [], "nets": [], "metrics": {}}))
    options = {"branch_width_mm": 0.2, "sinks": {"pad:b": {"sink_class": "logic"}}}
    route_negotiated_signals(candidate, [["pad:a", "pad:b"]], rules=routing_rules(candidate, 0.2, 0.2), copper_mode="replace",
                             topology_options=options)
    route_multi_pad_signal(candidate, ["pad:a", "pad:b"], rules=routing_rules(candidate, 0.2, 0.2))
    negotiated, multi = sent
    assert negotiated["mode"] == "replace"
    assert negotiated["topology"]["branch_width_mm"] == 0.2
    assert negotiated["topology"]["sinks"] == ["pad:b"]
    region = negotiated["rules"]["local_clearance_regions"][0]
    assert region["footprint"] == "J2" and region["clearance_mm"] == 0.1 and region["polygons"]
    assert region["scope"] == {"nets": ["SIG"]}
    assert multi["mode"] == "incremental" and multi["rules"]["local_clearance_regions"]


def test_power_tree_options_branch_known_logic_and_pull_up_sinks(tmp_path: Path) -> None:
    body = "\n  ".join([
        pad_footprint("s", "U1", 3, 5, 1, "+3V3", pintype="power_out"), pad_footprint("l", "U2", 10, 5, 1, "+3V3", pintype="input"),
        pad_footprint("c", "C1", 14, 5, 1, "+3V3"),
        '(footprint "T:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 20 5) (property "Reference" "R1")'
        ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3") (uuid "r1"))'
        ' (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "SDA") (uuid "r2")))',
    ])
    board = tmp_path / "rail.kicad_pcb"
    board.write_text(f'''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6)) (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "+3V3") (net 2 "SDA")
  {body})''', encoding="utf-8")
    graph = read_pcb_graph(board)
    group = [["pad:s", "pad:l", "pad:c", "pad:r1"]]
    options = _power_tree_topology_options(graph, group, "source_rooted_tree", ["pad:s"],
                                           {"1": 0.5}, 0.2)
    assert options == {"branch_width_mm": 0.2, "sinks": {
        "pad:l": {"sink_class": "logic"}, "pad:r1": {"sink_class": "pull_up"}}}
    assert _power_tree_topology_options(graph, group, "euclidean_mst", ["pad:s"],
                                        {"1": 0.5}, 0.2) is None


def test_enclosure_and_pin_field_rows_are_aliased_and_hinted(tmp_path: Path) -> None:
    candidate = workspace_candidate(courtyard_connector_workspace(tmp_path))
    payload = {
        "success": False, "status": "partially_routed",
        "unrouted_connections": [
            {"start_pad_id": "pad:a", "end_pad_id": "pad:b", "net": 1,
             "failure_kind": "enclosure", "enclosed_pad": "pad:pj",
             "enclosed_pad_net": 2, "enclosing_net": 1},
            {"start_pad_id": "pad:pj", "end_pad_id": "pad:a", "net": 2,
             "failure_kind": "pin_field_width",
             "pin_field": [{"pad_id": "pad:pj", "reference": "J2", "pitch_mm": 0.5,
                            "pad_width_mm": 0.3, "clearance_mm": 0.2, "nominal_width_mm": 0.35,
                            "fitting_width_mm": 0.1, "clearance_for_nominal_mm": 0.1}]},
        ],
    }
    result = routing_plan_response(candidate, payload, "compact", False,
                                    kind="pcb-negotiated-route-plan")
    enclosure, pin_field = result["unrouted_connections"]
    assert enclosure["enclosed_pad"] == "J2.1"
    assert (enclosure["enclosed_pad_net"], enclosure["enclosing_net"]) == ("OTHER", "SIG")
    assert pin_field["fitting_width_mm"] == 0.1 and pin_field["clearance_for_nominal_mm"] == 0.1
    assert pin_field["pin_field"][0]["pad_id"] == "J2.1"
    assert "add_local_clearance_rule" in pin_field["hint"] and "J2" in pin_field["hint"]
    assert "nets: [OTHER]" in pin_field["hint"]
    assert "pad:" not in json.dumps(result)


@pytest.mark.kicad
def test_publication_carries_the_kicad_dru_rule_only_on_opt_in(
        tmp_path: Path, monkeypatch) -> None:
    workspace, candidate = _with_rule(tmp_path)
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    active = Path(manifest["active_board"]["path"])
    review = tmp_path / "review.json"
    review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
        "status": "pass", "release_allowed": True,
        "input_hashes": {"board": file_sha256(candidate),
                         "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
        encoding="utf-8")
    monkeypatch.setattr(pcb_lifecycle, "run_pcb_drc", lambda _board: {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})

    preview = publish_candidate_to_active(workspace, review)
    diff = preview["plan"]["project_rules_diff"]["kicad_dru"]
    assert diff["changed"] is True
    assert diff["local_clearance_rules"] == ["kicad_auto_local_clearance:J2"]
    assert not active.with_suffix(".kicad_dru").exists()

    published = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    assert "kicad_auto_local_clearance:J2" in active.with_suffix(".kicad_dru").read_text(
        encoding="utf-8")
    written = published["audit"]["project_rules_written"]
    assert [record["suffix"] for record in written] == [".kicad_dru"]


@pytest.mark.kicad
def test_a_kicad_dru_rule_written_after_the_review_refuses_publication(
        tmp_path: Path, monkeypatch) -> None:
    """The rule write leaves the board hash alone; the review's rules fingerprint catches it."""
    workspace = courtyard_connector_workspace(tmp_path)
    candidate = workspace_candidate(workspace)
    active = Path(json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
                  ["active_board"]["path"])
    review = tmp_path / "review.json"

    def write_review() -> None:
        review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
            "status": "pass", "release_allowed": True,
            "input_hashes": {"board": file_sha256(candidate),
                             "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
            encoding="utf-8")

    monkeypatch.setattr(pcb_lifecycle, "run_pcb_drc", lambda _board: {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})
    write_review()
    board_hash = file_sha256(candidate)
    apply_patch(workspace, [{"op": "add_local_clearance_rule", "arguments": {
        "footprint": "J2", "clearance_mm": 0.1, "scope": {"nets": ["SIG"]}}}],
        dry_run=False, run_drc=False)
    assert file_sha256(candidate) == board_hash

    with pytest.raises(ReviewStaleError) as refused:
        publish_candidate_to_active(
            workspace, review, confirmation_id=confirm_publication(workspace, review, True),
            dry_run=False, include_project_rules=True)
    assert error_response(refused.value)["error_code"] == "review_stale"
    assert not active.with_suffix(".kicad_dru").exists()
    with pytest.raises(ReviewStaleError):
        publish_generation_bundle(workspace, review, operation_id="op-test")

    write_review()
    publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review, True),
        dry_run=False, include_project_rules=True)
    assert "kicad_auto_local_clearance:J2" in active.with_suffix(".kicad_dru").read_text(
        encoding="utf-8")
