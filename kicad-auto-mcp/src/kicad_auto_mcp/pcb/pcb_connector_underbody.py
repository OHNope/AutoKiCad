"""Copper under a connector's body: allowed, with what to look at (user rule 2026-10-31).

Routing under a connector is normal (a USB-C receptacle's D+/D- cross between its A and B pad
rows) while the copper stays under solder mask, its vias are tented and nothing enters a keepout
the footprint carries (the router and DRC enforce those).  What deserves a second look is
reported at ``should`` and never blocks:

* ``component_side_copper_under_connector`` -- track on the connector's own side under its body:
  another net's anywhere; the connector's own nets only on a surface-mount connector (one with SMD
  pads: it sits flush, often in a grounded metal shell) and only beyond its SMD pad field, towards
  the rear of the shell, where it takes the insertion force.  A through-hole housing stands on its
  pins, which leave under it.  Solder mask is all that separates the copper from the shell.
* ``untented_via_under_connector`` -- a via under the body whose mask is open on the connector's
  side (board setup ``tenting``, or the via's own override).
* ``pair_under_connector`` -- a differential pair that does not end on this connector, under its
  body on any layer: the shell and its legs disturb the pair's impedance.

Connectors are the references ``component_roles.v1`` gives role ``connector``; without bound
records the check reports ``unchecked`` rather than guess from names.  The body is the
footprint's F.Fab outline, else its silk outline, else its courtyard (:func:`connector_bodies`,
which the router's soft ``cost.connector_bodies`` term reads too, :func:`routing_connector_body_term`:
the same three cases cost there instead of being reported).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.outcome import CheckEvidence
from ..core.geometry import pad_world_half_extents, point_in_polygon
from ..core.sexpr_lite import child, children, text
from ..sch.component_roles import role_records
from .pcb_board import load_board, read_pcb_graph
from .pcb_body_spacing import footprint_body, silk_outline_boxes
from .pcb_net_selection import resolve_net_references
from .pcb_semantic_inputs import board_semantic_documents, workspace_declared_pairs

SCHEMA = "pcb_connector_underbody.v1"
_SAMPLE_MM = 0.05
#: Own-net copper within this of the connector's pads is its pad field (the A/B row crossing).
_PAD_FIELD_MARGIN_MM = 0.25
#: Shorter runs under the body are a pad's own exit, not a route.
_MIN_LENGTH_MM = 0.1
ROUTING_TERM_SCHEMA = "routing_connector_bodies.v1"
#: What the router adds per unit length of track under a body it pays for (2x its length).
ROUTING_TRACK_FACTOR = 1.0


def _tented(value: list[Any] | None, side: str, default: bool) -> bool:
    """``(tenting (front yes) (back no))``, or the older ``(tenting front back)``."""
    if value is None:
        return default
    node = child(value, side)
    if node is not None:
        return str(node[1]) == "yes" if len(node) > 1 else default
    if any(isinstance(item, list) for item in value[1:]):
        return default  # this side not overridden
    return side in [str(item) for item in value[1:]]


def _untented_vias(board: Path, side: str) -> set[str]:
    """Object ids of the vias whose mask is open on ``side`` (``front``/``back``)."""
    root = load_board(board)
    setup = child(root, "setup")
    default = _tented(child(setup, "tenting") if setup else None, side, False)
    return {f"via:{text(via, 'uuid')}" for via in children(root, "via")
            if not _tented(child(via, "tenting"), side, default)}


def _under_body(point: tuple[float, float], polygons: list[list[tuple[float, float]]]) -> bool:
    return any(point_in_polygon(point, polygon, include_boundary=False) for polygon in polygons)


def _length_under(track: dict[str, Any], polygons: list[list[tuple[float, float]]],
                  pad_field: tuple[float, float, float, float] | None) -> float:
    """Length of ``track`` inside the body, outside ``pad_field`` when given (sampled)."""
    (x0, y0), (x1, y1) = ((float(track[k]["x_mm"]), float(track[k]["y_mm"])) for k in ("start", "end"))
    span = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
    steps = max(1, int(span / _SAMPLE_MM))
    inside = 0
    for i in range(steps):
        t = (i + 0.5) / steps
        point = (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
        if pad_field and pad_field[0] <= point[0] <= pad_field[2] and pad_field[1] <= point[1] <= pad_field[3]:
            continue
        inside += _under_body(point, polygons)
    return span * inside / steps


def connector_bodies(board: Path, graph: dict[str, Any], connectors: list[str]) -> list[dict[str, Any]]:
    """Each connector footprint's body: ``reference``, ``footprint_id``, ``layer`` (its copper
    side), ``source`` and ``polygons`` (:func:`pcb_body_spacing.footprint_body`), ``own_nets``
    and, for a surface-mount connector, its SMD ``pad_field`` box ``(x0, y0, x1, y1)`` grown by
    ``_PAD_FIELD_MARGIN_MM`` (``None`` for a through-hole housing).  Footprints without a body
    are left out."""
    objects = graph.get("objects", {})
    silk = silk_outline_boxes(Path(board))
    wanted = set(connectors)
    out = []
    for index, footprint in enumerate(objects.get("footprints", []) or []):
        reference = str(footprint.get("reference") or "")
        if reference not in wanted:
            continue
        source, polygons = footprint_body(footprint, silk[index] if index < len(silk) else None)
        if not polygons:
            continue
        pads = [pad for pad in objects.get("pads", []) or []
                if pad.get("footprint_id") == footprint["object_id"]]
        boxes = [(float(pad["position"]["x_mm"]), float(pad["position"]["y_mm"]),
                  *pad_world_half_extents(pad)) for pad in pads if pad.get("pad_type") == "smd"]
        field = (min(x - hw for x, _, hw, _ in boxes) - _PAD_FIELD_MARGIN_MM,
                 min(y - hh for _, y, _, hh in boxes) - _PAD_FIELD_MARGIN_MM,
                 max(x + hw for x, _, hw, _ in boxes) + _PAD_FIELD_MARGIN_MM,
                 max(y + hh for _, y, _, hh in boxes) + _PAD_FIELD_MARGIN_MM) if boxes else None
        out.append({"reference": reference, "footprint_id": str(footprint["object_id"]),
                    "layer": str(footprint.get("layer") or "F.Cu"), "source": source,
                    "polygons": polygons, "own_nets": {int(pad.get("net") or 0) for pad in pads} - {0},
                    "pad_field": field})
    return out


def detect_connector_underbody(board: Path, connectors: list[str] | None, pair_nets: set[int],
                               *, graph: dict[str, Any] | None = None) -> dict[str, Any]:
    """Copper under each connector's body (see the module docstring); read-only.

    ``connectors`` are the references the component roles call connectors (``None``: no records
    bound); ``pair_nets`` the codes of the board's differential pairs.
    """
    if connectors is None:
        return {"schema_version": SCHEMA, "evidence": CheckEvidence(
            check="connector_underbody", status="unavailable", reason_code="input_missing",
            detail={"reason": "no component_roles.v1 bound to this board: which parts are "
                              "connectors comes from the role records, never from names"})}
    board = Path(board)
    graph = graph if graph is not None else read_pcb_graph(board)
    objects = graph.get("objects", {})
    names = {int(n["code"]): str(n.get("name") or "") for n in objects.get("nets", []) or []}
    untented: dict[str, set[str]] = {}
    findings: list[dict[str, Any]] = []
    checked: list[str] = []
    for body in connector_bodies(board, graph, connectors):
        reference, polygons, own, field = (body["reference"], body["polygons"], body["own_nets"],
                                           body["pad_field"])
        checked.append(reference)
        side_layer = body["layer"]
        mask_side = "back" if side_layer.startswith("B.") else "front"
        rows: dict[tuple[str, int, str], dict[str, Any]] = {}
        for track in objects.get("tracks", []) or []:
            net, layer = int(track.get("net") or 0), str(track.get("layer"))
            foreign = net not in own
            if net in pair_nets and foreign:
                code, length = "pair_under_connector", _length_under(track, polygons, None)
            elif layer == side_layer and (foreign or field is not None):
                code = "component_side_copper_under_connector"
                length = _length_under(track, polygons, None if foreign else field)
            else:
                continue
            if length <= 0.0:
                continue
            row = rows.setdefault((code, net, layer), {
                "code": code, "severity": "should", "reference": reference, "net": net,
                "net_name": names.get(net, ""), "layer": layer, "own_net": not foreign,
                "length_mm": 0.0, "tracks": []})
            row["length_mm"] += length
            row["tracks"].append(track["object_id"])
        findings.extend(dict(row, length_mm=round(row["length_mm"], 3)) for row in rows.values()
                        if row["length_mm"] >= _MIN_LENGTH_MM)
        if mask_side not in untented:
            untented[mask_side] = _untented_vias(board, mask_side)
        for via in objects.get("vias", []) or []:
            at = (float(via["position"]["x_mm"]), float(via["position"]["y_mm"]))
            if via["object_id"] in untented[mask_side] and _under_body(at, polygons):
                net = int(via.get("net") or 0)
                findings.append({"code": "untented_via_under_connector", "severity": "should",
                                 "reference": reference, "net": net, "net_name": names.get(net, ""),
                                 "mask_side": mask_side, "via": via["object_id"],
                                 "at_mm": [round(at[0], 4), round(at[1], 4)]})
    return {"schema_version": SCHEMA, "evidence": CheckEvidence(
                check="connector_underbody", status="rejected" if findings else "verified",
                subject={"board": str(graph.get("source", {}).get("sha256"))},
                counts={"connectors": len(checked), "findings": len(findings)}),
            "connectors_checked": checked, "finding_count": len(findings), "findings": findings,
            "requires_agent_decision": bool(findings),
            "limitations": ["Arc tracks are not sampled.",
                            "Keepouts a connector footprint carries are enforced by the router and "
                            "DRC, not here.",
                            "Whether a shell is metal and sits on the board is the datasheet's to "
                            "say; every connector body is treated alike."]}


def bound_connectors(board: Path) -> list[str] | None:
    """The references the component roles bound to ``board``'s workspace call connectors;
    ``None`` when no ``component_roles.v1`` is bound."""
    document = board_semantic_documents(Path(board)).get("component_roles")
    return None if document is None else sorted(
        reference for reference, record in role_records(document).items()
        if record.get("role") == "connector")


def routing_connector_body_term(board: Path, graph: dict[str, Any]) -> dict[str, Any] | None:
    """The router's ``cost.connector_bodies`` term for the bound connectors, ``None`` without
    any: what the three findings above would flag, a track there pays ``track_factor`` more per
    unit length (a pair under a connector it does not end on, on any layer; another net on the
    connector's side; its own nets beyond an SMD pad field).  Soft: it never refuses a route."""
    connectors = bound_connectors(board)
    bodies = connector_bodies(board, graph, connectors) if connectors else []
    if not bodies:
        return None
    return {"schema_version": ROUTING_TERM_SCHEMA, "coordinate_system": "board_mm",
            "track_factor": ROUTING_TRACK_FACTOR,
            "bodies": [{"footprint_id": body["footprint_id"], "reference": body["reference"],
                        "layer": body["layer"],
                        "polygons_mm": [[list(point) for point in polygon] for polygon in body["polygons"]],
                        "own_nets": sorted(body["own_nets"]),
                        "pad_field_mm": list(body["pad_field"]) if body["pad_field"] else None}
                       for body in bodies]}


def board_connector_underbody(board: Path, differential_pairs: list[list[int]] | None = None
                              ) -> dict[str, Any]:
    """``detect_connector_underbody`` with the connectors of the component roles bound to
    ``board``'s workspace and its pairs: ``differential_pairs`` (net codes) plus the declared ones."""
    board = Path(board)
    graph = read_pcb_graph(board)
    connectors = bound_connectors(board)
    pair_nets = {int(code) for pair in differential_pairs or [] for code in pair}
    declared, _ = workspace_declared_pairs(board)
    names = [net for pair in declared for net in (pair.get("nets") or [])]
    if names:
        pair_nets |= {code for found in resolve_net_references(graph, names).values() for code in found}
    return detect_connector_underbody(board, connectors, pair_nets, graph=graph)
