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
stop, and a stop's brackets frame all the ink it animates, as KiCad rendered it: nothing changes
outside the brackets of the stop on screen.  A step takes as few stops as can all be close-ups
(up to five, nearest first); when none can, it plays on one overview without brackets.  At a
stop, what leaves fades, moved objects slide from their old place and what arrives sweeps in;
after several stops the camera pulls back to all of them for the caption.  It frames what is
drawn, never the sheet.  The camera glides on a damped curve (``demo_canvas.glide``/``fly``) and stops dead between
moves; every frame is composed on whole pixels of one pyramid level and resampled to the card
once, at sub-pixel precision, so the sheet, its layers, the spotlight and the brackets move as
one picture.  All lengths are sheet raster pixels unless named in millimetres.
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
    fit,
    fly,
    glide,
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
MAX_STOPS = 5                  # camera stops in one step
CLOSE_UP = 0.6                 # widest close-up, as a share of the overview's width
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


LEVELS = (4, 2, 1)             # the sheet pyramid, coarsest first
PYRAMID = LEVELS[0]            # layers sit on whole cells of the coarsest level
MIN_DOWNSCALE = 1.5            # sheet px per output px a view is sampled at, where a level allows
EDGE = 4                       # level px of air around a view's region, for the resampling filter


def level_for(width: float) -> int:
    """The coarsest pyramid level that still samples a view ``width`` sheet px wide down by at
    least ``MIN_DOWNSCALE``.  A resample near 1:1 is sharp at whole-pixel offsets and soft at
    half-pixel ones, so a moving camera would make thin lines shimmer; a real downscale always
    low-passes the same way."""
    return next((level for level in LEVELS if width / level >= MIN_DOWNSCALE * cv.CW), 1)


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

    def region(self, level: int, x0: int, y0: int, x1: int, y1: int) -> Image.Image:
        """Pixels ``x0..x1, y0..y1`` of pyramid ``level``; whatever lies off the sheet is the card."""
        if not self.levels:
            self._load()
        image = self.levels[level]
        out = Image.new("RGB", (x1 - x0, y1 - y0), CARD)
        ix0, iy0, ix1, iy1 = max(0, x0), max(0, y0), min(image.width, x1), min(image.height, y1)
        if ix1 > ix0 and iy1 > iy0:
            out.paste(image.crop((ix0, iy0, ix1, iy1)), (ix0 - x0, iy0 - y0))
        return out


class Sprite:
    """An RGBA raster on the sheet grid (its origin and size whole cells of the coarsest level),
    with its pyramid levels made on first use, so at every level it lands on whole pixels."""

    def __init__(self, image: Image.Image) -> None:
        self.levels = {1: image}

    def at(self, level: int) -> Image.Image:
        if level not in self.levels:
            self.levels[level] = self.levels[1].reduce(level)
        return self.levels[level]


@dataclass
class Layer:
    """Objects KiCad rendered on their own: a transparent raster at ``(x, y)`` on the sheet."""

    path: Path | None
    x: int
    y: int
    _sprite: Sprite | None = field(default=None, repr=False)

    @property
    def sprite(self) -> Sprite:
        if self._sprite is None:
            self._sprite = Sprite(Image.open(self.path).convert("RGBA") if self.path
                                  else Image.new("RGBA", (PYRAMID, PYRAMID), (0, 0, 0, 0)))
        return self._sprite

    @property
    def image(self) -> Image.Image:
        return self.sprite.at(1)

    @property
    def box(self) -> Box:
        w, h = self.image.size
        return self.x, self.y, self.x + w, self.y + h


class SheetLayers(Protocol):
    def sheet(self, frame: dict) -> Sheet: ...
    def base(self, frame: dict, drop: frozenset[str]) -> Sheet: ...
    def objects_many(self, requests: list[tuple[dict, frozenset[str]]]) -> list[Layer]: ...


