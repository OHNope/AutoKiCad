"""The scene's geometry is what KiCad draws: every box is checked against a ``kicad-cli`` render.

One sheet holds labels of every type at every angle (written by ``add_label`` and turned by
``set_label_orientation``), symbols turned by ``transform_symbol``, and power symbols re-posed in
every direction.  KiCad plots text as strokes inside ``<g class="stroked-text"><desc>TEXT``, so
each text is found by its unique string; graphics are found near their object.  Boxes must
contain the plotted strokes (within a stroke width) and text boxes may not overshoot by more
than a glyph or so.  The planner's predictions (``SymbolPoser``, ``power_template``) must equal
what the writer then wrote.
"""

from __future__ import annotations

import copy
import re
import subprocess
from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.core.cli import executable
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.schematic import load
from kicad_auto_mcp.sch.schematic_scene import (SymbolPoser, cell, power_member, power_pose_operations,
                                            power_template, posed_power)
from kicad_auto_mcp.sch.symbol_geometry import placed_symbol_geometry, sheet_text_boxes

_ANGLES = (0, 90, 180, 270)
_PITCH = 38.1
_STROKE = 0.1            # half a plotted stroke plus rounding
_TEXT_SLACK = 1.3        # a text box may run this far past the plotted glyphs
_SYMBOLS = (("Device:R", "R"), ("Device:C", "C"), ("Switch:SW_Push", "SW"), ("Device:LED", "D"),
            ("Connector_Generic:Conn_01x04", "J"))
_POWER = (("power:+3V3", "P"), ("power:GND", "G"))
_LABEL_TYPES = ("label", "global_label", "hierarchical_label")


def _cell_origin(row: int, column: int) -> list[float]:
    return [50.8 + column * _PITCH, 38.1 + row * _PITCH]


def _label_text(label_type: str, angle: int, turned: bool) -> str:
    return f"{label_type[0].upper()}{'T' if turned else 'A'}{angle}WIDE"


