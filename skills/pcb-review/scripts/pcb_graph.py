#!/usr/bin/env python3
"""Extract a provider-neutral PCB object/relationship graph from KiCad S-expressions."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import parse_sexpr, children, child, atom  # noqa: E402

SCHEMA = "pcb_review_graph.v1"
NUMERIC = re.compile(r'^[-+]?\d+$')


def number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def xy(node: list, name: str) -> dict[str, float] | None:
    value = child(node, name)
    if not value or len(value) < 3:
        return None
    return {"x_mm": number(value[1]), "y_mm": number(value[2])}


def stable_id(kind: str, explicit: str, payload: object) -> str:
    if explicit:
        return f"{kind}:{explicit}"
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]
    return f"{kind}:fp-{digest}"


def uuid_of(node: list) -> str:
    return str(atom(node, "uuid") or atom(node, "tstamp"))


def rotate_local(local: dict[str, float], origin: dict[str, float], degrees: float) -> dict[str, float]:
    """Map footprint-local geometry to board coordinates.

    A KiCad rotation angle is counter-clockwise as drawn while board files store y downwards,
    so the stored angle turns clockwise in file coordinates. Applying it as a plain positive
    rotation mirrors every rotated footprint's pads about its origin, which reads as broken
    connectivity on boards KiCad itself considers fully routed.
    """
    radians = math.radians(-degrees)
    x, y = local["x_mm"], local["y_mm"]
    return {"x_mm": origin["x_mm"] + x * math.cos(radians) - y * math.sin(radians),
            "y_mm": origin["y_mm"] + x * math.sin(radians) + y * math.cos(radians)}


def property_value(node: list, name: str) -> str:
    for value in children(node, "property"):
        if len(value) > 2 and str(value[1]) == name:
            return str(value[2])
    for value in children(node, "fp_text"):
        if len(value) > 2 and str(value[1]) == name.lower():
            return str(value[2])
    return ""


def net_table(board: list) -> dict[int, str]:
    """Resolve the board's nets.

    Boards up to the 2024 format declare `(net <code> "<name>")` at the top level. KiCad 10
    board files (version 20260206) drop those declarations and reference nets by name only, so
    the names are collected from the copper objects and given deterministic sorted codes.
    """
    legacy = {int(number(item[1])): str(item[2]) for item in children(board, "net") if len(item) > 2}
    if legacy:
        return legacy
    named: set[str] = set()
    for owner in [board] + children(board, "footprint"):
        for kind in ("pad", "segment", "arc", "via", "zone"):
            for item in children(owner, kind):
                net = child(item, "net")
                if net and len(net) == 2 and isinstance(net[1], str) and net[1]:
                    named.add(net[1])
    return {index: name for index, name in enumerate(sorted(named), start=1)}


def resolve_net(node: list, net_names: dict[int, str],
                by_name: dict[str, int]) -> tuple[int, str, bool]:
    """Return (code, name, unresolved) for one copper object's net reference."""
    net_node = child(node, "net")
    if not net_node or len(net_node) < 2:
        return -1, "", False
    raw = net_node[1]
    if isinstance(raw, str) and not NUMERIC.match(raw):
        code = by_name.get(raw, -1)
        return code, raw, code < 0
    code = int(number(raw, -1))
    return code, net_names.get(code, ""), code < 0


