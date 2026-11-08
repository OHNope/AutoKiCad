"""``set_footprint_side`` stores a flipped footprint exactly as KiCad's own flip does."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_board import apply_board_operations, materialized_board, read_pcb_graph
from kicad_auto_mcp.pcb.pcb_footprint_transform import footprint_pose
from kicad_auto_mcp.pcb.pcb_contracts import PcbWorkspacePatchOperation, patch_operation_names
from kicad_auto_mcp.core.sexpr_lite import dumps, loads

FIXTURE = Path(__file__).parent / "fixtures" / "tutorial-49f08751.kicad_pcb"
# Footprints with only content the flip mirrors; the RF module carries an embedded keepout zone.
FLIPPABLE = ("C2", "U2", "U3", "SW1", "J1")


def _footprints(text: str) -> dict[str, list]:
    root = loads(text)
    found = {}
    for node in root[1:]:
        if isinstance(node, list) and node and str(node[0]) == "footprint":
            for child in node[1:]:
                if (isinstance(child, list) and len(child) > 2 and str(child[0]) == "property"
                        and str(child[1]) == "Reference"):
                    found[str(child[2])] = node
    return found


def _canonical(node, *, angle: bool = False):
    """Order-, uuid- and number-format-free form; the third ``at`` value is an angle mod 360."""
    if isinstance(node, list):
        if node and str(node[0]) in {"uuid", "tstamp"}:
            return None
        tag = str(node[0]) if node else ""
        items = []
        for index, item in enumerate(node):
            value = _canonical(item, angle=tag == "at" and index == 3)
            if value is not None:
                items.append(value)
        if tag == "at" and len(items) == 3:
            items.append(0.0)
        return items
    if isinstance(node, bool) or not isinstance(node, (int, float)):
        return node
    value = float(node) % 360.0 if angle else float(node)
    value = round(value, 4) + 0.0
    return 0.0 if angle and abs(value - 360.0) < 1e-4 else value


def _content(footprint: list) -> Counter:
    x, y, rotation, _ = footprint_pose(footprint)
    content = Counter(dumps(_canonical(child)) for child in footprint[1:]
                      if isinstance(child, list) and str(child[0]) not in {"uuid", "tstamp", "at", "transform"})
    content[f"pose:{round(x, 4)},{round(y, 4)},{round(rotation % 360, 4)}"] += 1
    return content


def _without_text_angles(content: Counter) -> Counter:
    stripped: Counter = Counter()
    for item, count in content.items():
        node = loads(item)
        if str(node[0]) in {"property", "fp_text"}:
            for child in node:
                if isinstance(child, list) and child and str(child[0]) == "at":
                    del child[3:]
        stripped[dumps(node)] += count
    return stripped


def _uuid(footprint: list) -> str:
    return next(str(child[1]) for child in footprint[1:]
                if isinstance(child, list) and str(child[0]) == "uuid")


def _flip(board: Path, reference: str, **arguments) -> str:
    target = {"kicad_uuid": _uuid(_footprints(board.read_text(encoding="utf-8"))[reference])}
    _, text = apply_board_operations(board, [{"op": "set_footprint_side", "target": target,
                                              "arguments": arguments}])
    return text


def test_the_workspace_patch_union_publishes_the_operation() -> None:
    assert "set_footprint_side" in patch_operation_names(PcbWorkspacePatchOperation)


def test_flip_to_back_mirrors_layers_pads_and_texts(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_bytes(FIXTURE.read_bytes())
    before = _footprints(board.read_text(encoding="utf-8"))["C2"]
    after = _footprints(_flip(board, "C2", side="back"))["C2"]

    assert dumps(next(c for c in after[1:] if isinstance(c, list) and str(c[0]) == "layer")) \
        == '(layer "B.Cu")'
    pads_before = {str(p[1]): p for p in before[1:] if isinstance(p, list) and str(p[0]) == "pad"}
    for pad in (p for p in after[1:] if isinstance(p, list) and str(p[0]) == "pad"):
        at = next(c for c in pad if isinstance(c, list) and str(c[0]) == "at")
        old = next(c for c in pads_before[str(pad[1])] if isinstance(c, list) and str(c[0]) == "at")
        assert (float(at[1]), float(at[2])) == (float(old[1]), -float(old[2]))
        layers = next(c for c in pad if isinstance(c, list) and str(c[0]) == "layers")
        assert all(not str(layer).startswith("F.") for layer in layers[1:])
    reference = next(c for c in after[1:] if isinstance(c, list) and str(c[0]) == "property"
                     and str(c[1]) == "Reference")
    assert "(justify mirror)" in dumps(reference)
    assert '(layer "B.SilkS")' in dumps(reference)


@pytest.mark.parametrize("reference", FLIPPABLE)
def test_flipping_twice_restores_the_footprint(tmp_path: Path, reference: str) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_bytes(FIXTURE.read_bytes())
    original = _content(_footprints(board.read_text(encoding="utf-8"))[reference])
    board.write_text(_flip(board, reference, side="back"), encoding="utf-8")
    assert _content(_footprints(board.read_text(encoding="utf-8"))[reference]) != original
    board.write_text(_flip(board, reference, side="front"), encoding="utf-8")
    assert _content(_footprints(board.read_text(encoding="utf-8"))[reference]) == original


def test_same_side_only_applies_the_pose(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_bytes(FIXTURE.read_bytes())
    target = {"kicad_uuid": _uuid(_footprints(board.read_text(encoding="utf-8"))["C2"])}
    results, _ = apply_board_operations(board, [{
        "op": "set_footprint_side", "target": target,
        "arguments": {"side": "front", "position": [10.0, 20.0]}}])
    assert results[0]["flipped"] is False and results[0]["position"] == [10.0, 20.0]


def test_content_it_cannot_mirror_is_refused(tmp_path: Path) -> None:
    board = tmp_path / "board.kicad_pcb"
    board.write_bytes(FIXTURE.read_bytes())
    with pytest.raises(ValueError, match="cannot mirror zone"):
        _flip(board, "U1", side="back")
