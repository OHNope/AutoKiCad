"""Versioned review factor registry and ``style_profile.v1`` compiler.

A profile sets how :func:`pcb_routing_review.evaluate_route_quality` judges and ranks finished
copper.  Only registered factors inside their declared bounds are accepted, and a hard
constraint (clearance, track width, via minimums, locked objects, keepouts, board outline) can
never be relaxed through a profile.

``review_limit``
    What the review measures copper against: via budget, preferred layer axis, corner policy,
    parallel-run window.
``board_review_metric``
    Weights used to rank complete routed candidates.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


REGISTRY_VERSION = "routing_factor_registry.v2"
PROFILE_SCHEMA = "style_profile.v1"
COMPILED_SCHEMA = "compiled_style_profile.v2"

# Names a profile may never carry.  They are enforced by the geometry/DRC layer
# and by explicit tool arguments, so accepting them here would create a second,
# weaker source of truth for the same rule.
HARD_CONSTRAINT_FIELDS = frozenset({
    "clearance_mm", "track_width_mm", "via_size_mm", "via_drill_mm",
    "board_outline", "keepout", "locked", "layer_count", "netclass_minimum",
    "drc_severity", "waiver",
})

TIERS = ("review_limit", "board_review_metric")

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
        # --- review limits ----------------------------------------------------
        Factor("parallel_window_mm", "review_limit", "number", 0.5, "mm",
               "centre distance to foreign copper that counts as a parallel run",
               ("parallel_too_close",), 0.0, 5.0),
        Factor("max_via_count", "review_limit", "integer", 4, "vias/net",
               "via budget per net", ("excessive_vias",), 0, 16),
        Factor("front_layer_direction", "review_limit", "enum", "none", "axis",
               "opt-in preferred routing axis on the first copper layer (a routability habit, not a crosstalk rule)",
               ("layer_direction_violation",), choices=("none", "horizontal", "vertical")),
        Factor("back_layer_direction", "review_limit", "enum", "none", "axis",
               "opt-in preferred routing axis on the last copper layer (a routability habit, not a crosstalk rule)",
               ("layer_direction_violation",), choices=("none", "horizontal", "vertical")),
        Factor("right_angle_policy", "review_limit", "enum", "chamfer", "policy",
               "chamfer: a 90-degree corner fails the style gate; strict: it is reported as a known deviation",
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
            "Only registered factors are executable; an unregistered one needs a registry version bump and tests before it can run.",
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
    tiers = {tier: {name: values[name] for name in sorted(FACTORS)
                    if FACTORS[name].tier == tier}
             for tier in TIERS}
    return {
        "schema_version": COMPILED_SCHEMA, "registry_version": REGISTRY_VERSION,
        "profile_id": profile_id, "profile_version": version,
        "source": {"kind": source["kind"], "reference": str(source["reference"])},
        "factors": {name: values[name] for name in sorted(FACTORS)},
        "explicit_factors": sorted(requested),
        "review_limits": tiers["review_limit"],
        "board_review_metrics": tiers["board_review_metric"],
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
