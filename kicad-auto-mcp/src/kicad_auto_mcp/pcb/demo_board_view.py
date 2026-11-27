"""Board steps of a demo video: the board drawn from its graph and animated from one recorded
state to the next.

A board step diffs the previous state against the new one and plays what changed in order:
removed copper flashes out, the outline is drawn, new footprints pop in and the ratsnest grows
out of their pads (with the netlist beside it), moved footprints glide with their airwires
following, pours sweep in (an inner plane gets the stage to itself), and new copper is drawn on
net by net from a pad outward while the pins of the nets being routed pulse and everything else
dims.  The camera stays on the board between steps and pushes in when the change is local.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw

from .demo_board_model import (
    BoardState,
    Pt,
    Zone,
    airwire_length,
    diff,
    ratsnest,
    strokes,
    via_reveal,
)
from .demo_board_paint import (
    PAD,
    RATS,
    RED,
    SS,
    BoardCanvas,
    layer_color,
    short_net,
    trim,
)
from . import demo_canvas as cv
from .demo_canvas import (
    ACCENT,
    AMBER,
    CARD,
    INK,
    MUTED,
    Cam,
    back_out,
    clamp,
    ease_out,
    fit,
    fly,
    grid_backdrop,
    pace,
    paste,
    rounded_mask,
    smooth,
    span,
    text_layer,
    u,
)

PANEL_DESIGN_W = 440          # net panel width on the design grid
BOARD_PACE_MID = 120          # changed objects at which a step is played halfway to the slowest


def _pip(render: Image.Image) -> Image.Image:
    """A 3D render as a small framed, labelled picture-in-picture card."""
    scale = min(u(520) / render.width, u(480) / render.height)
    pw, ph = int(render.width * scale), int(render.height * scale)
    rim = u(3)
    framed = Image.new("RGBA", (pw + 2 * rim, ph + 2 * rim), (0, 0, 0, 0))
    framed.paste((255, 255, 255, 60), (0, 0, *framed.size), rounded_mask(*framed.size, u(14)))
    framed.paste(render.resize((pw, ph), Image.LANCZOS), (rim, rim), rounded_mask(pw, ph, u(12)))
    framed.alpha_composite(chip("3D · KiCad"), (u(14), u(12)))
    return framed


# ------------------------------------------------------------------ panels

def _glass(width: int, height: int) -> Image.Image:
    panel = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(panel).rounded_rectangle((0, 0, width - 1, height - 1), u(16), fill=(13, 17, 23, 232),
                                            outline=(255, 255, 255, 26), width=u(1))
    return panel


@dataclass
class NetRow:
    net: str
    pins: str
    value: str
    bar: float = 0.0
    color: tuple[int, int, int] = ACCENT


def net_panel(title: str, stats: str, rows: list[NetRow], status: Callable[[int], float],
              height: int) -> Image.Image:
    """Glass panel listing nets; ``status(i)`` is 0 pending, 0..1 active, 1 done."""
    panel = _glass(u(PANEL_DESIGN_W), height)
    paste(panel, text_layer(title, 18, ACCENT, "bold", tracking=2.0), (u(24), u(22)))
    paste(panel, text_layer(stats, 20, INK, "regular"), (u(24), u(52)))
    draw = ImageDraw.Draw(panel)
    draw.line((u(24), u(92), u(PANEL_DESIGN_W) - u(24), u(92)), fill=(255, 255, 255, 30), width=u(1))
    row_h = u(50)
    fits = (height - u(110)) // row_h
    shown = rows if len(rows) <= fits else rows[:fits - 1]
    for k, row in enumerate(shown):
        y = u(106) + k * row_h
        s = status(k)
        cx, cy = u(34), y + u(14)

        def disc(r: float) -> tuple[float, float, float, float]:
            return cx - u(r), cy - u(r), cx + u(r), cy + u(r)

        if s >= 1:
            draw.ellipse(disc(7), fill=(*row.color, 255))
        elif s > 0:
            draw.ellipse(disc(8), outline=(*AMBER, 255), width=u(3))
            draw.pieslice(disc(5), -90, -90 + 360 * s, fill=(*AMBER, 255))
        else:
            draw.ellipse(disc(6), outline=(*MUTED, 160), width=u(2))
        name_color = INK if s > 0 else MUTED
        paste(panel, text_layer(short_net(row.net)[:22], 20, name_color, "mono"), (u(52), y + u(1)))
        value = text_layer(row.value, 18, MUTED if s < 1 else row.color, "mono")
        paste(panel, value, (u(PANEL_DESIGN_W) - u(24) - value.width, y + u(3)))
        if row.bar > 0:
            draw.rounded_rectangle((u(52), y + u(32), u(52) + (u(PANEL_DESIGN_W) - u(160)) * row.bar, y + u(38)), u(3),
                                   fill=(*row.color, 150 if s > 0 else 70))
        else:
            paste(panel, text_layer(row.pins[:44], 14, (110, 120, 132), "mono"), (u(52), y + u(28)))
    if len(shown) < len(rows):
        paste(panel, text_layer(f"+ {len(rows) - len(shown)} more", 18, MUTED, "regular"),
              (u(52), u(106) + len(shown) * row_h + u(4)))
    return panel


def chip(text: str, color: tuple[int, int, int] = INK, accent: tuple[int, int, int] = ACCENT) -> Image.Image:
    label = text_layer(text, 22, color, "mono")
    box = Image.new("RGBA", (label.width + u(30), label.height + u(14)), (0, 0, 0, 0))
    ImageDraw.Draw(box).rounded_rectangle((0, 0, box.width - 1, box.height - 1), u(10), fill=(13, 17, 23, 225),
                                          outline=(*accent, 150), width=u(2))
    box.alpha_composite(label, (u(15), u(7)))
    return box


# ------------------------------------------------------------------ step choreography

@dataclass
class Phase:
    name: str
    start: float
    end: float

    def at(self, t: float) -> float:
        return span(t, self.start, self.end)


class BoardStory:
    """The board view carried across consecutive board steps."""

    def __init__(self) -> None:
        self.state: BoardState | None = None
        self.cam: Cam | None = None

    def full_cam(self, state: BoardState, panel: bool) -> Cam:
        box = state.bounds() or (0.0, 0.0, 50.0, 50.0)
        return self._frame(box, panel, pad=3.0, min_w=10.0)

    @staticmethod
    def _frame(box: tuple[float, float, float, float], panel: bool, pad: float, min_w: float) -> Cam:
        usable = cv.CW - (u(PANEL_DESIGN_W) + u(40) if panel else 0)
        cx, cy, w = fit(box, usable / cv.CH, pad=pad, min_w=min_w)
        full_w = w * cv.CW / usable
        return cx + (full_w - w) / 2, cy, full_w

    def step(self, cur: BoardState, hold: float, render_3d: Callable[[], Path]
             ) -> tuple[float, Callable[[float], Image.Image]]:
        """Duration and frame function (CW x CH content) of one board step.

        ``render_3d`` gives the KiCad 3D render of ``cur``; it is asked for only when the step
        shows it (picture-in-picture after placement, full card when no copper changed).
        """
        prev = self.state
        d = diff(prev, cur)
        cam0 = self.cam or self.full_cam(cur, False)
        if d.empty:
            return self._still_step(cur, cam0, hold, render_3d())
        k = pace(len(d.tracks_added) + len(d.tracks_removed) + len(d.vias_added) + len(d.vias_removed)
                 + 4 * (len(d.added) + len(d.moved)) + 25 * (len(d.zones_added) + d.outline),
                 BOARD_PACE_MID)
        phases: list[Phase] = []
        clock = 0.55

        def add(name: str, length: float) -> None:
            nonlocal clock
            phases.append(Phase(name, clock, clock + length))
            clock += length + 0.1

        if d.tracks_removed or d.vias_removed:
            add("remove", 0.7 * k)
        if d.outline:
            add("outline", 1.5 * k)
        if d.added:
            add("appear", 2.3 * k)
        if d.moved:
            add("move", 2.0 * k)
        if d.zones_added:
            add("zones", 1.6 * k)
        routed = d.routed_nets
        nets = sorted(routed, key=lambda n: min(min(t.a[0], t.b[0]) for t in d.tracks_added if t.net == n))
        stagger = min(0.14, 1.5 / max(1, len(nets))) * k
        draw_len, lead = 1.0 * k, 0.45 * k
        if nets:
            add("route", lead + stagger * (len(nets) - 1) + draw_len)
        lone_vias = [v for v in d.vias_added if v.net not in routed]
        if lone_vias:
            add("vias", 1.6 * k)
        duration = clock + hold
        by = {p.name: p for p in phases}
        panel = "appear" in by or "route" in by
        region = d.region(prev, cur) if prev else None
        full = self.full_cam(cur, panel)
        target, settle = full, None
        board_box = cur.bounds()
        if region and board_box and not d.outline and not d.added:
            rw, rh = region[2] - region[0], region[3] - region[1]
            bw, bh = board_box[2] - board_box[0], board_box[3] - board_box[1]
            if rw * rh < 0.3 * bw * bh and rw < 0.6 * bw:
                target = self._frame(region, panel, pad=3.0, min_w=22.0)
            elif region[0] < board_box[0] - 1 or region[1] < board_box[1] - 1 or \
                    region[2] > board_box[2] + 1 or region[3] > board_box[3] + 1:
                # parts arrive from outside the board: show where they come from, then settle
                target = self._frame((min(region[0], board_box[0]), min(region[1], board_box[1]),
                                      max(region[2], board_box[2]), max(region[3], board_box[3])),
                                     panel, pad=3.0, min_w=22.0)
                settle = full

        # --- precomputed geometry for the step
        prev_poses = {ref: (fp.x, fp.y, fp.rot) for ref, fp in (prev.footprints.items() if prev else [])}
        strokes_by_net = {net: strokes(cur, [t for t in d.tracks_added if t.net == net]) for net in nets}
        vias_by_net = {net: via_reveal([v for v in d.vias_added if v.net == net], strokes_by_net[net]) for net in nets}
        net_start = {net: k * stagger for k, net in enumerate(nets)}
        added_keys = {t.key() for t in d.tracks_added}
        base_tracks = [t for t in cur.tracks if t.key() not in added_keys]
        added_vias = set(d.vias_added)
        base_vias = [v for v in cur.vias if v not in added_vias]
        new_pours = {(z.layer, z.net) for z in d.zones_added}
        refilled = {(z.layer, z.net) for z in d.zones_refilled}
        base_zones = [z for z in cur.zones if (z.layer, z.net) not in new_pours | refilled]
        old_zones = [z for z in d.zones_removed if (z.layer, z.net) in refilled]
        rats_cur = ratsnest(cur)
        rats_prev_by_net: dict[str, list[tuple[Pt, Pt]]] = {}
        if prev and nets:
            for net, i, j in ratsnest(prev):
                if net in routed:
                    rats_prev_by_net.setdefault(net, []).append((prev.pad_at(prev.pads[i])[:2],
                                                                 prev.pad_at(prev.pads[j])[:2]))
        move_lengths = (airwire_length(cur, rats_cur, prev_poses), airwire_length(cur, rats_cur)) if d.moved else None
        routed_pads = [pad for pad in cur.pads if pad.net in routed]
        lone_span = None
        if lone_vias:
            keys = [v.x + v.y for v in lone_vias]
            lone_span = (min(keys), max(keys) - min(keys) or 1.0)
        appear_order = sorted(d.added, key=lambda ref: (cur.footprints[ref].x, cur.footprints[ref].y))
        net_rows_appear = self._netlist_rows(cur)
        route_rows = [NetRow(net, " ".join(cur.pins(net)),
                             f"{sum(s.track.length for s in strokes_by_net[net]):.1f} mm"
                             + (f" · {len(vias_by_net[net])}v" if vias_by_net[net] else "")) for net in nets]
        inner_focus = sorted({z.layer for z in d.zones_added if cur.layer_types.get(z.layer) != "signal"
                              and z.layer not in ("F.Cu", "B.Cu")})
        zone_label = "  ·  ".join(f"{z.layer}  {short_net(z.net)}" for z in d.zones_added)
        pip = (_pip(trim(Image.open(render_3d()).convert("RGBA")))
               if d.moved and cur.outline and not d.outline and not d.added else None)
        copper = cur.copper
        # A net that owns a plane is drawn in its plane's colour, so a ground and a supply
        # connected in one step read apart and match their planes; other nets take the accent.
        plane_of: dict[str, str] = {}
        for zone in cur.zones:
            if zone.layer not in ("F.Cu", "B.Cu") and cur.layer_types.get(zone.layer) != "signal":
                plane_of.setdefault(zone.net, zone.layer)

        def net_color(net: str) -> tuple[int, int, int]:
            return layer_color(plane_of[net], copper) if net in plane_of else ACCENT

        for row in route_rows:
            row.color = net_color(row.net)

        def net_progress(net: str, t: float) -> float:
            route = by["route"]
            begin = route.start + lead + net_start[net]
            return smooth(span(t, begin, begin + draw_len))

        def frame(t: float) -> Image.Image:
            cam = fly(cam0, target, smooth(span(t, 0.0, 0.95)))
            if settle is not None:
                m = by["move"]
                e = smooth(span(t, m.start + 0.45 * (m.end - m.start), m.end + 0.4))
                cam = fly(target, settle, e) if e > 0 else cam
            drift = 1 - 0.035 * smooth(span(t, clock - 0.1, duration))
            cam = (cam[0], cam[1], cam[2] * drift)
            c = BoardCanvas(cam)

            outline_p = by["outline"].at(t) if "outline" in by else 1.0
            c.board(cur.outline, ease_out(outline_p) if "outline" in by else 1.0)

            # zones: inner planes faint unless their phase is on stage
            zp = by["zones"].at(t) if "zones" in by else 1.0
            settle_phase = by.get("route") or by.get("vias") or by.get("move")
            refill = smooth(settle_phase.at(t)) if settle_phase else smooth(span(t, 0.55, 1.4))
            focus = (math.sin(math.pi * clamp((t - by["zones"].start) / (by["zones"].end - by["zones"].start + 1.0)))
                     if "zones" in by and inner_focus else 0.0)

            def zone_alpha(zone: Zone) -> float:
                inner = zone.layer not in ("F.Cu", "B.Cu")
                if inner:
                    return 0.09 + (0.42 if zone.layer in inner_focus else -0.05) * focus
                return 0.22 * (1 - 0.6 * focus)

            ordered = sorted(copper, key=lambda layer: {"B.Cu": 1, "F.Cu": 3}.get(layer, 0))
            for layer in ordered:
                c.zones([z for z in base_zones if z.layer == layer], copper, zone_alpha)
                c.zones([z for z in old_zones if z.layer == layer], copper,
                        lambda z: zone_alpha(z) * (1 - refill))
                c.zones([z for z in d.zones_refilled if z.layer == layer], copper,
                        lambda z: zone_alpha(z) * refill)
                c.zones([z for z in d.zones_added if z.layer == layer], copper, zone_alpha,
                        wipe=lambda z: smooth(zp))
                if layer in ("F.Cu", "B.Cu") or cur.layer_types.get(layer) == "signal":
                    c.tracks([(tr, 1.0) for tr in base_tracks if tr.layer == layer], copper)
                    if nets:
                        c.tracks([(s.track, clamp((net_progress(s.track.net, t) - s.start) / max(1e-6, s.end - s.start)))
                                  for net in nets for s in strokes_by_net[net] if s.track.layer == layer], copper)

            # removed copper flashes out
            if "remove" in by:
                r = by["remove"].at(t)
                if r < 1:
                    c.tracks([(tr, 1.0) for tr in d.tracks_removed], copper, hi=True, color=RED)
                    c.vias([(v, 1.0) for v in d.vias_removed], hi=True, color=RED)
                    c.hi_alpha = 1 - r

            # footprints
            poses = None
            scale = None
            if "move" in by:
                m = by["move"].at(t)
                poses = {}
                for k, ref in enumerate(sorted(d.moved, key=lambda r: prev_poses[r][0])):
                    lag = 0.35 * k / max(1, len(d.moved) - 1)
                    e = smooth(clamp((m - lag) / (1 - 0.35)))
                    (x0, y0, r0), fp = prev_poses[ref], cur.footprints[ref]
                    dr = (fp.rot - r0 + 180) % 360 - 180
                    poses[ref] = (x0 + (fp.x - x0) * e, y0 + (fp.y - y0) * e, r0 + dr * e)
            if "appear" in by:
                a = span(t, by["appear"].start, by["appear"].start + 1.1)
                scale = {}
                for k, ref in enumerate(appear_order):
                    lag = 0.6 * k / max(1, len(appear_order) - 1)
                    scale[ref] = back_out(clamp((a - lag) / 0.4))
            c.courtyards(cur, poses, scale)
            c.pads(cur, cur.pads, poses, scale=scale)
            c.vias([(v, 1.0) for v in base_vias])
            if nets:
                for net in nets:
                    p = net_progress(net, t)
                    c.vias([(via, back_out(clamp((p - at) / 0.12)) if p >= at else 0.0)
                            for via, at in vias_by_net[net].items()])
            if lone_vias:
                lv = by["vias"]
                lo, width = lone_span  # type: ignore[misc]
                c.vias([(v, back_out(span(t, lv.start + 1.1 * (v.x + v.y - lo) / width,
                                          lv.start + 1.1 * (v.x + v.y - lo) / width + 0.3))) for v in lone_vias])

            # ratsnest
            if "appear" in by:
                g = smooth(span(t, by["appear"].start + 1.0, by["appear"].end))
                segs = []
                for net, i, j in rats_cur:
                    pa, pb = cur.pad_at(cur.pads[i], poses)[:2], cur.pad_at(cur.pads[j], poses)[:2]
                    segs.append((pa, (pa[0] + (pb[0] - pa[0]) * g, pa[1] + (pb[1] - pa[1]) * g)))
                c.lines(segs, RATS, 0.55)
            else:
                rest = [(cur.pad_at(cur.pads[i], poses)[:2], cur.pad_at(cur.pads[j], poses)[:2])
                        for net, i, j in rats_cur if net not in routed]
                c.lines(rest, RATS, 0.45 if not nets else 0.45 * (1 - 0.5 * by["route"].at(t)))
                for net in nets:
                    p = net_progress(net, t)
                    if p < 1:
                        c.lines(rats_prev_by_net.get(net, []), AMBER, 0.9 * (1 - p), hi=True, dash=7)
                    else:
                        c.lines([(cur.pad_at(cur.pads[i])[:2], cur.pad_at(cur.pads[j])[:2])
                                 for n, i, j in rats_cur if n == net], RATS, 0.5)

            # focus on what is being routed
            dim = 0.0
            if nets:
                route = by["route"]
                dim = smooth(span(t, route.start, route.start + 0.35)) * (1 - smooth(span(t, duration - 0.9, duration - 0.1)))
                relax = 1 - 0.65 * smooth(span(t, route.end, route.end + 0.8))
                for net in nets:
                    p = net_progress(net, t)
                    color = net_color(net) if p >= 1 else AMBER
                    c.pads(cur, [pad for pad in routed_pads if pad.net == net], None, hi=True,
                           color=color, holes=False)
                    begin = route.start + lead + net_start[net]
                    if begin - lead <= t <= begin + draw_len + 0.2:
                        phase = ((t - begin) * 1.4) % 1.0
                        for pad in routed_pads:
                            if pad.net == net:
                                x, y, _ = cur.pad_at(pad)
                                c.ring((x, y), 10 + 22 * phase, AMBER, (1 - phase) * 0.9)
                    if 0 < p:
                        c.tracks([(s.track, clamp((p - s.start) / max(1e-6, s.end - s.start)))
                                  for s in strokes_by_net[net]], copper, hi=True, color=net_color(net))
                        if p < 1:
                            tip = next((s for s in strokes_by_net[net] if s.start <= p <= s.end), None)
                            if tip:
                                frac = clamp((p - tip.start) / max(1e-6, tip.end - tip.start))
                                point = (tip.track.a[0] + (tip.track.b[0] - tip.track.a[0]) * frac,
                                         tip.track.a[1] + (tip.track.b[1] - tip.track.a[1]) * frac)
                                c.dot(c.p(point), u(6) * SS, (255, 255, 255), hi=True)
                c.hi_alpha = relax
            if "zones" in by:
                dim = max(dim, 0.5 * focus)
            image = c.finish(dim, 0.0 if "appear" in by else 1.0)

            # overlays: panels, chips, picture-in-picture
            slide_in = ease_out(span(t, 0.1, 0.55))
            slide_out = smooth(span(t, duration - 0.45, duration - 0.05))
            panel_x = cv.CW - u(PANEL_DESIGN_W) - u(20) + int((u(PANEL_DESIGN_W) + u(40)) * (1 - slide_in + slide_out))
            if "appear" in by:
                a = by["appear"]
                shown = smooth(span(t, a.start + 0.9, a.end))
                stats = f"{len(cur.footprints)} parts · {len(cur.pads)} pads · {len({p.net for p in cur.pads if p.net})} nets"
                paste(image, net_panel("NETLIST", stats, net_rows_appear,
                                       lambda k: 1.0 if shown * len(net_rows_appear) > k else 0.0, cv.CH - u(40)),
                      (panel_x, u(20)))
            if nets:
                vias_total = sum(len(v) for v in vias_by_net.values())
                stats = f"{len(nets)} nets · {sum(len(s) for s in strokes_by_net.values())} segments · {vias_total} vias"
                paste(image, net_panel("ROUTING", stats, route_rows,
                                       lambda k: 1.0 if net_progress(nets[k], t) >= 1 else
                                       (net_progress(nets[k], t) or (0.02 if t >= by["route"].start + net_start[nets[k]] else 0.0)),
                                       cv.CH - u(40)), (panel_x, u(20)))
            if move_lengths:
                m = smooth(by["move"].at(t))
                value = move_lengths[0] + (move_lengths[1] - move_lengths[0]) * m
                paste(image, chip(f"airwires {value:7.1f} mm"), (u(24), cv.CH - u(70)),
                      ease_out(span(t, by["move"].start - 0.2, by["move"].start + 0.2)))
            if "zones" in by and zone_label:
                paste(image, chip(zone_label, INK), (24, 24), ease_out(span(t, by["zones"].start - 0.2, by["zones"].start + 0.3))
                      * (1 - smooth(span(t, duration - 0.5, duration - 0.1))))
            if pip is not None:
                e = ease_out(span(t, clock - 0.1, clock + 0.5))
                paste(image, pip, (cv.CW - pip.width - u(30), cv.CH - pip.height - u(30) + u(60) * (1 - e)), e)
            return image

        self.state, self.cam = cur, settle or target
        return duration, frame

    @staticmethod
    def _netlist_rows(state: BoardState) -> list[NetRow]:
        counts: dict[str, int] = {}
        for pad in state.pads:
            if pad.net:
                counts[pad.net] = counts.get(pad.net, 0) + 1
        top = max(counts.values(), default=1)
        rows = [NetRow(net, "", f"{n} pins", bar=n / top) for net, n in counts.items() if n > 1]
        return sorted(rows, key=lambda r: (-r.bar, r.net))

    def _still_step(self, cur: BoardState, cam0: Cam, hold: float,
                    still: Path) -> tuple[float, Callable[[float], Image.Image]]:
        """A step that changed no copper (publication): cross to the KiCad 3D render."""
        duration = max(3.2, hold + 1.0)
        image = trim(Image.open(still).convert("RGBA"))
        board = BoardCanvas(cam0)
        board.board(cur.outline)
        for layer in sorted(cur.copper, key=lambda layer: {"B.Cu": 1, "F.Cu": 3}.get(layer, 0)):
            board.zones([z for z in cur.zones if z.layer == layer], cur.copper,
                        lambda z: 0.09 if z.layer not in ("F.Cu", "B.Cu") else 0.22)
            board.tracks([(tr, 1.0) for tr in cur.tracks if tr.layer == layer], cur.copper)
        board.courtyards(cur, None)
        board.pads(cur, cur.pads, None)
        board.vias([(v, 1.0) for v in cur.vias])
        flat = board.finish()
        scale = min((cv.CW - u(80)) / image.width, (cv.CH - u(60)) / image.height)
        shrunk = image.resize((int(image.width * scale), int(image.height * scale)), Image.LANCZOS)
        fitted = Image.new("RGBA", (cv.CW, cv.CH), (*CARD, 255))
        fitted.paste(shrunk, ((cv.CW - shrunk.width) // 2, (cv.CH - shrunk.height) // 2))

        def frame(t: float) -> Image.Image:
            k = 1 + 0.05 * smooth(t / duration)
            w, h = cv.CW / k, cv.CH / k
            pushed = fitted.crop((int((cv.CW - w) / 2), int((cv.CH - h) / 2), int((cv.CW + w) / 2),
                                  int((cv.CH + h) / 2))).resize((cv.CW, cv.CH), Image.BICUBIC)
            return Image.blend(flat, pushed, smooth(span(t, 0.2, 1.0)))

        self.state = cur
        return duration, frame


# ------------------------------------------------------------------ copper layer stack

def _layer_image(state: BoardState, layer: str, side: int) -> Image.Image:
    """One copper layer of the board, top view, transparent outside the outline."""
    box = state.bounds() or (0.0, 0.0, 50.0, 50.0)
    cam = fit(box, 1.0, pad=1.0)
    c = BoardCanvas(cam, (side, side))
    c.board(state.outline)
    inner = layer not in ("F.Cu", "B.Cu")
    c.zones([z for z in state.zones if z.layer == layer], state.copper, lambda z: 0.55 if inner else 0.4)
    c.tracks([(t, 1.0) for t in state.tracks if t.layer == layer], state.copper)
    c.pads(state, [p for p in state.pads if layer in p.layers], None,
           color=layer_color(layer, state.copper) if inner else PAD)
    c.vias([(v, 1.0) for v in state.vias])
    image = c.finish(halo=0.0)
    mask = Image.new("L", (side * SS, side * SS), 0)
    draw = ImageDraw.Draw(mask)
    if state.outline:
        draw.polygon([c.p(q) for q in state.outline[0]], fill=225)
        draw.line([c.p(q) for q in (*state.outline[0], state.outline[0][0])], fill=255, width=u(4) * SS)
        for cut in state.outline[1:]:
            draw.polygon([c.p(q) for q in cut], fill=0)
    else:
        mask.paste(225, (0, 0, *mask.size))
    image.putalpha(mask.reduce(SS))
    return image


def layer_stack(state: BoardState, duration: float = 6.0) -> Callable[[float], Image.Image]:
    """Every copper layer tilted into an isometric stack that pulls apart, each one named."""
    side = u(900)
    layers = list(state.copper)                      # top (F.Cu) first
    images = [_layer_image(state, layer, side) for layer in layers]
    labels = [(text_layer(layer, 30, layer_color(layer, state.copper), "bold"),
               text_layer(state.layer_types.get(layer, ""), 22, MUTED, "regular")) for layer in layers]

    def frame(t: float) -> Image.Image:
        out = grid_backdrop(t)
        tilt = smooth(span(t, 0.2, 1.4))
        theta = math.radians(40 * tilt + 4 * span(t, 1.4, duration))
        squash = 1 - 0.48 * tilt
        k = (0.78 - 0.18 * tilt) * cv.H / side
        gap = 150 * smooth(span(t, 1.1, 2.3)) * k * side / 640
        n = len(layers)
        cx, cy = cv.W / 2 - u(120) * tilt, cv.H / 2 + u(30)
        cos_t, sin_t = math.cos(theta), math.sin(theta)
        a, b = cos_t / k, sin_t / (squash * k)
        d, e = -sin_t / k, cos_t / (squash * k)
        for index in reversed(range(n)):          # bottom layer first
            oy = cy + (index - (n - 1) / 2) * gap
            data = (a, b, side / 2 - (a * cx + b * oy), d, e, side / 2 - (d * cx + e * oy))
            out.alpha_composite(images[index].transform((cv.W, cv.H), Image.AFFINE, data, Image.BILINEAR))
        reach = side / 2 * k * (abs(cos_t) + abs(sin_t))
        for index, (name, kind) in enumerate(labels):
            appear = ease_out(span(t, 2.0 + 0.15 * index, 2.5 + 0.15 * index))
            if appear <= 0:
                continue
            oy = cy + (index - (n - 1) / 2) * gap
            x = cx + reach + u(60)
            draw = ImageDraw.Draw(out)
            draw.line((cx + reach * 0.75, oy, x - u(12), oy), fill=(*MUTED, int(160 * appear)), width=u(2))
            paste(out, name, (x + u(20) * (1 - appear), oy - u(30)), appear)
            paste(out, kind, (x + u(20) * (1 - appear), oy + u(6)), appear)
        return out

    return frame


__all__ = ["BoardStory", "layer_stack"]
