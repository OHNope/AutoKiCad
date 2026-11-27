"""KiCad renders of recorded schematic states for demo videos, on one shared raster grid.

Three kinds of render, all by kicad-cli and inkscape and all cached: a frame's whole root sheet
as drawn; a base, the sheet without some objects; and an object layer, some objects alone on a
transparent ground, cropped to what they draw.  Variants are made by removing top-level objects
by uuid from a staged copy written with the native serializer.  Every raster shares one grid
(the union of all that any frame draws, at ``SCH_SCALE`` raster px per SVG px for the render's
resolution), so layers line up with sheets to the pixel whatever the paper size.
"""

from __future__ import annotations

import hashlib
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..core.cli import run_kicad_cli
from ..core.demo_recording import frame_files
from ..core.media import magick, rasterize_svg, svg_drawing_box
from ..core.sexpr_lite import child, tag
from ..sch.schematic import dumps, load
from . import demo_canvas as cv
from .demo_sch_view import PYRAMID, Box, Layer, Sheet, darken

# raster px per SVG document px: a 200 mm close-up is sampled down 1.5x at 1080p (an A2 sheet is
# about 7,700 px wide); 4K keeps 5 (about 11,000 px), as twice that would not fit in memory
SCH_SCALE = {1: 3.5, 2: 5.0}
SCH_MARGIN = 20.0         # document px of air around everything drawn
SVG_PX_PER_MM = 96 / 25.4  # kicad-cli SVG document px per sheet millimetre
PAPER = "rgb(245,244,239)"
_DRAWN = {"symbol", "wire", "bus", "bus_entry", "junction", "no_connect", "label", "global_label",
          "hierarchical_label", "rectangle", "text", "text_box", "polyline", "circle", "arc", "sheet",
          "image", "netclass_flag", "directive_label"}