@pytest.fixture(scope="module")
def sheet(tmp_path_factory: pytest.TempPathFactory) -> dict:
    directory = tmp_path_factory.mktemp("calibration")
    path = directory / "calibration.kicad_sch"
    create_schematic_file(path, "calibration")
    operations, turns = [], []
    for row, label_type in enumerate(_LABEL_TYPES):
        for column, angle in enumerate(_ANGLES):
            operations.append({"op": "add_label", "arguments": {
                "text": _label_text(label_type, angle, False), "position": _cell_origin(row, column),
                "angle": angle, "label_type": label_type}})
            turned = _cell_origin(row, column + 4)
            operations.append({"op": "add_label", "arguments": {
                "text": _label_text(label_type, angle, True), "position": turned, "angle": 0,
                "label_type": label_type}})
            turns.append({"op": "set_label_orientation", "target": {"locator": {
                "text": _label_text(label_type, angle, True), "position": turned}},
                "arguments": {"angle": angle}})
    for row, (lib_id, prefix) in enumerate(_SYMBOLS, start=3):
        for column, _ in enumerate(_ANGLES):
            operations.append({"op": "add_symbol", "arguments": {
                "lib_id": lib_id, "reference": f"{prefix}{column}", "position": _cell_origin(row, column),
                "value": f"V{prefix}{column}Q", "footprint": "", "properties": {}, "unit": 1, "angle": 0}})
    apply_operations(path, operations, dry_run=False)
    apply_operations(path, turns, dry_run=False)
    before = load(path)
    poser = SymbolPoser(before)
    predicted_symbols = {}
    transforms = []
    for row, (_, prefix) in enumerate(_SYMBOLS, start=3):
        for column, angle in enumerate(_ANGLES):
            reference = f"{prefix}{column}"
            position = _cell_origin(row, column)
            predicted_symbols[reference] = poser.pose(reference, position, angle)
            transforms.append({"op": "transform_symbol", "target": {"locator": {"reference": reference}},
                               "arguments": {"position": position, "angle": angle}})
    apply_operations(path, transforms, dry_run=False)
    root = copy.deepcopy(load(path))
    power_ops, predicted_power = [], {}
    for row, (lib_id, prefix) in enumerate(_POWER, start=8):
        member = power_member(path, {"reference": "#PWRX", "lib_id": lib_id, "value": lib_id.split(":")[1]})
        for column, direction in enumerate(_ANGLES):
            reference = f"#PWR{prefix}{column}"
            pose = {**member, "reference": reference, "value": f"{prefix}{direction}Z",
                    "origin": cell(_cell_origin(row, column)), "direction": direction}
            _, add = power_pose_operations(path, pose)
            power_ops.append(add)
            template = power_template(root, path, {**member, "value": f"{prefix}{direction}Z"})
            predicted_power[reference] = posed_power(template, pose["origin"], direction)
    apply_operations(path, power_ops, dry_run=False)
    subprocess.run([executable(), "sch", "export", "svg", "--exclude-drawing-sheet", "-o", str(directory),
                    str(path)], check=True, capture_output=True, timeout=120)
    svg = path.with_suffix(".svg").read_text()
    texts: dict[str, tuple[float, float, float, float]] = {}
    for match in re.finditer(r'<g class="stroked-text"><desc>([^<]*)</desc>(.*?)</g>', svg, re.S):
        texts[match.group(1)] = _bounds(_points(match.group(2)))
    graphics = re.sub(r'<g class="stroked-text">.*?</g>', "", svg, flags=re.S)
    points = _points(" ".join(re.findall(r'(?:\bd|points)="([^"]+)"', graphics)))
    for x, y, r in re.findall(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="([\d.]+)"', graphics):
        points += [(float(x) - float(r), float(y) - float(r)), (float(x) + float(r), float(y) + float(r))]
    for x, y, w, h in re.findall(r'<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)"', graphics):
        if float(w) < 300:
            points += [(float(x), float(y)), (float(x) + float(w), float(y) + float(h))]
    written = load(path)
    return {"texts": texts, "points": points, "root": written,
            "geometry": {item["reference"]: item for item in placed_symbol_geometry(written)},
            "labels": {item["text"]: item for item in sheet_text_boxes(written)},
            "predicted_symbols": predicted_symbols, "predicted_power": predicted_power}


def _points(data: str) -> list[tuple[float, float]]:
    values = [float(value) for value in re.findall(r"-?\d+\.\d+", data)]
    return list(zip(values[0::2], values[1::2]))


def _bounds(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    return (min(p[0] for p in points), min(p[1] for p in points),
            max(p[0] for p in points), max(p[1] for p in points))


def _near(sheet: dict, center: list[float], radius: float) -> tuple[float, float, float, float]:
    return _bounds([p for p in sheet["points"]
                    if abs(p[0] - center[0]) < radius and abs(p[1] - center[1]) < radius])


def _contains(box, drawn, slack: float = _STROKE) -> bool:
    return (box[0] <= drawn[0] + slack and box[1] <= drawn[1] + slack
            and box[2] >= drawn[2] - slack and box[3] >= drawn[3] - slack)


def _tight(box, drawn, slack: float) -> bool:
    return max(drawn[0] - box[0], drawn[1] - box[1], box[2] - drawn[2], box[3] - drawn[3]) <= slack


@pytest.mark.kicad
@pytest.mark.parametrize("turned", [False, True], ids=["added", "set_label_orientation"])
@pytest.mark.parametrize("label_type", _LABEL_TYPES)
@pytest.mark.parametrize("angle", _ANGLES)
def test_label_box_holds_the_plotted_label(sheet: dict, label_type: str, angle: int, turned: bool) -> None:
    text = _label_text(label_type, angle, turned)
    box = sheet["labels"][text]["box"]
    drawn = sheet["texts"][text]
    assert _contains(box, drawn), (box, drawn)
    if label_type == "global_label":
        row = _LABEL_TYPES.index(label_type)
        column = _ANGLES.index(angle) + (4 if turned else 0)
        outline = _near(sheet, _cell_origin(row, column), 18.0)
        assert _contains(box, outline) and _tight(box, outline, _TEXT_SLACK), (box, outline)
    else:
        assert _tight(box, drawn, _TEXT_SLACK + (1.9 if label_type == "hierarchical_label" else 0.4)), (box, drawn)
    # The text runs outward from the anchor: nothing is drawn on the inward side of it.
    anchor = _cell_origin(_LABEL_TYPES.index(label_type), _ANGLES.index(angle) + (4 if turned else 0))
    inward = {0: anchor[0] - drawn[0], 90: drawn[3] - anchor[1], 180: drawn[2] - anchor[0],
              270: anchor[1] - drawn[1]}[angle]
    assert inward <= _STROKE, (text, drawn)


@pytest.mark.kicad
@pytest.mark.parametrize("prefix", [prefix for _, prefix in _SYMBOLS])
@pytest.mark.parametrize("column", range(len(_ANGLES)))
def test_turned_symbol_body_fields_and_prediction_match_kicad(sheet: dict, prefix: str, column: int) -> None:
    reference = f"{prefix}{column}"
    geometry = sheet["geometry"][reference]
    drawn = _near(sheet, geometry["position"], 12.0)
    assert _contains(geometry["extent"], drawn, 0.05) and _tight(geometry["extent"], drawn, 0.05), (
        geometry["extent"], drawn)
    for field in geometry["fields"]:
        plotted = sheet["texts"][field["text"]]
        assert _contains(field["box"], plotted) and _tight(field["box"], plotted, _TEXT_SLACK), (
            field, plotted)
    predicted = sheet["predicted_symbols"][reference]
    assert predicted["body"] == geometry["body"]
    assert {item["name"]: item["box"] for item in predicted["fields"]} == {
        item["name"]: item["box"] for item in geometry["fields"]}


@pytest.mark.kicad
@pytest.mark.parametrize("prefix", [prefix for _, prefix in _POWER])
@pytest.mark.parametrize("column", range(len(_ANGLES)))
def test_reposed_power_symbol_matches_kicad_and_its_template(sheet: dict, prefix: str, column: int) -> None:
    reference = f"#PWR{prefix}{column}"
    geometry = sheet["geometry"][reference]
    drawn = _near(sheet, geometry["position"], 4.0)
    assert _contains(geometry["body"], drawn, 0.05) and _tight(geometry["body"], drawn, 0.05), (
        geometry["body"], drawn)
    (value,) = geometry["fields"]
    plotted = sheet["texts"][value["text"]]
    assert _contains(value["box"], plotted) and _tight(value["box"], plotted, _TEXT_SLACK), (value, plotted)
    predicted = sheet["predicted_power"][reference]
    assert predicted["body"] == geometry["body"]
    assert [item["box"] for item in predicted["fields"]] == [value["box"]]
