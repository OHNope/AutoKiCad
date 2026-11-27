"""Schematic steps of a demo video, played out object by object on a dark sheet.

KiCad renders the sheet; the video never cuts or blends regions of that picture.  Each step is
built from whole layers that KiCad renders separately (``SheetLayers``): a base (the new sheet
without the objects this step animates), what was removed, what each camera stop adds or
changes, and each group of moved objects.  Every effect -- fade, wipe, tint, glow, slide --
applies to a whole layer, so no fragment of a neighbour can leak into a shot.  A step's first
and last frames, composed from its layers, must match KiCad's own render of the old and the new
sheet; a step that does not is refused instead of rendered.

The camera works from the step's semantic diff (``demo_sch_model``).  Every change -- an object
that appears, changes or leaves, and a move over both its ends -- belongs to exactly one camera
stop (up to three, nearest first), and a stop's brackets frame all the ink it animates, as KiCad
rendered it: nothing changes outside the brackets of the stop on screen.  When the stops cannot
be close-ups, the step plays on one overview without brackets.  At a stop, what leaves fades,
moved objects slide from their old place and what arrives sweeps in; after several stops the
camera pulls back to all of them for the caption.  It frames what is drawn, never the sheet.
All lengths are output pixels unless named in millimetres.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from ..core.errors import KicadAutoError
from ..core.media import magick
from . import demo_canvas as cv
from .demo_canvas import (
    ACCENT,
    CARD,
    Cam,
    clamp,
    ease_out,
    fit,
    fly,
    pace,
    smooth,
    span,
    u,
)
from .demo_sch_model import Item, SheetDiff

Image.MAX_IMAGE_PIXELS = None  # sheet rasters are our own renders, often past Pillow's bomb guard

Box = tuple[float, float, float, float]
ASPECT = 1728 / 810           # the card's shape, at every resolution
MIN_VIEW_MM = 200.0            # narrowest view
STOP_PAD_MM = 20.0             # air around a stop
JOIN_MM = 12.0                 # changes closer than this share one camera stop
MAX_STOPS = 3                  # camera stops in one step
SCH_PACE_MID = 60              # changed objects at which a step is played halfway to the slowest
MISMATCH_LIMIT = 0.004         # share of a step's end frames allowed to differ from KiCad's render


def darken(light: Path, dark: Path, opaque: bool = True) -> Path:
    """A KiCad raster in a dark theme: lightness inverted, hue kept; an opaque sheet's paper
    becomes the card, a transparent layer keeps its alpha."""
    if not dark.exists():
        dark.parent.mkdir(parents=True, exist_ok=True)
        args: list[str | Path] = [light, "-colorspace", "HSL", "-channel", "B", "-negate", "+channel",
                                  "-colorspace", "sRGB"]
        if opaque:
            args += ["(", "+clone", "-fill", f"rgb{CARD}", "-colorize", "100", ")",
                     "-compose", "lighten", "-composite"]
        magick([*args, dark])
    return dark


class Sheet:
    """A whole dark sheet raster, with a pyramid for camera crops and a quarter-size copy."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.levels: dict[int, Image.Image] = {}
        self._load()
        self.size = self.levels[1].size
        self.quarter = self.levels[4].copy()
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
        level = 4 if width / 4 >= cv.CW * 0.95 else 2 if width / 2 >= cv.CW * 0.95 else 1
        return crop_view(self.levels[level], tuple(v / level for v in box), CARD)