class _Region:
    """The part of a pyramid level one frame samples, where the base and every layer are
    composed on whole level pixels before the one resample to the card."""

    def __init__(self, view: Box) -> None:
        self.view = view
        self.level = level = level_for(view[2] - view[0])
        self.x0, self.y0 = math.floor(view[0] / level) - EDGE, math.floor(view[1] / level) - EDGE
        self.x1, self.y1 = math.ceil(view[2] / level) + EDGE, math.ceil(view[3] / level) + EDGE
        self.image: Image.Image | None = None

    def of(self, sheet: Sheet) -> Image.Image:
        return sheet.region(self.level, self.x0, self.y0, self.x1, self.y1)

    def put(self, sprite: Sprite, x: float, y: float, alpha: float = 1.0,
            mask: Callable[[Image.Image, float, float], Image.Image] | None = None) -> None:
        """``sprite`` with its origin at sheet px ``(x, y)``, faded by ``alpha`` and ``mask``.

        A sprite at a fractional place (a sliding move) is shifted by that fraction with
        bilinear sampling rather than rounded, so it glides instead of stepping."""
        assert self.image is not None
        if alpha <= 0.003:
            return
        image = sprite.at(self.level)
        fx, fy = x / self.level - self.x0, y / self.level - self.y0
        ix, iy = math.floor(fx), math.floor(fy)
        left, top = max(0, -ix - 1), max(0, -iy - 1)
        right = min(image.width, self.image.width - ix + 1)
        bottom = min(image.height, self.image.height - iy + 1)
        if right <= left or bottom <= top:
            return
        part = image.crop((left, top, right, bottom))
        if mask is not None:
            part = mask(part, -left, image.width)
        if alpha < 1:
            part.putalpha(part.getchannel("A").point(lambda v: int(v * alpha)))
        sx, sy = fx - ix, fy - iy
        if sx > 1e-3 or sy > 1e-3:
            part = part.transform((part.width + 1, part.height + 1), Image.AFFINE, (1, 0, -sx, 0, 1, -sy),
                                  Image.BILINEAR)
        self.image.paste(part, (ix + left, iy + top), part)

    def card(self) -> Image.Image:
        """The composed region resampled once to the card, at sub-pixel precision."""
        assert self.image is not None
        k = 1 / self.level
        box = (self.view[0] * k - self.x0, self.view[1] * k - self.y0,
               self.view[2] * k - self.x0, self.view[3] * k - self.y0)
        return self.image.resize((cv.CW, cv.CH), Image.BILINEAR, box=box).convert("RGBA")


def _over(dst: Image.Image, src: Image.Image, x: int, y: int) -> None:
    """``src`` composited over ``dst`` at ``(x, y)``, clipped to ``dst``."""
    left, top = max(0, -x), max(0, -y)
    right, bottom = min(src.width, dst.width - x), min(src.height, dst.height - y)
    if right > left and bottom > top:
        dst.alpha_composite(src.crop((left, top, right, bottom)), (x + left, y + top))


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


