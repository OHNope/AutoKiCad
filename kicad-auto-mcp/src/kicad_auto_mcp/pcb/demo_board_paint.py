"""Painter for the board view of demo videos: the board drawn from its geometry at a camera,
with a dimmable base and a glowing highlight layer, plus the board's palette.
"""

from __future__ import annotations

import math
from typing import Callable

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from .demo_board_model import BoardState, Pad, Pose, Pt, Track, Via, Zone, rotate
from . import demo_canvas as cv
from .demo_canvas import (
    CARD,
    MUTED,
    Cam,
    clamp,
    font,
    glow,
    span,
    u,
    with_alpha,
)

# drawing px per design px: at 1080p a vertex or line width lands on a third of an output px, fine
# enough not to shimmer while the camera moves (a quarter costs twice as much per frame); 4K stays at 2
DRAW_PX = 3
BOARD = (15, 32, 29)
EDGE = (226, 204, 128)
PAD = (218, 182, 96)
VIA = (196, 203, 212)
HOLE = (9, 12, 16)
COURTYARD = (58, 76, 90)
REF = (128, 142, 156)
RATS = (176, 196, 216)
RED = (255, 92, 92)
LAYER = {"F.Cu": (216, 96, 72), "B.Cu": (74, 138, 216), "In1.Cu": (96, 206, 140),
         "In2.Cu": (164, 112, 226)}
EXTRA = [(96, 200, 150), (230, 120, 170), (120, 210, 220), (200, 200, 110)]


def layer_color(layer: str, copper: list[str]) -> tuple[int, int, int]:
    if layer in LAYER:
        return LAYER[layer]
    return EXTRA[copper.index(layer) % len(EXTRA)] if layer in copper else MUTED


def short_net(net: str) -> str:
    return net.lstrip("/")


def pad_outline(pad: Pad, x: float, y: float, rot: float, grow: float = 0.0) -> list[Pt]:
    sx, sy = pad.size[0] / 2 + grow, pad.size[1] / 2 + grow
    if pad.shape == "circle" or (pad.shape == "oval" and abs(sx - sy) < 1e-6):
        local = [(sx * math.cos(a), sy * math.sin(a)) for a in (k * math.pi / 12 for k in range(24))]
    elif pad.shape == "oval":
        r = min(sx, sy)
        cx, cy = (sx - r, 0.0) if sx > sy else (0.0, sy - r)
        local = [(cx + r * math.cos(a), cy + r * math.sin(a)) for a in (k * math.pi / 10 - math.pi / 2 for k in range(11))]
        local += [(-cx + r * math.cos(a), -cy + r * math.sin(a)) for a in (k * math.pi / 10 + math.pi / 2 for k in range(11))]
    else:
        r = min(sx, sy) * (pad.rratio * 2 if pad.shape == "roundrect" else 0.0)
        if r <= 1e-6:
            local = [(-sx, -sy), (sx, -sy), (sx, sy), (-sx, sy)]
        else:
            local = []
            for (cx, cy), a0 in (((sx - r, -sy + r), -90), ((sx - r, sy - r), 0), ((-sx + r, sy - r), 90),
                                 ((-sx + r, -sy + r), 180)):
                local += [(cx + r * math.cos(math.radians(a0 + 30 * k)), cy + r * math.sin(math.radians(a0 + 30 * k)))
                          for k in range(4)]
    return [(x + dx, y + dy) for dx, dy in (rotate(px, py, rot) for px, py in local)]


# ------------------------------------------------------------------ painter

