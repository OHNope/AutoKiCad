from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.pcb.pcb_drc_phase import _drc_delta, _drc_summary, _violation_identity
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_workspace_manifest import open_workspace
from kicad_auto_mcp.pcb.pcb_workspace_tx import apply_gated_patch, apply_workspace_patch
from kicad_auto_mcp.pcb.pcb_workspace_operations import (
    create_workspace_gnd_zone,
    draw_workspace_board_outline,
)
from kicad_auto_mcp.pcb.pcb_lifecycle import inspect_workspace
from kicad_auto_mcp.pcb.pcb_board import strip_board_copper
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph

from kicad_auto_mcp.pcb.pcb_net_selection import resolve_net_pad_groups, resolve_route_order
from kicad_auto_mcp.tools.pcb_route_execution_tools import (route_pcb_workspace_negotiated,
                                                      route_pcb_workspace_signal)
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes, plan_pcb_signal_route
from board_fixtures import clean_drc, routing_board, workspace_candidate
from kicad_auto_mcp.pcb import (pcb_plan_apply, pcb_special_routing, pcb_workspace_layout,
                                pcb_workspace_operations, pcb_workspace_tx)


BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "SIG"))'''


def test_workspace_outline_and_default_gnd_zone_use_board_bounds(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD.replace('(net 0 "") (net 1 "SIG")',
                                    '(net 0 "") (net 1 "SIG") (net 2 "GND")'), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "outline-zone")["workspace"])
    with clean_drc():
        outlined = draw_workspace_board_outline(
            workspace, [[0, 0], [20, 0], [20, 10], [0, 10]], dry_run=False,
        )
    assert outlined["result"]["graph"]["board"]["counts"]["board_edges"] == 4
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", return_value={
            "success": True, "provider": "pcbnew", "zone_count": 1,
            "filled_zone_count": 1, "filled_polygon_count": 1,
          }),
          clean_drc()):
        zoned = create_workspace_gnd_zone(workspace, dry_run=False)
    assert zoned["result"]["graph"]["objects"]["zones"][0]["outline"] == [
        {"x_mm": 0.0, "y_mm": 0.0}, {"x_mm": 20.0, "y_mm": 0.0},
        {"x_mm": 20.0, "y_mm": 10.0}, {"x_mm": 0.0, "y_mm": 10.0},
    ]
    assert len(zoned["manifest"]["patches"]) == 2


def test_workspace_from_board_strips_copper_and_outline(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    created = create_workspace(
        active, tmp_path / "runs", "strip-1",
        candidate_transform=lambda c: strip_board_copper(c, strip_copper=True,
                                                         strip_outline=True),
    )
    workspace = Path(created["workspace"])
    manifest = created["manifest"]
    # The original is never mutated; the candidate carries the stripped hash.
    assert active.read_bytes() == routing_board().encode("utf-8")
    assert manifest["active_board"]["sha256"] != manifest["candidate_board"]["sha256"]
    assert manifest["transform"]["kind"] == "strip_board"
    graph = read_pcb_graph(workspace / "candidate.kicad_pcb")
    objects = graph["objects"]
    assert not objects["tracks"] and not objects["vias"] and not objects["arcs"]
    assert not objects["zones"]
    # The netlist survives the strip: footprints and pads stay placed.
    assert objects["footprints"] and objects["pads"]


def test_workspace_isolated_patch_and_manifest_freshness(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    created = create_workspace(active, tmp_path / "runs", "run-1")
    # No .kicad_pro next to the board: the workspace declares KiCad defaults and says so.
    design_rules = created["manifest"]["design_rules"]
    assert design_rules["source"] == "kicad_defaults" and design_rules["limitations"]
    workspace = Path(created["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    before_active = active.read_bytes()
    with clean_drc():
        applied = apply_workspace_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}], dry_run=False)
    assert candidate.read_bytes() != before_active
    assert active.read_bytes() == before_active
    assert len(applied["manifest"]["patches"]) == 1
    assert (workspace / "patch-0001.json").is_file()


def test_patch_receipt_asks_only_for_rechecks_the_apply_did_not_run(tmp_path: Path) -> None:
    """Listing "drc" after the apply ran one told the caller to repeat a ~6 s kicad-cli
    DRC whose result is already in the receipt.  Ask for it only when it was skipped."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    operations = [{"op": "add_track", "arguments": {
        "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
    }}]

    with clean_drc():
        checked = Path(create_workspace(active, tmp_path / "runs", "recheck-drc")["workspace"])
        apply_workspace_patch(checked, operations, dry_run=False, run_drc=True)
        skipped = Path(create_workspace(active, tmp_path / "runs", "recheck-nodrc")["workspace"])
        apply_workspace_patch(skipped, operations, dry_run=False, run_drc=False)

    def rechecks(workspace: Path) -> list[str]:
        return json.loads((workspace / "patch-0001.json").read_text(
            encoding="utf-8"))["required_rechecks"]

    assert "drc" not in rechecks(checked)
    assert "drc" in rechecks(skipped)


def test_workspace_status_checks_persisted_placement_constraints(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    created = create_workspace(active, tmp_path / "runs", "placement-freshness")
    workspace = Path(created["workspace"])
    placement = workspace / "placement-constraints.json"
    placement.write_text(json.dumps({"schema_version": "placement_constraints.v1",
                                     "constraints": []}), encoding="utf-8")
    manifest_path = workspace / "workspace.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["placement_constraints"] = {"path": placement.name,
                                         "sha256": "sha256:" + "0" * 64}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    status = inspect_workspace(workspace)

    assert not status["resumable"]
    assert "placement_constraints" in status["freshness"]["closure_issues"]


def test_workspace_carries_project_design_rules_into_the_candidate(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    project = tmp_path / "active.kicad_pro"
    project.write_text('{"board": {"design_settings": {}}}\n', encoding="utf-8")
    rules = tmp_path / "active.kicad_dru"
    rules.write_text('(version 1)\n', encoding="utf-8")
    created = create_workspace(active, tmp_path / "runs", "rules-1")
    workspace = Path(created["workspace"])
    assert (workspace / "candidate.kicad_pro").is_file()
    assert (workspace / "candidate.kicad_dru").is_file()
    assert created["manifest"]["design_rules"]["source"] == "project"
    assert inspect_workspace(workspace)["freshness"]["input_closure"]
    project.write_text('{"board": {"design_settings": {"changed": true}}}\n', encoding="utf-8")
    status = inspect_workspace(workspace)
    assert not status["resumable"]
    assert status["freshness"]["closure_issues"] == ["design_rules:.kicad_pro"]
    with pytest.raises(ValueError, match="design_rules:.kicad_pro"):
        apply_workspace_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}])


def test_apply_reports_a_delta_against_the_board_just_before_it(tmp_path: Path) -> None:
    """Every DRC-running apply reports a delta separating introduced from pre-existing
    findings, measured against the board immediately before the apply."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "drc-delta")["workspace"])
    assert (workspace / "entry.kicad_pcb").is_file()
    pre_existing = [{"type": "silk_over_copper", "description": "pre-existing"},
                    {"type": "solder_mask_bridge", "description": "pre-existing"}]
    reports = iter([pre_existing,
                    [*pre_existing, {"type": "short", "description": "introduced by this apply"}]])

    def fake_drc(board: Path, **kwargs: object) -> dict:
        return {"success": True, "clean": False,
                "report": {"violations": next(reports), "unconnected_items": []}}

    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=fake_drc):
        applied = apply_workspace_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}], dry_run=False)

    delta = applied["drc_delta"]
    assert delta["baseline_source"] == "pre_apply_drc"
    assert delta["before_count"] == 2 and delta["after_count"] == 3
    assert delta["newly_introduced_types"] == ["short"]
    assert delta["newly_introduced_count"] == 1
    assert delta["resolved_types"] == []
    # The absolute per-type breakdown of the board as it now stands.  Without it the caller
    # has to spend a whole second kicad-cli DRC to learn how the remaining violations split.
    assert delta["after_counts_by_type"] == {"silk_over_copper": 1, "solder_mask_bridge": 1,
                                             "short": 1}
    assert delta["after_unconnected_count"] == 0
    persisted = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert persisted["patches"][0]["drc_delta"]["newly_introduced_types"] == ["short"]


def test_an_unavailable_reference_drc_counts_every_finding_as_introduced(tmp_path: Path) -> None:
    """KiCad failing on the pre-apply board is no evidence the after-apply errors were already
    there: the routing gate refuses the copper instead of waving it through."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "drc-unavailable")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    board_before = candidate.read_bytes()
    manifest_before = (workspace / "workspace.json").read_bytes()
    calls: list[Path] = []

    def fake_drc(board: Path, **kwargs: object) -> dict:
        calls.append(Path(board))
        if len(calls) == 1:
            raise RuntimeError("kicad-cli timed out")
        return {"success": True, "clean": False, "report": {"violations": [
            {"type": "shorting_items", "severity": "error", "description": "after the apply",
             "items": [{"uuid": "trk-1"}, {"uuid": "trk-2"}]}], "unconnected_items": []}}

    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=fake_drc):
        _, _, rejection = apply_gated_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}], dry_run=False, run_drc=True)

    assert rejection["status"] == "drc_rejected"
    assert rejection["drc_delta"]["baseline_source"] == "none"
    assert "timed out" in rejection["drc_delta"]["baseline_unavailable_reason"]
    assert candidate.read_bytes() == board_before
    assert (workspace / "workspace.json").read_bytes() == manifest_before


def test_a_failure_after_the_board_write_restores_the_whole_workspace(tmp_path: Path) -> None:
    """The candidate, graph, receipts and manifest of one apply commit together: a failure
    after the board is written leaves a workspace that still opens, unchanged."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "tx-failure")["workspace"])
    before = {path.name: path.read_bytes() for path in workspace.iterdir() if path.is_file()}
    original = pcb_workspace_tx.write_json_atomic

    def fail_on_receipt(path: Path, value: object) -> None:
        if path.name.startswith("patch-"):
            raise OSError("disk full")
        original(path, value)

    with clean_drc(), patch.object(pcb_workspace_tx, "write_json_atomic",
                                   side_effect=fail_on_receipt):
        with pytest.raises(OSError, match="disk full"):
            apply_workspace_patch(workspace, [{"op": "add_track", "arguments": {
                "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
            }}], dry_run=False)

    assert {path.name: path.read_bytes() for path in workspace.iterdir()
            if path.is_file()} == before
    open_workspace(workspace)


def test_drc_delta_names_the_violations_the_patch_introduced(tmp_path: Path) -> None:
    """A count and a type name do not locate a violation: the caller otherwise has to
    diff the full report in the patch receipt by hand.  The delta names the new ones,
    including a new violation of a type the baseline already had."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD, encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "drc-named")["workspace"])
    old = {"type": "clearance", "severity": "error", "description": "pre-existing",
           "items": [{"uuid": "aaa", "pos": {"x": 1.0, "y": 1.0}},
                     {"uuid": "bbb", "pos": {"x": 1.5, "y": 1.0}}]}
    new = {"type": "clearance", "severity": "error", "description": "introduced here",
           "items": [{"uuid": "ccc", "pos": {"x": 9.0, "y": 4.0}},
                     {"uuid": "ddd", "pos": {"x": 9.2, "y": 4.0}}]}

    reports = iter([[old], [old, new]])

    def fake_drc(board: Path, **kwargs: object) -> dict:
        return {"success": True, "clean": False,
                "report": {"violations": next(reports), "unconnected_items": []}}

    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=fake_drc):
        applied = apply_workspace_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}], dry_run=False)

    delta = applied["drc_delta"]
    # "clearance" existed before, so the by-type view sees nothing new; the identity
    # view is the one that tells the truth.
    assert delta["newly_introduced_types"] == []
    assert delta["newly_introduced_identity_count"] == 1
    assert delta["newly_introduced_violations_truncated"] is False
    named = delta["newly_introduced_violations"]
    assert len(named) == 1
    assert named[0]["type"] == "clearance"
    assert {item["uuid"] for item in named[0]["items"]} == {"ccc", "ddd"}
    # Citation order is not identity: the same pair reported the other way round is
    # the same finding, not a new one.
    swapped = {**new, "items": list(reversed(new["items"]))}
    assert _violation_identity(new) == _violation_identity(swapped)


def test_drc_delta_separates_identity_drift_from_new_violations() -> None:
    baseline_item = {
        "type": "invalid_outline", "severity": "error",
        "description": "Board outline has 1 open endpoint near (10.0, 5.0)",
        "items": [{"uuid": "old-edge", "pos": {"x": 10.0, "y": 5.0}}],
    }
    drifted_item = {
        **baseline_item,
        "description": "Board outline has 1 open endpoint near (10.0001, 5.0001)",
        "items": [{"uuid": "new-edge", "pos": {"x": 10.0001, "y": 5.0001}}],
    }
    introduced = {
        "type": "clearance", "severity": "error", "description": "new short",
        "items": [{"uuid": "track-a", "pos": {"x": 2.0, "y": 3.0}}],
    }
    baseline_drc = {"success": True, "clean": False,
                    "report": {"violations": [baseline_item], "unconnected_items": []}}
    after_drc = {"success": True, "clean": False,
                 "report": {"violations": [drifted_item, introduced], "unconnected_items": []}}

    delta = _drc_delta(_drc_summary(baseline_drc), _drc_summary(after_drc), after_drc)

    assert delta["raw_after_only_identity_count"] == 2
    assert delta["baseline_identity_drift_count"] == 1
    assert delta["newly_introduced_identity_count"] == 1
    assert delta["newly_introduced_violations"][0]["type"] == "clearance"


def test_workspace_routes_and_persists_connectivity_evidence(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "route-1")["workspace"])
    with clean_drc():
        planned = plan_pcb_signal_route(str(workspace_candidate(workspace)), "pad:pad-a",
                                        "pad:pad-b",
                                        rules={"track_width_mm": 0.25, "clearance_mm": 0.2})
        result = route_pcb_workspace_signal(str(workspace), planned["plan_artifact"]["artifact_id"],
                                            dry_run=False, response_profile="full")
    assert result["success"] and result["connectivity"]["connected"]
    patch_record = json.loads((workspace / "workspace.json").read_text())["patches"][-1]
    assert patch_record["target_connectivity"]["connected"]
    assert (workspace / patch_record["target_connectivity"]["artifact"]).is_file()

    workspace = Path(create_workspace(active, tmp_path / "runs", "run-2")["workspace"])
    # A re-save is the same board; a moved footprint is not.
    active.write_text(active.read_text() + "\n", encoding="utf-8")
    assert inspect_workspace(workspace)["freshness"]["active"] is True
    footprint_at = re.search(r"\(footprint [^\n]*?\(at ([0-9.]+) ", active.read_text())
    active.write_text(active.read_text().replace(
        f"(at {footprint_at.group(1)} ", f"(at {float(footprint_at.group(1)) + 1} ", 1),
        encoding="utf-8")
    with pytest.raises(ValueError, match="active board changed"):
        apply_workspace_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}])


def test_negotiated_apply_consumes_a_stored_plan_by_plan_id(tmp_path: Path) -> None:
    """Apply must not re-solve when a hash-bound plan is bound to the candidate board.

    The plan is solved against the workspace candidate so its artifact lands inside the
    workspace, and the apply verifies both the artifact hash and the board binding before
    consuming the operations.
    """
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "plan-bind")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]
    groups = [["pad:pad-a", "pad:pad-b"]]
    params = {"rules": {"track_width_mm": 0.25, "clearance_mm": 0.2, "via_size_mm": 0.8,
                        "via_drill_mm": 0.4},
              "allow_vias": True,
              "search": {"max_expansions_per_connection": 60000}}

    with clean_drc():
        planned = plan_pcb_negotiated_routes(str(candidate), groups, **params)
        artifact = planned["plan_artifact"]
        # A mismatched expected hash is rejected before the board is consulted.
        mismatch = route_pcb_workspace_negotiated(
            str(workspace), artifact["artifact_id"], expected_plan_sha256="sha256:deadbeef")
        applied = route_pcb_workspace_negotiated(
            str(workspace), artifact["artifact_id"], dry_run=False, response_profile="full")

    assert mismatch["success"] is False and "plan artifact hash mismatch" in mismatch["message"]
    assert applied["success"] is True
    assert applied["connectivity"]["connected"] is True
    record = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    assert record["patches"][-1]["negotiated_routing"]["plan_id"] == artifact["artifact_id"]

    # The active board is byte-identical to the pre-apply candidate, so its plan has the same
    # content address as the stored one -- and is refused because the candidate has moved on.
    with clean_drc():
        stale = plan_pcb_negotiated_routes(str(active), groups, **params)["plan_artifact"]
        refused = route_pcb_workspace_negotiated(str(workspace), stale["artifact_id"])
    assert refused["success"] is False and "plan was solved against board" in refused["message"]


def test_negotiated_tools_take_net_names_and_an_explicit_route_order(tmp_path: Path) -> None:
    """A caller should not have to read the board and emit pad uuids to name a net,
    and the order those nets route in -- the lever that decides which connection loses
    on a congested board -- should be a parameter rather than an array-order side effect."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "net-names")["workspace"])
    candidate = workspace / json.loads(
        (workspace / "workspace.json").read_text(encoding="utf-8"))["candidate_board"]["path"]

    # "SIG" expands to exactly the pads a hand-written group would have listed.
    assert resolve_net_pad_groups(candidate, ["SIG"]) == [["pad:pad-a", "pad:pad-b"]]
    # Net codes and net: references reach the same net.
    assert resolve_net_pad_groups(candidate, ["net:1"]) == resolve_net_pad_groups(candidate, ["SIG"])
    assert resolve_route_order(candidate, ["SIG"]) == [1]

    # BLOCK has one pad, so it is not routable and is refused rather than silently dropped.
    with pytest.raises(ValueError, match="at least two pads"):
        resolve_net_pad_groups(candidate, ["BLOCK"])
    with pytest.raises(ValueError, match="no net on this board matches"):
        resolve_net_pad_groups(candidate, ["/nonexistent"])
    with pytest.raises(ValueError, match="route_order names nets"):
        resolve_route_order(candidate, ["/nonexistent"])

    params = {"rules": {"track_width_mm": 0.25, "clearance_mm": 0.2},
              "search": {"max_expansions_per_connection": 60000}}
    with clean_drc():
        by_name = plan_pcb_negotiated_routes(
            str(candidate), nets=["SIG"], route_order=["SIG"], **params)
    assert by_name["success"] is True

    # Naming the nets both ways at once is a contradiction, and naming them neither way
    # is an empty request; both are refused instead of guessed at.
    both = plan_pcb_negotiated_routes(
        str(candidate), [["pad:pad-a", "pad:pad-b"]], nets=["SIG"], **params)
    assert both["success"] is False and "not both" in both["message"]
    neither = plan_pcb_negotiated_routes(str(candidate), **params)
    assert neither["success"] is False and "either net_pad_groups" in neither["message"]


def test_negotiated_plan_rules_reach_the_solver(tmp_path: Path) -> None:
    """edge_clearance_mm is a hard constraint a style profile cannot relax; the structured
    ``rules`` argument must carry it into the solve rather than taking the default."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "hard-constraints")["workspace"])
    candidate = str(workspace / "candidate.kicad_pcb")
    search = {"max_expansions_per_connection": 60000}

    with clean_drc():
        at_minimum = plan_pcb_negotiated_routes(
            candidate, nets=["SIG"], search=search,
            rules={"track_width_mm": 0.25, "clearance_mm": 0.2, "edge_clearance_mm": 0.2})
        # 4 mm of board-edge keepout on a 20x10 board leaves no room to escape the pads.
        walled = plan_pcb_negotiated_routes(
            candidate, nets=["SIG"], search=search,
            rules={"track_width_mm": 0.25, "clearance_mm": 0.2, "edge_clearance_mm": 4.0})

    assert at_minimum["success"] is True
    assert walled["success"] is False, "edge_clearance_mm reached the solver"


#: The stale check runs before the plan is read, so no plan has to exist.
_PLAN = "artifact:missing-plan.json"
_STALE_MUTATORS = {
    "apply_patch": lambda ws: apply_workspace_patch(ws, [{"op": "add_track", "arguments": {
        "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}]),
    "route_signal": lambda ws: pcb_plan_apply.apply_two_pad_plan(
        ws, _PLAN, None, True, True, "route_pcb_workspace_signal"),
    "route_net": lambda ws: pcb_plan_apply.apply_net_plan(ws, _PLAN, None, True, True),
    "route_negotiated": lambda ws: pcb_workspace_operations.route_workspace_negotiated(ws, _PLAN),
    "repair": lambda ws: pcb_plan_apply.apply_repair_plan(
        ws, _PLAN, None, True, True, "repair_pcb_workspace_local_displacement"),
    "pad_distance": lambda ws: pcb_plan_apply.apply_pad_distance_plan(ws, _PLAN, None, True, True),
    "via_plan": lambda ws: pcb_plan_apply.apply_via_plan(
        ws, _PLAN, None, True, True, "stitch_pcb_workspace_vias"),
    "special_route": lambda ws: pcb_special_routing.route_workspace_special(ws, _PLAN),
    "layout": lambda ws: pcb_workspace_layout._layout_workspace_impl(ws),
}


@pytest.mark.parametrize("mutator", sorted(_STALE_MUTATORS))
def test_every_workspace_mutator_refuses_a_stale_candidate(tmp_path: Path, mutator: str) -> None:
    """A candidate edited behind the manifest's back is never mutated further, by any tool."""
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "stale")["workspace"])
    candidate = workspace_candidate(workspace)
    candidate.write_text(candidate.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    tampered = candidate.read_bytes()

    with pytest.raises(ValueError, match="candidate board is stale"):
        _STALE_MUTATORS[mutator](workspace)
    assert candidate.read_bytes() == tampered
