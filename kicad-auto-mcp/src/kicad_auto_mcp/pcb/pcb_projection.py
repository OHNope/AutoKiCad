"""Layered projections of a board, and the semantic diff between two of them.

A visual diff (KiBot's ``diff`` output, KiRI) says where plotted pixels changed. This says what
changed in board terms: which footprint moved, which pad changed net, which pads a net's copper
now joins. A projection keeps one concern of a board and drops the rest, so two boards are
equivalent for a reader when every layer it reads is equal.

- parts: footprints keyed by the schematic symbol path they are bound to, so re-annotation reads
  as a changed reference rather than a removed and an added part. Value, library id, properties,
  attributes and pin annotations.
- netlist: the pads each named net joins.
- placement: side, position, rotation and lock of each footprint.
- footprints: each footprint's library definition: pads in footprint-local coordinates,
  graphics, models, footprint rule areas.
- routing: per net, which pads copper already joins, from the traversal behind
  ``report_pcb_open_connections`` (tracks, arcs, vias, pad layer bridges, filled same-net zones).
- copper: per net, straight tracks with touching collinear pieces merged, arcs, vias and the
  number of teardrops. KiCad splitting or merging a straight run is not a change; moving,
  widening or re-layering one is. Teardrops are counted only: KiCad regenerates them as zones
  with fresh UUIDs.
- zones: zone and rule-area outlines and settings, keyed by UUID.
- zone_fill: filled area per zone and layer. It follows from everything around the zone.
- board: Edge.Cuts outline, layer table, setup without plot settings, copper graphics.
- rules: the project's net_settings and board design_settings, and the .kicad_dru text.
- presentation: footprint text placement and non-copper board graphics.

Coordinates are rounded to 0.1 um and angles normalised to [0, 360), which absorbs what a KiCad
re-save does to unchanged items, and fields a file-format upgrade adds or drops at their default
value are left out. UUIDs serve as identity only and never reach a diff.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from ..core.sexpr_lite import Symbol, child as _child, children as _children, tag as _tag
from ..core.geometry import polygon_twice_area
from ..core.hash_utils import canonical_json_bytes, sha256_ref
from .pcb_board import (_decode_board_bytes, _load_text, _parse_pcb_graph, _unplace, _zone_layers,
                        board_copper_layers)
from .pcb_connectivity_analysis import net_open_connection_components
from .pcb_design_rules import project_sibling
from ..core.fileio import project_rules_document
from .pcb_project_rules import _diff as _document_diff
from .pcb_project_rules import _grouped_changes
from ..sch.schematic_projection import capped_items, drop_empty_categories, put_unique


PROJECTION_SCHEMA = "pcb_projection.v1"
ELECTRICAL_LAYERS = ("parts", "netlist")
LAYERS = (*ELECTRICAL_LAYERS, "placement", "footprints", "routing", "copper", "zones", "zone_fill",
          "board", "rules", "presentation")
_DIFF_LIMIT = 20
_GRAPHICS = {"fp_line", "fp_rect", "fp_arc", "fp_poly", "fp_circle", "fp_curve", "fp_text_box"}
# Footprint children that belong to the library definition rather than to this placement.
_DEFINITION = _GRAPHICS | {"model", "descr", "tags", "units", "private_layers",
                           "duplicate_pad_numbers_are_jumpers", "jumper_pad_groups",
                           "net_tie_pad_groups", "dimension"}
# Read elsewhere (identity, placement, presentation) or never compared (embedded payloads).
_FOOTPRINT_ELSEWHERE = {"at", "transform", "layer", "uuid", "tstamp", "locked", "property", "fp_text", "path",
                        "group", "embedded_fonts", "embedded_files"}
_PAD_ANNOTATIONS = {"net", "uuid", "tstamp", "pintype", "pinfunction"}
_BOARD_GRAPHICS = {"gr_line", "gr_rect", "gr_arc", "gr_poly", "gr_circle", "gr_curve", "gr_text",
                   "gr_text_box", "dimension", "image", "target"}
_ZONE_ELSEWHERE = {"uuid", "tstamp", "net", "net_name", "layer", "layers", "polygon",
                   "filled_polygon", "hatch", "name"}
# Fields a KiCad file-format upgrade adds or drops at their default value, by owner. Kept, a
# board re-saved by a newer KiCad would differ from itself.
_UPGRADE_DEFAULTS: dict[str, dict[str, Any]] = {
    "footprint": {"duplicate_pad_numbers_are_jumpers": ["no"]},
    "setup": {"covering": [["front", "no"], ["back", "no"]],
              "plugging": [["front", "no"], ["back", "no"]],
              "capping": ["no"], "filling": ["no"]},
    "zone": {"filled_areas_thickness": ["no"]},
    "fill": {"island_removal_mode": [0.0]},
}
_JOIN_TOLERANCE_MM = 1e-4
_FILL_TOLERANCE = (0.01, 0.005)  # mm^2 and relative: smaller fill moves are refill noise.


def _mm(value: Any) -> float:
    return round(float(value), 4) + 0.0


def _angle(value: Any) -> float:
    return round(float(value) % 360.0, 3) % 360.0 + 0.0


def _head(node: Any) -> str:
    return _tag(node[0]) if isinstance(node, list) and node and not isinstance(node[0], list) \
        else ""


def _scalar(value: Any) -> Any:
    if isinstance(value, Symbol):
        return value.value()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _mm(value)
    return value


def _plain(node: Any) -> Any:
    """An s-expression as nested JSON lists: rounded, without UUIDs, angles in [0, 360)."""
    if not isinstance(node, list):
        return _scalar(node)
    items = [_plain(item) for item in node if _head(item) not in {"uuid", "tstamp"}]
    if _head(node) == "at" and len(items) == 4 and isinstance(items[3], float):
        items[3] = _angle(items[3])
    return items


def _text(node: list[Any] | None, head: str) -> str:
    child = _child(node, head) if node else None
    return str(_scalar(child[1])) if child and len(child) > 1 else ""


def _sorted(values: list[Any]) -> list[Any]:
    return sorted(values, key=canonical_json_bytes)


def _fingerprint(value: Any) -> str:
    return sha256_ref(canonical_json_bytes(value))


def _footprint_keys(nodes: list[list[Any]], references: list[str]) -> list[str]:
    """Identity per footprint: its schematic symbol path, else its reference; UUID breaks ties."""
    bases = [f"path:{path}" if (path := _text(node, "path")) else f"ref:{reference}"
             for node, reference in zip(nodes, references)]
    counts = Counter(bases)
    return [base if counts[base] == 1 else f"{base}#{_text(node, 'uuid') or index}"
            for index, (base, node) in enumerate(zip(bases, nodes))]


def _pad_definition(pad: list[Any], rotation: float) -> list[Any]:
    """A pad as its library defines it: footprint-local pose, no net or pin annotation."""
    items: list[Any] = []
    for item in pad[1:]:
        head = _head(item)
        if head in _PAD_ANNOTATIONS:
            continue
        if head == "at":
            angle = float(item[3]) if len(item) > 3 else 0.0
            items.append(["at", _mm(item[1]), _mm(item[2]), _angle(angle - rotation)])
        else:
            items.append(_plain(item))
    return items


def _footprint_zone(zone: list[Any], origin: dict[str, float], rotation: float, affine: bool) -> list[Any]:
    """A footprint rule area or zone in footprint-local coordinates (the file stores board ones)."""
    items: list[Any] = []
    for child in zone[1:]:
        head = _head(child)
        if head in {"uuid", "tstamp", "net", "net_name", "filled_polygon"} or _upgrade_default(
                "zone", head, _plain(child[1:])):
            continue
        if head == "fill":
            items.append(["fill", *_fill_settings(child)])
        elif head == "polygon":
            points = [{"x_mm": float(item[1]), "y_mm": float(item[2])}
                      for item in _children(_child(child, "pts") or [], "xy")]
            local = points if affine else [_unplace(point, origin, rotation) for point in points]
            items.append(["polygon", [[_mm(point["x_mm"]), _mm(point["y_mm"])] for point in local]])
        else:
            items.append(_plain(child))
    return items


def _upgrade_default(owner: str, head: str, value: Any) -> bool:
    defaults = _UPGRADE_DEFAULTS[owner]
    return head in defaults and defaults[head] == value


def _footprint_layers(node: list[Any], graph_footprint: dict[str, Any]
                      ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """(parts, footprints, placement, presentation) records of one footprint."""
    rotation = float(graph_footprint["rotation_deg"])
    properties: dict[str, Any] = {}
    fields: dict[str, Any] = {}
    for prop in _children(node, "property"):
        name = str(_scalar(prop[1])) if len(prop) > 1 else ""
        if name not in {"Reference", "Value"}:
            put_unique(properties, name, _scalar(prop[2]) if len(prop) > 2 else "")
        put_unique(fields, name, _plain(prop[3:]))
    settings: dict[str, Any] = {}
    definition: dict[str, list[Any]] = defaultdict(list)
    pins: dict[str, Any] = {}
    for child in node[2:]:
        head = _head(child)
        if not head or head in _FOOTPRINT_ELSEWHERE or _upgrade_default(
                "footprint", head, _plain(child[1:])):
            continue
        if head == "pad":
            definition["pads"].append(_pad_definition(child, rotation))
            annotation = [_text(child, "pinfunction"), _text(child, "pintype")]
            if any(annotation):
                put_unique(pins, str(_scalar(child[1])) if len(child) > 1 else "", annotation)
        elif head == "zone":
            definition["zone"].append(_footprint_zone(child, graph_footprint["position"],
                                                      rotation, _child(node, "transform") is not None))
        elif head in _DEFINITION:
            # A graphic's net is netlist content, and KiCad drops it from non-copper graphics.
            definition[head].append([_plain(item) for item in child[1:] if _head(item) != "net"])
        else:
            put_unique(settings, head, _plain(child[1:]))
    part = {
        "reference": graph_footprint["reference"], "value": graph_footprint["value"],
        "library_id": graph_footprint["library_id"], "properties": properties,
        "settings": settings, "pins": pins,
    }
    position = graph_footprint["position"]
    placement = {"side": graph_footprint["layer"],
                 "position": [_mm(position["x_mm"]), _mm(position["y_mm"])],
                 "rotation": _angle(rotation), "locked": bool(graph_footprint["locked"])}
    presentation = {"fields": fields,
                    "texts": _sorted([_plain(item) for item in _children(node, "fp_text")])}
    return (part, {head: _sorted(items) for head, items in sorted(definition.items())},
            placement, presentation)


def _merged_segments(tracks: list[dict[str, Any]]) -> list[list[Any]]:
    """Straight tracks with touching collinear pieces of one width and layer merged."""
    lines: dict[tuple[Any, ...], list[tuple[float, float]]] = defaultdict(list)
    pieces: list[list[Any]] = []
    for track in tracks:
        if not track.get("start") or not track.get("end"):
            continue
        x1, y1 = track["start"]["x_mm"], track["start"]["y_mm"]
        x2, y2 = track["end"]["x_mm"], track["end"]["y_mm"]
        layer, width = str(track.get("layer", "")), _mm(track.get("width_mm", 0.0))
        length = math.hypot(x2 - x1, y2 - y1)
        if length < _JOIN_TOLERANCE_MM:
            pieces.append([layer, width, _mm(x1), _mm(y1), _mm(x1), _mm(y1)])
            continue
        # Direction folded into (-90, 90] and rounded so every piece of one line shares a key.
        angle = round(math.degrees(math.atan2(y2 - y1, x2 - x1)), 4)
        if angle <= -90.0 or angle > 90.0:
            angle = round(angle - 180.0 if angle > 90.0 else angle + 180.0, 4)
        ux, uy = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        offset = round(y1 * ux - x1 * uy, 4)
        t1, t2 = x1 * ux + y1 * uy, x2 * ux + y2 * uy
        lines[(layer, width, angle, offset)].append((min(t1, t2), max(t1, t2)))
    for (layer, width, angle, offset), spans in lines.items():
        ux, uy = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        spans.sort()
        merged = [list(spans[0])]
        for start, end in spans[1:]:
            if start <= merged[-1][1] + _JOIN_TOLERANCE_MM:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        for start, end in merged:
            pieces.append([layer, width,
                           _mm(start * ux - offset * uy), _mm(start * uy + offset * ux),
                           _mm(end * ux - offset * uy), _mm(end * uy + offset * ux)])
    return _sorted(pieces)


def _arc_piece(arc: dict[str, Any]) -> list[Any]:
    start, mid, end = ([_mm(arc[key]["x_mm"]), _mm(arc[key]["y_mm"])]
                       for key in ("start", "mid", "end"))
    start, end = sorted([start, end])
    return [str(arc.get("layer", "")), _mm(arc.get("width_mm", 0.0)), *start, *mid, *end]


def _copper(objects: dict[str, Any], teardrops: Counter[str]) -> dict[str, dict[str, Any]]:
    tracks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for track in objects.get("tracks", []):
        tracks[str(track.get("net_name") or "")].append(track)
    nets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"segments": [], "arcs": [], "vias": []})
    for name, items in tracks.items():
        nets[name]["segments"] = _merged_segments(items)
    for arc in objects.get("arcs", []):
        if all(arc.get(key) for key in ("start", "mid", "end")):
            nets[str(arc.get("net_name") or "")]["arcs"].append(_arc_piece(arc))
    for via in objects.get("vias", []):
        if via.get("position"):
            nets[str(via.get("net_name") or "")]["vias"].append([
                _mm(via["position"]["x_mm"]), _mm(via["position"]["y_mm"]),
                _mm(via.get("size_mm", 0.0)), _mm(via.get("drill_mm", 0.0)),
                "-".join(via.get("layers") or []), str(via.get("via_type", ""))])
    for name in teardrops:  # a net whose only copper is teardrops still has an entry
        nets.setdefault(name, {"segments": [], "arcs": [], "vias": []})
    return {name: {**{kind: _sorted(items) for kind, items in copper.items()},
                   "teardrops": teardrops[name]}
            for name, copper in sorted(nets.items())}


def _is_teardrop(zone: list[Any]) -> bool:
    attr = _child(zone, "attr")
    return (_text(zone, "name").startswith("$teardrop")
            or (attr is not None and _child(attr, "teardrop") is not None))


def _fill_settings(fill: list[Any]) -> list[Any]:
    """``(fill yes ...)`` records that the zone is filled; only the fill settings count."""
    settings = [_plain(item) for item in fill[1:] if isinstance(item, list)]
    # ``island_area_min`` only acts in island removal mode 2; KiCad 10 drops it otherwise.
    by_area = ["island_removal_mode", 2.0] in settings
    return [item for item in settings if not _upgrade_default("fill", item[0], item[1:])
            and (by_area or item[0] != "island_area_min")]


def _zones(root: list[Any], copper_layers: list[str]
           ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, float]], Counter[str]]:
    zones: dict[str, dict[str, Any]] = {}
    fills: dict[str, dict[str, float]] = {}
    teardrops: Counter[str] = Counter()
    for index, node in enumerate(_children(root, "zone")):
        rule_area = _child(node, "keepout") is not None
        net_node = _child(node, "net")
        net = "" if rule_area else (_text(node, "net_name") or (
            str(net_node[1]) if net_node and len(net_node) > 1 and isinstance(net_node[1], str)
            else ""))
        if _is_teardrop(node):
            teardrops[net] += 1
            continue
        layers = _zone_layers(node, copper_layers)
        settings: dict[str, Any] = {}
        for child in node[1:]:
            head = _head(child)
            if not head or head in _ZONE_ELSEWHERE or _upgrade_default("zone", head,
                                                                        _plain(child[1:])):
                continue
            put_unique(settings, head, _fill_settings(child) if head == "fill" else _plain(child[1:]))
        name = _text(node, "name")
        key = _text(node, "uuid") or _text(node, "tstamp") or f"index:{index}"
        owner = net or ("rule_area" if rule_area else "no_net")
        zones[key] = {
            "label": name or f"{owner}@{','.join(layers)}",
            "name": name, "kind": "rule_area" if rule_area else "zone", "net": net,
            "layers": layers,
            "outline": _sorted([_plain(_child(polygon, "pts") or [])
                                for polygon in _children(node, "polygon")]),
            "settings": settings,
        }
        areas: dict[str, float] = defaultdict(float)
        for filled in _children(node, "filled_polygon"):
            points = [(float(item[1]), float(item[2]))
                      for item in _children(_child(filled, "pts") or [], "xy")]
            if len(points) >= 3:
                areas[_text(filled, "layer") or _text(node, "layer")] += \
                    abs(polygon_twice_area(points)) / 2.0
        fills[key] = {layer: round(area, 3) for layer, area in sorted(areas.items())}
    labels = Counter(zone["label"] for zone in zones.values())
    seen: Counter[str] = Counter()
    for key in sorted(zones, key=lambda item: canonical_json_bytes(zones[item]["outline"])):
        label = zones[key]["label"]
        if labels[label] > 1:
            seen[label] += 1
            zones[key]["label"] = f"{label}#{seen[label]}"
    return zones, fills, teardrops


def _edge_piece(edge: dict[str, Any]) -> list[Any]:
    def point(name: str) -> list[float] | None:
        value = edge.get(name)
        return [_mm(value["x_mm"]), _mm(value["y_mm"])] if value else None

    kind = str(edge.get("geometry_kind", ""))
    if kind in {"gr_line", "gr_arc"}:
        ends = sorted([point("start"), point("end")], key=canonical_json_bytes)
        return [kind, *ends, point("mid")]
    if kind == "gr_rect":
        (x1, y1), (x2, y2) = point("start") or [0, 0], point("end") or [0, 0]
        return [kind, [min(x1, x2), min(y1, y2)], [max(x1, x2), max(y1, y2)]]
    if kind == "gr_circle":
        (cx, cy), (ex, ey) = point("center") or point("start") or [0, 0], point("end") or [0, 0]
        return [kind, [cx, cy], _mm(math.hypot(ex - cx, ey - cy))]
    return [kind, [[_mm(item["x_mm"]), _mm(item["y_mm"])] for item in edge.get("points") or []]]


def _board_and_presentation(root: list[Any], graph: dict[str, Any]
                            ) -> tuple[dict[str, Any], dict[str, list[Any]]]:
    copper_graphics: list[Any] = []
    graphics: dict[str, list[Any]] = defaultdict(list)
    for node in root[1:]:
        if _head(node) not in _BOARD_GRAPHICS:
            continue
        layer = _text(node, "layer")
        if layer == "Edge.Cuts":
            continue
        (copper_graphics if layer.endswith(".Cu") else graphics[layer]).append(_plain(node))
    setup: dict[str, Any] = {}
    for child in (_child(root, "setup") or [])[1:]:
        head, value = _head(child), _plain(child[1:])
        if head == "tenting" and all(isinstance(item, str) for item in value):
            # KiCad 9 lists the tented sides; KiCad 10 writes ``(front yes) (back yes)``.
            value = [[side, "yes" if side in value else "no"] for side in ("front", "back")]
        if head and head != "pcbplotparams" and not _upgrade_default("setup", head, value):
            put_unique(setup, head, value)
    board = {
        "outline": _sorted([_edge_piece(edge)
                            for edge in graph.get("objects", {}).get("board_edges", [])]),
        "layers": _sorted(_plain((_child(root, "layers") or [])[1:])),
        "general": _plain((_child(root, "general") or [])[1:]),
        "setup": setup,
        "copper_graphics": _sorted(copper_graphics),
    }
    return board, {layer: _sorted(items) for layer, items in sorted(graphics.items())}


def _rules(board: Path) -> dict[str, Any]:
    project = project_sibling(board, ".kicad_pro")
    document = project_rules_document(project) if project is not None else None
    dru = project_sibling(board, ".kicad_dru")
    return {
        "project": None if document is None else {
            "net_settings": document.get("net_settings"),
            "board": {"design_settings": (document.get("board") or {}).get("design_settings")}},
        "kicad_dru": dru.read_text(encoding="utf-8") if dru is not None else None,
    }


def pcb_projection(board: Path) -> dict[str, Any]:
    """Project the board on disk, and its project rules beside it, into comparable layers."""
    data = Path(board).read_bytes()
    root = _load_text(_decode_board_bytes(data))
    # One parse feeds both readers; the cached ``read_pcb_graph`` would parse the bytes again.
    graph = _parse_pcb_graph(Path(board), root, sha256_ref(data))
    objects = graph.get("objects", {})
    nodes = _children(root, "footprint")
    graph_footprints = objects.get("footprints", [])
    if len(nodes) != len(graph_footprints):
        raise ValueError(f"{board}: footprint parse disagrees with the board graph")
    keys = _footprint_keys(nodes, [item["reference"] for item in graph_footprints])
    parts, footprints, placement, footprint_text = {}, {}, {}, {}
    for key, node, item in zip(keys, nodes, graph_footprints):
        parts[key], footprints[key], placement[key], footprint_text[key] = \
            _footprint_layers(node, item)
    key_of = {item["object_id"]: key for key, item in zip(keys, graph_footprints)}

    # Pads by identity: owner footprint key plus pad number, numbered when a number repeats.
    pad_key: dict[int, str] = {}
    pad_labels: dict[str, str] = {}
    by_footprint: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pad in objects.get("pads", []):
        by_footprint[pad["footprint_id"]].append(pad)
    for footprint_id, pads in by_footprint.items():
        repeats = Counter(pad["number"] for pad in pads)
        seen: Counter[str] = Counter()
        for pad in sorted(pads, key=lambda item: (item["number"], item["local_position"]["x_mm"],
                                                  item["local_position"]["y_mm"])):
            seen[pad["number"]] += 1
            suffix = f"#{seen[pad['number']]}" if repeats[pad["number"]] > 1 else ""
            key = f"{key_of[footprint_id]}|{pad['number']}{suffix}"
            pad_key[id(pad)] = key
            pad_labels[key] = f"{pad['reference']}.{pad['number']}"

    members: dict[str, list[str]] = defaultdict(list)
    codes: dict[str, int] = {}
    for pad in objects.get("pads", []):
        name = str(pad.get("net_name") or "")
        if name and int(pad.get("net", 0) or 0) > 0:
            members[name].append(pad_key[id(pad)])
            codes[name] = int(pad["net"])
    # KiCad names a pad's private net after the pad ("unconnected-(U1-Pad3)"); it joins nothing.
    netlist = {name: sorted(pads) for name, pads in sorted(members.items())
               if not (len(pads) == 1 and name.startswith("unconnected-"))}
    routing = {name: sorted(sorted(pad_key[id(pad)] for pad in component["pads"])
                            for component in net_open_connection_components(graph, codes[name]))
               for name, pads in netlist.items() if len(pads) > 1}
    zones, zone_fill, teardrops = _zones(root, board_copper_layers(root))
    board_layer, graphics = _board_and_presentation(root, graph)
    layers = {
        "parts": parts, "netlist": netlist, "placement": placement, "footprints": footprints,
        "routing": routing, "copper": _copper(objects, teardrops), "zones": zones,
        "zone_fill": zone_fill, "board": board_layer,
        "rules": _rules(Path(board)),
        "presentation": {"footprints": footprint_text, "graphics": graphics},
    }
    fingerprints = {layer: _fingerprint(value) for layer, value in layers.items()}
    fingerprints["electrical"] = _fingerprint({layer: fingerprints[layer]
                                               for layer in ELECTRICAL_LAYERS})
    return {
        "schema_version": PROJECTION_SCHEMA,
        "format_version": str(graph["board"]["format_version"]),
        "fingerprints": fingerprints,
        # Display only: the reference and pad label each identity key had in this snapshot.
        "references": {key: record["reference"] for key, record in parts.items()},
        "pad_labels": pad_labels,
        **layers,
    }


def _owner(pad: str) -> str:
    return pad.rpartition("|")[0]


def _change(was: Any, now: Any) -> Any:
    """Short scalar values are shown; anything structural is named only."""
    small = all(value is None or isinstance(value, (bool, int, float))
                or (isinstance(value, str) and len(value) <= 80) for value in (was, now))
    return [was, now] if small else "changed"


def _keyed_changes(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    return {name: _change(old.get(name), new.get(name)) for name in sorted(old.keys() | new.keys())
            if old.get(name) != new.get(name)}


def _named(labels: list[str], limit: int) -> list[str]:
    ordered = sorted(labels)
    return ordered[:limit] + ([f"+{len(ordered) - limit} more"] if len(ordered) > limit else [])


def diff_pcb_projections(before: dict[str, Any], after: dict[str, Any],
                         limit: int = _DIFF_LIMIT) -> dict[str, Any]:
    """Say which layers differ and, for each, what changed in terms a reviewer can act on."""
    changed = [layer for layer in LAYERS
               if before["fingerprints"].get(layer) != after["fingerprints"].get(layer)]
    references = {**before["references"], **after["references"]}
    pad_labels = {**before["pad_labels"], **after["pad_labels"]}

    def label(pad: str) -> str:
        return pad_labels.get(pad, pad)

    def reference(key: str) -> str:
        return references.get(key, key)

    def pose(placement: dict[str, Any]) -> dict[str, Any]:
        return {name: value for name, value in placement.items() if name != "locked"}

    moved = {key for key in before["placement"].keys() & after["placement"].keys()
             if pose(before["placement"][key]) != pose(after["placement"][key])}

    def moved_on(net: str, previous: str) -> list[str]:
        pads = set(after["netlist"].get(net, [])) | set(before["netlist"].get(previous, []))
        return sorted({reference(_owner(pad)) for pad in pads if _owner(pad) in moved})

    result: dict[str, Any] = {
        "electrical_equivalent": not any(layer in ELECTRICAL_LAYERS for layer in changed),
        "routing_equivalent": "routing" not in changed,
        "changed_layers": changed,
    }
    if before["format_version"] != after["format_version"]:
        # Different KiCad file versions: an upgrade default this module does not know yet can
        # still read as a footprints, zones or board change.
        result["format_version"] = [before["format_version"], after["format_version"]]
    renamed: dict[str, str] = {}
    if "parts" in changed:
        result["parts"] = _parts_diff(before["parts"], after["parts"], reference, limit)
    if "netlist" in changed:
        result["netlist"] = _netlist_diff(before["netlist"], after["netlist"], label, limit,
                                          renamed)
    if "placement" in changed:
        result["placement"] = _placement_diff(before["placement"], after["placement"],
                                              reference, limit)
    if "footprints" in changed:
        result["footprints"] = _footprints_diff(before["footprints"], after["footprints"],
                                                reference, limit)
    if "routing" in changed:
        result["routing"] = _routing_diff(before["routing"], after["routing"], renamed, label,
                                          moved_on, limit)
    if "copper" in changed:
        result["copper"] = _copper_diff(before["copper"], after["copper"], renamed, moved_on,
                                        limit)
    pairs = _zone_pairs(before["zones"], after["zones"])
    if "zones" in changed:
        result["zones"] = _zones_diff(before["zones"], after["zones"], pairs, limit)
    if "zone_fill" in changed:
        result["zone_fill"] = _zone_fill_diff(before, after, pairs, limit)
    if "board" in changed:
        result["board"] = _board_diff(before["board"], after["board"])
    if "rules" in changed:
        result["rules"] = _rules_diff(before["rules"], after["rules"])
    if "presentation" in changed:
        result["presentation"] = _presentation_diff(before["presentation"],
                                                    after["presentation"], reference, limit)
    for layer in LAYERS:
        if layer in result:
            result[layer] = drop_empty_categories(result[layer])
            if not result[layer]:
                del result[layer]
    return result


def _parts_diff(old: dict[str, Any], new: dict[str, Any], reference: Any,
                limit: int) -> dict[str, Any]:
    changes = []
    for key in sorted(old.keys() & new.keys(), key=reference):
        was, now = old[key], new[key]
        if was == now:
            continue
        entry: dict[str, Any] = {"ref": now["reference"]}
        for name in ("reference", "value", "library_id"):
            if was[name] != now[name]:
                entry[name] = [was[name], now[name]]
        for section in ("properties", "settings"):
            if was[section] != now[section]:
                entry[section] = _keyed_changes(was[section], now[section])
        if was["pins"] != now["pins"]:
            entry["pins"] = sorted(_keyed_changes(was["pins"], now["pins"]))
        changes.append(entry)
    return {"added": capped_items(sorted(new[key]["reference"] for key in new.keys() - old.keys()),
                             limit),
            "removed": capped_items(sorted(old[key]["reference"] for key in old.keys() - new.keys()),
                               limit),
            "changed": capped_items(changes, limit)}


def _footprints_diff(old: dict[str, Any], new: dict[str, Any], reference: Any,
                     limit: int) -> dict[str, Any]:
    rows = [{"ref": reference(key),
             "changed": sorted(name for name in old[key].keys() | new[key].keys()
                               if old[key].get(name) != new[key].get(name))}
            for key in old.keys() & new.keys() if old[key] != new[key]]
    return {"changed": capped_items(sorted(rows, key=lambda row: row["ref"]), limit)}


def _placement_diff(old: dict[str, Any], new: dict[str, Any], reference: Any,
                    limit: int) -> dict[str, Any]:
    rows = []
    for key in old.keys() & new.keys():
        was, now = old[key], new[key]
        if was == now:
            continue
        entry: dict[str, Any] = {"ref": reference(key)}
        if was["position"] != now["position"]:
            entry["position"] = [was["position"], now["position"]]
            entry["distance_mm"] = round(math.dist(was["position"], now["position"]), 4)
        for name in ("rotation", "side", "locked"):
            if was[name] != now[name]:
                entry[name] = [was[name], now[name]]
        rows.append(entry)
    rows.sort(key=lambda row: (-row.get("distance_mm", 0.0), row["ref"]))
    return {"changed": capped_items(rows, limit)}


def _netlist_diff(old: dict[str, list[str]], new: dict[str, list[str]], label: Any, limit: int,
                  renamed: dict[str, str]) -> dict[str, Any]:
    """Nets by name; a name present on one side only is matched to its best pad overlap."""

    def members(was: set[str], now: set[str]) -> dict[str, Any]:
        moved = {"pads_added": _named([label(pad) for pad in now - was], limit),
                 "pads_removed": _named([label(pad) for pad in was - now], limit)}
        return {name: pads for name, pads in moved.items() if pads}

    changed = [{"net": name, **members(set(old[name]), set(new[name]))}
               for name in sorted(old.keys() & new.keys()) if old[name] != new[name]]
    fresh = set(new.keys() - old.keys())
    rename_rows, removed = [], []
    for name in sorted(old.keys() - new.keys(), key=lambda item: (-len(old[item]), item)):
        pads = set(old[name])
        match = max(fresh, key=lambda candidate: (len(pads & set(new[candidate])), candidate),
                    default=None)
        if match is None or not pads & set(new[match]):
            removed.append({"net": name, "pads": _named([label(pad) for pad in pads], limit)})
            continue
        fresh.discard(match)
        renamed[match] = name
        rename_rows.append({"before": name, "after": match, **members(pads, set(new[match]))})
    added = [{"net": name, "pads": _named([label(pad) for pad in new[name]], limit)}
             for name in sorted(fresh)]
    return {"nets_changed": capped_items(changed, limit), "nets_renamed": capped_items(rename_rows, limit),
            "nets_added": capped_items(added, limit), "nets_removed": capped_items(removed, limit)}


def _routing_diff(old: dict[str, list[list[str]]], new: dict[str, list[list[str]]],
                  renamed: dict[str, str], label: Any, moved_on: Any,
                  limit: int) -> dict[str, Any]:
    """Per net, which previously separate pad groups copper now joins, and which it split."""

    def merges(groups: list[list[str]], others: list[list[str]], common: set[str]) -> list[Any]:
        owner = {pad: index for index, group in enumerate(others) for pad in group}
        found = []
        for group in groups:
            parts: dict[int, list[str]] = defaultdict(list)
            for pad in group:
                if pad in common:
                    parts[owner[pad]].append(label(pad))
            if len(parts) > 1:
                found.append(sorted(min(names) + (f"+{len(names) - 1}" if len(names) > 1 else "")
                                    for names in parts.values()))
        return sorted(found)

    rows = []
    for name, groups in sorted(new.items()):
        previous = renamed.get(name, name)
        was = old.get(previous)
        if was is None or was == groups:
            continue
        common = ({pad for group in groups for pad in group}
                  & {pad for group in was for pad in group})
        joined, split = merges(groups, was, common), merges(was, groups, common)
        if not joined and not split:
            continue
        entry: dict[str, Any] = {"net": name, "open": [len(was) - 1, len(groups) - 1]}
        if joined:
            entry["joined"] = joined[:limit]
        if split:
            entry["split"] = split[:limit]
        if footprints := moved_on(name, previous):
            entry["moved_footprints"] = footprints[:limit]
        rows.append(entry)
    return {"nets": capped_items(rows, limit)}


def _arc_length(piece: list[Any]) -> float:
    (x1, y1), (x2, y2), (x3, y3) = piece[2:4], piece[4:6], piece[6:8]
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return math.hypot(x3 - x1, y3 - y1)
    s1, s2, s3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    cy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d
    a1, a2, a3 = (math.atan2(y - cy, x - cx) for x, y in ((x1, y1), (x2, y2), (x3, y3)))
    turn = (a3 - a1) % math.tau
    sweep = turn if (a2 - a1) % math.tau <= turn else math.tau - turn
    return math.hypot(x1 - cx, y1 - cy) * sweep


def _lengths(copper: dict[str, list[Any]]) -> dict[str, float]:
    lengths: dict[str, float] = defaultdict(float)
    for piece in copper["segments"]:
        lengths[piece[0]] += math.hypot(piece[4] - piece[2], piece[5] - piece[3])
    for piece in copper["arcs"]:
        lengths[piece[0]] += _arc_length(piece)
    return lengths


def _shape(copper: dict[str, list[Any]]) -> list[bytes]:
    """Track and arc geometry without widths."""
    return sorted(canonical_json_bytes([piece[0], *piece[2:]])
                  for kind in ("segments", "arcs") for piece in copper[kind])


def _copper_diff(old: dict[str, Any], new: dict[str, Any], renamed: dict[str, str],
                 moved_on: Any, limit: int) -> dict[str, Any]:
    empty = {"segments": [], "arcs": [], "vias": [], "teardrops": 0}
    pairs: list[tuple[str | None, str]] = [(name, renamed.get(name, name)) for name in sorted(new)]
    covered = {previous for _, previous in pairs}
    pairs += [(None, name) for name in sorted(old) if name not in covered]
    rows = []
    for name, previous in pairs:
        was, now = old.get(previous, empty), new.get(name, empty) if name is not None else empty
        if was == now:
            continue
        shown = previous if name is None else name
        entry: dict[str, Any] = {"net": shown or "<no net>"}
        before_lengths, after_lengths = _lengths(was), _lengths(now)
        lengths = {layer: [round(before_lengths.get(layer, 0.0), 3),
                           round(after_lengths.get(layer, 0.0), 3)]
                   for layer in sorted(before_lengths.keys() | after_lengths.keys())
                   if abs(before_lengths.get(layer, 0.0) - after_lengths.get(layer, 0.0)) > 1e-3}
        if lengths:
            entry["length_mm"] = lengths
        if was["vias"] != now["vias"]:
            entry["vias"] = [len(was["vias"]), len(now["vias"])]
        if was["teardrops"] != now["teardrops"]:
            entry["teardrops"] = [was["teardrops"], now["teardrops"]]
        points: list[tuple[float, float]] = []
        for kind in ("segments", "arcs"):
            differing = ({tuple(item) for item in was[kind]} ^ {tuple(item) for item in now[kind]})
            points.extend((piece[index], piece[index + 1]) for piece in differing
                          for index in range(2, len(piece), 2))
        points.extend((via[0], via[1]) for via in {tuple(item) for item in was["vias"]}
                      ^ {tuple(item) for item in now["vias"]})
        if points:
            xs, ys = [x for x, _ in points], [y for _, y in points]
            entry["region"] = [round(min(xs), 3), round(min(ys), 3),
                               round(max(xs), 3), round(max(ys), 3)]
        if (was["vias"] == now["vias"] and was["teardrops"] == now["teardrops"]
                and _shape(was) == _shape(now)):
            entry["width_only"] = True
        if footprints := moved_on(shown, previous):
            entry["moved_footprints"] = footprints[:limit]
        rows.append(entry)
    return {"nets": capped_items(rows, limit)}


def _zone_pairs(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str]]:
    """Zones matched by UUID, then by kind, net and layers when that is unambiguous."""
    pairs = [(key, key) for key in sorted(old.keys() & new.keys())]

    def by_signature(zones: dict[str, Any], keys: set[str]) -> dict[Any, list[str]]:
        grouped: dict[Any, list[str]] = defaultdict(list)
        for key in sorted(keys):
            zone = zones[key]
            grouped[(zone["kind"], zone["net"], tuple(zone["layers"]))].append(key)
        return grouped

    left = by_signature(old, old.keys() - new.keys())
    right = by_signature(new, new.keys() - old.keys())
    pairs.extend((left[signature][0], right[signature][0])
                 for signature in sorted(left.keys() & right.keys())
                 if len(left[signature]) == len(right[signature]) == 1)
    return pairs


def _zones_diff(old: dict[str, Any], new: dict[str, Any], pairs: list[tuple[str, str]],
                limit: int) -> dict[str, Any]:
    rows = []
    for before_key, after_key in pairs:
        was, now = old[before_key], new[after_key]
        entry: dict[str, Any] = {"zone": now["label"]}
        for name in ("name", "net", "layers"):
            if was[name] != now[name]:
                entry[name] = [was[name], now[name]]
        if was["outline"] != now["outline"]:
            entry["outline"] = "changed"
        if was["settings"] != now["settings"]:
            entry["settings"] = _keyed_changes(was["settings"], now["settings"])
        if len(entry) > 1:
            rows.append(entry)
    matched_old, matched_new = {left for left, _ in pairs}, {right for _, right in pairs}
    return {"added": capped_items(sorted(new[key]["label"] for key in new.keys() - matched_new), limit),
            "removed": capped_items(sorted(old[key]["label"] for key in old.keys() - matched_old),
                               limit),
            "changed": capped_items(sorted(rows, key=lambda row: row["zone"]), limit)}


def _zone_fill_diff(before: dict[str, Any], after: dict[str, Any], pairs: list[tuple[str, str]],
                    limit: int) -> dict[str, Any]:
    absolute, relative = _FILL_TOLERANCE
    rows = []
    for before_key, after_key in pairs:
        was, now = before["zone_fill"][before_key], after["zone_fill"][after_key]
        for layer in sorted(was.keys() | now.keys()):
            area_before, area_after = was.get(layer, 0.0), now.get(layer, 0.0)
            noise = max(absolute, relative * max(area_before, area_after))
            if abs(area_after - area_before) > noise:
                rows.append({"zone": after["zones"][after_key]["label"], "layer": layer,
                             "area_mm2": [area_before, area_after]})
    return {"changed": capped_items(rows, limit)}


def _board_diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    def bbox(outline: list[Any]) -> list[float] | None:
        points: list[list[float]] = []

        def collect(value: Any) -> None:
            if (isinstance(value, list) and len(value) == 2
                    and all(isinstance(item, float) for item in value)):
                points.append(value)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        collect(outline)
        return ([min(x for x, _ in points), min(y for _, y in points),
                 max(x for x, _ in points), max(y for _, y in points)] if points else None)

    result: dict[str, Any] = {}
    if old["outline"] != new["outline"]:
        result["outline"] = {"bbox": [bbox(old["outline"]), bbox(new["outline"])]}
    if old["layers"] != new["layers"]:
        def copper(layers: list[Any]) -> list[str]:
            return [str(item[1]) for item in layers
                    if isinstance(item, list) and len(item) > 1 and str(item[1]).endswith(".Cu")]
        result["layers"] = ({"copper": [copper(old["layers"]), copper(new["layers"])]}
                            if copper(old["layers"]) != copper(new["layers"]) else "changed")
    if old["general"] != new["general"]:
        result["general"] = "changed"
    if old["setup"] != new["setup"]:
        result["setup"] = sorted(_keyed_changes(old["setup"], new["setup"]))
    if old["copper_graphics"] != new["copper_graphics"]:
        result["copper_graphics"] = _multiset(old["copper_graphics"], new["copper_graphics"])
    return result


def _multiset(old: list[Any], new: list[Any]) -> dict[str, int]:
    was, now = Counter(map(canonical_json_bytes, old)), Counter(map(canonical_json_bytes, new))
    return {"added": sum((now - was).values()), "removed": sum((was - now).values())}


def _rules_diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if old["project"] is None or new["project"] is None:
        if old["project"] != new["project"]:
            result["project"] = "added" if old["project"] is None else "removed"
    elif old["project"] != new["project"]:
        changes: list[tuple[tuple[str, ...], Any, Any]] = []
        _document_diff(old["project"], new["project"], (), changes)
        result["project"] = _grouped_changes(changes)
    if old["kicad_dru"] != new["kicad_dru"]:
        result["kicad_dru"] = ("added" if old["kicad_dru"] is None
                               else "removed" if new["kicad_dru"] is None else "changed")
    return result


def _presentation_diff(old: dict[str, Any], new: dict[str, Any], reference: Any,
                       limit: int) -> dict[str, Any]:
    common = old["footprints"].keys() & new["footprints"].keys()
    footprints = sorted(reference(key) for key in common
                        if old["footprints"][key] != new["footprints"][key])
    graphics = {}
    for layer in sorted(old["graphics"].keys() | new["graphics"].keys()):
        counts = _multiset(old["graphics"].get(layer, []), new["graphics"].get(layer, []))
        if any(counts.values()):
            graphics[layer] = counts
    return {"footprint_text": capped_items(footprints, limit), "graphics": graphics}
