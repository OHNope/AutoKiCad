"""Structured arguments shared by the PCB plan tools.

A plan tool keeps the arguments a caller normally sets flat and moves rarely tuned solver knobs
into one nested argument per concern, so FastMCP emits a nested object schema with per-field
descriptions instead of a forty-parameter flat list.  Every model is closed: a misspelled knob
fails validation instead of silently taking its default.  Leaf names match the solver keyword
they feed, so error messages that name a knob still name a real field.

MCP calls arrive as validated model instances; in-process callers may pass a plain dict.
:func:`model_arg` normalizes both (and ``None``) to a model instance.
"""

from __future__ import annotations

from typing import Literal, TypeVar

from pydantic import ConfigDict, Field

from ..core.models import ContractModel
from .pcb_tool_contracts import PairSkew, SpecialRoutingProfile
from .pcb_displacement import (
    DEFAULT_CONGESTION_GRID_MM,
    DEFAULT_CONGESTION_RADIUS_MM,
    DEFAULT_GRID_MM,
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MAX_ROUNDS,
    DEFAULT_MIN_IMPROVEMENT_MM,
    DEFAULT_TRUST_REGION_MM,
)

TopologyStrategy = Literal["euclidean_mst", "routed_cost_mst", "source_rooted_tree"]

_Model = TypeVar("_Model", bound=ContractModel)


def _drop_titles(schema: dict, _model: type) -> None:
    """Drop pydantic's generated titles ("Grid Mm"): pure per-session context weight."""
    schema.pop("title", None)
    for field in schema.get("properties", {}).values():
        field.pop("title", None)


class _Params(ContractModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=_drop_titles)


def model_arg(model_type: type[_Model], value: _Model | dict | None) -> _Model:
    """``value`` as a validated ``model_type`` instance; ``None`` means all defaults."""
    if value is None:
        return model_type()
    if isinstance(value, model_type):
        return value
    return model_type.model_validate(value)


class RouteRules(_Params):
    """Hard design-rule overrides. An omitted field resolves from the project's .kicad_pro
    netclasses, then built-in defaults; design_rules.sources reports which tier won."""

    track_width_mm: float | None = None
    clearance_mm: float | None = None
    via_size_mm: float | None = None
    via_drill_mm: float | None = None
    net_track_widths_mm: dict[str, float] | None = Field(
        None, description="Per-net widths by net code; omitted = netclass widths.")
    net_clearances_mm: dict[str, float] | None = Field(
        None, description="Per-net clearances by net code, name or glob; omitted = netclass.")
    edge_clearance_mm: float | None = Field(
        None, description="Board-edge copper margin; may only tighten the project floor.")
    zones_block: bool = Field(False, description="Treat existing zones as obstacles.")


class RouteSearch(_Params):
    """Search knobs of the single-net routers; omit for defaults."""

    grid_mm: float = Field(0.25, gt=0)
    max_expansions: int | None = Field(
        None, ge=1, description="Node budget per connection; omitted = scaled with its length.")
    allow_diagonal: bool = True


class RouteGuideCorridor(_Params):
    """One soft corridor of one net, in board millimetres."""

    net: str = Field(description="Net name.")
    polyline_mm: list[list[float]] = Field(min_length=2, description="[[x, y], ...] board mm.")
    half_width_mm: float = Field(gt=0, description="At least ~0.75 of the coarse grid it came from.")
    layers: list[str] | None = Field(None, description="Copper layers it guides; omit for all.")


class RouteGuides(_Params):
    """Soft corridors (e.g. a global plan's corridor polylines, merged per net): a step outside
    its net's corridors costs outside_factor times its price, never less."""

    corridors: list[RouteGuideCorridor] = Field(min_length=1)
    outside_factor: float = Field(1.5, ge=1)
    pad_exempt_radius_mm: float = Field(1.0, ge=0, description="Free zone around the net's pads.")
    include_pairs: bool = Field(False, description="Guide differential-pair nets too.")
    try_waypoints: bool = Field(False, description="Try the ordered single-layer runs before lattice search.")


class PlaneDamage(_Params):
    """Price copper that will damage a later pour: track on pour layers, vias whose antipads
    leave too thin a plane web."""

    pour_net: str = Field(description="The plane net, e.g. GND.")
    pour_layers: list[str] = Field(min_length=1)
    track_factor: float = Field(0.5, ge=0, description="Extra cost per unit length on a pour layer.")
    antipad_clearance_mm: float = Field(0.2, ge=0)
    min_web_mm: float = Field(0.3, ge=0)
    via_penalty_mm: float = Field(3.0, ge=0)


class NegotiatedSearch(_Params):
    """Negotiation grid, budget and ordering policy; omit for defaults."""

    grid_mm: float = Field(0.25, gt=0)
    allow_diagonal: bool = True
    max_expansions_per_connection: int | None = Field(
        None, ge=1, description="Omitted = scaled with each connection's length.")
    route_order_policy: Literal["auto", "planner"] = Field(
        "auto", description="Order when route_order is omitted: board-derived or the engine's own.")
    bus_groups: list[list[str]] | None = Field(
        None, description="Nets that route contiguously, in any order mode: each group "
        "moves up to its first member's place, members keeping their relative order.")
    guides: RouteGuides | None = None
    plane_damage: PlaneDamage | None = None