class SheetRenderer:
    """Renders of the root sheets of ``frames`` (the frames a video shows, plus its first)."""

    def __init__(self, cache: Path, stem: str, stage: Callable[[Path, dict[str, Path]], None],
                 frames: list[dict[str, Any]]) -> None:
        self.cache, self.stem, self.stage = cache, stem, stage
        self._sheets: dict[str, Sheet] = {}
        drawn, self._content = {}, {}
        for frame in frames:
            whole, content = self._svgs(frame)
            drawn[frame["name"]] = svg_drawing_box(whole)
            self._content[frame["name"]] = svg_drawing_box(content)
        boxes = [box for box in drawn.values() if box]
        self.x0, self.y0 = min(b[0] for b in boxes) - SCH_MARGIN, min(b[1] for b in boxes) - SCH_MARGIN
        self.x1, self.y1 = max(b[2] for b in boxes) + SCH_MARGIN, max(b[3] for b in boxes) + SCH_MARGIN
        self.area = f"{self.x0:.3f}:{self.y0:.3f}:{self.x1:.3f}:{self.y1:.3f}"
        self.scale = SCH_SCALE[cv.U]
        self.grid = hashlib.sha256(f"{self.area}@{self.scale}".encode()).hexdigest()[:12]
        self._drawn = drawn
        self.px_per_mm = self.scale * SVG_PX_PER_MM

    # ------------------------------------------------------------ geometry

    def _px(self, box: tuple[float, float, float, float]) -> Box:
        return tuple((v - o) * self.scale for v, o in zip(box, (self.x0, self.y0, self.x0, self.y0)))  # type: ignore[return-value]

    def to_px(self, box_mm: Box) -> Box:
        """A box in sheet millimetres on the raster grid."""
        return self._px(tuple(v * SVG_PX_PER_MM for v in box_mm))  # type: ignore[arg-type]

    def content(self, frame: dict[str, Any]) -> Box | None:
        """What ``frame`` draws besides its drawing sheet; None for an empty sheet."""
        box = self._content[frame["name"]]
        return self._px(box) if box else None

    def page(self, frame: dict[str, Any]) -> Box:
        return self._px(self._drawn[frame["name"]])  # type: ignore[arg-type]

    def source(self, frame: dict[str, Any]) -> Path:
        """The staged root sheet of ``frame``."""
        self._svgs(frame)
        return self.cache / "sch-src" / frame["name"] / f"{self.stem}.kicad_sch"

    # ------------------------------------------------------------ renders

    def _svgs(self, frame: dict[str, Any]) -> tuple[Path, Path]:
        files = {key: path for key, path in frame_files(frame).items()
                 if key.endswith((".kicad_sch", ".kicad_pro")) and not key.startswith(
                     (".kicad-auto/", "external/"))}
        directory = self.cache / "sch-src" / frame["name"]
        self.stage(directory, files)
        return (self._export(directory, "svg", content_only=False),
                self._export(directory, "svg-content", content_only=True))

    def _export(self, directory: Path, name: str, content_only: bool) -> Path:
        svg = directory / name / f"{self.stem}.svg"
        if not svg.exists():
            svg.parent.mkdir(parents=True, exist_ok=True)   # kicad-cli ignores a missing -o dir
            flags = ["-e", "--no-background-color"] if content_only else []
            run_kicad_cli("sch_export_svg", ["sch", "export", "svg", *flags, "-o", str(directory / name),
                                             str(directory / f"{self.stem}.kicad_sch")])
        return svg

    def _whole(self, svg: Path, out: Path) -> Sheet:
        light = out.with_name(out.stem + "-light.png")
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            rasterize_svg(svg, light, round((self.x1 - self.x0) * self.scale), f"--export-area={self.area}",
                          "--export-background=white", "--export-background-opacity=1")
            magick([light, "-fuzz", "1%", "-fill", "white", "-opaque", PAPER, light])
            darken(light, out)
            light.unlink()
        return Sheet(out)

    def sheet(self, frame: dict[str, Any]) -> Sheet:
        """``frame``'s whole root sheet as KiCad draws it."""
        if frame["name"] not in self._sheets:
            whole, _ = self._svgs(frame)
            self._sheets[frame["name"]] = self._whole(
                whole, self.cache / "sch-dark" / self.grid / f"{frame['name']}.png")
        return self._sheets[frame["name"]]

    def _variant(self, frame: dict[str, Any], ids: frozenset[str], keep: bool) -> tuple[Path, str]:
        """A staged copy of ``frame``'s sheet holding only ``ids`` (keep) or all but them."""
        key = hashlib.sha256(("keep" if keep else "drop").join([frame["name"], *sorted(ids)]).encode()).hexdigest()[:16]
        directory = self.cache / "sch-variants" / key
        sheet = directory / f"{self.stem}.kicad_sch"
        if not sheet.exists():
            source = self.source(frame)
            project = source.with_suffix(".kicad_pro")
            self.stage(directory, {f"{self.stem}.kicad_pro": project} if project.exists() else {})
            root = load(source)
            kept = [root[0]]
            for node in root[1:]:
                drawn = isinstance(node, list) and bool(node) and tag(node[0]) in _DRAWN
                uuid_node = child(node, "uuid") if drawn else None
                uuid = str(uuid_node[1]) if uuid_node and len(uuid_node) > 1 else None
                if not drawn or (uuid in ids) == keep:
                    kept.append(node)
            sheet.write_text(dumps(kept), encoding="utf-8")
        return directory, key

    def base(self, frame: dict[str, Any], drop: frozenset[str]) -> Sheet:
        """``frame``'s sheet as drawn, without the objects ``drop``."""
        if not drop:
            return self.sheet(frame)
        directory, key = self._variant(frame, drop, keep=False)
        return self._whole(self._export(directory, "svg", content_only=False),
                           self.cache / "sch-dark" / self.grid / f"base-{key}.png")

    def objects(self, frame: dict[str, Any], keep: frozenset[str]) -> Layer:
        """The objects ``keep`` of ``frame`` alone, on a transparent ground cropped to their ink."""
        directory, key = self._variant(frame, keep, keep=True)
        svg = self._export(directory, "svg-content", content_only=True)
        box = svg_drawing_box(svg)
        if box is None:
            return Layer(None, 0, 0)
        # snap to the shared grid, on whole cells of the sheets' pyramid, so the layer lines up
        # with the sheets to the pixel at every level
        def down(v: float) -> int:
            return math.floor(v * self.scale / PYRAMID) * PYRAMID - PYRAMID

        def up(v: float) -> int:
            return math.ceil(v * self.scale / PYRAMID) * PYRAMID + PYRAMID

        rx0, ry0 = down(box[0] - self.x0), down(box[1] - self.y0)
        rx1, ry1 = up(box[2] - self.x0), up(box[3] - self.y0)
        out = self.cache / "sch-layers" / self.grid / f"{key}-{rx0}-{ry0}-{rx1}-{ry1}.png"
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            light = out.with_name(out.stem + "-light.png")
            area = (f"{self.x0 + rx0 / self.scale:.4f}:{self.y0 + ry0 / self.scale:.4f}:"
                    f"{self.x0 + rx1 / self.scale:.4f}:{self.y0 + ry1 / self.scale:.4f}")
            rasterize_svg(svg, light, rx1 - rx0, f"--export-area={area}", f"--export-height={ry1 - ry0}")
            darken(light, out, opaque=False)
            light.unlink()
        return Layer(out, rx0, ry0)

    def objects_many(self, requests: list[tuple[dict[str, Any], frozenset[str]]]) -> list[Layer]:
        """Several object layers, rendered side by side."""
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(lambda request: self.objects(*request), requests))


__all__ = ["SheetRenderer", "SCH_SCALE", "SVG_PX_PER_MM"]