def extract(path: Path) -> dict:
    raw = path.read_bytes()
    roots = parse_sexpr(raw.decode("utf-8"))
    board = next((item for item in roots if isinstance(item, list) and item and item[0] == "kicad_pcb"), None)
    if board is None:
        raise ValueError("file does not contain a kicad_pcb root")
    net_names = net_table(board)
    by_name = {name: code for code, name in net_names.items()}
    unresolved_nets: list[str] = []
    objects: dict[str, list[dict]] = {key: [] for key in
        ("footprints", "pads", "nets", "tracks", "arcs", "vias", "zones", "keepouts", "board_edges")}
    relations: list[dict[str, str]] = []

    for code, name in sorted(net_names.items()):
        objects["nets"].append({"object_id": f"net:{code}", "code": code, "name": name})

    for fp in children(board, "footprint"):
        at = child(fp, "at") or ["at", "0", "0", "0"]
        position = {"x_mm": number(at[1]), "y_mm": number(at[2])}
        rotation = number(at[3]) if len(at) > 3 else 0.0
        reference = property_value(fp, "Reference") or "?"
        payload = {"reference": reference, "position": position, "rotation_deg": rotation}
        object_id = stable_id("footprint", uuid_of(fp), payload)
        objects["footprints"].append({
            "object_id": object_id, "kicad_uuid": uuid_of(fp), "reference": reference,
            "value": property_value(fp, "Value"), "library_id": str(fp[1]) if len(fp) > 1 else "",
            "layer": str(atom(fp, "layer")), "position": position, "rotation_deg": rotation,
            "locked": any(item == "locked" for item in fp[1:] if isinstance(item, str)),
        })
        for pad in children(fp, "pad"):
            local = xy(pad, "at") or {"x_mm": 0.0, "y_mm": 0.0}
            pad_at = child(pad, "at") or []
            # A board file stores the pad angle already rotated with its footprint.
            pad_rotation = number(pad_at[3]) if len(pad_at) > 3 else rotation
            pad_num = str(pad[1]) if len(pad) > 1 else ""
            net_code, net_name, unresolved = resolve_net(pad, net_names, by_name)
            if unresolved:
                unresolved_nets.append(f"pad {reference}.{pad_num}")
            pad_payload = {"footprint": object_id, "number": pad_num, "local": local}
            pad_id = stable_id("pad", uuid_of(pad), pad_payload)
            layers = child(pad, "layers") or []
            objects["pads"].append({
                "object_id": pad_id, "kicad_uuid": uuid_of(pad), "footprint_id": object_id,
                "reference": reference, "number": pad_num,
                "pad_type": str(pad[2]) if len(pad) > 2 else "",
                "shape": str(pad[3]) if len(pad) > 3 else "", "local_position": local,
                "position": rotate_local(local, position, rotation),
                "rotation_deg": pad_rotation,
                "size": xy(pad, "size") or {"x_mm": 0.0, "y_mm": 0.0},
                "layers": [str(x) for x in layers[1:]],
                "net_code": net_code, "net_name": net_name or net_names.get(net_code, ""),
            })
            relations.append({"type": "belongs_to", "from": pad_id, "to": object_id})
            if net_code >= 0:
                relations.append({"type": "electrical_net", "from": pad_id, "to": f"net:{net_code}"})

    for kind, key in (("segment", "tracks"), ("arc", "arcs")):
        for item in children(board, kind):
            net_code, net_name, unresolved = resolve_net(item, net_names, by_name)
            if unresolved:
                unresolved_nets.append(f"{kind} {uuid_of(item) or 'unknown'}")
            payload = {"kind": kind, "start": xy(item, "start"), "end": xy(item, "end"),
                       "mid": xy(item, "mid"), "layer": atom(item, "layer"), "net": net_code}
            object_id = stable_id(kind, uuid_of(item), payload)
            record = {"object_id": object_id, "kicad_uuid": uuid_of(item), **payload,
                      "width_mm": number(atom(item, "width")), "net_name": net_name}
            objects[key].append(record)
            if net_code >= 0:
                relations.append({"type": "electrical_net", "from": object_id, "to": f"net:{net_code}"})

    for via in children(board, "via"):
        net_code, net_name, unresolved = resolve_net(via, net_names, by_name)
        if unresolved:
            unresolved_nets.append(f"via {uuid_of(via) or 'unknown'}")
        payload = {"position": xy(via, "at"), "net": net_code, "layers": (child(via, "layers") or [])[1:]}
        object_id = stable_id("via", uuid_of(via), payload)
        objects["vias"].append({"object_id": object_id, "kicad_uuid": uuid_of(via), **payload,
                                "size_mm": number(atom(via, "size")), "drill_mm": number(atom(via, "drill")),
                                "net_name": net_name})
        if net_code >= 0:
            relations.append({"type": "electrical_net", "from": object_id, "to": f"net:{net_code}"})

    for zone in children(board, "zone"):
        net_code, net_name, _ = resolve_net(zone, net_names, by_name)
        polygon = child(zone, "polygon")
        pts = child(polygon, "pts") if polygon else None
        points = [{"x_mm": number(p[1]), "y_mm": number(p[2])} for p in children(pts, "xy")] if pts else []
        is_keepout = child(zone, "keepout") is not None
        payload = {"net": net_code, "layers": (child(zone, "layers") or [])[1:],
                   "layer": str(atom(zone, "layer")), "outline": points}
        object_id = stable_id("keepout" if is_keepout else "zone", uuid_of(zone), payload)
        target = "keepouts" if is_keepout else "zones"
        objects[target].append({"object_id": object_id, "kicad_uuid": uuid_of(zone), **payload,
                                "net_name": net_name, "filled": bool(children(zone, "filled_polygon"))})
        if net_code >= 0 and not is_keepout:
            relations.append({"type": "electrical_net", "from": object_id, "to": f"net:{net_code}"})

    for graphic_kind in ("gr_line", "gr_arc", "gr_rect", "gr_poly"):
        for item in children(board, graphic_kind):
            if str(atom(item, "layer")) != "Edge.Cuts":
                continue
            payload = {"geometry_kind": graphic_kind, "start": xy(item, "start"),
                       "mid": xy(item, "mid"), "end": xy(item, "end")}
            objects["board_edges"].append({"object_id": stable_id("board_edge", uuid_of(item), payload),
                                            "kicad_uuid": uuid_of(item), **payload})

    counts = {key: len(value) for key, value in objects.items()}
    unsupported = []
    if unresolved_nets:
        unsupported.append({
            "feature": "unresolved_net_reference",
            "detail": "Copper objects reference nets this collector cannot resolve; net-scoped "
                      "evidence would silently omit them.",
            "objects": sorted(set(unresolved_nets))[:50],
            "object_count": len(unresolved_nets),
        })
    return {"schema_version": SCHEMA,
            "source": {"path": str(path.resolve()), "sha256": "sha256:" + hashlib.sha256(raw).hexdigest()},
            "board": {"format_version": str(atom(board, "version")), "counts": counts},
            "objects": objects, "relations": relations,
            "unsupported_features": unsupported,
            "limitations": ["Geometric copper intersection and post-fill zone connectivity are not computed in pcb_review_graph.v1.",
                            "Review-scoped subset: footprint envelopes, provenance and placement geometry from the pcb_graph.v1 generation contract are absent."]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("board")
    parser.add_argument("--output")
    args = parser.parse_args()
    graph = extract(Path(args.board).expanduser().resolve())
    text = json.dumps(graph, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