class NegotiatedPair(_Params):
    """A differential pair negotiated with the batch as one unit (routing engine only)."""

    net_pad_groups: list[list[str]] = Field(
        min_length=2, max_length=2, description="[[positive pads], [negative pads]], two pads each.")
    target_spacing_mm: float = Field(gt=0, description="Lane centre-to-centre pitch.")
    skew: PairSkew = Field(description="Intra-pair skew budget in time; routed to its planning limit.")
    escape_radius_mm: float = Field(0.0, ge=0, description="Merge region: lanes may run apart this far from their pads.")
    minimum_track_width_mm: float | None = Field(None, gt=0, description="Neck width for fine-pitch pads.")


class GlobalSearch(_Params):
    """Coarse-planner grid, capacity and negotiation budgets; omit for defaults."""

    coarse_grid_mm: float = Field(1.0, ge=0, description="0 = a quarter of the finest pad pitch.")
    via_cost: int = 4
    capacity: int | None = None
    max_iterations: int = 8
    max_expansions_per_connection: int = Field(100_000, ge=1)
    present_penalty: int = 4
    history_penalty: int = 2


class SpecialSearch(_Params):
    """Search knobs of the special router; omit for defaults."""

    grid_mm: float = Field(0.1, gt=0)
    allow_diagonal: bool = Field(True, description="Refused false for a differential_pair (45° only).")
    topology_strategy: TopologyStrategy | None = Field(
        None, description="Omitted = routed_cost_mst. Refused for a differential_pair.")


class TuningPair(_Params):
    """A match group's differential pair, routed again by the length tuning."""

    profile: SpecialRoutingProfile = Field(description="Its differential_pair routing profile.")
    net_pad_groups: list[list[str]] = Field(
        min_length=2, max_length=2, description="[[positive pads], [negative pads]], two each.")
    layer: str = "auto"
    allow_vias: bool = True


class EscapeOptions(_Params):
    """Fine-pitch pad escape levers."""

    allow_neckdown: bool | None = Field(
        None, description="null = auto neck for fine-pitch escapes; false = never.")
    neck_width_mm: float | None = None


class HighSpeedKeepout(_Params):
    """Keep every via of another net away from these nets' copper; tracks may still cross."""

    nets: list[str] = Field(min_length=1, description="Protected net names, codes or globs.")
    keepout_mm: float | None = Field(
        None, gt=0, description="Edge-to-edge distance; default 3x their widest track.")
    exempt_nets: list[str] | None = Field(None, description='Exempt nets; default ["GND"].')


class RerouteOptions(_Params):
    """How the moved footprints' incident nets are rerouted inside the plan."""

    layer: str = "auto"
    topology_strategy: Literal["euclidean_mst", "routed_cost_mst"] = "routed_cost_mst"
    allow_diagonal: bool = True


class DisplacementSearch(_Params):
    """Candidate search of a feedback-driven footprint move; omit for defaults."""

    grid_mm: float = 0.5
    coarse_grid_mm: float = 1.0
    trust_region_mm: float = 2.0
    max_candidates: int = 64


class PlacementLoopSearch(DisplacementSearch):
    """Candidate search and round budget of the placement repair loop; omit for defaults."""

    max_rounds: int = 3
    no_improvement_rounds: int = 1
    joint_cluster_size: int = 2


class PadDistanceSearch(_Params):
    """Candidate search and stop rule of the pad-distance pass; omit for defaults."""

    grid_mm: float = DEFAULT_GRID_MM
    trust_region_mm: float = DEFAULT_TRUST_REGION_MM
    max_candidates_per_footprint: int = DEFAULT_MAX_CANDIDATES
    max_rounds: int = DEFAULT_MAX_ROUNDS
    min_improvement_mm: float = DEFAULT_MIN_IMPROVEMENT_MM
    congestion_grid_mm: float = Field(
        DEFAULT_CONGESTION_GRID_MM, description="Tie-break occupancy grid.")
    congestion_radius_mm: float = DEFAULT_CONGESTION_RADIUS_MM


class StitchPattern(_Params):
    """Priority passes and keepout sources of the stitching scatter; omit for defaults."""

    edge_ring_enabled: bool = True
    edge_ring_margin_mm: float = 1.0
    include_board_keepout_objects: bool = Field(
        True, description="Honour forbid.vias/copperpour keepout objects.")


class LayoutSearch(_Params):
    """Deterministic layout search knobs; omit for defaults."""

    grid_mm: float = 0.5
    seed: int = 0
    force_iterations: int = 30
    anneal_iterations: int | None = Field(None, description="null = solver default (300).")


__all__ = [
    "DisplacementSearch", "EscapeOptions", "GlobalSearch", "HighSpeedKeepout", "LayoutSearch",
    "NegotiatedSearch", "PadDistanceSearch", "PlacementLoopSearch", "RerouteOptions",
    "RouteRules", "RouteSearch", "SpecialSearch", "StitchPattern", "TopologyStrategy",
    "model_arg",
]
