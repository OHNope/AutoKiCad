"""Schematic steps of a demo video: the sheet in a dark theme, the camera carried from step to
step, and each change pushed into, spotlit and wiped in.

A step diffs its raster against the previous step's, groups the changed pixels into clusters and
visits them (up to three; one framing when they sit together).  At each stop the rest of the
sheet dims, focus brackets close in on the cluster, and the new ink sweeps in tinted in the
accent colour with a glow, which fades back to the sheet's own colours while the caption holds.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from ..core.media import magick
from .demo_canvas import (
    ACCENT,
    CARD,
    CH,
    CW,
    Cam,
    clamp,
    ease_out,
    fit,
    fly,
    pace,
    smooth,
    span,
)

Box = tuple[float, float, float, float]
Q = 4                          # analysis scale: masks are kept at a quarter of the raster
ASPECT = CW / CH
MIN_VIEW = 2600                # narrowest view, raster px
SCH_PACE_MID = 400             # changed grid cells at which a step is played halfway to the slowest


def darken(light: Path, dark: Path) -> Path:
    """The KiCad raster in a dark theme: lightness inverted, hue kept, paper set to the card."""
    if not dark.exists():
        dark.parent.mkdir(parents=True, exist_ok=True)
        magick([light, "-colorspace", "HSL", "-channel", "B", "-negate", "+channel",
                "-colorspace", "sRGB", "(", "+clone", "-fill", f"rgb{CARD}", "-colorize", "100", ")",
                "-compose", "lighten", "-composite", dark])
    return dark


class Sheet:
    """A dark schematic raster with a pyramid for fast camera crops and a quarter-size gray."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.levels: dict[int, Image.Image] = {}
        self._load()
        self.size = self.levels[1].size
        self.gray = self.levels[4].convert("L")
        self.release()

    def _load(self) -> None:
        full = Image.open(self.path).convert("RGB")
        half = full.reduce(2)
        self.levels = {1: full, 2: half, 4: half.reduce(2)}

    def release(self) -> None:
        """Drop the full-size pixels; the next view loads them again."""
        self.levels = {}

    def view(self, box: Box) -> Image.Image:
        if not self.levels:
            self._load()
        width = box[2] - box[0]
        level = 4 if width / 4 >= CW * 0.95 else 2 if width / 2 >= CW * 0.95 else 1
        return crop_view(self.levels[level], tuple(v / level for v in box), CARD)


def crop_view(image: Image.Image, box: Box, fill: int | tuple[int, int, int]) -> Image.Image:
    """``box`` of ``image`` scaled to the card; whatever lies outside the image is ``fill``."""
    x0, y0, x1, y1 = box
    if x0 >= 0 and y0 >= 0 and x1 <= image.width and y1 <= image.height:
        return image.resize((CW, CH), Image.BILINEAR, box=box)
    out = Image.new(image.mode, (CW, CH), fill)
    ix0, iy0, ix1, iy1 = max(0.0, x0), max(0.0, y0), min(float(image.width), x1), min(float(image.height), y1)
    if ix1 > ix0 and iy1 > iy0:
        sx, sy = CW / (x1 - x0), CH / (y1 - y0)
        part = image.resize((max(1, round((ix1 - ix0) * sx)), max(1, round((iy1 - iy0) * sy))),
                            Image.BILINEAR, box=(ix0, iy0, ix1, iy1))
        out.paste(part, (round((ix0 - x0) * sx), round((iy0 - y0) * sy)))
    return out


def box_of(cam: Cam) -> Box:
    cx, cy, w = cam
    h = w / ASPECT
    return cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2