def _brackets(overlay: Image.Image, box: Box, alpha: float, grow: float) -> None:
    """Corner brackets around ``box`` (card px), drawn four times oversampled per corner so they
    sit at sub-pixel precision and keep their place against the content while the camera moves."""
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    x0, x1 = cx + (x0 - cx) * grow, cx + (x1 - cx) * grow
    y0, y1 = cy + (y0 - cy) * grow, cy + (y1 - cy) * grow
    arm, width, q = min(u(46), (x1 - x0) / 4, (y1 - y0) / 4), u(4), 4
    side = math.ceil(arm + 2 * width) + 2
    for (px, py, sx, sy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
        ox, oy = math.floor(min(px, px + sx * arm) - width), math.floor(min(py, py + sy * arm) - width)
        mask = Image.new("L", (side * q, side * q), 0)
        ImageDraw.Draw(mask).line((((px - ox) * q, (py + sy * arm - oy) * q), ((px - ox) * q, (py - oy) * q),
                                   ((px + sx * arm - ox) * q, (py - oy) * q)), fill=255, width=width * q,
                                  joint="curve")
        corner = Image.new("RGBA", (side, side), (*ACCENT, 0))
        corner.putalpha(mask.reduce(q).point(lambda v: int(v * alpha)))
        _over(overlay, corner, ox, oy)


def _spot(box: Box) -> Image.Image:
    """A soft light over ``box`` (card px): drawn at full size, so its edge moves smoothly with
    the camera, then blurred at an eighth of the size for speed."""
    w8, h8 = math.ceil(cv.CW / 8), math.ceil(cv.CH / 8)
    full = Image.new("L", (w8 * 8, h8 * 8), 0)
    ImageDraw.Draw(full).rounded_rectangle(box, u(24), fill=255)
    small = full.reduce(8).filter(ImageFilter.GaussianBlur(5))
    return small.resize(full.size, Image.BILINEAR).crop((0, 0, cv.CW, cv.CH))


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
    glow: list[tuple[Sprite, Sprite]] = field(default_factory=list)       # (halo, tinted)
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
        # as few stops as can all be close-ups; when none can, the whole step on one overview
        boxes = [change[0] for change in changes]
        groups = [list(range(len(changes)))]
        for limit in range(1, MAX_STOPS + 1) if zoom and changes else ():
            trial = _group(boxes, JOIN_MM * mm, limit)
            if all(close_up(union([boxes[i] for i in members]))[2] <= CLOSE_UP * overview[2]
                   for members in trial):
                groups = trial
                break
        else:
            zoom = False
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
        if not zoom or any(stop.cam[2] > CLOSE_UP * overview[2] for stop in stops):
            whole = _Stop(overview, None)
            for stop in stops:
                whole.arrive += stop.arrive
                whole.layers += stop.layers
                whole.outgoing += stop.outgoing
                whole.moves += stop.moves
            stops = [whole]
        move_stop = [0] * len(moves)
        for n, stop in enumerate(stops):
            stop.glow = [(Sprite(_halo(layer.image)), Sprite(_tinted(layer.image))) for layer in stop.layers]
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

        def spotlight(n: int, t: float) -> float:
            """How lit stop ``n`` is: on once the camera is nearly there, off as it leaves."""
            leave_at = (starts[n + 1] if n + 1 < len(stops) else closing_start if closing else duration - 1.0)
            fade = 0.35 if n + 1 < len(stops) or closing else 0.8
            return smooth(span(t, starts[n] + 0.5, starts[n] + 0.85)) * (1 - smooth(span(t, leave_at, leave_at + fade)))

        def frame_at(t: float) -> Image.Image:
            # camera: glide between stops, then pull back after several
            cam = cam0
            for n, start in enumerate(starts):
                if t >= start:
                    cam = fly(cam0 if n == 0 else stops[n - 1].cam, stops[n].cam,
                              glide(span(t, start, start + fly_s)))
            if closing and t >= closing_start:
                cam = fly(stops[-1].cam, closing, glide(span(t, closing_start, closing_start + fly_s)))
            view = box_of(cam)
            sx, sy = cv.CW / (view[2] - view[0]), cv.CH / (view[3] - view[1])
            region = _Region(view)
            region.image = region.of(base)
            if base_from is not None:
                settle = smooth(span(t, 0.15, 0.15 + fly_s))
                if settle < 1:
                    region.image = Image.blend(region.of(base_from), region.image, settle)

            # what leaves fades at its stop
            for n, stop in enumerate(stops):
                for layer in stop.outgoing:
                    region.put(layer.sprite, layer.x, layer.y, leave(n, t))

            # moved objects slide from where they were, trailing their path
            overlay = Image.new("RGBA", (cv.CW, cv.CH), (0, 0, 0, 0))
            trails = ImageDraw.Draw(overlay)
            for layer, (dx, dy), n in zip(movers, offsets, move_stop):
                m = reveal(n, t)
                region.put(layer.sprite, layer.x + dx * (1 - m), layer.y + dy * (1 - m))
                if 0 < m < 1:
                    w, h = layer.image.size
                    a = (layer.x + dx + w / 2, layer.y + dy + h / 2)
                    b = (layer.x + dx * (1 - m) + w / 2, layer.y + dy * (1 - m) + h / 2)
                    trails.line((((a[0] - view[0]) * sx, (a[1] - view[1]) * sy),
                                 ((b[0] - view[0]) * sx, (b[1] - view[1]) * sy)),
                                fill=(*ACCENT, int(150 * (1 - m * m))), width=u(3))

            # what each stop adds sweeps in tinted and glowing, then settles to the sheet's colours
            first = starts[0] + 0.8 * fly_s
            # ... and has fully settled by the step's end, so the next step starts on the same picture
            heat = smooth(span(t, first, first + 0.4)) * (1 - smooth(span(t, clock - 0.3, duration - 0.2)))
            for n, stop in enumerate(stops):
                p = reveal(n, t)
                if p <= 0:
                    continue
                sweep = _sweep(p)
                for layer, (halo, tinted) in zip(stop.layers, stop.glow):
                    if heat > 0.01:
                        region.put(halo, layer.x, layer.y, 0.55 * heat, sweep)
                    region.put(layer.sprite, layer.x, layer.y, 1.0, sweep)
                    if heat > 0.01:
                        region.put(tinted, layer.x, layer.y, heat, sweep)
            out = region.card()

            # spotlight and focus brackets: the stop being shown lights up as the camera
            # arrives and hands over to the next one as the camera leaves
            pad = STOP_PAD_MM * mm * 0.5
            lit = []
            for n, stop in enumerate(stops):
                level = spotlight(n, t) if stop.box is not None else 0.0
                if level > 0.01:
                    box = stop.box
                    lit.append((n, level, ((box[0] - pad - view[0]) * sx, (box[1] - pad - view[1]) * sy,
                                           (box[2] + pad - view[0]) * sx, (box[3] + pad - view[1]) * sy)))
            if lit:
                peak = max(level for _, level, _ in lit)
                light = None
                for _, level, sbox in lit:
                    spot = _spot(sbox).point(lambda v, level=level: int(v * level / peak))
                    light = spot if light is None else ImageChops.lighter(light, spot)
                out = Image.composite(out, Image.blend(out, bg, 0.62 * peak), light)
                for n, level, sbox in lit:
                    _brackets(overlay, sbox, level, 1 + 0.12 * (1 - glide(span(t, starts[n] + 0.5, starts[n] + 0.95))))
            out.alpha_composite(overlay)
            return out

        self.prev, self.prev_content = frame, content
        self.cam = closing or stops[-1].cam
        return duration, frame_at


__all__ = ["Sheet", "Layer", "SheetLayers", "SchematicStory", "darken", "box_of", "ASPECT"]
