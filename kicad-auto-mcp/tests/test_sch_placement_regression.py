"""Real-sheet placement regression (manual): every declared part places, nets and text hold."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sch_placement_regression.py"
_SOURCE = Path(os.environ.get("KICAD_AUTO_SCH_PLACEMENT_SOURCE", "/nonexistent"))


def _harness():
    spec = importlib.util.spec_from_file_location("sch_placement_regression", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.real_board
@pytest.mark.parametrize("case", ["main-board", "cam-adapter"])
def test_real_sheet_places_every_declared_part_without_new_text_overlap(tmp_path: Path, case: str) -> None:
    harness = _harness()
    if not (_SOURCE / harness.CASES[case]["schematic"]).is_file():
        pytest.skip("set KICAD_AUTO_SCH_PLACEMENT_SOURCE to the source project checkout")

    metrics = harness.run_case(case, _SOURCE, tmp_path)

    assert metrics["success"], metrics
    assert not metrics["advisories"] and len(metrics["planned"]) == metrics["requested"], metrics
    assert metrics["net_membership_unchanged"] and not metrics["text_overlaps"]["new"], metrics