def clusters(mask: Image.Image, cell: int = 12, join: int = 6, keep: int = 3) -> tuple[list[Box], int]:
    """Boxes (full raster px) of the largest groups of changed pixels in a quarter-size mask, and
    how many grid cells changed in all (the step's amount of change)."""
    gw, gh = max(1, mask.width // cell), max(1, mask.height // cell)
    grid = mask.resize((gw, gh), Image.BOX)
    on = {(i % gw, i // gw) for i, v in enumerate(grid.getdata()) if v > 0}
    seen: set[tuple[int, int]] = set()
    groups = []
    for start in on:
        if start in seen:
            continue
        stack, cells = [start], []
        seen.add(start)
        while stack:
            x, y = stack.pop()
            cells.append((x, y))
            for dx in range(-join, join + 1):
                for dy in range(-join, join + 1):
                    q = (x + dx, y + dy)
                    if q in on and q not in seen:
                        seen.add(q)
                        stack.append(q)
        groups.append(cells)
    groups.sort(key=len, reverse=True)
    groups = [g for g in groups[:keep] if len(g) >= 0.15 * len(groups[0])] if groups else []
    scale = cell * Q
    return [(min(c[0] for c in g) * scale, min(c[1] for c in g) * scale,
             (max(c[0] for c in g) + 1) * scale, (max(c[1] for c in g) + 1) * scale)
            for g in groups], len(on)


def union(boxes: list[Box]) -> Box:
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _brackets(draw: ImageDraw.ImageDraw, box: Box, alpha: float, grow: float) -> None:
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    x0, x1 = cx + (x0 - cx) * grow, cx + (x1 - cx) * grow
    y0, y1 = cy + (y0 - cy) * grow, cy + (y1 - cy) * grow
    arm = min(46.0, (x1 - x0) / 4, (y1 - y0) / 4)
    color = (*ACCENT, int(255 * alpha))
    for (px, py, sx, sy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
        draw.line(((px, py + sy * arm), (px, py), (px + sx * arm, py)), fill=color, width=4, joint="curve")


class SchematicStory:
    """The schematic view carried across consecutive schematic steps.

    The camera frames what is drawn (the content of this step and the one before), not the
    sheet: content placed beyond the sheet stays in shot, and a sheet that is mostly empty does
    not push the drawing into a corner.
    """

    def __init__(self, first: Sheet, page: Box) -> None:
        self.first = first
        self.prev: Sheet | None = None
        self.prev_content: Box | None = None
        self.cam: Cam = fit(page, ASPECT)

    def step(self, sheet: Sheet, content: Box | None, page: Box, zoom: bool,
             hold: float) -> tuple[float, Callable[[float], Image.Image]]:
        prev = self.prev or self.first
        diff = ImageChops.difference(prev.gray, sheet.gray).point(lambda v: 255 if v > 20 else 0)
        changed = diff.filter(ImageFilter.MaxFilter(5))
        new_ink = ImageChops.subtract(sheet.gray, prev.gray).point(lambda v: 255 if v > 20 else 0)
        glow_q = new_ink.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(3))
        groups, cells = clusters(changed) if diff.getbbox() else ([], 0)
        k = pace(cells, SCH_PACE_MID)
        shown = [box for box in (content, self.prev_content) if box]
        overview = fit(union(shown), ASPECT, pad=0.05 * (union(shown)[2] - union(shown)[0]),
                       min_w=MIN_VIEW) if shown else fit(page, ASPECT)
        targets: list[tuple[Cam, Box | None]] = []
        if zoom and groups and self.prev is not None:
            whole = union(groups)
            plan = [whole] if whole[2] - whole[0] <= 0.6 * overview[2] else groups
            for g in plan:
                cam = fit(g, ASPECT, pad=260, min_w=MIN_VIEW)
                targets.append((cam, g) if cam[2] <= 0.6 * overview[2] else (overview, None))
        if not targets:
            targets = [(overview, None)]
        # the stops of one step share its time: each extra stop adds half a stop, so a step's
        # length stays bounded by its amount of change, not by how scattered the change is
        share = k * (1 + 0.5 * (len(targets) - 1)) / len(targets)
        fly_s, stop, reveal_s = 0.85 * share, 1.25 * share, 1.0 * share
        cam0 = self.cam
        legs = []
        clock = 0.15
        for cam, box in targets:
            legs.append((clock, cam, box))
            clock += fly_s + stop
        duration = clock + hold
        accent = Image.new("RGB", (CW, CH), ACCENT)
        tint_rgb = Image.new("RGB", (CW, CH), (150, 222, 255))
        bg = Image.new("RGB", (CW, CH), CARD)
        full_reveal = changed
        leg_masks = []
        for _, _, box in legs:
            if box is None:
                leg_masks.append(full_reveal)
                continue
            m = Image.new("L", changed.size, 0)
            region = tuple(int(v / Q) for v in box)
            m.paste(changed.crop(region), region[:2])
            leg_masks.append(m)

        def wipe(box: Box | None, progress: float) -> Image.Image:
            x0, _, x1, _ = (v / Q for v in box) if box else (0, 0, changed.width, 0)
            feather = max(20.0, (x1 - x0) * 0.3)
            front = x0 - feather + (x1 - x0 + 2 * feather) * progress
            row = Image.new("L", (changed.width, 1))
            row.putdata([int(255 * clamp((front - x) / feather)) for x in range(changed.width)])
            return row.resize(changed.size, Image.NEAREST)

        def frame(t: float) -> Image.Image:
            # camera: fly between stops, then a slow breath while the caption holds
            cam = cam0
            for k, (start, target, _) in enumerate(legs):
                if t >= start:
                    origin = cam0 if k == 0 else legs[k - 1][1]
                    cam = fly(origin, target, smooth(span(t, start, start + fly_s)))
            cam = (cam[0], cam[1], cam[2] * (1 - 0.03 * smooth(span(t, clock - 0.2, duration))))
            box = box_of(cam)

            revealed = Image.new("L", changed.size, 0)
            for k, (start, _, _) in enumerate(legs):
                p = smooth(span(t, start + 0.8 * fly_s, start + 0.8 * fly_s + reveal_s))
                if p >= 1:
                    revealed = ImageChops.lighter(revealed, leg_masks[k])
                elif p > 0:
                    revealed = ImageChops.lighter(revealed, ImageChops.multiply(leg_masks[k], wipe(legs[k][2], p)))
            q = tuple(v / Q for v in box)
            revealed_s = crop_view(revealed, q, 0)
            image = Image.composite(sheet.view(box), prev.view(box), revealed_s)

            # tint and glow on new ink, fading back to the sheet's colours
            first = legs[0][0] + 0.8 * fly_s
            heat = smooth(span(t, first, first + 0.4)) * (1 - 0.85 * smooth(span(t, clock - 0.3, duration - 0.2)))
            if heat > 0.01:
                ink_s = ImageChops.multiply(crop_view(new_ink, q, 0), revealed_s)
                tinted = ImageChops.multiply(image, tint_rgb)
                image = Image.composite(tinted, image, ink_s.point(lambda v: int(v * heat)))
                halo = ImageChops.multiply(crop_view(glow_q, q, 0), revealed_s)
                image = ImageChops.screen(image, Image.composite(accent, Image.new("RGB", (CW, CH)),
                                                                 halo.point(lambda v: int(v * 0.55 * heat))))

            # spotlight and focus brackets on the current stop
            current = None
            for start, target, tbox in legs:
                if t >= start + 0.5 and tbox is not None:
                    current = (start, tbox)
            out = image.convert("RGBA")
            if current is not None:
                start, tbox = current
                level = smooth(span(t, start + 0.5, start + 0.85)) * (1 - smooth(span(t, duration - 1.0, duration - 0.2)))
                sx, sy = CW / (box[2] - box[0]), CH / (box[3] - box[1])
                sbox = ((tbox[0] - box[0]) * sx - 30, (tbox[1] - box[1]) * sy - 30,
                        (tbox[2] - box[0]) * sx + 30, (tbox[3] - box[1]) * sy + 30)
                if level > 0.01:
                    spot = Image.new("L", (CW // 4, CH // 4), 0)
                    ImageDraw.Draw(spot).rounded_rectangle(tuple(v / 4 for v in sbox), 10, fill=255)
                    spot = spot.filter(ImageFilter.GaussianBlur(10)).resize((CW, CH), Image.BILINEAR)
                    dimmed = Image.blend(image, bg, 0.62 * level)
                    out = Image.composite(image, dimmed, spot).convert("RGBA")
                    layer = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
                    _brackets(ImageDraw.Draw(layer), sbox, level, 1 + 0.12 * (1 - ease_out(span(t, start + 0.5, start + 0.95))))
                    out.alpha_composite(layer)
            return out

        if self.prev is not None and self.prev is not sheet:
            self.prev.release()
        self.prev, self.prev_content, self.cam = sheet, content, legs[-1][1]
        return duration, frame


__all__ = ["Sheet", "SchematicStory", "darken", "box_of", "ASPECT"]
