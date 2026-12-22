"""What copper the project's rules allow, judged by ``routing-review`` (its ``legality`` module).

This is the only clearance model: every planner and check that needs to know whether a track, arc
or via fits asks here, under one :class:`RoutingRules` resolution.  Nothing here proposes a
route.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.geometry import pad_world_half_extents
from .pcb_board import read_pcb_graph
from .pcb_board_constraints import project_edge_clearance_floor
from .pcb_copper_text import plotted_copper_text
from .pcb_design_rules import project_min_clearance
from .pcb_review_binary import review_call
from .pcb_routing_rules import RoutingRules, resolve_routing_rules

#: KiCad's ``min_resolved_spokes`` when Board Setup states none.
KICAD_DEFAULT_MIN_SPOKES = 2


def _judge(method: str, board: Path, graph: dict[str, Any], rules: RoutingRules,
           params: dict[str, Any]) -> dict[str, Any]:
    if graph["board"].get("copper_text_layers"):
        graph = {**graph, "objects": {**graph["objects"], "copper_text": plotted_copper_text(graph)}}
    return review_call(method, {"board_graph": graph, "rules": legality_rules(rules, board, graph),
                                **params})


def legality_rules(rules: RoutingRules, board: Path, graph: dict[str, Any]) -> dict[str, Any]:
    """The complete rule block: the resolved rules plus the scalars the judge requires."""
    block = rules.request(graph)["rules"]
    block.setdefault("min_hole_to_hole_mm", 0.0)
    block.setdefault("min_hole_clearance_mm", 0.0)
    if block.get("edge_clearance_mm") is None:
        block["edge_clearance_mm"] = project_edge_clearance_floor(board)[0]
    block["min_clearance_mm"] = project_min_clearance(board) or 0.0
    if block.get("thermal_min_spokes") is None:
        block["thermal_min_spokes"] = KICAD_DEFAULT_MIN_SPOKES
    return block


def check_copper(board: Path, graph: dict[str, Any], operations: list[dict[str, Any]], *,
                 rules: RoutingRules, removed_object_ids: list[str] | None = None) -> dict[str, Any]:
    """The verdict on ``operations`` together (each item against the board minus
    ``removed_object_ids`` and against the others): ``clear`` and the ``findings``."""
    return _judge("check_copper", board, graph, rules, {
        "operations": operations, "removed_object_ids": list(removed_object_ids or [])})


def sealed_pads(board: Path, graph: dict[str, Any], operations: list[dict[str, Any]], *,
                rules: RoutingRules, removed_object_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """The pads of other nets that ``operations`` close in while no copper of their net reaches
    them: ``{by_net_name, reference, pad_id, net_name, ...}``."""
    return _judge("seal_check", board, graph, rules, {
        "operations": operations, "removed_object_ids": list(removed_object_ids or [])})["sealing"]


def judge_candidates(board: Path, graph: dict[str, Any], candidates: list[list[dict[str, Any]]], *,
                     rules: RoutingRules) -> list[dict[str, Any] | None]:
    """Each candidate (copper operations) judged on its own against the board: ``None`` when
    legal, else the first rule it breaks.  One request per pass: the callers never
    compute a clearance themselves."""
    if not candidates:
        return []
    return _judge("judge_candidates", board, graph, rules, {"candidates": candidates})["verdicts"]


def required_clearances(board: Path, graph: dict[str, Any], pairs: list[dict[str, Any]], *,
                        rules: RoutingRules) -> list[float]:
    """The clearance the rules require between each pair of items (``{"a", "b"}``, each
    ``{"net", "layers", "box": [x0, y0, x1, y1]}``), for the Python models that need a number."""
    if not pairs:
        return []
    return _judge("required_clearances", board, graph, rules, {"pairs": pairs})["required_mm"]


def pad_item(pad: dict[str, Any], copper_layers: list[str]) -> dict[str, Any]:
    """A pad as a ``required_clearances`` item: its net, copper layers and bounding box."""
    hw, hh = pad_world_half_extents(pad)
    x, y = float(pad["position"]["x_mm"]), float(pad["position"]["y_mm"])
    layers = [layer for layer in pad.get("layers") or [] if layer in copper_layers]
    if any(str(layer) in {"*.Cu", "F&B.Cu"} for layer in pad.get("layers") or []):
        layers = list(copper_layers)
    return {"net": int(pad.get("net") or 0), "layers": layers, "box": [x - hw, y - hh, x + hw, y + hh]}


def explain_obstacle(board: Path, object_id: str, *, net: int = -1,
                     layers: list[str] | None = None, track_width_mm: float | None = None,
                     clearance_mm: float | None = None, edge_clearance_mm: float | None = None,
                     zones_block: bool = False) -> dict[str, Any]:
    """The keep-out regions ``object_id`` casts for a track of net ``net``, one row per item it
    owns, layer and rule, under the rules ``board``'s project resolves (explicit arguments win)."""
    graph = read_pcb_graph(Path(board))
    rules = resolve_routing_rules(board, graph, track_width_mm=track_width_mm,
                                  clearance_mm=clearance_mm, edge_clearance_mm=edge_clearance_mm,
                                  zones_block=zones_block)
    params: dict[str, Any] = {"object_id": object_id, "net": net}
    if layers:
        params["layers"] = layers
    if track_width_mm is not None:
        params["width_mm"] = track_width_mm
    return _judge("explain_obstacle", Path(board), graph, rules, params)


def explain_connection(board: Path, start_pad_id: str, end_pad_id: str, *,
                       track_width_mm: float | None = None, clearance_mm: float | None = None,
                       margin_mm: float = 0.5, max_objects: int = 40) -> dict[str, Any]:
    """The corridor between two pads: the keep-outs in it and whether a straight track of the net
    fits; ``design_rules`` names where the width and clearance came from."""
    graph = read_pcb_graph(Path(board))
    rules = resolve_routing_rules(board, graph, track_width_mm=track_width_mm,
                                  clearance_mm=clearance_mm)
    params: dict[str, Any] = {"start_pad_id": start_pad_id, "end_pad_id": end_pad_id,
                              "margin_mm": margin_mm, "max_objects": max_objects}
    if track_width_mm is not None:
        params["width_mm"] = track_width_mm
    result = _judge("explain_connection", Path(board), graph, rules, params)
    sources = rules.design_rules.get("sources") or {}
    result["design_rules"] = {key: sources.get(key) for key in ("track_width_mm", "clearance_mm")}
    return result
