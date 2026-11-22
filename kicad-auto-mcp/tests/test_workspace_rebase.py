"""An active-board edit that leaves the candidate's work valid is rebased, not rebuilt.

Regression for the cam-adapter run (2026-10-09): every fabrication-profile or layer-role change on
the active project made the open workspace stale, and the run rebuilt five workspaces by
replaying placement, outline, zones and routes by hand.  A KiCad re-save or a silkscreen edit on
the active board did the same.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from board_fixtures import clean_drc, pad_footprint, with_project, workspace_candidate, write_board
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_schematic_sync import bind_sync
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_input_equivalence import schematic_input_status
from kicad_auto_mcp.pcb.pcb_lifecycle import inspect_workspace
from kicad_auto_mcp.tools.pcb_workspace_tools import resume_pcb_generation_workspace
from kicad_auto_mcp.sch.schematic_projection import diff_schematic_projections, project_netlist


def _edit_project(path: Path, rules: dict, widths: list[float]) -> None:
    document = json.loads(path.read_text(encoding="utf-8"))
    document["board"]["design_settings"]["rules"].update(rules)
    document["board"]["design_settings"]["track_widths"] += widths
    path.write_text(json.dumps(document), encoding="utf-8")


def test_active_rule_change_is_rebased_into_the_candidate_and_rechecked(tmp_path: Path) -> None:
    (tmp_path / "proj").mkdir()
    active = with_project(
        write_board(tmp_path / "proj", {1: "SIG"}, pad_footprint("p1", "R1", 5, 5, 1, "SIG"),
                    name="active.kicad_pcb"),
        {"board": {"design_settings": {"rules": {"min_clearance": 0.1},
                                       "track_widths": [0.0, 0.2]}},
         "net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}})
    workspace = Path(create_workspace(active, tmp_path / "runs", "g")["workspace"])
    # The candidate's own work since entry: copper and a size preset.
    candidate = workspace_candidate(workspace)
    track = '(segment (start 5 5) (end 9 5) (width 0.2) (layer "F.Cu") (net 1) (uuid "t1"))'
    candidate.write_text(candidate.read_text(encoding="utf-8").rstrip()[:-1] + track + ")\n",
                         encoding="utf-8")
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    manifest["candidate_board"]["sha256"] = file_sha256(candidate)
    (workspace / "workspace.json").write_text(json.dumps(manifest), encoding="utf-8")
    _edit_project(candidate.with_suffix(".kicad_pro"), {}, [0.3])

    # A footprint moved on the active board is not a rule change: no rebase.
    original = active.read_text(encoding="utf-8")
    active.write_text(original.replace("(at 5 5)", "(at 6 5)"), encoding="utf-8")
    moved = resume_pcb_generation_workspace(str(workspace), rebase_active_changes=True)
    assert moved["success"] is False and moved["rebase"]["eligible"] is False

    # The fabrication-profile kind of change: layer role and rule floor plus a new preset.
    active.write_text(original.replace('(31 "B.Cu" signal)', '(31 "B.Cu" power)'),
                      encoding="utf-8")
    _edit_project(active.with_suffix(".kicad_pro"), {"min_clearance": 0.15}, [0.18])
    preview = resume_pcb_generation_workspace(str(workspace))
    assert preview["success"] is False and preview["rebase"]["eligible"] is True
    assert preview["rebase"]["board_forms"] == ["layers"]

    with clean_drc() as drc:
        rebased = resume_pcb_generation_workspace(str(workspace), rebase_active_changes=True)
    assert rebased["success"] and rebased["rebase"]["applied"]
    assert drc.call_args.args[0] == candidate and rebased["rebase"]["review_required"]
    assert inspect_workspace(workspace)["resumable"]
    board = candidate.read_text(encoding="utf-8")
    assert '(31 "B.Cu" power)' in board and '(uuid "t1")' in board
    settings = json.loads(candidate.with_suffix(".kicad_pro").read_text(
        encoding="utf-8"))["board"]["design_settings"]
    assert settings["rules"]["min_clearance"] == 0.15
    assert settings["track_widths"] == [0.0, 0.2, 0.3, 0.18]


def _workspace_with_candidate_work(tmp_path: Path) -> tuple[Path, Path, Path]:
    (tmp_path / "proj").mkdir()
    active = write_board(tmp_path / "proj", {1: "SIG"}, pad_footprint("p1", "R1", 5, 5, 1, "SIG"),
                         name="active.kicad_pcb")
    workspace = Path(create_workspace(active, tmp_path / "runs", "g")["workspace"])
    candidate = workspace_candidate(workspace)
    track = '(segment (start 7 5) (end 9 5) (width 0.2) (layer "F.Cu") (net 1) (uuid "t1"))'
    text = candidate.read_text(encoding="utf-8").replace("(at 5 5)", "(at 7 5)")
    candidate.write_text(text.rstrip()[:-1] + track + ")\n", encoding="utf-8")
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    manifest["candidate_board"]["sha256"] = file_sha256(candidate)
    (workspace / "workspace.json").write_text(json.dumps(manifest), encoding="utf-8")
    return active, workspace, candidate


def test_active_resave_keeps_and_silkscreen_edit_rebases_the_workspace(tmp_path: Path) -> None:
    active, workspace, candidate = _workspace_with_candidate_work(tmp_path)
    original = active.read_text(encoding="utf-8")

    # Same content in other bytes, as a KiCad re-save writes it: still fresh, nothing to rebase.
    active.write_text(original.replace(" (", "\n  ("), encoding="utf-8")
    assert inspect_workspace(workspace)["resumable"]

    # A moved reference designator and a new silkscreen note, the candidate having moved R1.
    active.write_text(original.replace(
        '(property "Reference" "R1")',
        '(property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS"))').rstrip()[:-1]
        + '(gr_text "rev B" (at 2 2) (layer "F.SilkS") (uuid "note")))\n', encoding="utf-8")
    preview = resume_pcb_generation_workspace(str(workspace))
    assert preview["rebase"]["eligible"] is True
    assert sorted(preview["rebase"]["presentation_items"]) == [
        "R1.property:Reference", "gr_text:note"]
    with clean_drc():
        rebased = resume_pcb_generation_workspace(str(workspace), rebase_active_changes=True)
    assert rebased["success"] and rebased["rebase"]["applied"]
    board = candidate.read_text(encoding="utf-8")
    assert '(at 0 -1.5 0) (layer "F.SilkS")' in board and '"rev B"' in board
    assert "(at 7 5)" in board and '(uuid "t1")' in board
    assert inspect_workspace(workspace)["resumable"]


def _projection(name: str, netclass: str) -> dict:
    raw = ('(export (version "E") (components (comp (ref "R1") (value "10k") (tstamps "a")))'
           f' (nets (net (code "1") (name "{name}") (class "{netclass}")'
           ' (node (ref "R1") (pin "1")))))')
    return project_netlist(raw, {"wires": [], "labels": [], "symbols": []}, [])


def test_schematic_input_is_fresh_while_its_circuit_is_unchanged(tmp_path: Path) -> None:
    """Stamp-P4 run (2026-10-20): publishing PWR_* netclass patterns into the active project
    re-resolved the schematic's netclasses, and every later workspace mutation read stale."""
    schematic, handoff = tmp_path / "board.kicad_sch", tmp_path / "handoff.json"
    schematic.write_text("bound", encoding="utf-8")
    handoff.write_text('{"project": {}}', encoding="utf-8")
    closure = {"schematic_path": str(schematic), "schematic_sha256": file_sha256(schematic),
               "semantic_handoff_path": str(handoff)}
    analysed = _projection("+3V3", "Default")

    def status(edit: str, current: dict) -> dict:
        schematic.write_text(edit, encoding="utf-8")
        diff = diff_schematic_projections(analysed, current, "semantic_handoff")
        with patch("kicad_auto_mcp.pcb.pcb_input_equivalence.handoff_circuit_status",
                   return_value={"equivalent": diff["fresh"], "diff": diff}):
            return schematic_input_status(closure)

    assert status("label moved", _projection("+3V3", "Default"))["fresh"] is True
    assert status("rules published", _projection("+3V3", "PWR_3V3"))["fresh"] is True
    renamed = status("net renamed", _projection("+3V3_MAIN", "Default"))
    assert renamed["fresh"] is False and "net_naming" in renamed["reason"]