class BoardCanvas:
    """One frame of the board: an opaque base layer (dimmable) and a highlight layer that glows.

    The base is RGB so translucent shapes blend as they are drawn; the highlight layer is drawn
    opaque and faded as a whole after the downsample (``hi_alpha``).
    """

    def __init__(self, cam: Cam, size: tuple[int, int] | None = None) -> None:
        size = size or (cv.CW, cv.CH)
        cx, cy, cw = cam
        ch = cw * size[1] / size[0]
        self.ss = max(2, DRAW_PX // cv.U)           # supersampling of the vector drawing
        self.s = size[0] * self.ss / cw
        self.ox, self.oy = cx - cw / 2, cy - ch / 2
        self.size = (size[0] * self.ss, size[1] * self.ss)
        self.base = Image.new("RGB", self.size, CARD)
        self.hi = Image.new("RGBA", self.size, (0, 0, 0, 0))
        self.hi_alpha = 1.0
        self._base = ImageDraw.Draw(self.base, "RGBA")
        self._hi = ImageDraw.Draw(self.hi)

    def p(self, point: Pt) -> tuple[float, float]:
        return (point[0] - self.ox) * self.s, (point[1] - self.oy) * self.s

    def mm(self, value: float) -> float:
        return value * self.s

    def draw(self, hi: bool) -> ImageDraw.ImageDraw:
        return self._hi if hi else self._base

    # -- primitives

    def board(self, outline: list[tuple[Pt, ...]], progress: float = 1.0) -> None:
        if not outline:
            return
        fill = span(progress, 0.7, 1.0)
        if fill > 0:
            self._base.polygon([self.p(q) for q in outline[0]], fill=(*BOARD, int(255 * fill)))
            for cut in outline[1:]:
                self._base.polygon([self.p(q) for q in cut], fill=(*CARD, 255))
        width = max(u(1) * self.ss, int(self.mm(0.25)))
        for poly in outline:
            points = [self.p(q) for q in (*poly, poly[0])]
            if progress >= 1:
                self._base.line(points, fill=(*EDGE, 255), width=width, joint="curve")
                continue
            lengths = [math.dist(a, b) for a, b in zip(points, points[1:])]
            left = sum(lengths) * progress
            path = [points[0]]
            for (a, b), length in zip(zip(points, points[1:]), lengths):
                if left <= 0:
                    break
                frac = min(1.0, left / length) if length else 1.0
                path.append((a[0] + (b[0] - a[0]) * frac, a[1] + (b[1] - a[1]) * frac))
                left -= length
            if len(path) > 1:
                self._hi.line(path, fill=(*EDGE, 255), width=width, joint="curve")
                self.dot(path[-1], width * 2.2, (255, 244, 200), hi=True)

    def zones(self, zones: list[Zone], copper: list[str], alpha: Callable[[Zone], float],
              wipe: Callable[[Zone], float] | None = None) -> None:
        for zone in zones:
            a = alpha(zone)
            progress = 1.0 if wipe is None else wipe(zone)
            if a <= 0.003 or progress <= 0:
                continue
            color = layer_color(zone.layer, copper)
            if progress >= 1:
                for poly in zone.polygons:
                    if len(poly) > 2:
                        self._base.polygon([self.p(q) for q in poly], fill=(*color, int(255 * a)))
                continue
            mask = Image.new("L", self.size, 0)
            draw = ImageDraw.Draw(mask)
            for poly in zone.polygons:
                if len(poly) > 2:
                    draw.polygon([self.p(q) for q in poly], fill=int(255 * a))
            mask = ImageChops.multiply(mask, self._wipe(zone, progress))
            self.base.paste(color, (0, 0, *self.size), mask)
            # the sweeping front glows
            front = self._front(zone, progress)
            self._hi.line(((front, 0), (front, self.size[1])), fill=(*color, 90), width=u(3) * self.ss)

    def _span_x(self, zone: Zone) -> tuple[float, float, float]:
        xs = [self.p(q)[0] for poly in zone.polygons for q in poly]
        x0, x1 = min(xs), max(xs)
        return x0, x1, max(float(u(20) * self.ss), (x1 - x0) * 0.18)

    def _front(self, zone: Zone, progress: float) -> float:
        x0, x1, feather = self._span_x(zone)
        return x0 - feather + (x1 - x0 + 2 * feather) * progress

    def _wipe(self, zone: Zone, progress: float) -> Image.Image:
        _, _, feather = self._span_x(zone)
        front = self._front(zone, progress)
        row = Image.new("L", (self.size[0], 1))
        row.putdata([int(255 * clamp((front - x) / feather)) for x in range(self.size[0])])
        return row.resize(self.size, Image.NEAREST)

    def tracks(self, items: list[tuple[Track, float]], copper: list[str], *, hi: bool = False,
               color: tuple[int, int, int] | None = None, grow: float = 0.0) -> None:
        draw = self.draw(hi)
        for track, frac in items:
            if frac <= 0:
                continue
            a = self.p(track.a)
            b = self.p((track.a[0] + (track.b[0] - track.a[0]) * frac, track.a[1] + (track.b[1] - track.a[1]) * frac))
            width = max(float(u(1) * self.ss), self.mm(track.width + grow))
            fill = (*(color or layer_color(track.layer, copper)), 255)
            draw.line((a, b), fill=fill, width=int(round(width)))
            for end in (a, b):
                draw.ellipse((end[0] - width / 2, end[1] - width / 2, end[0] + width / 2, end[1] + width / 2), fill=fill)

    def pads(self, state: BoardState, pads: list[Pad], poses: dict[str, Pose] | None, *,
             hi: bool = False, color: tuple[int, int, int] = PAD, grow: float = 0.0,
             scale: dict[str, float] | None = None, holes: bool = True) -> None:
        draw = self.draw(hi)
        for pad in pads:
            k = 1.0 if scale is None else scale.get(pad.ref, 1.0)
            if k <= 0.01:
                continue
            x, y, rot = state.pad_at(pad, poses)
            if k != 1.0:
                fx, fy, _ = state.pose(pad.ref, poses)
                x, y = fx + (x - fx) * k, fy + (y - fy) * k
            outline = pad_outline(pad, x, y, rot, grow)
            if k != 1.0:
                outline = [(x + (px - x) * k, y + (py - y) * k) for px, py in outline]
            draw.polygon([self.p(q) for q in outline], fill=(*color, 255))
            if holes and pad.drill:
                r = self.mm(pad.drill / 2 * k)
                cx, cy = self.p((x, y))
                draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*HOLE, 255))

    def vias(self, items: list[tuple[Via, float]], *, hi: bool = False,
             color: tuple[int, int, int] = VIA) -> None:
        draw = self.draw(hi)
        for via, k in items:
            if k <= 0.01:
                continue
            cx, cy = self.p((via.x, via.y))
            r, d = max(float(u(1) * self.ss), self.mm(via.size / 2 * k)), self.mm(via.drill / 2 * k)
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*color, 255))
            if not hi and d > 0.8:
                draw.ellipse((cx - d, cy - d, cx + d, cy + d), fill=(*HOLE, 255))

    def courtyards(self, state: BoardState, poses: dict[str, Pose] | None,
                   scale: dict[str, float] | None = None) -> None:
        width = max(1, int(self.mm(0.05)))
        for ref, fp in state.footprints.items():
            k = 1.0 if scale is None else scale.get(ref, 1.0)
            if k <= 0.01:
                continue
            x, y, rot = state.pose(ref, poses)
            for poly in fp.courtyard:
                points = [self.p((x + dx * k, y + dy * k)) for dx, dy in (rotate(px, py, rot) for px, py in poly)]
                self._base.line([*points, points[0]], fill=(*COURTYARD, 255), width=width)
            box = state.footprint_box(ref, (x, y, rot))
            size = min(box[2] - box[0], box[3] - box[1]) * self.s * 0.32 * k
            if size >= u(9) * self.ss:
                face = font(int(min(size, u(24) * self.ss)), "bold")
                self._base.text(self.p((x, y)), ref, font=face, fill=(*REF, 190), anchor="mm")

    def lines(self, segments: list[tuple[Pt, Pt]], color: tuple[int, int, int], alpha: float, *,
              hi: bool = False, width: float = 1.6, dash: float = 0.0) -> None:
        if alpha <= 0.003 or not segments:
            return
        draw = self.draw(hi)
        fill = (*color, int(255 * clamp(alpha)))
        px = max(1, int(u(width) * self.ss))
        for a, b in segments:
            pa, pb = self.p(a), self.p(b)
            if dash <= 0:
                draw.line((pa, pb), fill=fill, width=px)
                continue
            n = max(1, int(math.dist(pa, pb) / (dash * self.ss)))
            for k in range(0, n, 2):
                u0, u1 = k / n, min(1.0, (k + 1) / n)
                draw.line(((pa[0] + (pb[0] - pa[0]) * u0, pa[1] + (pb[1] - pa[1]) * u0),
                           (pa[0] + (pb[0] - pa[0]) * u1, pa[1] + (pb[1] - pa[1]) * u1)), fill=fill, width=px)

    def ring(self, point: Pt, radius_px: float, color: tuple[int, int, int], alpha: float) -> None:
        if alpha <= 0.01:
            return
        cx, cy = self.p(point)
        r = u(radius_px) * self.ss
        self._hi.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*color, int(255 * alpha)), width=u(2) * self.ss)

    def dot(self, point: tuple[float, float], radius: float, color: tuple[int, int, int], *, hi: bool) -> None:
        cx, cy = point
        self.draw(hi).ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(*color, 255))

    def finish(self, dim: float = 0.0, halo: float = 1.0) -> Image.Image:
        base = self.base.reduce(self.ss)
        if dim > 0:
            base = Image.blend(base, Image.new("RGB", base.size, CARD), 0.66 * clamp(dim))
        base = base.convert("RGBA")
        hi = with_alpha(self.hi.reduce(self.ss), self.hi_alpha)
        if halo > 0:
            base.alpha_composite(glow(hi, 14, 1.8 * halo))
        base.alpha_composite(hi)
        return base


def trim(image: Image.Image, margin: int = 24) -> Image.Image:
    """Crop a KiCad render to the board: its backdrop is a weakly saturated blue-grey gradient."""
    hue, saturation, _ = image.convert("RGB").convert("HSV").split()
    off_hue = hue.point(lambda v: 0 if 155 <= v <= 185 else 255)
    weak = saturation.point(lambda v: 0 if v < 60 else 255)
    box = ImageChops.lighter(off_hue, weak).filter(ImageFilter.MedianFilter(5)).getbbox()
    if not box:
        return image
    x0, y0, x1, y1 = box
    return image.crop((max(0, x0 - margin), max(0, y0 - margin), min(image.width, x1 + margin),
                       min(image.height, y1 + margin)))


__all__ = ["BOARD", "EDGE", "PAD", "VIA", "HOLE", "RED", "RATS", "BoardCanvas", "layer_color",
           "pad_outline", "short_net", "trim"]
