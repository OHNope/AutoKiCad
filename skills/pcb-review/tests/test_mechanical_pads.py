from __future__ import annotations

import importlib.util
from pathlib import Path

from kicad_auto_mcp.api import PcbCheckInputs, run_pcb_checks

SCRIPTS = Path(__file__).parents[1] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_test", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


mechanical_pads = _load("mechanical_pads")


def test_hold_down_land_on_supply_net_blocks_release(tmp_path: Path) -> None:
    """sc035hgs: J1's pin-1-side hold-down was numbered 6, i.e. +3V3."""
    nets = {1: "GND", 6: "+3V3", 9: "GND", 15: "GND"}
    contacts = "\n".join(
        f'(pad "{n}" smd rect (at {n - 8} -0.9) (size 0.6 1.8) (layers "F.Cu") '
        f'(net "{nets.get(n, f"SIG{n}")}") (uuid "p{n}"))' for n in range(1, 16))
    board = tmp_path / "j1.kicad_pcb"
    board.write_text(
        f'''(kicad_pcb (version 20260206) (generator pcbnew)
          (footprint "Adapter_Local:HDGC_1.0K-GT-15PB_1x15_P1.00mm_Vertical" (layer "F.Cu")
            (uuid "fp-j1") (at 50 40 180) (property "Reference" "J1")
            {contacts}
            (pad "6" smd rect (at -9.35 1.27) (size 2.6 3) (layers "F.Cu") (net "+3V3") (uuid "hd-6"))
            (pad "9" smd rect (at 9.35 1.227) (size 2.6 3) (layers "F.Cu") (net "GND") (uuid "hd-9"))))''',
        encoding="utf-8")
    key = "pcb.footprint.mechanical_pad_nets"
    report = run_pcb_checks(PcbCheckInputs(board, tmp_path, board, tmp_path), check_ids={key})
    assert report["status"] == "fail"
    findings = report["evidence"]["pcb_mechanical_pads.json"]
    assert [(item["reference"], item["pin"], item["net"], item["blocking"]) for item in findings] == [
        ("J1", "6", "+3V3", True)]
    [item] = mechanical_pads.review_items(findings, "pcb_graph.json")
    assert item["objects"] == ["pad:hd-6", "footprint:fp-j1"]
    assert (item["blocking_level"], item["level"], item["waiver_allowed"]) == (
        "blocks_release", "must", True)
    assert item["review_id"].startswith(mechanical_pads.REVIEW_PREFIX)
