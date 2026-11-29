"""Project board-level copper text with KiCad's own glyph renderer."""

from __future__ import annotations

import re
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from ..core.cli import run_kicad_cli
from ..core.errors import ProviderUnavailable
from ..core.fileio import load_project_document
from ..core.hash_utils import sha256_ref
from ..core.sexpr_lite import atom, children, dumps, loads

_SVG = "{http://www.w3.org/2000/svg}"
_XY = r"(-?\d+(?:\.\d+)?)(?:\s*,\s*|\s+)(-?\d+(?:\.\d+)?)"
_STROKE = re.compile(rf"M\s*{_XY}(?:\s*L\s*{_XY})+\s*")
_FILL = re.compile(rf"M\s*(?:{_XY}\s*){{3,}}Z\s*")
_PLOT_HEADER = {"version", "generator", "generator_version", "general", "paper",
                "title_block", "layers", "setup"}


def copper_text_layers(root: list[Any]) -> list[str]:
    """Layers containing nonempty board-level text plotted as copper."""
    return sorted({layer for item in children(root, "gr_text") if str(item[1]).strip()
                   and (layer := str(atom(item, "layer"))).endswith(".Cu")})


def _geometry(svg: Path) -> list[dict[str, Any]]:
    """Read the stroke paths and filled glyph contours emitted by KiCad, in board mm."""
    document = ElementTree.parse(svg).getroot()
    origin_x, origin_y, width, height = map(float, document.attrib["viewBox"].split())
    if (origin_x, origin_y) != (0, 0) or (
        document.get("width"), document.get("height")
    ) != (f"{width:.4f}mm", f"{height:.4f}mm"):
        raise ValueError("the copper text plot is not in board millimetres")

    geometry = []
    for group in document.findall(_SVG + "g"):
        if group.get("transform", "translate(0 0) scale(1 1)") != "translate(0 0) scale(1 1)":
            raise ValueError("the copper text plot has a non-identity transform")
        for path in group.findall(_SVG + "path"):
            data = path.attrib["d"]
            if "fill-rule:evenodd" not in path.get("style", "") or not _FILL.fullmatch(data):
                raise ValueError("unsupported copper text contour")
            geometry.append({"stroke_mm": 0.0, "points": [
                [float(x), float(y)] for x, y in re.findall(_XY, data)
            ]})
        width = re.search(r"(?:^|;)\s*stroke-width:([\d.]+)", group.get("style", ""))
        for stroke in group.findall(f"{_SVG}g[@class='stroked-text']/{_SVG}path"):
            data = stroke.attrib["d"]
            if width is None or not _STROKE.fullmatch(data):
                raise ValueError("unsupported copper text stroke")
            geometry.append({"stroke_mm": float(width[1]), "points": [
                [float(x), float(y)] for x, y in re.findall(_XY, data)
            ]})
    if len(geometry) != len(document.findall(".//" + _SVG + "path")):
        raise ValueError("a copper text plot path has no geometry")
    return geometry


@lru_cache(maxsize=16)
def _plot_text(board_name: str, contents: str, layers: tuple[str, ...],
               variables: tuple[tuple[str, str], ...]) -> list[dict[str, Any]]:
    # Tracks and pours never reach this plot. Its cache key does not change when routing adds them.
    with tempfile.TemporaryDirectory(prefix="kicad-copper-text-") as directory:
        folder = Path(directory)
        board = folder / board_name
        board.write_text(contents, encoding="utf-8")
        definition_args = [value for key, text in variables for value in ("--define-var", f"{key}={text}")]
        run_kicad_cli("pcb_copper_text", [
            "pcb", "export", "svg", "--mode-multi", "--exclude-drawing-sheet", "--black-and-white",
            "--page-size-mode", "0", "--layers", ",".join(layers), *definition_args,
            "-o", str(folder), str(board),
        ])
        try:
            return [{"layer": layer, "paths": _geometry(
                folder / f"{board.stem}-{layer.replace('.', '_')}.svg"
            )} for layer in layers]
        except (OSError, ElementTree.ParseError, KeyError, ValueError) as exc:
            raise ProviderUnavailable("kicad-cli", f"Cannot read plotted copper text: {exc}",
                                      reason_code="provider_failed") from exc


def plotted_copper_text(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Get copper text for the same board revision as the graph used by the engine."""
    layers = graph["board"]["copper_text_layers"]
    source = graph["source"]
    board = Path(source["path"])
    data = board.read_bytes()
    if sha256_ref(data) != source["sha256"]:
        raise ValueError("the board changed before its copper text could be plotted")
    root = loads(data.decode("utf-8"))
    records = [root[0], *(item for item in root[1:] if isinstance(item, list) and item and (
        str(item[0]) in _PLOT_HEADER or str(item[0]) == "gr_text" and str(atom(item, "layer")) in layers
    ))]
    # Plot filenames use KiCad's layer aliases, so use canonical names on the scratch board.
    for item in records[1:]:
        if str(item[0]) == "layers":
            item[1:] = [layer[:3] for layer in item[1:]]
    project = board.with_suffix(".kicad_pro")
    variables = load_project_document(project).get("text_variables", {}) if project.is_file() else {}
    return _plot_text(board.name, dumps(records), tuple(layers), tuple(sorted(variables.items())))
