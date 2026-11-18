"""Fan-out feasibility precheck at the placement layer.

The placement gate (``pcb_placement_validation.validate_placement``) answers "are any two
courtyards touching, is everything contained, are the hard constraints met".  It has one blind
spot that this module closes: it never asks whether a fine-pitch pin can actually *escape* its own
footprint.  A USB-C receptacle whose 16 pins sit in a 0.5 mm-pitch column with the courtyard edge
half a millimetre from the pin row can be perfectly legal on every placement predicate and still
be geometrically unrouteable -- routing slams into the wall the moment it tries to pull a track
out of a pin, and ``failure_kind=geometry`` is the only evidence anyone gets, at a stage that can
no longer move the part.

This module is the placement-stage version of that check.  For every pin on a multi-pad net it
asks, in local geometry only (no full route, no A*), whether at least one escape direction exists
given the track width and clearance rules:

- **Adjacent-pin channel** (``cause="pin_field"``): the width of the valid-track-centreline
  interval at the pin, bounded by the clearance-inflated pads of its same-footprint neighbours.
  The interval is already net of the track half-width and the clearance, so the direction is
  closed only when it is *empty* (below :data:`CHANNEL_TOLERANCE_MM`).  Comparing it against
  ``track_width + clearance`` a second time sealed every 0.5 mm-pitch connector pin at 0.2/0.2
  (the sc035hgs J2 false positives, retro A6).
- **Envelope band** (``envelope_min_band_mm``): the gap from the pin's edge to its footprint's own
  envelope.  Reported only: the router does not treat a pad's own courtyard as an obstacle, so a
  courtyard that hugs a sparse pad row (every 0603) never seals it.
- **Foreign obstruction** (:mod:`pcb_placement_access`): a different footprint's envelope on the
  pad's side, other-net copper on the pad's layers, a track keepout or the board edge, closer
  ahead than the gap a track needs to turn into -- or a gap that is wide enough but shut both ways
  (a pocket).  A footprint move can open these, so they classify differently.

A pad sealed by its pin field alone, or by its pin field against the board edge, is
``geometry_source_envelope`` and informative per pad; with the project floors the fine-pitch
two-row field it belongs to is then judged as a whole (``pin_field_escape_capacity``: can the
pads that must escape between the rows get enough vias and end tracks?).  Any other seal blocks
only as ``pad_access_closed``: no escape even at the minimum track width and no fan-out via site.
A pad array of three or more rows is not modelled and gets an explicit blocking
``pin_field_escape_unchecked`` finding instead of a silent pass.

The classification vocabulary is fixed and shared with the routing-failure classifier (Task-C):
``geometry_single_moveable`` (A), ``geometry_source_envelope`` (B), ``geometry_mechanical`` (C) and
``budget`` (D).  This module only ever produces the first three; ``budget`` exists because routing
uses it, and the placement precheck must not rename the enum.  See
``docs/pcb-placement-fanout.md`` for the classification table.

Nothing here mutates a board and nothing here runs a route: it is a cheap, deterministic geometry
precheck that the placement gate calls so a fine-pitch fan-out error is caught while the part can
still be moved or swapped, instead of at the router.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.geometry import pad_world_bbox
from .pcb_board_constraints import DEFAULT_BOARD_EDGE_CLEARANCE_MM
from .pcb_design_rules import drilled_keepout_mm
from .pcb_footprint_envelope import _natural_key
from .pcb_placement_access import (ACCESS_REACH_MM, DIRECTIONS, PERPENDICULAR, AccessRules,
                                   Obstacle, ObstacleIndex, board_outline, build_obstacles,
                                   copper_layers_of, envelope_bounds, find_via_site, gap_ahead,
                                   strip_box, via_count, via_keepout_polygons)
from .pcb_routing_engine import pad_item, required_clearances, routing_timeout_s
from .pcb_routing_rules import RoutingRules


FANOUT_SCHEMA = "pcb_placement_fanout.v1"


@dataclass(frozen=True)
class PinClearance:
    """The clearance each pad's escape keeps, as the rules model requires it: the largest the
    routing engine asks between the pad and the copper around it (its own footprint's pads on
    other nets, and other copper within the fan-out reach), never below the board's ``floor``.
    """

    floor: float
    by_pad: dict[str, float] = field(default_factory=dict)

    def of(self, pad: dict[str, Any]) -> float:
        return self.by_pad.get(str(pad["object_id"]), self.floor)

    def of_field(self, pads: list[dict[str, Any]]) -> float:
        return max([self.floor, *(self.of(pad) for pad in pads)])


def pin_clearances(board: Path, graph: dict[str, Any], rules: RoutingRules) -> PinClearance:
    """Each copper pad's escape clearance from the engine, in one request (:class:`PinClearance`).

    ``graph`` may be a projected one (a placement candidate's poses); ``board`` supplies the
    project rules.
    """
    objects = graph["objects"]
    copper = list((graph.get("board") or {}).get("copper_layers") or ["F.Cu", "B.Cu"])
    reach = ACCESS_REACH_MM
    cell = 2.0
    items: list[tuple[dict[str, Any], tuple[float, float, float, float]]] = []
    for pad in objects.get("pads") or []:
        item = pad_item(pad, copper)
        if item["layers"]:
            items.append((item, tuple(item["box"])))
    for track in [*(objects.get("tracks") or []), *(objects.get("arcs") or [])]:
        a, b = track["start"], track["end"]
        half = float(track.get("width_mm") or 0.0) / 2
        items.append(({"net": int(track.get("net") or 0), "layers": [track["layer"]],
                       "box": [min(a["x_mm"], b["x_mm"]) - half, min(a["y_mm"], b["y_mm"]) - half,
                               max(a["x_mm"], b["x_mm"]) + half, max(a["y_mm"], b["y_mm"]) + half]},
                      None))
    for via in objects.get("vias") or []:
        r = float(via.get("size_mm") or 0.0) / 2
        x, y = via["position"]["x_mm"], via["position"]["y_mm"]
        items.append(({"net": int(via.get("net") or 0), "layers": list(copper),
                       "box": [x - r, y - r, x + r, y + r]}, None))
    grid: dict[tuple[int, int], list[int]] = {}
    for index, (item, _) in enumerate(items):
        x0, y0, x1, y1 = item["box"]
        for gx in range(math.floor(x0 / cell), math.floor(x1 / cell) + 1):
            for gy in range(math.floor(y0 / cell), math.floor(y1 / cell) + 1):
                grid.setdefault((gx, gy), []).append(index)
    pads = [pad for pad in objects.get("pads") or [] if int(pad.get("net") or 0) > 0]
    pairs, owners = [], []
    for pad in pads:
        mine = pad_item(pad, copper)
        if not mine["layers"]:
            continue
        x0, y0, x1, y1 = mine["box"]
        near: set[int] = set()
        for gx in range(math.floor((x0 - reach) / cell), math.floor((x1 + reach) / cell) + 1):
            for gy in range(math.floor((y0 - reach) / cell), math.floor((y1 + reach) / cell) + 1):
                near.update(grid.get((gx, gy), ()))
        for index in sorted(near):
            other = items[index][0]
            ox0, oy0, ox1, oy1 = other["box"]
            if other["net"] in (0, mine["net"]) or ox1 < x0 - reach or ox0 > x1 + reach \
                    or oy1 < y0 - reach or oy0 > y1 + reach:
                continue
            pairs.append({"a": mine, "b": other})
            owners.append(str(pad["object_id"]))
    by_pad: dict[str, float] = {}
    for owner, value in zip(owners, required_clearances(board, graph, pairs, rules=rules,
                                                        timeout_s=routing_timeout_s())):
        by_pad[owner] = max(by_pad.get(owner, rules.clearance_mm), float(value))
    return PinClearance(floor=rules.clearance_mm, by_pad=by_pad)

#: Shared failure-classification vocabulary.  Do not rename these values: the routing-failure
#: classifier reads ``classification`` off the precheck result and maps it to its own findings.
CLASSIFICATION_SINGLE_MOVEABLE = "geometry_single_moveable"
CLASSIFICATION_SOURCE_ENVELOPE = "geometry_source_envelope"
CLASSIFICATION_MECHANICAL = "geometry_mechanical"
CLASSIFICATION_BUDGET = "budget"

#: Placement-stage classification table, documented in docs/pcb-placement-fanout.md.
CLASSIFICATION_LETTERS: dict[str, str] = {
    CLASSIFICATION_SINGLE_MOVEABLE: "A",
    CLASSIFICATION_SOURCE_ENVELOPE: "B",
    CLASSIFICATION_MECHANICAL: "C",
    CLASSIFICATION_BUDGET: "D",
}

#: Coarse-planner pad-escape deficit vocabulary (the ``pad_escape_deficits`` the
#: negotiated/global planner emits).  Distinct from the shared ``geometry_*``
#: classification above: a deficit is a *capacity* signal from the coarse planner,
#: not a proven geometric seal.  ``source_envelope`` = the pad's own fine-pitch pin
#: field limits the escape (the classic connector seal) -- the displacement skip
#: exception applies to it.  ``neighbor_envelope`` = a normal-pitch pad whose
#: escape is blocked by a DIFFERENT footprint's envelope -- a placement defect the
#: displacement stage must act on, not carry to routing.
DEFICIT_SOURCE_ENVELOPE = "source_envelope"
DEFICIT_NEIGHBOR_ENVELOPE = "neighbor_envelope"

#: A centreline channel narrower than this (i.e. negative beyond float noise) is empty.  The
#: channel is already net of ``width/2 + clearance`` on each side, so zero width is still legal.
CHANNEL_TOLERANCE_MM = 1e-6
#: Pads whose cross coordinates agree within this lie on one lattice line (row or column).
LATTICE_ALIGNMENT_MM = 0.02
#: A lattice neighbour further than this many pitches away is a gap in the array, not a neighbour.
LATTICE_NEIGHBOUR_PITCHES = 1.5
#: Bound on the pad aliases a field finding lists.
FIELD_PAD_LIMIT = 16


def normalize_net_track_widths(graph: dict[str, Any],
                               net_track_widths_mm: dict[str, float] | None,
                               ) -> dict[str, float] | None:
    """Return ``net_track_widths_mm`` keyed by ``str(net_code)``, accepting net names as keys.

    A key that is a decimal net code is kept as-is; any other key is resolved as a net name
    (with or without the leading ``/``).  An unknown name fails closed rather than silently
    checking that net at the scalar width.
    """
    if not net_track_widths_mm:
        return net_track_widths_mm
    names: dict[str, int] = {}
    for item in graph.get("objects", {}).get("nets", []) or []:
        name, code = str(item.get("name") or ""), int(item.get("code", 0) or 0)
        if name and code > 0:
            names.setdefault(name, code)
            names.setdefault(name.lstrip("/"), code)
    for pad in graph.get("objects", {}).get("pads", []) or []:
        name, code = str(pad.get("net_name") or ""), int(pad.get("net", 0) or 0)
        if name and code > 0:
            names.setdefault(name, code)
            names.setdefault(name.lstrip("/"), code)
    resolved: dict[str, float] = {}
    unknown: list[str] = []
    for key, width in net_track_widths_mm.items():
        text = str(key).strip()
        if text.isdigit():
            resolved[str(int(text))] = float(width)
            continue
        code = names.get(text, names.get(text.lstrip("/")))
        if code is None:
            unknown.append(text)
        else:
            resolved[str(code)] = float(width)
    if unknown:
        raise ValueError(f"net_track_widths_mm names unknown nets: {sorted(unknown)}")
    return resolved


#: An obstacle kind's cause name in a finding; an own-footprint pad is the pin field.
_FOREIGN_CAUSE = {"envelope": "foreign_envelope", "pad": "foreign_copper",
                  "track": "foreign_copper", "via": "foreign_copper", "keepout": "keepout",
                  "board_edge": "board_edge"}
#: Which cause headlines a finding when several closed it.
_CAUSE_ORDER = ("foreign_envelope", "foreign_copper", "keepout", "board_edge", "pin_field")


def _span_overlap(first_min: float, first_max: float, second_min: float, second_max: float,
                  tol: float = 0.0) -> bool:
    return first_min - tol <= second_max and second_min - tol <= first_max


class _Board:
    """One board as the precheck reads it: pads by footprint and net, obstacles, floors."""

    def __init__(self, graph: dict[str, Any], rules: AccessRules | None) -> None:
        self.graph = graph
        self.rules = rules
        self.copper_layers = graph.get("board", {}).get("copper_layers") or ["F.Cu", "B.Cu"]
        self.footprints = {item["object_id"]: item for item in graph["objects"]["footprints"]}
        self.by_footprint: dict[str, list[dict[str, Any]]] = {}
        self.nets: dict[int, list[dict[str, Any]]] = {}
        for pad in graph["objects"]["pads"]:
            self.by_footprint.setdefault(pad["footprint_id"], []).append(pad)
            net = int(pad.get("net", 0) or 0)
            if net > 0:
                self.nets.setdefault(net, []).append(pad)
        self.index = ObstacleIndex(build_obstacles(graph, self.copper_layers))
        self.edge_clearance = (rules.edge_clearance_mm if rules is not None
                               else DEFAULT_BOARD_EDGE_CLEARANCE_MM)
        self._outline = board_outline(graph) if rules is not None else None
        self._via_keepouts = via_keepout_polygons(graph) if rules is not None else []
        self.routed_pad_ids = _pads_with_copper(graph, self.by_footprint) if rules is not None \
            else set()

    def routed(self, pad: dict[str, Any]) -> bool:
        net = int(pad.get("net", 0) or 0)
        return (net > 0 and len(self.nets.get(net, [])) >= 2 and
                bool(copper_layers_of(pad, self.copper_layers)))

    @staticmethod
    def width(pad: dict[str, Any], scalar: float,
              net_track_widths_mm: dict[str, float] | None) -> float:
        net_width = (net_track_widths_mm or {}).get(str(int(pad.get("net", 0) or 0)))
        return float(net_width) if net_width is not None else float(scalar)

    def margin(self, obstacle: Obstacle, width: float, clearance: float) -> float:
        """The gap a track needs in front of ``obstacle`` to turn into it and run along it."""
        if obstacle.kind == "board_edge":
            return width + clearance + self.edge_clearance
        return width + 2 * clearance

    def via_site(self, pad: dict[str, Any], width: float, clearance: float,
                 rules: AccessRules | None = None) -> dict[str, Any] | None:
        return find_via_site(self.index, pad, copper_layers_of(pad, self.copper_layers),
                             self._outline, rules or self.rules, width, clearance,
                             self._via_keepouts)


def _pads_with_copper(graph: dict[str, Any], by_footprint: dict[str, list[dict[str, Any]]]
                      ) -> set[str]:
    """Pads a same-net track end or via already lands on."""
    points: dict[int, list[tuple[float, float]]] = {}
    for kind in ("tracks", "arcs"):
        for item in graph["objects"].get(kind, []):
            points.setdefault(int(item.get("net", 0) or 0), []).extend(
                (float(item[key]["x_mm"]), float(item[key]["y_mm"])) for key in ("start", "end"))
    for via in graph["objects"].get("vias", []):
        points.setdefault(int(via.get("net", 0) or 0), []).append(
            (float(via["position"]["x_mm"]), float(via["position"]["y_mm"])))
    attached: set[str] = set()
    for pads in by_footprint.values():
        for pad in pads:
            x0, y0, x1, y1 = pad_world_bbox(pad, 1e-6)
            if any(x0 <= x <= x1 and y0 <= y <= y1
                   for x, y in points.get(int(pad.get("net", 0) or 0), ()) if pad.get("net")):
                attached.add(pad["object_id"])
    return attached


@dataclass
class _PinField:
    """The pad's own footprint, seen from the pad: what the existing fine-pitch seal measures."""
    closed: dict[str, bool]
    band: dict[str, float]
    ahead: dict[str, float]    # gap to the nearest other-net own pad straight ahead; inf if none
    pitch: float


def _pin_field(pad: dict[str, Any], own_pads: list[dict[str, Any]], width: float,
               clearance: float) -> _PinField:
    """Adjacent-pin channel and straight-ahead gap in each direction (see the module docstring).

    A direction is closed when an other-net pad of the same footprint sits directly ahead closer
    than ``width + clearance``, or when the neighbours squeeze the valid-track-centreline interval
    across the direction below zero.  ``up`` is +y.
    """
    net = int(pad.get("net", 0) or 0)
    half = width / 2
    x0, y0, x1, y1 = pad_world_bbox(pad)
    above: list[float] = []   # bottom edges of pads above that overlap P's x-span
    below: list[float] = []   # top edges of pads below that overlap P's x-span
    left: list[float] = []    # right edges of pads left that overlap P's y-span
    right: list[float] = []   # left edges of pads right that overlap P's y-span
    pitch_candidates: list[float] = []
    for other in own_pads:
        if other["object_id"] == pad["object_id"] or int(other.get("net", 0) or 0) == net:
            continue
        ox0, oy0, ox1, oy1 = pad_world_bbox(other)
        if _span_overlap(x0, x1, ox0, ox1):
            if oy0 >= y1:
                above.append(oy0)
                pitch_candidates.append(abs(other["position"]["y_mm"] - pad["position"]["y_mm"]))
            elif oy1 <= y0:
                below.append(oy1)
                pitch_candidates.append(abs(other["position"]["y_mm"] - pad["position"]["y_mm"]))
        if _span_overlap(y0, y1, oy0, oy1):
            if ox1 <= x0:
                left.append(ox1)
                pitch_candidates.append(abs(other["position"]["x_mm"] - pad["position"]["x_mm"]))
            elif ox0 >= x1:
                right.append(ox0)
                pitch_candidates.append(abs(other["position"]["x_mm"] - pad["position"]["x_mm"]))
    # The channels are centreline intervals already net of half-width and clearance, so the
    # channel itself is the band: >= 0 is an open escape, < 0 is the shortfall.
    vertical_channel = (min(y1, min((edge - clearance - half for edge in above), default=y1)) -
                        max(y0, max((edge + clearance + half for edge in below), default=y0)))
    horizontal_channel = (min(x1, min((edge - clearance - half for edge in right), default=x1)) -
                          max(x0, max((edge + clearance + half for edge in left), default=x0)))
    ahead = {"left": min((x0 - edge for edge in left), default=math.inf),
             "right": min((edge - x1 for edge in right), default=math.inf),
             "up": min((edge - y1 for edge in above), default=math.inf),
             "down": min((y0 - edge for edge in below), default=math.inf)}
    closed: dict[str, bool] = {}
    band: dict[str, float] = {}
    for direction, channel in (("left", vertical_channel), ("right", vertical_channel),
                               ("up", horizontal_channel), ("down", horizontal_channel)):
        if ahead[direction] < width + clearance:
            closed[direction], band[direction] = True, ahead[direction] - (width + clearance)
        elif channel < -CHANNEL_TOLERANCE_MM:
            closed[direction], band[direction] = True, channel
        else:
            closed[direction], band[direction] = False, 0.0
    return _PinField(closed, band, ahead, min(pitch_candidates, default=0.0))


def _row_axis(field: _PinField) -> tuple[str, tuple[str, str]] | None:
    """``(axis, cross directions)`` of the row a pad sits in when its neighbours seal it along it."""
    if field.closed["left"] and field.closed["right"]:
        return "x", ("up", "down")
    if field.closed["up"] and field.closed["down"]:
        return "y", ("left", "right")
    return None


def _direction_status(board: _Board, pad: dict[str, Any], width: float, clearance: float,
                      directions: tuple[str, ...] = DIRECTIONS, pockets: bool = True,
                      ) -> tuple[dict[str, dict[str, Any]], float]:
    """Per-direction escape status of one pad: pin field, foreign obstacles and pockets.

    ``source_closed`` is the pin field.  ``foreign_closed`` means another footprint's envelope,
    other-net copper, a track keepout or the board edge sits ahead closer than the gap a track
    needs to turn (``width + 2*clearance``; ``width + clearance + edge_clearance`` for the edge)
    on every copper layer of the pad.  A direction whose straight gap is wide enough can still be
    a pocket (``pocket_closed``): the track turns into the gap, and both ways along it are shut by
    copper or the board edge within :data:`ACCESS_REACH_MM` -- the 0402 between a routed lane and
    the board edge whose 0.5 mm pad gaps lead nowhere.
    """
    footprint_id = pad["footprint_id"]
    net = int(pad.get("net", 0) or 0)
    field = _pin_field(pad, board.by_footprint.get(footprint_id, []), width, clearance)
    pad_box = pad_world_bbox(pad)
    layers = copper_layers_of(pad, board.copper_layers)
    reach = max(ACCESS_REACH_MM, width + clearance + board.edge_clearance)
    nearby = board.index.near(pad_box, 2 * reach)
    own = [item for item in nearby if item.kind == "pad" and item.owner == footprint_id and
           (item.net == 0 or item.net != net)]
    foreign = [item for item in nearby
               if item.owner != footprint_id and
               (item.kind not in {"pad", "track", "via"} or item.net == 0 or item.net != net)]
    status: dict[str, dict[str, Any]] = {}
    for direction in directions:
        hits: dict[str, list[tuple[float, float, Obstacle]]] = {}
        for layer in layers:
            hits[layer] = []
            for item in foreign:
                if not item.on_layer(layer):
                    continue
                gap = gap_ahead(item, pad_box, direction)
                if gap is not None and gap <= reach:
                    hits[layer].append((gap, gap - board.margin(item, width, clearance), item))
        closing = {layer: [hit for hit in items if hit[1] < 0] for layer, items in hits.items()}
        foreign_closed = bool(layers) and all(closing[layer] for layer in layers)
        all_hits = sorted((hit for items in hits.values() for hit in items),
                          key=lambda hit: (hit[0], hit[2].kind, hit[2].owner))
        footprint_hits = [hit for hit in all_hits if hit[2].owner in board.footprints]
        closing_hits = [hit for hit in footprint_hits if hit[1] < 0]
        info: dict[str, Any] = {
            "source_closed": field.closed[direction], "source_band": field.band[direction],
            "foreign_closed": foreign_closed,
            "foreign_band": (max(min(hit[1] for hit in closing[layer]) for layer in layers)
                             if foreign_closed else None),
            "foreign_gap_mm": round(all_hits[0][0], 6) if all_hits else None,
            "blocker_footprint_id": ((closing_hits or footprint_hits)[0][2].owner
                                     if footprint_hits else None),
            "blockers": _unique([hit[2] for layer in layers for hit in closing[layer]])
            if foreign_closed else [],
            "pocket_closed": False, "pocket_band": None, "pocket_blockers": [],
        }
        if pockets and not field.closed[direction] and not foreign_closed:
            _pocket(board, info, pad_box, direction, field.ahead[direction], hits, closing,
                    layers, own, foreign, width, clearance, reach)
        info["closed"] = bool(info["source_closed"] or foreign_closed or info["pocket_closed"])
        status[direction] = info
    return status, field.pitch


def _pocket(board: _Board, info: dict[str, Any], pad_box: tuple[float, float, float, float],
            direction: str, own_ahead: float, hits: dict[str, list[tuple[float, float, Obstacle]]],
            closing: dict[str, list[tuple[float, float, Obstacle]]], layers: list[str],
            own: list[Obstacle], foreign: list[Obstacle], width: float, clearance: float,
            reach: float) -> None:
    """Close ``direction`` when, on every open layer, the gap ahead is shut both ways."""
    blockers: list[Obstacle] = []
    bands: list[float] = []
    for layer in layers:
        if closing[layer]:
            continue
        ahead = min([hit[0] for hit in hits[layer]] + [own_ahead])
        if ahead > reach:
            return
        strip = strip_box(pad_box, direction, ahead)
        turned_bands: list[float] = []
        for turn in PERPENDICULAR[direction]:
            shut: list[tuple[float, Obstacle]] = []
            for item in own:
                gap = gap_ahead(item, strip, turn)
                if gap is not None and gap < width + clearance:
                    shut.append((gap - (width + clearance), item))
            for item in foreign:
                # Copper and the edge only: a track runs under a neighbour's courtyard, and
                # stacking the courtyard on the pocket test would seal ordinary 0402 rows.
                if item.kind == "envelope" or not item.on_layer(layer):
                    continue
                gap = gap_ahead(item, strip, turn)
                if gap is not None and gap < board.margin(item, width, clearance):
                    shut.append((gap - board.margin(item, width, clearance), item))
            if not shut:
                return
            turned_bands.append(min(band for band, _ in shut))
            blockers.extend(item for _, item in shut)
        bands.append(max(turned_bands))
    info.update(pocket_closed=True, pocket_band=max(bands) if bands else None,
                pocket_blockers=_unique(blockers))


def _unique(items: list[Obstacle]) -> list[Obstacle]:
    seen: set[tuple[str, str]] = set()
    unique: list[Obstacle] = []
    for item in items:
        key = (item.kind, item.owner if item.kind == "envelope" else item.label or item.owner)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _direction_cause(info: dict[str, Any], footprint_id: str) -> str:
    if info["source_closed"]:
        return "pin_field"
    blockers = info["blockers"] if info["foreign_closed"] else info["pocket_blockers"]
    causes = {"pin_field" if item.kind == "pad" and item.owner == footprint_id
              else _FOREIGN_CAUSE[item.kind] for item in blockers}
    return next((cause for cause in _CAUSE_ORDER if cause in causes), "pin_field")


def _direction_band(info: dict[str, Any]) -> float:
    if info["source_closed"]:
        return info["source_band"]
    if info["foreign_closed"]:
        return info["foreign_band"]
    return info["pocket_band"] if info["pocket_band"] is not None else 0.0


def _blocker_rows(board: _Board, status: dict[str, dict[str, Any]], footprint_id: str
                  ) -> list[dict[str, Any]]:
    """Every foreign obstacle that closes a direction, once."""
    items = _unique([item for info in status.values() if not info["source_closed"]
                     for item in (info["blockers"] if info["foreign_closed"]
                                  else info["pocket_blockers"])
                     if not (item.kind == "pad" and item.owner == footprint_id)])
    rows = []
    for item in items:
        row = item.summary()
        if item.owner in board.footprints:
            row["reference"] = str(board.footprints[item.owner].get("reference", ""))
        rows.append(row)
    return sorted(rows, key=lambda row: (row["kind"], str(row["label"]), str(row["id"])))


def _check_pin(board: _Board, footprint: dict[str, Any], pad: dict[str, Any],
               track_width_mm: float, clearance: PinClearance,
               net_track_widths_mm: dict[str, float] | None = None) -> dict[str, Any] | None:
    """Return a sealed-fan-out finding for one pad, or ``None`` when an escape exists."""
    if not board.routed(pad):
        return None
    envelope = envelope_bounds(footprint)
    if envelope is None:
        return None
    width = board.width(pad, track_width_mm, net_track_widths_mm)
    clearance = clearance.of(pad)
    status, pitch = _direction_status(board, pad, width, clearance)
    if not all(info["closed"] for info in status.values()):
        return None

    footprint_id = footprint["object_id"]
    causes = sorted({_direction_cause(info, footprint_id) for info in status.values()})
    # The pad's own pin field, or its pin field against the board edge, is a source-envelope (B)
    # seal: no footprint move opens it.  Anything a different footprint or copper closes is (A).
    source = "pin_field" in causes and set(causes) <= {"pin_field", "board_edge"}
    classification = CLASSIFICATION_SOURCE_ENVELOPE if source else CLASSIFICATION_SINGLE_MOVEABLE
    # The headline band is the *easiest* exit's shortfall -- a pin needs only one open direction,
    # so that is how much must change (neck down, pitch, clearance) to unseal it.
    bands = {direction: _direction_band(info) for direction, info in status.items()}
    direction = min(DIRECTIONS, key=lambda name: (-bands[name], name))
    x0, y0, x1, y1 = pad_world_bbox(pad)
    env_x0, env_y0, env_x1, env_y1 = envelope
    required_cross = width + 2 * clearance
    envelope_min_band = min((x0 - env_x0), (env_x1 - x1), (env_y1 - y1),
                            (y0 - env_y0)) - required_cross
    net_name = pad.get("net_name") or ""
    blockers = _blocker_rows(board, status, footprint_id)
    finding: dict[str, Any] = {
        "kind": "pad_escape_closed",
        # A source-envelope (B) seal is informative evidence (neck down, swap the part or waive);
        # the field-level capacity verdict decides whether the field can be escaped at all.
        "blocking": not source,
        "classification": classification,
        "classification_letter": CLASSIFICATION_LETTERS[classification],
        "footprint_id": pad["footprint_id"],
        "reference": footprint["reference"],
        "pad_id": pad["object_id"],
        "pad_number": pad["number"],
        "pad_alias": f"{footprint['reference']}.{pad['number']}",
        "net_code": int(pad.get("net", 0) or 0),
        "net_name": net_name,
        "direction": direction,
        "cause": next(cause for cause in _CAUSE_ORDER if cause in causes),
        "causes": causes,
        "escape_band_mm": round(bands[direction], 6),
        "envelope_min_band_mm": round(envelope_min_band, 6),
        "pin_pitch_mm": round(pitch, 6),
        "track_width_mm": round(width, 6),
        "clearance_mm": round(clearance, 6),
        "blockers": blockers,
        "blocker_references": sorted({row["reference"] for row in blockers if "reference" in row}),
        "message": (f"{footprint['reference']} {net_name} escape band "
                    f"{bands[direction]:+.3f}mm (pin pitch {pitch:.3f} / track {width:.3f} / "
                    f"clearance {clearance:.3f})"),
    }
    if source or board.rules is None:
        return finding
    if pad["object_id"] in board.routed_pad_ids:
        # Copper already leaves this pad: whatever surrounds it now, it is not unreachable.
        finding.update(access={"kind": "already_routed"}, blocking=False)
        return finding
    # A foreign seal blocks only when the pad has no access at all at the project floors: no
    # escape at the minimum track width and no fan-out via site.
    floor = board.rules.floor_width(width)
    access: dict[str, Any] | None = None
    if floor < width - 1e-9:
        floor_status, _ = _direction_status(board, pad, floor, clearance)
        open_directions = [name for name, info in floor_status.items() if not info["closed"]]
        if open_directions:
            access = {"kind": "track_at_floor_width", "track_width_mm": round(floor, 6),
                      "directions": open_directions}
    if access is None:
        site = board.via_site(pad, floor, clearance)
        if site is not None:
            access = {"kind": "via_site", **site}
    fine = board.rules.fine()
    if access is None and fine is not None:
        # The pre-approved fine tier is used, without a question, exactly where it opens access.
        site = board.via_site(pad, floor, clearance, fine)
        if site is not None:
            access = {"kind": "via_site", "via_tier": "fine",
                      "via_diameter_mm": fine.via_diameter_mm,
                      "via_drill_mm": fine.via_drill_mm, **site}
            finding["via_tier"] = "fine"
    finding["access"] = access
    finding["blocking"] = access is None
    if access is None:
        rules = board.rules
        finding.update(_user_decision(rules))
        finding["kind"] = "pad_access_closed"
        finding["message"] = (
            f"{finding['pad_alias']} {net_name}: no escape on "
            f"{'/'.join(copper_layers_of(pad, board.copper_layers))} and no via site within "
            f"{ACCESS_REACH_MM:g} mm (track {floor:.3f} / clearance {clearance:.3f} / via "
            f"{rules.via_diameter_mm:g}/{rules.via_drill_mm:g} / edge "
            f"{rules.edge_clearance_mm:g}); closed by "
            + ", ".join(row.get("reference") or row["label"] for row in blockers))
    return finding


def _field_findings(board: _Board, footprint: dict[str, Any], track_width_mm: float,
                    pin_clearance: PinClearance, net_track_widths_mm: dict[str, float] | None
                    ) -> list[dict[str, Any]]:
    """Can a fine-pitch two-row field be escaped at all at the board's floors?

    A pad whose neighbours seal it along its row (pin field on both sides) and whose outward
    direction is closed (board edge, a foreign part, routed copper) has one way out: inward, into
    the channel between its row and the facing row.  That channel holds vias (lanes across it at
    the via diameter + clearance, along it at ``max(diameter + clearance, drill +
    hole_to_hole)``) and tracks leaving through its two ends; when it cannot hold a via lane and a
    track lane side by side, a track leaving through an end occupies the channel from its pad to
    that end.  The finding counts the pads that need the channel against the most exits any split
    between end tracks and vias can provide -- an optimistic bound, so ``blocking`` means the
    field is provably unescapable, not merely hard.
    """
    rules = board.rules
    footprint_id = footprint["object_id"]
    own_pads = board.by_footprint.get(footprint_id, [])
    clearance = pin_clearance.of_field(own_pads)
    channels: dict[tuple[str, float, float], dict[str, Any]] = {}
    for pad in own_pads:
        if not board.routed(pad) or pad["object_id"] in board.routed_pad_ids:
            continue
        width = rules.floor_width(board.width(pad, track_width_mm, net_track_widths_mm))
        field = _pin_field(pad, own_pads, width, clearance)
        row = _row_axis(field)
        if row is None:
            continue
        axis, cross = row
        facing = [name for name in cross if math.isfinite(field.ahead[name])]
        if len(facing) != 1:
            # A single row escapes across itself; an inner row of a 3+-row array is not modelled
            # here and is reported as unchecked by :func:`_unchecked_field_finding`.
            continue
        inward = facing[0]
        outward = next(name for name in cross if name != inward)
        status, _ = _direction_status(board, pad, width, clearance, directions=(outward,))
        if not status[outward]["closed"]:
            continue
        x0, y0, x1, y1 = pad_world_bbox(pad)
        gap = field.ahead[inward]
        low, high = {"up": (y1, y1 + gap), "down": (y0 - gap, y0),
                     "right": (x1, x1 + gap), "left": (x0 - gap, x0)}[inward]
        channel = channels.setdefault((axis, round(low, 3), round(high, 3)), {
            "axis": axis, "low": low, "high": high, "width": width, "demand": [],
            "sealed": [], "blockers": []})
        channel["width"] = min(channel["width"], width)
        along = pad["position"]["x_mm" if axis == "x" else "y_mm"]
        if field.closed[inward]:
            channel["sealed"].append((pad, width))  # reaches the channel only through a via
        else:
            channel["demand"].append((along, pad))
        channel["blockers"].extend(_blocker_rows(board, status, footprint_id))
    findings = []
    for channel in channels.values():
        unreachable = _unreachable(board, channel, clearance, rules)
        finding = _channel_finding(board, footprint, own_pads, channel, clearance, rules,
                                   unreachable)
        if finding is None:
            continue
        if not finding["blocking"]:
            findings.append(finding)
            continue
        fine = rules.fine()
        fine_finding = None if fine is None else _channel_finding(
            board, footprint, own_pads, channel, clearance, fine,
            _unreachable(board, channel, clearance, fine))
        if fine_finding is not None and not fine_finding["blocking"]:
            # The fine via opens the field: every pad that has to drop a via in the channel
            # gets it (those escaping into it and those only a via reaches).
            pads = sorted([pad for _, pad in channel["demand"]] + unreachable,
                          key=lambda pad: str(pad["number"]))
            fine_finding.update(
                via_tier="fine",
                fine_via_pads=[{"pad_alias": f"{footprint.get('reference', '')}.{pad['number']}",
                                "net_code": int(pad.get("net", 0) or 0),
                                "net_name": str(pad.get("net_name") or "")} for pad in pads],
                standard_via={key: finding[key] for key in (
                    "escape_capacity", "unreachable_pads", "via_diameter_mm", "via_drill_mm",
                    "message")})
            findings.append(fine_finding)
        else:
            finding.update(_user_decision(rules, fine_finding))
            findings.append(finding)
    return findings


def _unreachable(board: _Board, channel: dict[str, Any], clearance: float,
                 rules: AccessRules) -> list[dict[str, Any]]:
    """Pads sealed towards the channel that have no fan-out via site at ``rules``' via."""
    return [pad for pad, width in channel["sealed"]
            if board.via_site(pad, width, clearance, rules) is None]


def _user_decision(rules: AccessRules, fine_finding: dict[str, Any] | None = None
                   ) -> dict[str, Any]:
    """What a finding the fine tier cannot clear asks of the user: never a silent smaller via."""
    if rules.fine_via is None:
        fine: dict[str, Any] = {
            "configured": False,
            "message": "no fine via tier is configured in the fabrication profile "
                       "(kicad_project_settings.via_tiers.fine)"}
    else:
        fine = {"configured": True, "diameter_mm": rules.fine_via[0],
                "drill_mm": rules.fine_via[1], "fits": False}
        if fine_finding is not None:
            fine["escape_capacity"] = fine_finding["escape_capacity"]
            fine["message"] = fine_finding["message"]
    return {"fine_via": fine, "user_decision_required": True, "options": [
        {"option": "smaller_via",
         "detail": "a via below the profile's tiers is an extra-cost fabrication option; it "
                   "needs the user's approval and a fabrication-profile change"},
        {"option": "different_connector",
         "detail": "a part whose pin field escapes with the profile's vias"},
        {"option": "placement_change",
         "detail": "move or rotate the part, or what closes its escape, so the pads gain access"},
    ]}


def _channel_finding(board: _Board, footprint: dict[str, Any], own_pads: list[dict[str, Any]],
                     channel: dict[str, Any], clearance: float, rules: AccessRules,
                     unreachable: list[dict[str, Any]]) -> dict[str, Any] | None:
    demand = sorted(channel["demand"], key=lambda item: (item[0], item[1]["number"]))
    if not demand and not unreachable:
        return None
    axis, low, high, width = channel["axis"], channel["low"], channel["high"], channel["width"]
    gap = high - low

    def span(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        """``(along_min, along_max, across_min, across_max)`` of a box for this channel."""
        return (box[0], box[2], box[1], box[3]) if axis == "x" else (box[1], box[3], box[0], box[2])

    rows = [pad for pad in own_pads
            if abs(span(pad_world_bbox(pad))[3] - low) < 1e-3 or
            abs(span(pad_world_bbox(pad))[2] - high) < 1e-3]
    row_low = min(span(pad_world_bbox(pad))[0] for pad in rows)
    row_high = max(span(pad_world_bbox(pad))[1] for pad in rows)
    layer = copper_layers_of((demand or [(0, unreachable[0])])[0][1], board.copper_layers)[0]

    def end_lanes(along_low: float, along_high: float) -> int:
        region = ((along_low, low, along_high, high) if axis == "x"
                  else (low, along_low, high, along_high))
        free = [(low + clearance + width / 2, high - clearance - width / 2)]
        for item in board.index.near(region, 0.0):
            if item.kind == "envelope" or not item.on_layer(layer):  # copper and the edge only
                continue
            item_along_low, item_along_high, item_low, item_high = span(item.box)
            if item_along_high <= along_low + 1e-9 or item_along_low >= along_high - 1e-9:
                continue  # the rows themselves end where the region starts
            reach = (rules.edge_clearance_mm if item.kind == "board_edge" else clearance)
            blocked = (item_low - reach - width / 2, item_high + reach + width / 2)
            free = [piece for start, end in free for piece in
                    ((start, min(end, blocked[0])), (max(start, blocked[1]), end))
                    if piece[1] >= piece[0] - 1e-9]
        return sum(int(math.floor(max(0.0, end - start) / (width + clearance) + 1e-9)) + 1
                   for start, end in free if end >= start - 1e-9)

    lanes_low = end_lanes(row_low - ACCESS_REACH_MM, row_low)
    lanes_high = end_lanes(row_high, row_high + ACCESS_REACH_MM)
    diameter, drill = rules.via_diameter_mm, rules.via_drill_mm
    via_lanes = max(0, int(math.floor((gap - clearance) / (diameter + clearance) + 1e-9)))
    via_pitch = max(drilled_keepout_mm(diameter / 2, drill / 2, clearance, rules.hole_clearance_mm)
                    + diameter / 2, drill + rules.hole_to_hole_mm)
    vias_alone = via_lanes * via_count(row_low, row_high, via_pitch)
    exclusive = gap < diameter + width + 3 * clearance - 1e-9
    positions = [along for along, _ in demand]
    count = len(positions)
    if not exclusive:
        capacity = lanes_low + lanes_high + vias_alone
    else:
        # A track leaving through an end fills the channel from its pad to that end, so the low
        # ``a`` pads take the low end, the high ``b`` pads the high end, and vias go between.
        keep = width / 2 + clearance + diameter / 2
        capacity = 0
        for low_exits in range(min(lanes_low, count) + 1):
            for high_exits in range(min(lanes_high, count - low_exits) + 1):
                start = positions[low_exits - 1] + keep if low_exits else row_low
                end = positions[count - high_exits] - keep if high_exits else row_high
                capacity = max(capacity, low_exits + high_exits +
                               via_lanes * via_count(start, end, via_pitch))
    blocking = count > capacity or bool(unreachable)
    reference = str(footprint.get("reference", ""))
    blockers = sorted({(row["kind"], row.get("reference") or row["label"])
                       for row in channel["blockers"]})
    return {
        "kind": "pin_field_escape_capacity",
        "blocking": blocking,
        "classification": CLASSIFICATION_SOURCE_ENVELOPE,
        "classification_letter": CLASSIFICATION_LETTERS[CLASSIFICATION_SOURCE_ENVELOPE],
        "footprint_id": footprint["object_id"],
        "reference": reference,
        "row_axis": axis,
        "channel_gap_mm": round(gap, 6),
        "demand_pad_count": count,
        "demand_pads": [f"{reference}.{pad['number']}" for _, pad in demand],
        "unreachable_pads": [f"{reference}.{pad['number']}" for pad in unreachable],
        "outward_blockers": [{"kind": kind, "label": label} for kind, label in blockers],
        "via_lanes": via_lanes,
        "via_pitch_mm": round(via_pitch, 6),
        "via_sites_alone": vias_alone,
        "end_track_lanes": [lanes_low, lanes_high],
        "vias_and_tracks_exclusive": exclusive,
        "escape_capacity": capacity,
        "track_width_mm": round(width, 6),
        "clearance_mm": round(clearance, 6),
        "via_diameter_mm": diameter,
        "via_drill_mm": drill,
        "message": (f"{reference}: {count} pads can only escape into the {gap:.3f} mm channel "
                    f"between its rows, which holds at most {capacity} exits (via "
                    f"{diameter:g}/{drill:g} at {via_pitch:.3f} mm pitch in {via_lanes} lane(s), "
                    f"{lanes_low}+{lanes_high} tracks out of its ends)"
                    + (f"; {len(unreachable)} pads cannot reach it" if unreachable else "")),
    }


def _lattice_neighbours(cells: list[tuple[float, float, float, dict[str, Any]]], along: int
                        ) -> dict[int, dict[str, tuple[float, int]]]:
    """Nearest same-size neighbour of every cell on each side along axis ``along`` (0 x, 1 y).

    Cells whose cross coordinate agrees within :data:`LATTICE_ALIGNMENT_MM` form one line; within
    a line only the adjacent cell is a neighbour, and only when the two pads are of similar size,
    so an exposed pad between two QFN side pins is never a lattice member.
    """
    across = 1 - along
    order = sorted(range(len(cells)), key=lambda index: (cells[index][across], cells[index][along]))
    lines: list[list[int]] = []
    for index in order:
        if lines and abs(cells[index][across] - cells[lines[-1][0]][across]) <= \
                LATTICE_ALIGNMENT_MM:
            lines[-1].append(index)
        else:
            lines.append([index])
    found: dict[int, dict[str, tuple[float, int]]] = {}
    for line in lines:
        line.sort(key=lambda index: cells[index][along])
        for first, second in zip(line, line[1:]):
            ratio = cells[first][2] / max(cells[second][2], 1e-9)
            if not 0.5 <= ratio <= 2.0:
                continue
            distance = cells[second][along] - cells[first][along]
            found.setdefault(first, {})["+"] = (distance, second)
            found.setdefault(second, {})["-"] = (distance, first)
    return found


def _unchecked_field_finding(board: _Board, footprint: dict[str, Any]) -> dict[str, Any] | None:
    """An explicit "escape capacity not checked" finding for a pad array of three or more rows.

    The field model above reasons about one row or two facing rows.  A BGA/LGA-style array has
    interior pads -- a lattice neighbour on all four sides -- whose escape runs between other pads
    or through a via, and nothing here measures that.  Detection is pad geometry only, in the
    footprint frame: pads with a unique number (a thermal-pad grid shares one), similar size, on a
    regular lattice, and an interior pad on a routed net that differs from a neighbour's (an
    all-GND thermal array needs no escape).  Blocking, because a gate that cannot evaluate a
    field must not report it as passing; the finding says so instead of skipping it silently.
    """
    pads = board.by_footprint.get(footprint["object_id"], [])
    numbers: dict[str, int] = {}
    for pad in pads:
        numbers[str(pad.get("number"))] = numbers.get(str(pad.get("number")), 0) + 1
    cells = []
    for pad in pads:
        if numbers[str(pad.get("number"))] != 1 or pad.get("pad_type") == "np_thru_hole" or \
                not copper_layers_of(pad, board.copper_layers):
            continue
        local, size = pad.get("local_position") or {}, pad.get("size") or {}
        cells.append((float(local.get("x_mm", 0.0)), float(local.get("y_mm", 0.0)),
                      max(float(size.get("x_mm", 0.0)), float(size.get("y_mm", 0.0))), pad))
    if len(cells) < 9:
        return None
    neighbours = (_lattice_neighbours(cells, 0), _lattice_neighbours(cells, 1))
    pitches = [min((step[0] for item in axis.values() for step in item.values()), default=0.0)
               for axis in neighbours]
    if not all(pitches):
        return None

    def near(index: int, axis: int) -> list[int]:
        steps = neighbours[axis].get(index, {})
        return [step[1] for step in steps.values()
                if step[0] <= LATTICE_NEIGHBOUR_PITCHES * pitches[axis] + 1e-9]

    interior = []
    for index, (_, _, _, pad) in enumerate(cells):
        adjacent = near(index, 0) + near(index, 1)
        if len(adjacent) == 4 and board.routed(pad) and any(
                int(cells[other][3].get("net", 0) or 0) != int(pad.get("net", 0) or 0)
                for other in adjacent):
            interior.append(pad)
    if not interior:
        return None
    members = [cell for index, cell in enumerate(cells) if near(index, 0) or near(index, 1)]
    rows = len({round(cell[1] / LATTICE_ALIGNMENT_MM) for cell in members})
    columns = len({round(cell[0] / LATTICE_ALIGNMENT_MM) for cell in members})
    reference = str(footprint.get("reference", ""))
    aliases = sorted((f"{reference}.{pad['number']}" for pad in interior), key=_natural_key)
    return {
        "kind": "pin_field_escape_unchecked",
        "blocking": True,
        "classification": CLASSIFICATION_SOURCE_ENVELOPE,
        "classification_letter": CLASSIFICATION_LETTERS[CLASSIFICATION_SOURCE_ENVELOPE],
        "footprint_id": footprint["object_id"],
        "reference": reference,
        "library_id": str(footprint.get("library_id") or ""),
        "row_count": min(rows, columns),
        "lattice_rows_columns": [rows, columns],
        "lattice_pitch_mm": [round(pitches[0], 6), round(pitches[1], 6)],
        "interior_pad_count": len(interior),
        "interior_pads": aliases[:FIELD_PAD_LIMIT],
        "interior_pads_truncated": len(aliases) > FIELD_PAD_LIMIT,
        "message": (f"{reference}: escape capacity not checked -- {rows}x{columns} pad array, "
                    f"{len(interior)} interior pads must escape between other pads or by via, "
                    f"which the placement gate does not evaluate; prove the fan-out (escape "
                    f"pattern, via-in-pad or HDI) or have the user accept it"),
    }


def unchecked_pin_fields(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Every 3+-row pad array on ``graph`` as the gate's blocking ``pin_field_escape_unchecked``.

    The detection :func:`fanout_feasibility` runs per footprint, for callers that only need the
    arrays (pcb-review checks them independently of the placement gate).
    """
    board = _Board(graph, None)
    found = (_unchecked_field_finding(board, footprint)
             for footprint in graph["objects"]["footprints"])
    return sorted((item for item in found if item is not None),
                  key=lambda item: _natural_key(item["reference"]))


def pin_field_escape_regions(graph: dict[str, Any], *, track_width_mm: float,
                             clearance: PinClearance,
                             net_track_widths_mm: dict[str, float] | None = None,
                             access_rules: AccessRules | None = None) -> list[dict[str, Any]]:
    """Where the tracks of each fine-pitch row must leave their footprint, in board coordinates.

    A row is fine-pitch exactly when the field model above calls it one: its pads are sealed along
    the row by their own neighbours at the floor track width.  Each such row reserves its outward
    fan -- the row's span, :data:`ACCESS_REACH_MM` deep beyond its outer pad edge, the reach the
    access check already treats as the fan-out zone -- and a two-row field also reserves the two
    ends of the channel between its rows, the ``ACCESS_REACH_MM`` the capacity verdict counts end
    tracks in.  Inner rows of a 3+-row array are not modelled (see ``pin_field_escape_unchecked``).
    """
    board = _Board(graph, access_rules)
    width_scalar = float(track_width_mm)
    depth = ACCESS_REACH_MM
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for footprint in graph["objects"]["footprints"]:
        footprint_id = footprint["object_id"]
        own_pads = board.by_footprint.get(footprint_id, [])
        for pad in own_pads:
            if not board.routed(pad):
                continue
            width = board.width(pad, width_scalar, net_track_widths_mm)
            if access_rules is not None:
                width = access_rules.floor_width(width)
            field = _pin_field(pad, own_pads, width, clearance.of(pad))
            row = _row_axis(field)
            if row is None:
                continue
            axis, cross = row
            facing = [name for name in cross if math.isfinite(field.ahead[name])]
            if len(facing) == 2:
                continue
            x0, y0, x1, y1 = pad_world_bbox(pad)
            along = (x0, x1) if axis == "x" else (y0, y1)
            for direction in cross:
                if direction in facing:
                    gap = field.ahead[direction]
                    low, high = {"up": (y1, y1 + gap), "down": (y0 - gap, y0),
                                 "right": (x1, x1 + gap), "left": (x0 - gap, x0)}[direction]
                    key = (footprint_id, "channel_ends", axis, round(low, 3), round(high, 3))
                    group = groups.setdefault(key, {"region": "channel_ends", "direction": None,
                                                    "low": low, "high": high})
                else:
                    edge = {"up": y1, "down": y0, "right": x1, "left": x0}[direction]
                    centre = pad["position"]["y_mm" if axis == "x" else "x_mm"]
                    key = (footprint_id, "outward_fan", axis, direction, round(centre, 2))
                    group = groups.setdefault(key, {"region": "outward_fan",
                                                    "direction": direction, "edge": edge})
                    group["edge"] = (max(group["edge"], edge) if direction in {"up", "right"}
                                     else min(group["edge"], edge))
                group.update(footprint=footprint, axis=axis)
                group.setdefault("pads", []).append(pad)
                group["along"] = (min(group.get("along", along)[0], along[0]),
                                  max(group.get("along", along)[1], along[1]))
    regions = []
    for group in groups.values():
        if len(group["pads"]) < 2:
            continue
        start, end = group["along"]
        if group["region"] == "channel_ends":
            spans = [((start - depth, start), (group["low"], group["high"])),
                     ((end, end + depth), (group["low"], group["high"]))]
        else:
            edge = group["edge"]
            outward = (edge, edge + depth) if group["direction"] in {"up", "right"} \
                else (edge - depth, edge)
            spans = [((start, end), outward)]
        boxes = [(along[0], cross[0], along[1], cross[1]) if group["axis"] == "x"
                 else (cross[0], along[0], cross[1], along[1]) for along, cross in spans]
        pads = group["pads"]
        regions.append({
            "footprint_id": group["footprint"]["object_id"],
            "reference": str(group["footprint"].get("reference", "")),
            "region": group["region"], "axis": group["axis"], "direction": group["direction"],
            "boxes": boxes,
            "pad_numbers": sorted({str(pad["number"]) for pad in pads}, key=_natural_key),
            "net_names": sorted({str(pad.get("net_name") or "") for pad in pads} - {""}),
            "layers": sorted({layer for pad in pads
                              for layer in copper_layers_of(pad, board.copper_layers)}),
        })
    return sorted(regions, key=lambda item: (item["reference"], item["region"], item["axis"],
                                             str(item["direction"]), item["boxes"][0]))


def fanout_feasibility(graph: dict[str, Any], *, track_width_mm: float, clearance: PinClearance,
                       footprint_ids: list[str] | None = None,
                       net_track_widths_mm: dict[str, float] | None = None,
                       access_rules: AccessRules | None = None) -> dict[str, Any]:
    """Evaluate pad fan-out feasibility for every multi-pad net on the board.

    Read-only, deterministic, and deliberately local: it decides whether each pin has at least one
    geometry-feasible escape direction under the given track/clearance rules, without running any
    route.  Sealed pins are returned as ``pad_escape_closed`` findings carrying the shared
    ``classification`` vocabulary (see ``docs/pcb-placement-fanout.md``).

    ``net_track_widths_mm`` is a ``{str(net_code) | net_name: width_mm}`` map.  When a pad's net has an entry
    (e.g. a Power netclass at 0.5 mm when the scalar is 0.25 mm), the wider track width is used for
    that pad's escape band check, so the placement gate naturally reserves a wider channel for the
    net to escape.  Omitted nets use the scalar ``track_width_mm``.

    With ``access_rules`` (the project floors) a foreign seal is checked once more at the minimum
    track width and for a fan-out via site: only a pad with neither is blocking, as
    ``pad_access_closed``.  The fine-pitch two-row fields are then judged as a whole
    (``field_findings``, kind ``pin_field_escape_capacity``).  Where the standard via leaves a
    pad or field closed, the profile's fine via (``access_rules.fine_via``) is tried: a finding it
    clears is non-blocking with ``via_tier: "fine"`` and its nets land in
    ``via_tiers.fine_via_nets``; one it does not clear blocks with ``user_decision_required`` and
    the ``options``.  Without ``access_rules`` every foreign seal blocks and no field verdict is
    computed.  A pad array of three or more rows is never judged; it always gets a blocking
    ``pin_field_escape_unchecked`` field finding instead.
    """
    width = float(track_width_mm)
    if width <= 0 or not math.isfinite(width):
        raise ValueError("track_width_mm must be positive and finite")

    net_track_widths_mm = normalize_net_track_widths(graph, net_track_widths_mm)
    board = _Board(graph, access_rules)
    scope = set(footprint_ids or [])
    if scope:
        missing = scope - set(board.by_footprint)
        if missing:
            raise ValueError(f"fan-out feasibility footprint targets are missing: {sorted(missing)}")

    findings: list[dict[str, Any]] = []
    field_findings: list[dict[str, Any]] = []
    for footprint in graph["objects"]["footprints"]:
        if scope and footprint["object_id"] not in scope:
            continue
        for pad in board.by_footprint.get(footprint["object_id"], []):
            finding = _check_pin(board, footprint, pad, width, clearance, net_track_widths_mm)
            if finding is not None:
                findings.append(finding)
        if access_rules is not None:
            field_findings.extend(_field_findings(board, footprint, width, clearance,
                                                  net_track_widths_mm))
        unchecked = _unchecked_field_finding(board, footprint)
        if unchecked is not None:
            field_findings.append(unchecked)

    findings.sort(key=lambda item: (item["reference"], item["net_name"], item["pad_number"]))
    field_findings.sort(key=lambda item: (item["reference"], item["kind"],
                                          item.get("row_axis", ""),
                                          item.get("channel_gap_mm", 0.0)))
    track_width_source = "per_net" if net_track_widths_mm else "scalar"
    return {
        "schema_version": FANOUT_SCHEMA,
        "track_width_mm": round(width, 6),
        "clearance_mm": round(clearance.floor, 6),
        "clearance_source": "rules_model_per_pin",
        "required_track_band_mm": round(width + 2 * clearance.floor, 6),
        "track_width_source": track_width_source,
        "access_rules": access_rules.as_dict() if access_rules is not None else None,
        "checked_pad_count": sum(1 for pad in graph["objects"]["pads"]
                                 if int(pad.get("net", 0) or 0) > 0),
        "sealed_pad_count": len(findings),
        "blocking_sealed_pad_count": sum(1 for item in findings if item["blocking"]),
        "informative_sealed_pad_count": sum(1 for item in findings if not item["blocking"]),
        "pad_access_closed_count": sum(1 for item in findings
                                       if item["kind"] == "pad_access_closed"),
        "sealed_net_count": len({item["net_code"] for item in findings}),
        "sealed_footprint_count": len({item["footprint_id"] for item in findings}),
        "findings": findings,
        "field_blocking_count": sum(1 for item in field_findings if item["blocking"]),
        "field_unchecked_count": sum(1 for item in field_findings
                                     if item["kind"] == "pin_field_escape_unchecked"),
        "field_findings": field_findings,
        "via_tiers": (_via_tier_assignment(access_rules, findings, field_findings)
                      if access_rules is not None else None),
    }


def _via_tier_assignment(rules: AccessRules, findings: list[dict[str, Any]],
                         field_findings: list[dict[str, Any]]) -> dict[str, Any]:
    """The nets the gate gives the fine via, each with its pads and why.

    ``fine_via_nets`` is what ``assign_fine_vias`` writes into the candidate rules; routing then
    drops the fine via on exactly these nets.
    """
    rows: dict[str, dict[str, Any]] = {}

    def add(net_name: str, alias: str, reason: str) -> None:
        row = rows.setdefault(net_name, {"net_name": net_name, "pads": [], "reasons": []})
        if alias not in row["pads"]:
            row["pads"].append(alias)
        if reason not in row["reasons"]:
            row["reasons"].append(reason)

    standard = f"{rules.via_diameter_mm:g}/{rules.via_drill_mm:g}"
    for item in findings:
        if item.get("via_tier") == "fine" and item.get("net_name"):
            add(item["net_name"], item["pad_alias"],
                f"pad_access_closed {item['pad_alias']}: no {standard} via site within "
                f"{ACCESS_REACH_MM:g} mm and no escape track; a fine via fits")
    for item in field_findings:
        if item.get("via_tier") != "fine":
            continue
        reason = (f"pin_field_escape_capacity {item['reference']}: {standard} vias give "
                  f"{item['standard_via']['escape_capacity']} exits for "
                  f"{item['demand_pad_count']} pads"
                  + (f" and leave {len(item['standard_via']['unreachable_pads'])} pads without "
                     "a via site" if item["standard_via"]["unreachable_pads"] else "")
                  + f"; fine vias give {item['escape_capacity']}")
        for pad in item["fine_via_pads"]:
            if pad["net_name"]:
                add(pad["net_name"], pad["pad_alias"], reason)
    for row in rows.values():
        row["pads"].sort()
    return {
        "standard": {"diameter_mm": rules.via_diameter_mm, "drill_mm": rules.via_drill_mm,
                     "source": rules.sources.get("via")},
        "fine": ({"diameter_mm": rules.fine_via[0], "drill_mm": rules.fine_via[1]}
                 if rules.fine_via else None),
        "fine_via_nets": [rows[name] for name in sorted(rows)],
    }


def classify_pad_escape_deficits(graph: dict[str, Any],
                                 pad_escape_deficits: list[dict[str, Any]],
                                 track_width_mm: float, clearance: PinClearance,
                                 net_track_widths_mm: dict[str, float] | None = None,
                                 ) -> list[dict[str, Any]]:
    """Classify coarse-plan ``pad_escape_deficits`` as source- or neighbor-envelope.

    ``pad_escape_deficits`` is the ``layout_feedback.pad_escape_deficits`` list the
    global/negotiated planner emits (each item carries ``pad_id``, ``demand``,
    ``capacity``, ``deficit`` and per-direction ``directions``).  Each is classified:

    * ``source_envelope`` -- the pad's own fine-pitch pin field limits the escape
      (the classic connector seal).  The displacement skill's fine-pitch skip
      exception applies to these only.
    * ``neighbor_envelope`` -- a normal-pitch pad whose escape is blocked by a
      DIFFERENT footprint's envelope.  This is a placement defect: the displacement
      stage must move the blocking footprint (named in ``blocker_footprint_ids`` /
      ``blocker_references``) rather than carry the deficit to routing.

    The per-direction rule: a direction is neighbour-blocked when a foreign
    footprint envelope sits inside the required escape band AND the pad's own pin
    field does not already seal it.  When any such direction exists the deficit is
    ``neighbor_envelope``; otherwise ``source_envelope``.  A deficit whose pad is
    missing from the graph is left ``classification: null`` and is never acted on.
    """
    if not isinstance(pad_escape_deficits, list):
        return []
    net_track_widths_mm = normalize_net_track_widths(graph, net_track_widths_mm)
    board = _Board(graph, None)
    footprints = board.footprints
    pads = {item["object_id"]: item for item in graph["objects"]["pads"]}

    result: list[dict[str, Any]] = []
    for deficit in pad_escape_deficits:
        if not isinstance(deficit, dict):
            continue
        pad_id = deficit.get("pad_id")
        entry: dict[str, Any] = {
            "pad_id": pad_id,
            "reference": deficit.get("reference"),
            "pad_number": deficit.get("pad_number"),
            "demand": deficit.get("demand"),
            "capacity": deficit.get("capacity"),
            "deficit": deficit.get("deficit"),
            "directions": list(deficit.get("directions") or []),
        }
        pad = pads.get(pad_id)
        footprint = footprints.get((pad or {}).get("footprint_id"))
        if pad is None or footprint is None:
            entry["classification"] = None
            result.append(entry)
            continue
        try:
            status, pitch = _direction_status(
                board, pad, board.width(pad, track_width_mm, net_track_widths_mm),
                clearance.of(pad), pockets=False)
        except (ValueError, KeyError, TypeError):
            entry["classification"] = None
            result.append(entry)
            continue
        # Neighbour-blocked: another footprint closes a direction the pin field leaves open.
        neighbour = {direction: [item.owner for item in info["blockers"]
                                 if item.owner in footprints]
                     for direction, info in status.items() if not info["source_closed"]}
        foreign_dirs = [direction for direction, owners in neighbour.items() if owners]
        blockers = sorted({owner for direction in foreign_dirs for owner in neighbour[direction]})
        entry["classification"] = (
            DEFICIT_NEIGHBOR_ENVELOPE if foreign_dirs else DEFICIT_SOURCE_ENVELOPE)
        entry["pin_pitch_mm"] = round(pitch, 6)
        entry["blocker_footprint_ids"] = blockers
        entry["blocker_references"] = [
            str(footprints[item].get("reference", "")) for item in blockers if item in footprints
        ]
        enriched_directions = []
        for direction in entry["directions"]:
            if not isinstance(direction, dict):
                enriched_directions.append(direction)
                continue
            info = status.get(direction.get("direction"), {})
            if direction.get("direction") in foreign_dirs:
                cause = "foreign_envelope"
            elif info.get("source_closed"):
                cause = "pin_field"
            else:
                cause = "open"
            enriched_directions.append({**direction, "cause": cause})
        entry["directions"] = enriched_directions
        result.append(entry)
    return result


def neighbor_envelope_blocking_findings(graph: dict[str, Any],
                                        pad_escape_deficits: list[dict[str, Any]],
                                        track_width_mm: float, clearance: PinClearance,
                                        net_track_widths_mm: dict[str, float] | None = None,
                                        ) -> list[dict[str, Any]]:
    """Blocking ``pad_escape_closed`` findings for neighbor-envelope deficits.

    A ``neighbor_envelope`` deficit with total escape capacity 0 in every direction
    is the escape-corridor hard constraint: a different footprint's envelope seals
    a normal-pitch pad's escape, so the displacement stage must act on it rather
    than carry it to routing.  The finding names the blocking footprint.

    A ``source_envelope`` deficit is deliberately NOT raised here: ``fanout_``
    ``feasibility`` already reports the pad's own-footprint seal, and that is the
    informative skip case the displacement skill keeps.
    """
    classified = classify_pad_escape_deficits(
        graph, pad_escape_deficits, track_width_mm, clearance, net_track_widths_mm)
    findings: list[dict[str, Any]] = []
    pads = {item["object_id"]: item for item in graph["objects"]["pads"]}
    for entry in classified:
        if entry.get("classification") != DEFICIT_NEIGHBOR_ENVELOPE:
            continue
        capacity = sum(int(direction.get("capacity", 0))
                       for direction in entry.get("directions", []) if isinstance(direction, dict))
        if capacity != 0:
            continue
        pad = pads.get(entry.get("pad_id"))
        if pad is None:
            continue
        blockers = entry.get("blocker_references") or []
        findings.append({
            "kind": "pad_escape_closed",
            "blocking": True,
            "classification": CLASSIFICATION_SINGLE_MOVEABLE,
            "classification_letter": CLASSIFICATION_LETTERS[CLASSIFICATION_SINGLE_MOVEABLE],
            "footprint_id": pad["footprint_id"],
            "reference": entry.get("reference") or str(pad.get("reference", "")),
            "pad_id": entry["pad_id"],
            "pad_number": entry.get("pad_number") or pad.get("number"),
            "net_code": int(pad.get("net", 0)),
            "net_name": str(pad.get("net_name", "")),
            "direction": "neighbor_envelope",
            "cause": "foreign_envelope",
            "causes": ["foreign_envelope"],
            "escape_band_mm": 0.0,
            "pin_pitch_mm": entry.get("pin_pitch_mm"),
            "track_width_mm": round(float(track_width_mm), 6),
            "clearance_mm": round(clearance.of(pad), 6),
            "deficit_demand": entry.get("demand"),
            "deficit_capacity": entry.get("capacity"),
            "blocker_footprint_ids": entry.get("blocker_footprint_ids") or [],
            "blocker_references": blockers,
            "message": (
                f"{entry.get('reference') or ''} {pad.get('net_name') or ''} "
                f"neighbor-envelope escape sealed (capacity 0/"
                f"{entry.get('demand') or 0} in all directions; "
                f"blocker {', '.join(blockers) or 'unknown'})"),
        })
    return findings


__all__ = [
    "FANOUT_SCHEMA",
    "CLASSIFICATION_SINGLE_MOVEABLE",
    "CLASSIFICATION_SOURCE_ENVELOPE",
    "CLASSIFICATION_MECHANICAL",
    "CLASSIFICATION_BUDGET",
    "CLASSIFICATION_LETTERS",
    "DEFICIT_SOURCE_ENVELOPE",
    "DEFICIT_NEIGHBOR_ENVELOPE",
    "CHANNEL_TOLERANCE_MM",
    "AccessRules",
    "normalize_net_track_widths",
    "fanout_feasibility",
    "pin_field_escape_regions",
    "unchecked_pin_fields",
    "classify_pad_escape_deficits",
    "neighbor_envelope_blocking_findings",
]
