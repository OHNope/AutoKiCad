"""The design rules copper on one board is judged under, resolved once (``RoutingRules``).

:func:`resolve_routing_rules` is the one place a caller's overrides, the project (netclasses with
their per-net widths and clearances, Board Setup floors and hole rules, the fine-via nets,
``.kicad_dru`` courtyard clearance rules) and the board binding (outline, keepouts, edge
clearance) become rules.  :meth:`RoutingRules.request` is the ``rules`` block of a
``routing-review`` legality request, the only clearance model: Python never computes a pairwise
clearance itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pcb_board_constraints import (
    resolve_board_routing_constraints,
    resolve_workspace_board_routing_constraints,
)
from .pcb_design_rules import (
    clearance_regions_on,
    local_clearance_rules,
    project_hole_rules,
    project_min_resolved_spokes,
    unmodelled_dru_rules,
    resolve_design_rules,
    resolve_net_clearances,
    resolve_net_track_widths,
)
from .pcb_via_tiers import fine_via_report, net_vias_mm
from .pcb_workspace_manifest import workspace_of


@dataclass(frozen=True)
class RoutingRules:
    """Every hard rule copper on one board obeys."""

    track_width_mm: float
    clearance_mm: float
    via_size_mm: float
    via_drill_mm: float
    #: Board Setup hole rules; ``0.0`` disables them.
    min_hole_to_hole_mm: float = 0.0
    min_hole_clearance_mm: float = 0.0
    edge_clearance_mm: float | None = None
    zones_block: bool = False
    #: ``{str(net code): mm}``; ``None`` when no net differs from the scalar.
    net_track_widths_mm: dict[str, float] | None = None
    net_clearances_mm: dict[str, float] | None = None
    #: The fine-via nets, ``{str(net code): {"size_mm", "drill_mm"}}``.
    net_vias_mm: dict[str, dict[str, float]] | None = None
    #: Courtyard clearance rules (:func:`pcb_design_rules.local_clearance_rules`), placed on the
    #: judged board's courtyards per request, so they follow a moved footprint.
    local_clearance_rules: tuple[dict[str, Any], ...] = ()
    #: Board Setup ``min_resolved_spokes``; ``None`` keeps ``routing-review``'s KiCad default.
    thermal_min_spokes: int | None = None
    #: Provenance for the response's ``design_rules`` block.
    design_rules: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def values(self) -> dict[str, float]:
        """The scalar rules by name."""
        return {"track_width_mm": self.track_width_mm, "clearance_mm": self.clearance_mm,
                "via_size_mm": self.via_size_mm, "via_drill_mm": self.via_drill_mm,
                "min_hole_to_hole_mm": self.min_hole_to_hole_mm,
                "min_hole_clearance_mm": self.min_hole_clearance_mm}

    def request(self, graph: dict[str, Any]) -> dict[str, Any]:
        """The ``rules`` block of a ``routing-review`` request on ``graph``."""
        regions = clearance_regions_on(list(self.local_clearance_rules), graph)
        block = {
            "track_width_mm": self.track_width_mm, "clearance_mm": self.clearance_mm,
            "via_size_mm": self.via_size_mm, "via_drill_mm": self.via_drill_mm,
            "min_hole_to_hole_mm": self.min_hole_to_hole_mm or None,
            "min_hole_clearance_mm": self.min_hole_clearance_mm or None,
            "edge_clearance_mm": self.edge_clearance_mm,
            "net_clearances_mm": self.net_clearances_mm,
            "net_track_widths_mm": self.net_track_widths_mm,
            "net_vias_mm": self.net_vias_mm,
            "local_clearance_regions": regions or None,
            "zones_block": self.zones_block,
            "thermal_min_spokes": self.thermal_min_spokes,
        }
        return {"rules": {key: value for key, value in block.items() if value is not None}}

    @property
    def clearance_reach_mm(self) -> float:
        """The farthest any rule here keeps one conductor's copper from another's: the largest
        clearance (scalar, per net or courtyard region), hole rule or edge margin."""
        regions = self.local_clearance_rules
        return max(self.clearance_mm, self.min_hole_to_hole_mm, self.min_hole_clearance_mm,
                   self.edge_clearance_mm or 0.0, *(self.net_clearances_mm or {}).values(),
                   *(float(region["clearance_mm"]) for region in regions))


def routing_design_rules(board: Path, *, track_width_mm: float | None = None,
                         clearance_mm: float | None = None, via_size_mm: float | None = None,
                         via_drill_mm: float | None = None) -> dict[str, Any]:
    """The scalar routing rules and their provenance: explicit, then project, then built-in.

    ``values`` holds the four routing dimensions and the Board Setup hole rules (``0.0`` when the
    project states none); ``fine_via`` the candidate rules' fine-via assignment.
    """
    rules = resolve_design_rules(board, {
        "track_width_mm": track_width_mm, "clearance_mm": clearance_mm,
        "via_size_mm": via_size_mm, "via_drill_mm": via_drill_mm})
    holes = project_hole_rules(
        board, Path(rules["project_path"]) if rules.get("project_path") else None)
    for name, value in holes.items():
        rules["values"][name] = value
        rules["sources"][name] = "project_board_setup" if value > 0.0 else "builtin_default"
    rules["fine_via"] = fine_via_report(board)
    return rules


def with_net_track_widths(audit: dict[str, Any], board: Path,
                          caller: dict[str, float] | None) -> dict[str, float] | None:
    """The per-net width map for ``audit`` (:func:`routing_design_rules`), audited on it.

    The project's netclass widths apply, and a caller map overrides the nets it names
    (``resolve_net_track_widths``).  The audit lands under ``audit["net_track_widths"]``.
    """
    widths = resolve_net_track_widths(
        board, audit["values"]["track_width_mm"], caller,
        project_path=Path(audit["project_path"]) if audit.get("project_path") else None)
    audit["net_track_widths"] = widths
    return widths["net_track_widths_mm"]


def _board_binding(board: Path, graph: dict[str, Any], edge_clearance_mm: float | None,
                   verify_binding: bool = True) -> tuple[dict[str, Any], float]:
    """The board constraints and edge margin.

    A workspace candidate uses the workspace-bound binding (outline, keepouts and the routing
    side of its placement constraints), which is what the replay verifies against.
    """
    workspace = workspace_of(board)
    if workspace is not None:
        return resolve_workspace_board_routing_constraints(*workspace, graph, edge_clearance_mm,
                                                           verify_binding=verify_binding)
    return resolve_board_routing_constraints(graph, edge_clearance_mm, board=board)


def resolve_routing_rules(board: Path, graph: dict[str, Any], *,
                          track_width_mm: float | None = None, clearance_mm: float | None = None,
                          via_size_mm: float | None = None, via_drill_mm: float | None = None,
                          edge_clearance_mm: float | None = None,
                          net_track_widths_mm: dict[str, float] | None = None,
                          net_clearances_mm: dict[str, float] | None = None,
                          zones_block: bool = False,
                          verify_binding: bool = True) -> RoutingRules:
    """Resolve the rules copper on ``board`` is judged under.

    ``board`` supplies the project rules and the binding; ``graph`` is its board graph, or a
    projection of it with ``verify_binding=False``.  Explicit
    arguments win, then the project, then the built-in defaults.  A caller per-net width map
    overrides the netclass width of the nets it names; a caller per-net clearance map can only tighten the netclass
    clearances; ``edge_clearance_mm`` can only tighten the project floor.
    """
    board = Path(board)
    _, edge = _board_binding(board, graph, edge_clearance_mm, verify_binding)
    audit = routing_design_rules(board, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
                                 via_size_mm=via_size_mm, via_drill_mm=via_drill_mm)
    values = audit["values"]
    widths = with_net_track_widths(audit, board, net_track_widths_mm)
    clearances = resolve_net_clearances(
        board, values["clearance_mm"], net_clearances_mm,
        project_path=Path(audit["project_path"]) if audit.get("project_path") else None)
    audit["net_clearances"] = clearances
    unmodelled = unmodelled_dru_rules(board)
    if unmodelled:
        # KiCad DRC enforces these; the legality judge does not, so DRC stays the judge of them.
        audit["unmodelled_dru_rules"] = unmodelled
    return RoutingRules(
        track_width_mm=values["track_width_mm"], clearance_mm=values["clearance_mm"],
        via_size_mm=values["via_size_mm"], via_drill_mm=values["via_drill_mm"],
        min_hole_to_hole_mm=values["min_hole_to_hole_mm"],
        min_hole_clearance_mm=values["min_hole_clearance_mm"],
        edge_clearance_mm=edge, zones_block=bool(zones_block),
        net_track_widths_mm=widths, net_clearances_mm=clearances["net_clearances_mm"],
        net_vias_mm=net_vias_mm(board, graph),
        local_clearance_rules=tuple(local_clearance_rules(board)),
        thermal_min_spokes=project_min_resolved_spokes(board),
        design_rules=audit,
    )


__all__ = ["RoutingRules", "resolve_routing_rules", "routing_design_rules",
           "with_net_track_widths"]
