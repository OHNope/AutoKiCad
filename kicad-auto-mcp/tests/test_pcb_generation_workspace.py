from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_auto_mcp.pcb.pcb_drc_phase import _drc_delta, _drc_summary, _violation_identity
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_lifecycle import inspect_workspace
from kicad_auto_mcp.pcb.pcb_board import strip_board_copper
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph

from board_fixtures import apply_patch, clean_drc, routing_board, workspace_candidate
from kicad_auto_mcp.app.context import new_context
from kicad_auto_mcp.app.pcb_apply import apply_staged
from kicad_auto_mcp.app.policies import COPPER_APPLY
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.pcb.pcb_workspace_tx import StagedApply
from kicad_auto_mcp.tools import pcb_displacement_tools, pcb_workspace_tools


BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "SIG"))'''


def _delta(outcome) -> dict:
    return outcome.validation.entries["drc"].evidence.detail["drc_delta"]


def test_workspace_outline_and_default_gnd_zone_use_board_bounds(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(BOARD.replace('(net 0 "") (net 1 "SIG")',
                                    '''(net 0 "") (net 1 "SIG") (net 2 "GND")
    (footprint "Test:GND" (layer "F.Cu") (uuid "11111111-1111-4111-8111-111111111111") (at 10 5)
      (property "Reference" "J1")
      (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu")
        (net 2 "GND") (uuid "22222222-2222-4222-8222-222222222222")))'''), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "outline-zone")["workspace"])
    with clean_drc():
        outlined = pcb_workspace_tools.draw_pcb_workspace_board_outline(
            str(workspace), [[0, 0], [20, 0], [20, 10], [0, 10]], dry_run=False,
        )
    assert outlined["status"] == "committed"
    candidate = workspace_candidate(workspace)
    assert read_pcb_graph(candidate)["board"]["counts"]["board_edges"] == 4
    with (patch("kicad_auto_mcp.pcb.pcb_workspace_tx.fill_pcb_zones", return_value={
            "success": True, "provider": "kicad-ipc", "zone_count": 1,
            "filled_zone_count": 1, "filled_polygon_count": 1,
          }),
          clean_drc()):
        zoned = pcb_workspace_tools.create_pcb_workspace_gnd_zone(str(workspace), dry_run=False)
    assert zoned["status"] == "committed"
    assert read_pcb_graph(candidate)["objects"]["zones"][0]["outline"] == [
        {"x_mm": 0.0, "y_mm": 0.0}, {"x_mm": 20.0, "y_mm": 0.0},
        {"x_mm": 20.0, "y_mm": 10.0}, {"x_mm": 0.0, "y_mm": 10.0},
    ]
    assert len(json.loads((workspace / "workspace.json").read_text())["patches"]) == 2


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
        applied = apply_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}], dry_run=False)
    assert candidate.read_bytes() != before_active
    assert active.read_bytes() == before_active
    assert applied.status == "committed"
    assert len(json.loads((workspace / "workspace.json").read_text())["patches"]) == 1
    assert (workspace / "patch-0001.json").is_file()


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
    with pytest.raises(KicadAutoError, match="design_rules:.kicad_pro"):
        apply_patch(workspace, [{"op": "add_track", "arguments": {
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
        applied = apply_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}], dry_run=False)

    delta = _delta(applied)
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

    track = [{"op": "add_track", "arguments": {
        "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}]
    with patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", side_effect=fake_drc):
        rejection = apply_staged(new_context(), workspace, operation="test_copper",
                                 policy=COPPER_APPLY, dry_run=False,
                                 prepare=lambda *_args: StagedApply(operations=track))

    assert (rejection.status, rejection.rejection.check) == ("rejected", "drc")
    delta = _delta(rejection)
    assert delta["baseline_source"] == "none"
    assert "timed out" in delta["baseline_unavailable_reason"]
    assert candidate.read_bytes() == board_before
    assert (workspace / "workspace.json").read_bytes() == manifest_before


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
        applied = apply_patch(workspace, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1,
        }}], dry_run=False)

    delta = _delta(applied)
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


#: The stale check runs before the plan is read, so no plan has to exist.
_PLAN = "plan:signal-route:" + "0" * 20
_STALE_MUTATORS = {
    "apply_patch": lambda ws: pcb_workspace_tools.apply_pcb_workspace_patch(
        ws, [{"op": "add_track", "arguments": {
            "start": [1, 1], "end": [2, 1], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}]),
    "pad_distance": lambda ws: pcb_displacement_tools.refine_pcb_workspace_pad_distance(
        ws, _PLAN),
    "via_plan": lambda ws: pcb_workspace_tools.stitch_pcb_workspace_vias(ws, _PLAN),
    "layout": lambda ws: pcb_workspace_tools.layout_pcb_workspace(ws, _PLAN),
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

    refused = _STALE_MUTATORS[mutator](str(workspace))
    assert refused["success"] is False and "candidate board is stale" in refused["message"]
    assert candidate.read_bytes() == tampered


def test_strip_board_copper_keeps_rule_areas(tmp_path: Path) -> None:
    board = tmp_path / "keepout.kicad_pcb"
    board.write_text('''(kicad_pcb (version 20240108) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "GND")
  (zone (net 1) (net_name "GND") (layer "B.Cu") (uuid "pour")
    (polygon (pts (xy 0 0) (xy 10 0) (xy 10 10))))
  (zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (uuid "antenna") (name "antenna")
    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed)
      (footprints allowed))
    (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5)))))
''', encoding="utf-8")
    receipt = strip_board_copper(board, strip_copper=True, strip_outline=False)
    assert receipt["removed"]["zone"] == 1 and receipt["removed"]["kept_rule_areas"] == 1
    text = board.read_text(encoding="utf-8")
    assert '"pour"' not in text and '"antenna"' in text
