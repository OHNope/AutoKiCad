"""The design rules one routing plan runs under, resolved once (``RoutingRules``).

:func:`resolve_routing_rules` is the one place an ordinary routing call turns caller overrides,
the project (netclasses with their per-net widths and clearances, Board Setup floors and hole
rules, the fine-via nets, ``.kicad_dru`` courtyard clearance rules) and the board binding
(outline, keepouts, edge clearance) into rules.  The resulting :class:`RoutingRules` is passed to
every router; :meth:`RoutingRules.request` is the single ``rules`` block of a sidecar request,
which the sidecar parses once (``engine::rules::RuleSet``).

The special and pair routers still pass flat rule arguments to the routers;
:meth:`RoutingRules.from_arguments` turns those into the same object until they resolve their
own rules here.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .pcb_board_constraints import (
    resolve_board_routing_constraints,
    resolve_workspace_board_routing_constraints,
    stamp_board_routing_constraints,
)
from .pcb_design_rules import (
    clearance_regions_on,
    local_clearance_rules,
    project_hole_rules,
    project_min_resolved_spokes,
    resolve_design_rules,
    resolve_net_clearances,
    resolve_net_track_widths,
)
from .pcb_via_tiers import fine_via_report, net_vias_mm
from .pcb_workspace_manifest import workspace_of


@dataclass(frozen=True)
class RoutingRules:
    """Every hard rule a router obeys, for one board and one plan."""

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
    #: routed board's courtyards per request, so they follow a moved footprint.
    local_clearance_rules: tuple[dict[str, Any], ...] = ()
    #: Already-placed regions a flat-argument caller supplied; they replace the rules above.
    local_clearance_regions: tuple[dict[str, Any], ...] | None = None
    #: Board Setup ``min_resolved_spokes``; ``None`` keeps the sidecar's KiCad default.
    thermal_min_spokes: int | None = None
    #: The sidecar's high-speed via keepout request (``resolve_high_speed_keepout``).
    high_speed_keepout: dict[str, Any] | None = None
    #: Outline/keepout binding the plan is stamped with (``None`` for flat-argument callers).
    board_constraints: dict[str, Any] | None = None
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
        """The ``rules`` block of a sidecar request routing on ``graph``."""
        regions = (list(self.local_clearance_regions) if self.local_clearance_regions is not None
                   else clearance_regions_on(list(self.local_clearance_rules), graph))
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
            "high_speed_keepout": self.high_speed_keepout,
            "zones_block": self.zones_block,
            "thermal_min_spokes": self.thermal_min_spokes,
        }
        return {"rules": {key: value for key, value in block.items() if value is not None}}

    @property
    def clearance_reach_mm(self) -> float:
        """The farthest any rule here keeps one conductor's copper from another's: the largest
        clearance (scalar, per net or courtyard region), hole rule, edge margin or high-speed via
        keepout."""
        regions = (self.local_clearance_regions if self.local_clearance_regions is not None
                   else self.local_clearance_rules)
        return max(self.clearance_mm, self.min_hole_to_hole_mm, self.min_hole_clearance_mm,
                   self.edge_clearance_mm or 0.0, *(self.net_clearances_mm or {}).values(),
                   *(float(region["clearance_mm"]) for region in regions),
                   float((self.high_speed_keepout or {}).get("distance_mm") or 0.0))

    def stamp(self, plan: dict[str, Any], board: Path) -> dict[str, Any]:
        """Bind ``plan`` to the board constraints, edge margin and design rules it was solved under,
        and record how far those rules reach (``pcb_plan_region`` re-checks that neighbourhood)."""
        if self.board_constraints is None or self.edge_clearance_mm is None:
            raise ValueError("these routing rules carry no board binding to stamp")
        stamped = stamp_board_routing_constraints(plan, self.board_constraints,
                                                  self.edge_clearance_mm, board=board)
        stamped["context"]["clearance_reach_mm"] = self.clearance_reach_mm
        return stamped

    @classmethod
    def from_arguments(cls, board: Path, graph: dict[str, Any], *,
                       track_width_mm: float, clearance_mm: float,
                       via_size_mm: float | None = None, via_drill_mm: float | None = None,
                       edge_clearance_mm: float | None = None,
                       net_clearances_mm: dict[str, float] | None = None,
                       net_track_widths_mm: dict[str, float] | None = None,
                       zones_block: bool | None = None,
                       min_hole_to_hole_mm: float | None = None,
                       local_clearance_regions: list[dict[str, Any]] | None = None,
                       high_speed_keepout: dict[str, Any] | None = None) -> RoutingRules:
        """Rules from the flat arguments of a caller that resolved them itself.

        The arguments are taken as given (the via defaults to 0.8/0.4 mm); the project-only rules
        a caller cannot pass -- hole clearance, fine-via nets, thermal spokes and, unless
        ``local_clearance_regions`` is given, the courtyard rules -- come from ``board``.
        """
        board = Path(board)
        return cls(
            track_width_mm=float(track_width_mm), clearance_mm=float(clearance_mm),
            via_size_mm=0.8 if via_size_mm is None else float(via_size_mm),
            via_drill_mm=0.4 if via_drill_mm is None else float(via_drill_mm),
            min_hole_to_hole_mm=float(min_hole_to_hole_mm or 0.0),
            min_hole_clearance_mm=project_hole_rules(board)["min_hole_clearance_mm"],
            edge_clearance_mm=edge_clearance_mm, zones_block=bool(zones_block),
            net_track_widths_mm=net_track_widths_mm, net_clearances_mm=net_clearances_mm,
            net_vias_mm=net_vias_mm(board, graph),
            local_clearance_rules=tuple(local_clearance_rules(board)),
            local_clearance_regions=(None if local_clearance_regions is None
                                     else tuple(local_clearance_regions)),
            thermal_min_spokes=project_min_resolved_spokes(board),
            high_speed_keepout=high_speed_keepout,
        )


def rebind_net_codes(source: dict[str, Any], target: dict[str, Any]) -> dict[int, int]:
    """Bind numeric net codes across native board normalization by exact net name."""
    source_nets = source["objects"]["nets"]
    target_nets = target["objects"]["nets"]
    names: dict[str, int] = {}
    for net in target_nets:
        name, code = str(net["name"]), int(net["code"])
        if name and name in names:
            raise ValueError(f"ambiguous target net name: {name}")
        if name:
            names[name] = code
    result = {0: 0}
    seen: set[str] = set()
    for net in source_nets:
        code, name = int(net["code"]), str(net["name"])
        if code and name in seen:
            raise ValueError(f"ambiguous source net name: {name}")
        if name:
            seen.add(name)
        if code and name and name in names:
            result[code] = names[name]
    return result


def rebind_routing_rules(rules: RoutingRules, source: dict[str, Any],
                         target: dict[str, Any]) -> RoutingRules:
    """Move every per-net rule to the target graph without silently dropping a rule."""
    codes = rebind_net_codes(source, target)

    def mapped(code: Any) -> int:
        value = int(code)
        if value not in codes:
            raise ValueError(f"routing rule net {value} is missing after board normalization")
        return codes[value]

    def mapping(values: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if values is None else {str(mapped(code)): value for code, value in values.items()}

    keepout = rules.high_speed_keepout
    if keepout is not None:
        keepout = {**keepout, **{key: [mapped(code) for code in keepout.get(key, [])]
                                 for key in ("net_codes", "exempt_net_codes")}}
    return replace(rules, net_track_widths_mm=mapping(rules.net_track_widths_mm),
                   net_clearances_mm=mapping(rules.net_clearances_mm),
                   net_vias_mm=mapping(rules.net_vias_mm), high_speed_keepout=keepout)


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


def _board_binding(board: Path, graph: dict[str, Any],
                   edge_clearance_mm: float | None) -> tuple[dict[str, Any], float]:
    """The board constraints and edge margin a plan is stamped with.

    A workspace candidate uses the workspace-bound binding (outline, keepouts and the routing
    side of its placement constraints), which is what the replay verifies against.
    """
    workspace = workspace_of(board)
    if workspace is not None:
        return resolve_workspace_board_routing_constraints(*workspace, graph, edge_clearance_mm)
    return resolve_board_routing_constraints(graph, edge_clearance_mm, board=board)


def resolve_routing_rules(board: Path, graph: dict[str, Any], *,
                          track_width_mm: float | None = None, clearance_mm: float | None = None,
                          via_size_mm: float | None = None, via_drill_mm: float | None = None,
                          edge_clearance_mm: float | None = None,
                          net_track_widths_mm: dict[str, float] | None = None,
                          net_clearances_mm: dict[str, float] | None = None,
                          zones_block: bool = False,
                          high_speed_keepout: dict[str, Any] | None = None) -> RoutingRules:
    """Resolve the rules a routing plan on ``board`` runs under.

    ``board`` supplies the project rules and the binding; ``graph`` is its board graph.  Explicit
    arguments win, then the project, then the built-in defaults.  A caller per-net width map
    overrides the netclass width of the nets it names; a caller per-net clearance map can only tighten the netclass
    clearances; ``edge_clearance_mm`` can only tighten the project floor.
    """
    board = Path(board)
    constraints, edge = _board_binding(board, graph, edge_clearance_mm)
    audit = routing_design_rules(board, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
                                 via_size_mm=via_size_mm, via_drill_mm=via_drill_mm)
    values = audit["values"]
    widths = with_net_track_widths(audit, board, net_track_widths_mm)
    clearances = resolve_net_clearances(
        board, values["clearance_mm"], net_clearances_mm,
        project_path=Path(audit["project_path"]) if audit.get("project_path") else None)
    audit["net_clearances"] = clearances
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
        high_speed_keepout=high_speed_keepout,
        board_constraints=constraints, design_rules=audit,
    )


def resolve_route_rules(board: Path, graph: dict[str, Any], overrides: Any, *,
                        high_speed_keepout: dict[str, Any] | None = None) -> RoutingRules:
    """:func:`resolve_routing_rules` under a tool's ``RouteRules`` overrides."""
    return resolve_routing_rules(
        board, graph, track_width_mm=overrides.track_width_mm,
        clearance_mm=overrides.clearance_mm, via_size_mm=overrides.via_size_mm,
        via_drill_mm=overrides.via_drill_mm, edge_clearance_mm=overrides.edge_clearance_mm,
        net_track_widths_mm=overrides.net_track_widths_mm,
        net_clearances_mm=overrides.net_clearances_mm, zones_block=overrides.zones_block,
        high_speed_keepout=high_speed_keepout)


__all__ = ["RoutingRules", "resolve_route_rules", "resolve_routing_rules", "routing_design_rules",
           "with_net_track_widths"]
