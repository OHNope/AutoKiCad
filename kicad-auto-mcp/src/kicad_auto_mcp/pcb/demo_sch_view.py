"""Schematic steps of a demo video: the sheet in a dark theme, the camera carried from step to
step, and each change pushed into, spotlit and played out.

What a step shows comes from its semantic diff (``demo_sch_model``): the camera stops where
objects appeared or changed, moved objects slide from their old place, removed ones fade.  The
raster diff only supplies the pixels to wipe in and the glow on new ink.  At each stop the rest
of the sheet dims, focus brackets close in, and new ink sweeps in tinted in the accent colour
with a glow, which fades back to the sheet's own colours while the caption holds.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Callable

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from ..core.media import magick
from .demo_sch_model import SheetDiff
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
SCH_PACE_MID = 60              # changed objects at which a step is played halfway to the slowest
JOIN_MM = 12.0                 # changes closer than this share one camera stop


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


    def sprite(self, box: Box, size: tuple[int, int]) -> Image.Image:
        """``box`` of the sheet at ``size`` pixels."""
        if not self.levels:
            self._load()
        level = 4 if (box[2] - box[0]) / 4 >= size[0] else 2 if (box[2] - box[0]) / 2 >= size[0] else 1
        return self.levels[level].resize(size, Image.BILINEAR, box=tuple(v / level for v in box))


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


def _merge(boxes: list[tuple[Box, int]], gap: float) -> list[tuple[Box, int]]:
    """Boxes closer than ``gap`` joined into one, their weights summed."""
    groups = [[box, weight] for box, weight in boxes]
    merged = True
    while merged:
        merged, out = False, []
        for box, weight in groups:
            for group in out:
                other = group[0]
                if (box[0] - gap <= other[2] and other[0] - gap <= box[2]
                        and box[1] - gap <= other[3] and other[1] - gap <= box[3]):
                    group[0], group[1], merged = union([other, box]), group[1] + weight, True
                    break
            else:
                out.append([box, weight])
        groups = out
    return [(tuple(box), weight) for box, weight in groups]  # type: ignore[misc]


def _centre(box: Box) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


class SchematicStory:
    """The schematic view carried across consecutive schematic steps.

    The camera works from the step's semantic diff, not from pixels: it stops only where
    objects appeared or changed (up to three places, nearest first), plays each move as the
    moved objects sliding from where they were, lets what was only removed fade with the first
    camera move, and after several stops pulls back to all of them for the caption.  It frames
    what is drawn (this step's content and the last), never the sheet, so content beyond the
    sheet stays in shot and an emptyish sheet does not push the drawing into a corner.
    """

    def __init__(self, first: Sheet, page: Box, to_px: Callable[[Box], Box], px_per_mm: float) -> None:
        self.first = first
        self.prev: Sheet | None = None
        self.prev_content: Box | None = None
        self.to_px = to_px
        self.px_per_mm = px_per_mm
        self.cam: Cam = fit(page, ASPECT)

    def step(self, sheet: Sheet, evidence: SheetDiff, content: Box | None, page: Box, zoom: bool,
             hold: float) -> tuple[float, Callable[[float], Image.Image]]:
        prev = self.prev or self.first
        changed = ImageChops.difference(prev.gray, sheet.gray).point(
            lambda v: 255 if v > 20 else 0).filter(ImageFilter.MaxFilter(5))
        new_ink = ImageChops.subtract(sheet.gray, prev.gray).point(lambda v: 255 if v > 20 else 0)
        glow_q = new_ink.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(3))
        k = pace(evidence.amount, SCH_PACE_MID)
        shown = [box for box in (content, self.prev_content) if box]
        overview = fit(union(shown), ASPECT, pad=0.05 * (union(shown)[2] - union(shown)[0]),
                       min_w=MIN_VIEW) if shown else fit(page, ASPECT)

        # --- where to stop: the evidence of what appeared, changed or arrived
        moves = [(self.to_px(m.old), self.to_px(m.new)) for m in evidence.moves]
        focus = [(self.to_px(item.box), 1) for item in evidence.added + evidence.changed]
        focus += [(new, m.count) for (_, new), m in zip(moves, evidence.moves)]
        stops: list[tuple[Cam, Box | None]] = []
        if zoom and focus and self.prev is not None:
            groups = sorted(_merge(focus, JOIN_MM * self.px_per_mm), key=lambda g: -g[1])[:3]
            boxes, ordered, here = [box for box, _ in groups], [], self.cam[:2]
            while boxes:
                nearest = min(boxes, key=lambda b: math.dist(here, _centre(b)))
                boxes.remove(nearest)
                ordered.append(nearest)
                here = _centre(nearest)
            cams = [fit(box, ASPECT, pad=260, min_w=MIN_VIEW) for box in ordered]
            if all(cam[2] <= 0.6 * overview[2] for cam in cams):
                stops = list(zip(cams, ordered))
        if not stops:
            stops = [(overview, None)]
        move_stop = [min(range(len(stops)), key=lambda s: math.dist(_centre(stops[s][1]), _centre(new))
                         if stops[s][1] else 0.0) for _, new in moves]
        closing = None
        if len(stops) > 1:
            closing = fit(union([box for _, box in stops if box]), ASPECT, pad=260, min_w=MIN_VIEW)
            closing = overview if closing[2] > overview[2] else closing

        # the stops of one step share its time: each extra stop adds half a stop, so a step's
        # length stays bounded by its amount of change, not by how scattered the change is
        share = k * (1 + 0.5 * (len(stops) - 1)) / len(stops)
        fly_s, stop_s, reveal_s = 0.85 * share, 1.25 * share, 1.0 * share
        cam0 = self.cam
        legs, clock = [], 0.15
        for cam, box in stops:
            legs.append((clock, cam, box))
            clock += fly_s + stop_s
        closing_start = clock
        if closing:
            clock += fly_s
        duration = clock + hold

        # --- reveal masks (quarter raster): moves slide as sprites, so they stay out of wipes
        def quarter(box: Box) -> tuple[int, int, int, int]:
            return tuple(int(v / Q) for v in box)  # type: ignore[return-value]

        move_area = Image.new("L", changed.size, 0)
        stop_area = Image.new("L", changed.size, 0)
        for old, new in moves:
            ImageDraw.Draw(move_area).rectangle(quarter(old), fill=255)
            ImageDraw.Draw(move_area).rectangle(quarter(new), fill=255)
        story = ImageChops.subtract(changed, move_area)
        leg_masks = []
        for _, _, box in legs:
            if box is None:
                leg_masks.append(story)
                continue
            ImageDraw.Draw(stop_area).rectangle(quarter(box), fill=255)
            mask = Image.new("L", changed.size, 0)
            mask.paste(story.crop(quarter(box)), quarter(box)[:2])
            leg_masks.append(mask)
        context = ImageChops.subtract(story, stop_area) if legs[0][2] is not None else None
        accent = Image.new("RGB", (CW, CH), ACCENT)
        tint_rgb = Image.new("RGB", (CW, CH), (150, 222, 255))
        bg = Image.new("RGB", (CW, CH), CARD)
        black = Image.new("RGB", (CW, CH))

        def wipe(box: Box | None, progress: float) -> Image.Image:
            x0, _, x1, _ = (v / Q for v in box) if box else (0, 0, changed.width, 0)
            feather = max(20.0, (x1 - x0) * 0.3)
            front = x0 - feather + (x1 - x0 + 2 * feather) * progress
            row = Image.new("L", (changed.width, 1))
            row.putdata([int(255 * clamp((front - x) / feather)) for x in range(changed.width)])
            return row.resize(changed.size, Image.NEAREST)

        def slide(i: int, t: float) -> float:
            start = legs[move_stop[i]][0] + 0.8 * fly_s
            return smooth(span(t, start, start + reveal_s))

        def frame(t: float) -> Image.Image:
            # camera: fly between stops, pull back after several, breathe while the caption holds
            cam = cam0
            for n, (start, target, _) in enumerate(legs):
                if t >= start:
                    origin = cam0 if n == 0 else legs[n - 1][1]
                    cam = fly(origin, target, smooth(span(t, start, start + fly_s)))
            if closing and t >= closing_start:
                cam = fly(legs[-1][1], closing, smooth(span(t, closing_start, closing_start + fly_s)))
            cam = (cam[0], cam[1], cam[2] * (1 - 0.03 * smooth(span(t, clock - 0.2, duration))))
            box = box_of(cam)

            fade = smooth(span(t, 0.15, 0.15 + fly_s))
            revealed = context.point(lambda v: int(v * fade)) if context else Image.new("L", changed.size, 0)
            for n, (start, _, _) in enumerate(legs):
                p = smooth(span(t, start + 0.8 * fly_s, start + 0.8 * fly_s + reveal_s))
                if p >= 1:
                    revealed = ImageChops.lighter(revealed, leg_masks[n])
                elif p > 0:
                    revealed = ImageChops.lighter(revealed, ImageChops.multiply(leg_masks[n], wipe(legs[n][2], p)))
            draw = ImageDraw.Draw(revealed)
            for i, (old, new) in enumerate(moves):
                m = slide(i, t)
                if m > 0:
                    draw.rectangle(quarter(old), fill=255)
                    draw.rectangle(quarter(new), fill=255 if m >= 1 else 0)
            q = tuple(v / Q for v in box)
            revealed_s = crop_view(revealed, q, 0)
            image = Image.composite(sheet.view(box), prev.view(box), revealed_s)

            # tint and glow on new ink, fading back to the sheet's colours
            first = legs[0][0] + 0.8 * fly_s
            heat = smooth(span(t, first, first + 0.4)) * (1 - 0.85 * smooth(span(t, clock - 0.3, duration - 0.2)))
            if heat > 0.01:
                ink_s = ImageChops.multiply(crop_view(new_ink, q, 0), revealed_s)
                image = Image.composite(ImageChops.multiply(image, tint_rgb), image,
                                        ink_s.point(lambda v: int(v * heat)))
                halo = ImageChops.multiply(crop_view(glow_q, q, 0), revealed_s)
                image = ImageChops.screen(image, Image.composite(accent, black,
                                                                 halo.point(lambda v: int(v * 0.55 * heat))))

            # moved objects slide from where they were, trailing their path
            sx, sy = CW / (box[2] - box[0]), CH / (box[3] - box[1])
            trails = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
            trail = ImageDraw.Draw(trails)
            for i, (old, new) in enumerate(moves):
                m = slide(i, t)
                if not 0 < m < 1:
                    continue
                dx, dy = (new[0] - old[0]) * (1 - m), (new[1] - old[1]) * (1 - m)
                at = (new[0] - dx, new[1] - dy, new[2] - dx, new[3] - dy)
                size = (round((at[2] - at[0]) * sx), round((at[3] - at[1]) * sy))
                if size[0] < 2 or size[1] < 2:
                    continue
                sprite = sheet.sprite(new, size)
                alpha = sprite.convert("L").point(lambda v: min(255, max(0, (v - 32) * 4)))
                image.paste(sprite, (round((at[0] - box[0]) * sx), round((at[1] - box[1]) * sy)), alpha)
                a, b = _centre(old), _centre(at)
                trail.line((((a[0] - box[0]) * sx, (a[1] - box[1]) * sy), ((b[0] - box[0]) * sx, (b[1] - box[1]) * sy)),
                           fill=(*ACCENT, int(150 * (1 - m * m))), width=3)

            # spotlight and focus brackets on the current stop
            current = None
            for start, _, tbox in legs:
                if t >= start + 0.5 and tbox is not None:
                    current = (start, tbox)
            out = image.convert("RGBA")
            if current is not None:
                start, tbox = current
                level = smooth(span(t, start + 0.5, start + 0.85)) * (1 - smooth(span(t, duration - 1.0, duration - 0.2)))
                if closing:
                    level *= 1 - smooth(span(t, closing_start, closing_start + 0.4))
                sbox = ((tbox[0] - box[0]) * sx - 30, (tbox[1] - box[1]) * sy - 30,
                        (tbox[2] - box[0]) * sx + 30, (tbox[3] - box[1]) * sy + 30)
                if level > 0.01:
                    spot = Image.new("L", (CW // 4, CH // 4), 0)
                    ImageDraw.Draw(spot).rounded_rectangle(tuple(v / 4 for v in sbox), 10, fill=255)
                    spot = spot.filter(ImageFilter.GaussianBlur(10)).resize((CW, CH), Image.BILINEAR)
                    out = Image.composite(image, Image.blend(image, bg, 0.62 * level), spot).convert("RGBA")
                    layer = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
                    _brackets(ImageDraw.Draw(layer), sbox, level, 1 + 0.12 * (1 - ease_out(span(t, start + 0.5, start + 0.95))))
                    out.alpha_composite(layer)
            out.alpha_composite(trails)
            return out

        if self.prev is not None and self.prev is not sheet:
            self.prev.release()
        self.prev, self.prev_content = sheet, content
        self.cam = closing or legs[-1][1]
        return duration, frame


__all__ = ["Sheet", "SchematicStory", "darken", "box_of", "ASPECT"]
