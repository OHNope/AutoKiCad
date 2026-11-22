"""Generation receives bounded, localized blockers without changing the workspace."""
from pathlib import Path

from board_fixtures import routing_board, with_project
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb import pcb_check_drc
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.tools.pcb_read_tools import check_pcb_workspace


def test_workspace_check_localizes_disagreement_and_discards_drc_scratch(tmp_path, monkeypatch):
    active = tmp_path / "board.kicad_pcb"
    active.write_text(routing_board())
    with_project(active, {"board": {"design_settings": {}}})
    root = Path(create_workspace(active, tmp_path / "runs", "checks")["workspace"])
    before = {p: file_sha256(p) for p in root.rglob("*") if p.is_file()}
    staged = []

    def clean_kicad(board, output, *, schematic_parity, timeout_s):
        # The geometric fixture has two disconnected SIG pads. A clean KiCad verdict must
        # leave a localized conflict, even on the compact workspace read path.
        assert board.with_suffix(".kicad_pro").is_file() and not schematic_parity
        staged.append(board.parent)
        output.write_text('{"violations":[],"unconnected_items":[]}')
        return {"command": ["kicad-cli", "pcb", "drc"], "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(pcb_check_drc, "pcb_drc_report", clean_kicad)
    monkeypatch.setattr(pcb_check_drc, "kicad_version", lambda: "fixture")
    summary = check_pcb_workspace(str(root))
    assert summary["checks"]["pcb.connectivity.complete"] == "unknown"
    conflict = next(r for r in summary["must_items"] if r["finding_id"] == "pcb.connectivity.provider_conflict")
    assert conflict["bbox_mm"][0] <= 2 and conflict["bbox_mm"][2] >= 18
    assert conflict["repair_hint"]["action"]
    assert staged and not any(directory.exists() for directory in staged)
    assert before == {p: file_sha256(p) for p in root.rglob("*") if p.is_file()}
