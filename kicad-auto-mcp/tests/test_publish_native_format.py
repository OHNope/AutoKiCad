"""Publication writes the reviewed board in KiCad's own file format.

kicad-auto serializes boards on one line; KiCad reads that, but a committed one-line board makes
every change a whole-file diff (the sc035hgs active board went from 14462 lines to 1).  Publish
re-saves the reviewed candidate through KiCad and keeps the result only when the parsed board is
unchanged, so the published content is always the reviewed content.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from board_fixtures import confirm_publication, edge_cuts_rectangle, record_board_outline
from kicad_auto_mcp.pcb.pcb_review_policy import review_dependencies
from kicad_auto_mcp.pcb import pcb_lifecycle
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_input_equivalence import _board_tree, _board_tree_difference
from kicad_auto_mcp.pcb.pcb_lifecycle import publish_candidate_to_active
from board_fixtures import apply_patch

FIXTURE = Path(__file__).parent / "fixtures" / "tutorial-49f08751.kicad_pcb"


def _setup(tmp_path: Path, monkeypatch, *, add_via: bool = True):
    """A KiCad 10 board (kicad-auto writes it on one line) plus a kicad-auto via."""
    active = tmp_path / "proj" / "board.kicad_pcb"
    active.parent.mkdir()
    text = FIXTURE.read_text(encoding="utf-8").rstrip()
    active.write_text(f"{text[:-1]}\n{edge_cuts_rectangle(300, 300)})\n", encoding="utf-8")
    record_board_outline(active)
    workspace = Path(create_workspace(active, tmp_path / "runs", "g")["workspace"])
    candidate = workspace / "candidate.kicad_pcb"
    if add_via:
        apply_patch(workspace, [{"op": "add_via", "arguments": {
            "at": [5, 5], "size_mm": 0.6, "drill_mm": 0.3, "layers": ["F.Cu", "B.Cu"],
            "net_name": "+3.3V"}}], dry_run=False, run_drc=False)
    review = tmp_path / "review.json"
    review.write_text(json.dumps({"schema_version": "pcb_review.v1", "gate_result": {
        "status": "pass", "release_allowed": True,
        "input_hashes": {"board": file_sha256(candidate),
                         "design_rules": design_rules_fingerprint(candidate)}, "dependencies": review_dependencies(candidate)}}),
        encoding="utf-8")
    monkeypatch.setattr(pcb_lifecycle, "run_pcb_drc", lambda _board: {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}})
    return workspace, candidate, active, review


def _content(graph: dict) -> dict:
    """Board content keyed by reference, pad number and position rather than by UUID."""
    objects = graph["objects"]
    footprints = {item["kicad_uuid"]: item.get("reference") for item in objects["footprints"]}
    return {
        "counts": graph["board"]["counts"],
        "footprints": sorted((item.get("reference"), round(item["position"]["x_mm"], 3),
                              round(item["position"]["y_mm"], 3),
                              round(float(item.get("rotation_deg") or 0) % 360, 3))
                             for item in objects["footprints"]),
        "pads": sorted((footprints.get(str(item.get("footprint_id", "")).split(":")[-1]),
                        str(item.get("number")), item.get("net_name"))
                       for item in objects["pads"]),
        "vias": sorted((round(item["position"]["x_mm"], 3), round(item["position"]["y_mm"], 3),
                        item.get("net_name")) for item in objects["vias"]),
    }


@pytest.mark.kicad
def test_publish_writes_the_reviewed_board_in_kicad_format(tmp_path: Path, monkeypatch) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch)
    assert len(candidate.read_text(encoding="utf-8").splitlines()) == 1

    audit = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review),
        dry_run=False)["audit"]
    assert audit["native_format"]["status"] == "written"
    assert len(active.read_text(encoding="utf-8").splitlines()) > 20
    assert _board_tree_difference(_board_tree(candidate.read_bytes()),
                                  _board_tree(active.read_bytes())) is None
    assert _content(read_pcb_graph(active)) == _content(read_pcb_graph(candidate))
    assert audit["active_after_sha256"] == file_sha256(active) != audit["candidate_sha256"]

    # Publishing the same candidate again recognises the native board as already published.
    published = active.read_bytes()
    again = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review),
        dry_run=False)["audit"]
    assert again["board_already_published"] is True
    assert again["native_format"] == {"status": "unchanged"}
    assert again["board_changed"] is False and active.read_bytes() == published


@pytest.mark.kicad
def test_publish_rewrites_an_earlier_one_line_publication(tmp_path: Path, monkeypatch) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch)
    active.write_bytes(candidate.read_bytes())  # what publication wrote before this fix
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    manifest["active_board"]["sha256"] = file_sha256(active)
    (workspace / "workspace.json").write_text(json.dumps(manifest), encoding="utf-8")

    audit = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review),
        dry_run=False)["audit"]
    assert audit["board_already_published"] is True
    assert audit["native_format"]["status"] == "written" and audit["board_changed"] is True
    assert len(active.read_text(encoding="utf-8").splitlines()) > 20


@pytest.mark.parametrize("resave", ["changes_content", "fails"])
def test_publish_keeps_the_reviewed_bytes_when_kicad_changes_content(
        tmp_path: Path, monkeypatch, resave: str) -> None:
    workspace, candidate, active, review = _setup(tmp_path, monkeypatch)
    reviewed = candidate.read_bytes()
    if resave == "changes_content":
        altered = reviewed.replace(b"(at 5.0 5.0)", b"(at 5.0 6.0)")
        assert altered != reviewed
        monkeypatch.setattr(pcb_lifecycle, "resave_pcb_native", lambda _board: altered)
    else:
        def fail(_board: Path) -> bytes:
            raise RuntimeError("kicad-cli was not found")
        monkeypatch.setattr(pcb_lifecycle, "resave_pcb_native", fail)

    audit = publish_candidate_to_active(
        workspace, review, confirmation_id=confirm_publication(workspace, review),
        dry_run=False)["audit"]
    assert audit["native_format"]["status"] == "skipped"
    assert active.read_bytes() == reviewed


def _tree(text: str):
    return _board_tree(text.encode("utf-8"))


def test_board_tree_difference_allows_only_what_a_kicad_save_does() -> None:
    reviewed = _tree('(kicad_pcb (version 1) '
                     '(footprint "A" (uuid "f1") (at 1 2 270) (fp_line (uuid "dup") (layer "F.SilkS")) '
                     '(property "Reference" "R1" (at 0 1.5))) '
                     '(via (at 5.0 5.0) (size 0.6) (uuid "v1")) '
                     '(gr_arc (mid 8.548426 -13.15673) (layer "F.SilkS") (uuid "a1")))')
    resaved = _tree('(kicad_pcb (version 1) '
                    '(gr_arc (mid 8.548424 -13.156774) (layer "F.SilkS") (uuid "a1")) '
                    '(via (at 5 5) (size 0.6) (tenting (front none)) (uuid "v1")) '
                    '(footprint "A" (uuid "f1") (at 1 2 -90) (fp_line (uuid "fresh") (layer "F.SilkS")) '
                    '(property "Reference" "R1" (at 0 1.5 0)) (embedded_fonts no)))')
    # Reordered items, -90 for 270, nanometre rounding, added defaults (a zero field angle:
    # rec11/rec12 skipped every native publication on it) and a fresh sub-item UUID.
    assert _board_tree_difference(reviewed, resaved) is None

    moved = _tree('(kicad_pcb (version 1) (via (at 5.0 6.0) (size 0.6) (uuid "v1")))')
    assert "[5.0, 5.0]" in _board_tree_difference(reviewed, moved) or \
        "missing" in _board_tree_difference(reviewed, moved)
    turned = _tree('(kicad_pcb (version 1) '
                   '(footprint "A" (uuid "f1") (at 1 2 0) (fp_line (uuid "x") (layer "F.SilkS"))) '
                   '(via (at 5.0 5.0) (size 0.6) (uuid "v1")) '
                   '(gr_arc (mid 8.548426 -13.15673) (layer "F.SilkS") (uuid "a1")))')
    assert "footprint/at" in _board_tree_difference(reviewed, turned)
    relayered = _tree('(kicad_pcb (version 1) '
                      '(footprint "A" (uuid "f1") (at 1 2 270) (fp_line (uuid "dup") (layer "B.SilkS"))) '
                      '(via (at 5.0 5.0) (size 0.6) (uuid "v1")) '
                      '(gr_arc (mid 8.548426 -13.15673) (layer "F.SilkS") (uuid "a1")))')
    assert "B.SilkS" in _board_tree_difference(reviewed, relayered)
    dropped = _tree('(kicad_pcb (version 1) '
                    '(footprint "A" (uuid "f1") (at 1 2 270) (fp_line (uuid "dup") (layer "F.SilkS"))) '
                    '(via (at 5.0 5.0) (size 0.6) (uuid "v1")))')
    assert "missing" in _board_tree_difference(reviewed, dropped)
