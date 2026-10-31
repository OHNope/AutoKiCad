"""Versioned routing factor registry and ``style_profile.v1`` compiler.

The registry is the execution contract between design intent and the router.  An
agent or a GA may only select registered factors and only inside their declared
bounds; a factor that does not exist here has no way to reach the A* cost
function, and a hard constraint (clearance, track width, via minimums, locked
objects, keepouts, board outline) can never be relaxed through a profile.

Three tiers are compiled separately because they execute in different places:

``local_routing_cost``
    Per-step terms the detailed A* adds to ``g(n)``.
``search_action``
    Switches that change the action set (vias, 45-degree moves, via budget,
    per-layer preferred direction) rather than the cost of an action.
``board_review_metric``
    Weights used to rank complete routed candidates; they never enter A*.
``repair_strategy``
    Bounds for the placement/rip-up repair loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


REGISTRY_VERSION = "routing_factor_registry.v1"
PROFILE_SCHEMA = "style_profile.v1"
COMPILED_SCHEMA = "compiled_style_profile.v1"

# Names a profile may never carry.  They are enforced by the geometry/DRC layer
# and by explicit tool arguments, so accepting them here would create a second,
# weaker source of truth for the same rule.
HARD_CONSTRAINT_FIELDS = frozenset({
    "clearance_mm", "track_width_mm", "via_size_mm", "via_drill_mm",
    "board_outline", "keepout", "locked", "layer_count", "netclass_minimum",
    "drc_severity", "waiver",
})

TIERS = ("local_routing_cost", "search_action", "board_review_metric", "repair_strategy")

SOURCE_KINDS = frozenset({
    "user_request", "project_profile", "organization_default", "datasheet",
    "review_feedback", "strategy_search",
})


@dataclass(frozen=True)
class Factor:
    """One registered, bounded, explainable knob."""

    factor_id: str
    tier: str
    kind: str
    default: Any
    unit: str
    normalization: str
    review_reasons: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    risk: str = "low"
    applies_to: tuple[str, ...] = ("ordinary_signal",)

    def describe(self) -> dict[str, Any]:
        described: dict[str, Any] = {
            "factor_id": self.factor_id, "tier": self.tier, "kind": self.kind,
            "default": self.default, "unit": self.unit,
            "normalization": self.normalization, "risk": self.risk,
            "applies_to": list(self.applies_to),
            "review_reasons": list(self.review_reasons),
        }
        if self.kind in {"number", "integer"}:
            described["minimum"], described["maximum"] = self.minimum, self.maximum
        if self.kind == "enum":
            described["choices"] = list(self.choices)
        return described

    def coerce(self, value: Any) -> Any:
        if self.kind == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"factor {self.factor_id} expects a boolean")
            return value
        if self.kind == "enum":
            if value not in self.choices:
                raise ValueError(
                    f"factor {self.factor_id} expects one of {', '.join(self.choices)}"
                )
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"factor {self.factor_id} expects a number")
        if self.kind == "integer":
            if int(value) != value:
                raise ValueError(f"factor {self.factor_id} expects an integer")
            value = int(value)
        else:
            value = float(value)
        if self.minimum is not None and value < self.minimum:
            raise ValueError(
                f"factor {self.factor_id} is below its registered minimum {self.minimum}"
            )
        if self.maximum is not None and value > self.maximum:
            raise ValueError(
                f"factor {self.factor_id} is above its registered maximum {self.maximum}"
            )
        return value


def _factors() -> dict[str, Factor]:
    registered = (
        # --- local routing costs -------------------------------------------
        Factor("length_cost", "local_routing_cost", "number", 1.0, "cost/mm",
               "multiplied by the step length in mm", ("route_too_long",), 0.0, 100.0),
        Factor("via_cost", "local_routing_cost", "number", 4.0, "cost/via",
               "added once per layer transition", ("excessive_vias",), 0.0, 1000.0),
        Factor("turn_cost_45", "local_routing_cost", "number", 0.3, "cost/turn",
               "added per 45-degree direction change; a small tiebreaker only, so the "
               "lattice fallback never detours to dodge a bend (0.3 mm equivalent)",
               ("jagged_route",), 0.0, 200.0),
        Factor("turn_cost_90", "local_routing_cost", "number", 1.5, "cost/turn",
               "added per 90-degree or sharper direction change; a small preference, "
               "not a 20 mm dominant term, so the fallback prefers straighter runs "
               "without routing around a corner",
               ("right_angle_bend", "jagged_route"), 0.0, 1000.0),
        Factor("clearance_margin_cost", "local_routing_cost", "number", 0.0, "cost/step",
               "linear ramp from zero at the window edge to the full value at the legal limit",
               ("clearance_margin_risk",), 0.0, 500.0),
        Factor("clearance_margin_window_mm", "local_routing_cost", "number", 0.3, "mm",
               "slack above the hard clearance where the soft ramp applies",
               ("clearance_margin_risk",), 0.0, 5.0),
        Factor("board_edge_margin_cost", "local_routing_cost", "number", 0.0, "cost/step",
               "linear ramp toward the board outline and cutouts",
               ("board_edge_proximity",), 0.0, 500.0),
        Factor("board_edge_margin_window_mm", "local_routing_cost", "number", 1.0, "mm",
               "distance from the outline where the soft ramp applies",
               ("board_edge_proximity",), 0.0, 10.0),
        Factor("parallel_trace_cost", "local_routing_cost", "number", 0.0, "cost/step",
               "linear ramp for steps running parallel to foreign copper on the same layer",
               ("parallel_too_close",), 0.0, 500.0),
        Factor("parallel_window_mm", "local_routing_cost", "number", 0.5, "mm",
               "centre distance to foreign copper where the parallel ramp applies",
               ("parallel_too_close",), 0.0, 5.0),
        Factor("cross_layer_parallel_cost", "local_routing_cost", "number", 0.0, "cost/mm",
               "linear penalty for steps running parallel in projection to foreign copper on a physically adjacent copper layer; zero across an intervening plane",
               ("parallel_too_close",), 0.0, 500.0),
        Factor("cross_layer_parallel_window_mm", "local_routing_cost", "number", 0.5, "mm",
               "minimum projected overlap (and lateral neighbourhood reach) for the opposite-layer broadside parallel penalty",
               ("parallel_too_close",), 0.0, 5.0),
        Factor("layer_direction_cost", "local_routing_cost", "number", 0.0, "cost/step",
               "added when a step disagrees with the layer's preferred direction",
               ("layer_direction_violation",), 0.0, 200.0),
        Factor("corridor_deviation_cost", "local_routing_cost", "number", 2.0, "cost/mm",
               "added per mm outside the global corridor radius",
               ("corridor_deviation",), 0.0, 200.0),
        Factor("history_penalty", "local_routing_cost", "number", 2.0, "cost/conflict",
               "added per historical negotiation conflict on the step's resources",
               ("congestion_conflict",), 0.0, 200.0),
        Factor("congestion_cost", "local_routing_cost", "number", 0.0, "cost/obstacle",
               "added once per foreign obstacle whose neighbourhood contains the node; "
               "makes occupied regions more expensive so routes prefer open channels and "
               "the board periphery over a straight cut through a crowded centre",
               ("congested_region",), 0.0, 500.0),
        Factor("congestion_window_mm", "local_routing_cost", "number", 1.0, "mm",
               "distance within which a foreign obstacle counts toward congestion",
               ("congested_region",), 0.0, 10.0),
        # --- search actions -------------------------------------------------
        Factor("allow_via", "search_action", "boolean", True, "switch",
               "enables layer transitions in the action set", ("excessive_vias",)),
        Factor("allow_diagonal", "search_action", "boolean", True, "switch",
               "enables 45-degree moves in the action set", ("jagged_route",)),
        Factor("max_via_count", "search_action", "integer", 4, "vias/connection",
               "hard search bound on vias per two-pad connection",
               ("excessive_vias",), 0, 16),
        Factor("front_layer_direction", "search_action", "enum", "none", "axis",
               "opt-in preferred routing axis on the first copper layer (a routability habit, not a crosstalk rule)",
               ("layer_direction_violation",), choices=("none", "horizontal", "vertical")),
        Factor("back_layer_direction", "search_action", "enum", "none", "axis",
               "opt-in preferred routing axis on the last copper layer (a routability habit, not a crosstalk rule)",
               ("layer_direction_violation",), choices=("none", "horizontal", "vertical")),
        Factor("via_in_pad_policy", "search_action", "enum", "forbid", "policy",
               "whether a via may overlap any pad (forbid => escape the pad then transition); layer-transition vias on clear track are always allowed",
               ("excessive_vias",), choices=("allow", "forbid")),
        Factor("right_angle_policy", "search_action", "enum", "chamfer", "policy",
               "prefer to avoid 90-degree corners (strict: strong A* turn penalty, surviving corners reported as known deviations) or chamfer them where possible and gate-fail on survivors (chamfer)",
               ("right_angle_bend",), choices=("chamfer", "strict")),
        # --- board review metrics -------------------------------------------
        Factor("metric_weight_length_mm", "board_review_metric", "number", 1.0, "score/mm",
               "candidate ranking weight for total routed length",
               ("route_too_long",), 0.0, 100.0),
        Factor("metric_weight_via_count", "board_review_metric", "number", 10.0, "score/via",
               "candidate ranking weight for via count", ("excessive_vias",), 0.0, 1000.0),
        Factor("metric_weight_right_angle_count", "board_review_metric", "number", 5.0,
               "score/bend", "candidate ranking weight for 90-degree or sharper bends",
               ("right_angle_bend",), 0.0, 1000.0),
        Factor("metric_weight_parallel_risk", "board_review_metric", "number", 5.0,
               "score/segment", "candidate ranking weight for parallel foreign-copper runs",
               ("parallel_too_close",), 0.0, 1000.0),
        Factor("metric_weight_fragment_count", "board_review_metric", "number", 2.0,
               "score/segment", "candidate ranking weight for sub-grid track fragments",
               ("fragmented_route",), 0.0, 1000.0),
        Factor("metric_weight_layer_direction", "board_review_metric", "number", 1.0,
               "score/mm", "candidate ranking weight for length against the preferred axis",
               ("layer_direction_violation",), 0.0, 1000.0),
        # --- repair strategy -------------------------------------------------
        Factor("max_local_blast_radius_mm", "repair_strategy", "number", 12.0, "mm",
               "upper bound on one placement repair trust region",
               ("layout_repair_scope",), 0.0, 50.0),
        Factor("displacement_penalty", "repair_strategy", "number", 0.8, "weight",
               "relative weight of footprint travel against routing improvement",
               ("layout_repair_scope",), 0.0, 10.0),
        Factor("preserve_good_routes", "repair_strategy", "number", 0.7, "weight",
               "relative weight of keeping already-routed copper during repair",
               ("rip_up_scope",), 0.0, 10.0),
        Factor("incident_track_penalty", "repair_strategy", "number", 0.5, "weight",
               "per-track collateral of moving a footprint: the cost of a candidate "
               "move/rotate/mirror scales with the number of tracks attached to it, "
               "so a zero-track or pour-connected passive prices near zero",
               ("rip_up_scope",), 0.0, 10.0),
    )
    return {item.factor_id: item for item in registered}


FACTORS: dict[str, Factor] = _factors()

DEFAULT_PROFILE_ID = "prototype_2layer_default"
DEFAULT_PROFILE_VERSION = "1.0.0"


def registry_manifest() -> dict[str, Any]:
    """Return the published, machine-readable factor registry."""
    return {
        "success": True, "schema_version": REGISTRY_VERSION,
        "profile_schema": PROFILE_SCHEMA, "compiled_schema": COMPILED_SCHEMA,
        "tiers": list(TIERS),
        "source_kinds": sorted(SOURCE_KINDS),
        "hard_constraint_fields": sorted(HARD_CONSTRAINT_FIELDS),
        "factors": [FACTORS[name].describe() for name in sorted(FACTORS)],
        "review_reason_map": review_reason_map(),
        "default_profile": default_profile(),
        "limitations": [
            "Only registered factors are executable; an unregistered cost term needs a registry version bump, tests and benchmarks before it can run.",
            "Hard constraints are enforced by geometry and DRC and cannot be softened through a profile.",
        ],
    }


def review_reason_map() -> dict[str, list[str]]:
    """Map a structured review reason back to the factors that can act on it."""
    mapping: dict[str, list[str]] = {}
    for name in sorted(FACTORS):
        for reason in FACTORS[name].review_reasons:
            mapping.setdefault(reason, []).append(name)
    return mapping


def default_profile() -> dict[str, Any]:
    """Return the deterministic baseline profile every candidate is compared against."""
    return {
        "schema_version": PROFILE_SCHEMA,
        "profile_id": DEFAULT_PROFILE_ID,
        "version": DEFAULT_PROFILE_VERSION,
        "source": {"kind": "organization_default",
                   "reference": "kicad-auto prototype 2-layer fallback"},
        "factors": {name: FACTORS[name].default for name in sorted(FACTORS)},
    }


def compile_style_profile(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compile ``style_profile.v1`` into executable, tier-separated parameters.

    Fails closed on an unknown factor, a wrong type, an out-of-range value or any
    attempt to redefine a hard constraint.  Omitted factors take their registered
    default, so a compiled profile is always complete.
    """
    profile = default_profile() if profile is None else profile
    if not isinstance(profile, dict):
        raise ValueError("style profile must be an object")
    if profile.get("schema_version") != PROFILE_SCHEMA:
        raise ValueError(f"style profile must use {PROFILE_SCHEMA}")
    profile_id = str(profile.get("profile_id") or "").strip()
    version = str(profile.get("version") or "").strip()
    if not profile_id or not version:
        raise ValueError("style profile requires a non-empty profile_id and version")
    source = profile.get("source")
    if not isinstance(source, dict) or source.get("kind") not in SOURCE_KINDS:
        raise ValueError(
            f"style profile source.kind must be one of {', '.join(sorted(SOURCE_KINDS))}"
        )
    if not str(source.get("reference") or "").strip():
        raise ValueError("style profile source requires a non-empty reference")
    requested = profile.get("factors") or {}
    if not isinstance(requested, dict):
        raise ValueError("style profile factors must be an object")
    hard = sorted(set(requested) & HARD_CONSTRAINT_FIELDS)
    if hard:
        raise ValueError(
            f"style profile cannot redefine hard constraints: {', '.join(hard)}"
        )
    unknown = sorted(set(requested) - set(FACTORS))
    if unknown:
        raise ValueError(f"style profile uses unregistered factors: {', '.join(unknown)}")
    values = {name: FACTORS[name].default for name in FACTORS}
    for name, value in requested.items():
        values[name] = FACTORS[name].coerce(value)
    if values["clearance_margin_cost"] > 0 and values["clearance_margin_window_mm"] <= 0:
        raise ValueError("clearance_margin_cost requires a positive clearance_margin_window_mm")
    if values["parallel_trace_cost"] > 0 and values["parallel_window_mm"] <= 0:
        raise ValueError("parallel_trace_cost requires a positive parallel_window_mm")
    if values["cross_layer_parallel_cost"] > 0 and values["cross_layer_parallel_window_mm"] <= 0:
        raise ValueError("cross_layer_parallel_cost requires a positive cross_layer_parallel_window_mm")
    if values["board_edge_margin_cost"] > 0 and values["board_edge_margin_window_mm"] <= 0:
        raise ValueError("board_edge_margin_cost requires a positive board_edge_margin_window_mm")
    if values["congestion_cost"] > 0 and values["congestion_window_mm"] <= 0:
        raise ValueError("congestion_cost requires a positive congestion_window_mm")
    tiers = {tier: {name: values[name] for name in sorted(FACTORS)
                    if FACTORS[name].tier == tier}
             for tier in TIERS}
    return {
        "schema_version": COMPILED_SCHEMA, "registry_version": REGISTRY_VERSION,
        "profile_id": profile_id, "profile_version": version,
        "source": {"kind": source["kind"], "reference": str(source["reference"])},
        "factors": {name: values[name] for name in sorted(FACTORS)},
        "explicit_factors": sorted(requested),
        "local_routing_costs": tiers["local_routing_cost"],
        "search_actions": tiers["search_action"],
        "board_review_metrics": tiers["board_review_metric"],
        "repair_strategy": tiers["repair_strategy"],
        "hard_constraints_locked": sorted(HARD_CONSTRAINT_FIELDS),
        "review_reason_map": review_reason_map(),
    }


def profile_from_factors(factors: dict[str, Any], profile_id: str, version: str,
                         source_kind: str = "user_request",
                         reference: str = "constructed from a factor map") -> dict[str, Any]:
    """Wrap a bare factor map into a ``style_profile.v1`` document."""
    return {
        "schema_version": PROFILE_SCHEMA, "profile_id": profile_id, "version": version,
        "source": {"kind": source_kind, "reference": reference},
        "factors": dict(factors),
    }