def test_rebase_syncs_bom_attribute_before_resume(tmp_path: Path) -> None:
    active, root, candidate = _workspace_with_candidate_work(tmp_path)
    schematic = active.with_suffix(".kicad_sch")
    schematic.write_text("before")
    before = _projection("VCC", "Default")
    part = next(iter(before["parts"]["components"].values()))
    part["footprint"] = "Test:R"
    manifest_path = root / "workspace.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["input_closure"] = {"schematic_path": str(schematic),
                                 "schematic_sha256": file_sha256(schematic)}
    (root / "input_closure.json").write_text("{}")
    bind_sync(root, manifest, {"schematic_sha256": file_sha256(schematic), "projection": before})
    manifest_path.write_text(json.dumps(manifest))
    schematic.write_text("exclude R1")
    after = json.loads(json.dumps(before))
    next(iter(after["parts"]["components"].values()))["property:exclude_from_bom"] = ""
    with patch("kicad_auto_mcp.pcb.pcb_schematic_sync.schematic_projection", return_value=after), \
            patch("kicad_auto_mcp.pcb.pcb_workspace_tx.schematic_input_status",
                  return_value={"fresh": True}), clean_drc():
        assert "schematic_sync:R1/in_bom" in inspect_workspace(root)["freshness"]["closure_issues"]
        assert resume_pcb_generation_workspace(str(root), rebase_active_changes=True)["success"]
        assert inspect_workspace(root)["resumable"]
    assert "exclude_from_bom" in candidate.read_text()