@dataclass
class Layer:
    """Objects KiCad rendered on their own: a transparent raster at ``(x, y)`` on the sheet."""

    path: Path | None
    x: int
    y: int
    _image: Image.Image | None = field(default=None, repr=False)

    @property
    def image(self) -> Image.Image:
        if self._image is None:
            self._image = (Image.open(self.path).convert("RGBA") if self.path
                           else Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
        return self._image

    @property
    def box(self) -> Box:
        w, h = self.image.size
        return self.x, self.y, self.x + w, self.y + h


class SheetLayers(Protocol):
    def sheet(self, frame: dict) -> Sheet: ...
    def base(self, frame: dict, drop: frozenset[str]) -> Sheet: ...
    def objects_many(self, requests: list[tuple[dict, frozenset[str]]]) -> list[Layer]: ...


def crop_view(image: Image.Image, box: Box, fill: int | tuple[int, int, int]) -> Image.Image:
    """``box`` of ``image`` scaled to the card; whatever lies outside the image is ``fill``."""
    x0, y0, x1, y1 = box
    if x0 >= 0 and y0 >= 0 and x1 <= image.width and y1 <= image.height:
        return image.resize((cv.CW, cv.CH), Image.BILINEAR, box=box)
    out = Image.new(image.mode, (cv.CW, cv.CH), fill)
    ix0, iy0, ix1, iy1 = max(0.0, x0), max(0.0, y0), min(float(image.width), x1), min(float(image.height), y1)
    if ix1 > ix0 and iy1 > iy0:
        sx, sy = cv.CW / (x1 - x0), cv.CH / (y1 - y0)
        part = image.resize((max(1, round((ix1 - ix0) * sx)), max(1, round((iy1 - iy0) * sy))),
                            Image.BILINEAR, box=(ix0, iy0, ix1, iy1))
        out.paste(part, (round((ix0 - x0) * sx), round((iy0 - y0) * sy)))
    return out


def place(out: Image.Image, layer: Image.Image, at: Box, view: Box, alpha: float = 1.0,
          mask: Callable[[Image.Image], Image.Image] | None = None) -> None:
    """Paint ``layer`` (an RGBA raster covering sheet box ``at``) into the card showing ``view``."""
    if alpha <= 0.003:
        return
    sx, sy = cv.CW / (view[2] - view[0]), cv.CH / (view[3] - view[1])
    left, top = (at[0] - view[0]) * sx, (at[1] - view[1]) * sy
    right, bottom = (at[2] - view[0]) * sx, (at[3] - view[1]) * sy
    cl, ct, cr, cb = max(0.0, left), max(0.0, top), min(float(cv.CW), right), min(float(cv.CH), bottom)
    if cr - cl < 1 or cb - ct < 1:
        return
    kx, ky = layer.width / (right - left), layer.height / (bottom - top)
    src = ((cl - left) * kx, (ct - top) * ky, (cr - left) * kx, (cb - top) * ky)
    part = layer.resize((max(1, round(cr - cl)), max(1, round(cb - ct))), Image.BILINEAR, box=src)
    if mask is not None:
        part = mask(part, left - cl, right - left)
    if alpha < 1:
        part.putalpha(part.getchannel("A").point(lambda v: int(v * alpha)))
    out.alpha_composite(part, (round(cl), round(ct)))


def box_of(cam: Cam) -> Box:
    cx, cy, w = cam
    h = w / ASPECT
    return cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2


def union(boxes: list[Box]) -> Box:
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _centre(box: Box) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _group(boxes: list[Box], gap: float, limit: int) -> list[list[int]]:
    """The indices of ``boxes`` in at most ``limit`` groups, every box in exactly one.

    Boxes closer than ``gap`` share a group; then the two groups that together need the
    narrowest camera join, until ``limit`` remain.  No box is left out: a change outside every
    group would play outside the brackets.
    """
    def near(a: Box, b: Box) -> bool:
        return a[0] - gap <= b[2] and b[0] - gap <= a[2] and a[1] - gap <= b[3] and b[1] - gap <= a[3]

    groups = [([i], box) for i, box in enumerate(boxes)]
    joined = True
    while joined:
        joined = False
        out: list[tuple[list[int], Box]] = []
        for members, box in groups:
            for k, (others, other) in enumerate(out):
                if near(box, other):
                    out[k], joined = (others + members, union([other, box])), True
                    break
            else:
                out.append((members, box))
        groups = out
    while len(groups) > limit:
        a, b = min(((a, b) for a in range(len(groups)) for b in range(a + 1, len(groups))),
                   key=lambda p: fit(union([groups[p[0]][1], groups[p[1]][1]]), ASPECT)[2])
        groups[a] = (groups[a][0] + groups[b][0], union([groups[a][1], groups[b][1]]))
        del groups[b]
    return [members for members, _ in groups]


def _brackets(draw: ImageDraw.ImageDraw, box: Box, alpha: float, grow: float) -> None:
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    x0, x1 = cx + (x0 - cx) * grow, cx + (x1 - cx) * grow
    y0, y1 = cy + (y0 - cy) * grow, cy + (y1 - cy) * grow
    arm = min(u(46), (x1 - x0) / 4, (y1 - y0) / 4)
    color = (*ACCENT, int(255 * alpha))
    for (px, py, sx, sy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
        draw.line(((px, py + sy * arm), (px, py), (px + sx * arm, py)), fill=color, width=u(4), joint="curve")


def _halo(layer: Image.Image) -> Image.Image:
    """An accent glow around a layer's ink, the size of the layer (blurred small for speed)."""
    small = layer.getchannel("A").resize((max(1, layer.width // 4), max(1, layer.height // 4)), Image.BILINEAR)
    halo = Image.new("RGBA", small.size, (*ACCENT, 255))
    halo.putalpha(small.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(3)))
    return halo.resize(layer.size, Image.BILINEAR)


def _tinted(layer: Image.Image) -> Image.Image:
    out = ImageChops.multiply(layer.convert("RGB"), Image.new("RGB", layer.size, (150, 222, 255))).convert("RGBA")
    out.putalpha(layer.getchannel("A"))
    return out


def _sweep(progress: float) -> Callable[[Image.Image, float, float], Image.Image]:
    """A left-to-right reveal across a whole layer (``offset``/``width``: the layer on the card)."""
    def mask(part: Image.Image, offset: float, width: float) -> Image.Image:
        if progress >= 1:
            return part
        feather = max(1.0, width * 0.3)
        front = -feather + (width + 2 * feather) * progress + offset
        row = Image.new("L", (part.width, 1))
        row.putdata([int(255 * clamp((front - x) / feather)) for x in range(part.width)])
        part.putalpha(ImageChops.multiply(part.getchannel("A"), row.resize(part.size, Image.NEAREST)))
        return part
    return mask


def _compose_quarter(base: Sheet, layers: list[tuple[Layer, float, float]]) -> Image.Image:
    """Base and layers (each at an offset) at a quarter of the sheet's size, as gray."""
    out = base.quarter.convert("RGBA")
    for layer, dx, dy in layers:
        image = layer.image
        small = image.resize((max(1, round(image.width / 4)), max(1, round(image.height / 4))), Image.BOX)
        out.alpha_composite(small, (round((layer.x + dx) / 4), round((layer.y + dy) / 4)))
    return out.convert("L")


def _mismatch(composed: Image.Image, truth: Image.Image) -> float:
    """Share of the inked pixels of ``truth`` that ``composed`` gets visibly wrong.

    A composed pixel counts as right when it lies within the range of its 3x3 neighbourhood in
    ``truth``: sub-pixel offsets (a moved layer, resampling) pass, a missing or extra object
    does not.
    """
    gray = truth.convert("L")
    over = ImageChops.subtract(composed, gray.filter(ImageFilter.MaxFilter(3)))
    under = ImageChops.subtract(gray.filter(ImageFilter.MinFilter(3)), composed)
    differs = ImageChops.lighter(over, under).point(lambda v: 255 if v > 48 else 0)
    ink = gray.point(lambda v: 255 if v > 40 else 0).histogram()[255] or 1
    return differs.histogram()[255] / ink


@dataclass
class _Stop:
    cam: Cam
    box: Box | None                  # what the brackets frame; None for the overview
    arrive: list[Item] = field(default_factory=list)
    leave: list[str] = field(default_factory=list)
    moves: list[int] = field(default_factory=list)
    layers: list[Layer] = field(default_factory=list)                     # what arrives
    glow: list[tuple[Image.Image, Image.Image]] = field(default_factory=list)  # (halo, tinted)
    outgoing: list[Layer] = field(default_factory=list)                   # what leaves


class SchematicStory:
    """The schematic view carried across consecutive schematic steps."""

    def __init__(self, layers: SheetLayers, first: dict, page: Box,
                 to_px: Callable[[Box], Box], px_per_mm: float) -> None:
        self.layers = layers
        self.prev = first
        self.prev_content: Box | None = None
        self.to_px = to_px
        self.px_per_mm = px_per_mm
        self.cam: Cam = fit(page, ASPECT)

    def step(self, frame: dict, evidence: SheetDiff, content: Box | None, page: Box, zoom: bool,
             hold: float) -> tuple[float, Callable[[float], Image.Image]]:
        mm = self.px_per_mm
        k = pace(evidence.amount, SCH_PACE_MID)
        shown = [box for box in (content, self.prev_content) if box]
        overview = (fit(union(shown), ASPECT, pad=0.05 * (union(shown)[2] - union(shown)[0]),
                        min_w=MIN_VIEW_MM * mm) if shown else fit(page, ASPECT))

        def close_up(box: Box) -> Cam:
            return fit(box, ASPECT, pad=STOP_PAD_MM * mm, min_w=MIN_VIEW_MM * mm)

        # --- every change, where it plays: what arrives (a changed object also leaves its old
        # drawing), what leaves, and a move over both its ends; each belongs to one stop
        moves = [(self.to_px(m.old), self.to_px(m.new), m) for m in evidence.moves]
        changes: list[tuple[Box, Item | None, tuple[str, ...], int | None]] = (
            [(self.to_px(i.box), i, (), None) for i in evidence.added]
            + [(self.to_px(i.box), i, (i.uuid,), None) for i in evidence.changed]
            + [(self.to_px(i.box), None, (i.uuid,), None) for i in evidence.removed]
            + [(union([old, new]), None, (), n) for n, (old, new, _) in enumerate(moves)])
        groups = (_group([change[0] for change in changes], JOIN_MM * mm, MAX_STOPS) if zoom
                  else [list(range(len(changes)))])
        pending = [(union([changes[i][0] for i in members]), members) for members in groups if members]
        stops: list[_Stop] = []
        here = self.cam[:2]
        while pending:                              # nearest first
            box, members = pending.pop(min(range(len(pending)),
                                           key=lambda p: math.dist(here, _centre(pending[p][0]))))
            stop = _Stop(close_up(box), box)
            for i in members:
                _, item, leave, move = changes[i]
                if item is not None:
                    stop.arrive.append(item)
                stop.leave.extend(leave)
                if move is not None:
                    stop.moves.append(move)
            stops.append(stop)
            here = _centre(box)
        if not stops:
            stops = [_Stop(overview, None)]

        # --- layers, all rendered by KiCad
        moved = frozenset(x for m in evidence.moves for x in m.uuids)
        outgoing_ids = frozenset(i.uuid for i in evidence.removed + evidence.changed)
        # each end has its own base: the old sheet without what leaves or moves, the new sheet
        # without what arrives or moves; they differ only where the sheet itself changed
        # (paper, title block), which then cross-fades while the camera travels
        base = self.layers.base(frame, frozenset(i.uuid for s in stops for i in s.arrive) | moved)
        base_from: Sheet | None = self.layers.base(self.prev, outgoing_ids | moved)
        if _mismatch(base_from.quarter.convert("L"), base.quarter) == 0.0:
            base_from = None
        leaving = [stop for stop in stops if stop.leave]
        arriving = [stop for stop in stops if stop.arrive]
        rendered = iter(self.layers.objects_many(
            [(self.prev, frozenset(stop.leave)) for stop in leaving]
            + [(frame, frozenset(i.uuid for i in stop.arrive)) for stop in arriving]
            + [(frame, frozenset(m.uuids)) for _, _, m in moves]))
        for stop in leaving:
            stop.outgoing.append(next(rendered))
        for stop in arriving:
            stop.layers.append(next(rendered))
        movers = [next(rendered) for _ in moves]
        offsets = [(-m.dx * mm, -m.dy * mm) for _, _, m in moves]     # exact, not from boxes

        # --- the brackets frame the ink, not the model's extents: grow each stop to all it
        # animates (a moved layer at both ends); stops too wide for a close-up become one overview
        for stop in stops:
            ink = [layer.box for layer in stop.outgoing + stop.layers if layer.path]
            for n in stop.moves:
                if movers[n].path:
                    x0, y0, x1, y1 = movers[n].box
                    dx, dy = offsets[n]
                    ink += [movers[n].box, (x0 + dx, y0 + dy, x1 + dx, y1 + dy)]
            if stop.box is not None and ink:
                stop.box = union([stop.box, *ink])
                stop.cam = close_up(stop.box)
        if not zoom or any(stop.cam[2] > 0.6 * overview[2] for stop in stops):
            whole = _Stop(overview, None)
            for stop in stops:
                whole.arrive += stop.arrive
                whole.layers += stop.layers
                whole.outgoing += stop.outgoing
                whole.moves += stop.moves
            stops = [whole]
        move_stop = [0] * len(moves)
        for n, stop in enumerate(stops):
            stop.glow = [(_halo(layer.image), _tinted(layer.image)) for layer in stop.layers]
            for m in stop.moves:
                move_stop[m] = n
        closing = None
        if len(stops) > 1:
            closing = close_up(union([stop.box for stop in stops if stop.box]))
            closing = overview if closing[2] > overview[2] else closing

        # --- the layers must add up to KiCad's own render of both ends of the step
        before = _compose_quarter(base_from or base, [(layer, 0.0, 0.0) for stop in stops for layer in stop.outgoing]
                                  + [(layer, dx, dy) for layer, (dx, dy) in zip(movers, offsets)])
        after = _compose_quarter(base, [(layer, 0.0, 0.0) for stop in stops for layer in stop.layers]
                                 + [(layer, 0.0, 0.0) for layer in movers])
        for phase, composed, truth in (("start", before, self.layers.sheet(self.prev).quarter),
                                       ("end", after, self.layers.sheet(frame).quarter)):
            mismatch = _mismatch(composed, truth)
            if mismatch > MISMATCH_LIMIT:
                raise KicadAutoError("demo_layers_mismatch",
                                     "a schematic step's layers do not add up to KiCad's render of the sheet",
                                     frame=frame["name"], phase=phase, mismatch=round(mismatch, 4))
        base.release()
        if base_from is not None:
            base_from.release()

        # the stops of one step share its time: each extra stop adds half a stop, so a step's
        # length stays bounded by its amount of change, not by how scattered the change is
        share = k * (1 + 0.5 * (len(stops) - 1)) / len(stops)
        fly_s, stop_s, reveal_s = 0.85 * share, 1.25 * share, 1.0 * share
        cam0 = self.cam
        starts, clock = [], 0.15
        for _ in stops:
            starts.append(clock)
            clock += fly_s + stop_s
        closing_start = clock
        if closing:
            clock += fly_s
        duration = clock + hold
        bg = Image.new("RGBA", (cv.CW, cv.CH), (*CARD, 255))

        def reveal(n: int, t: float) -> float:
            return smooth(span(t, starts[n] + 0.8 * fly_s, starts[n] + 0.8 * fly_s + reveal_s))

        def leave(n: int, t: float) -> float:
            """What leaves at stop ``n`` fades as the camera arrives, before the sweep."""
            return 1 - smooth(span(t, starts[n] + 0.5 * fly_s, starts[n] + 0.8 * fly_s + 0.3 * reveal_s))

        def frame_at(t: float) -> Image.Image:
            # camera: fly between stops, pull back after several, breathe while the caption holds
            cam = cam0
            for n, start in enumerate(starts):
                if t >= start:
                    cam = fly(cam0 if n == 0 else stops[n - 1].cam, stops[n].cam,
                              smooth(span(t, start, start + fly_s)))
            if closing and t >= closing_start:
                cam = fly(stops[-1].cam, closing, smooth(span(t, closing_start, closing_start + fly_s)))
            cam = (cam[0], cam[1], cam[2] * (1 - 0.03 * smooth(span(t, clock - 0.2, duration))))
            view = box_of(cam)
            sx, sy = cv.CW / (view[2] - view[0]), cv.CH / (view[3] - view[1])
            out = base.view(view).convert("RGBA")
            if base_from is not None:
                settle = smooth(span(t, 0.15, 0.15 + fly_s))
                if settle < 1:
                    out = Image.blend(base_from.view(view).convert("RGBA"), out, settle)

            # what leaves fades at its stop
            for n, stop in enumerate(stops):
                for layer in stop.outgoing:
                    place(out, layer.image, layer.box, view, leave(n, t))

            # moved objects slide from where they were, trailing their path
            overlay = Image.new("RGBA", (cv.CW, cv.CH), (0, 0, 0, 0))
            trails = ImageDraw.Draw(overlay)
            for layer, (dx, dy), n in zip(movers, offsets, move_stop):
                m = reveal(n, t)
                at = (layer.x + dx * (1 - m), layer.y + dy * (1 - m),
                      layer.box[2] + dx * (1 - m), layer.box[3] + dy * (1 - m))
                place(out, layer.image, at, view)
                if 0 < m < 1:
                    a = _centre((layer.x + dx, layer.y + dy, layer.box[2] + dx, layer.box[3] + dy))
                    b = _centre(at)
                    trails.line((((a[0] - view[0]) * sx, (a[1] - view[1]) * sy),
                                 ((b[0] - view[0]) * sx, (b[1] - view[1]) * sy)),
                                fill=(*ACCENT, int(150 * (1 - m * m))), width=u(3))

            # what each stop adds sweeps in tinted and glowing, then settles to the sheet's colours
            first = starts[0] + 0.8 * fly_s
            heat = smooth(span(t, first, first + 0.4)) * (1 - 0.85 * smooth(span(t, clock - 0.3, duration - 0.2)))
            for n, stop in enumerate(stops):
                p = reveal(n, t)
                if p <= 0:
                    continue
                sweep = _sweep(p)
                for layer, (halo, tinted) in zip(stop.layers, stop.glow):
                    if heat > 0.01:
                        place(out, halo, layer.box, view, 0.55 * heat, sweep)
                    place(out, layer.image, layer.box, view, 1.0, sweep)
                    if heat > 0.01:
                        place(out, tinted, layer.box, view, heat, sweep)

            # spotlight and focus brackets on the current stop
            current = None
            for n, stop in enumerate(stops):
                if t >= starts[n] + 0.5 and stop.box is not None:
                    current = (starts[n], stop.box)
            if current is not None:
                start, focus_box = current
                level = smooth(span(t, start + 0.5, start + 0.85)) * (1 - smooth(span(t, duration - 1.0, duration - 0.2)))
                if closing:
                    level *= 1 - smooth(span(t, closing_start, closing_start + 0.4))
                pad = STOP_PAD_MM * mm * 0.5
                sbox = ((focus_box[0] - pad - view[0]) * sx, (focus_box[1] - pad - view[1]) * sy,
                        (focus_box[2] + pad - view[0]) * sx, (focus_box[3] + pad - view[1]) * sy)
                if level > 0.01:
                    spot = Image.new("L", (cv.CW // 8, cv.CH // 8), 0)
                    ImageDraw.Draw(spot).rounded_rectangle(tuple(v / 8 for v in sbox), 6, fill=255)
                    spot = spot.filter(ImageFilter.GaussianBlur(5)).resize((cv.CW, cv.CH), Image.BILINEAR)
                    out = Image.composite(out, Image.blend(out, bg, 0.62 * level), spot)
                    _brackets(ImageDraw.Draw(overlay), sbox, level,
                              1 + 0.12 * (1 - ease_out(span(t, start + 0.5, start + 0.95))))
            out.alpha_composite(overlay)
            return out

        self.prev, self.prev_content = frame, content
        self.cam = closing or stops[-1].cam
        return duration, frame_at


__all__ = ["Sheet", "Layer", "SheetLayers", "SchematicStory", "darken", "box_of", "ASPECT"]
