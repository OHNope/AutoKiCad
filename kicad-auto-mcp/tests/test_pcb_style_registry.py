"""Registry bounds, A* cost terms and board-level route quality.

Scope follows the repository rule: prove the new APIs register, compile, execute a
minimal transaction and fail closed on their published boundaries.  Whether a
given weight produces the prettiest board on a real design is settled by
production runs, KiCad DRC and independent review, not by synthetic fixtures.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest


from kicad_auto_mcp.pcb.pcb_workspace_tx import write_board_operations
from kicad_auto_mcp.pcb.pcb_routing_review import evaluate_route_quality
from kicad_auto_mcp.pcb.pcb_routing import route_two_pad_signal
from kicad_auto_mcp.pcb.pcb_style import (COMPILED_SCHEMA, FACTORS, HARD_CONSTRAINT_FIELDS,
                                      TIERS, compile_style_profile, default_profile,
                                      profile_from_factors, registry_manifest,
                                      review_reason_map)

from board_fixtures import routing_board
from board_fixtures import routing_rules


CONTRACTS = Path(__file__).parents[2] / "docs/contracts"


def _schema(area: str, name: str) -> dict:
    return json.loads((CONTRACTS / area / "schemas" / f"{name}.schema.json")
                      .read_text(encoding="utf-8"))


def _profile(factors: dict, profile_id: str = "test_profile") -> dict:
    return profile_from_factors(factors, profile_id, "1.0.0", "user_request", "targeted test")


# --- registry ---------------------------------------------------------------

def test_registry_manifest_publishes_bounded_explainable_factors() -> None:
    manifest = registry_manifest()
    assert manifest["schema_version"] == "routing_factor_registry.v1"
    assert set(manifest["tiers"]) == set(TIERS)
    described = {item["factor_id"]: item for item in manifest["factors"]}
    assert described and set(described) == set(FACTORS)
    for factor_id, item in described.items():
        assert item["tier"] in TIERS, factor_id
        assert item["normalization"] and item["unit"], factor_id
        if item["kind"] in {"number", "integer"}:
            assert item["minimum"] is not None and item["maximum"] is not None, factor_id
            assert item["minimum"] <= item["default"] <= item["maximum"], factor_id
        if item["kind"] == "enum":
            assert item["default"] in item["choices"], factor_id
    # Every reason the review side can emit must resolve to at least one factor.
    for reason, factors in review_reason_map().items():
        assert factors and set(factors) <= set(FACTORS), reason


def test_default_profile_compiles_into_complete_separated_tiers() -> None:
    compiled = compile_style_profile()
    jsonschema.Draft202012Validator(
        _schema("pcb-generation", "style_profile.v1")).validate(default_profile())
    assert compiled["schema_version"] == COMPILED_SCHEMA
    assert set(compiled["factors"]) == set(FACTORS)
    assert compiled["explicit_factors"] == sorted(FACTORS)
    assert compiled["hard_constraints_locked"] == sorted(HARD_CONSTRAINT_FIELDS)
    tiers = ("local_routing_costs", "search_actions", "board_review_metrics",
             "repair_strategy")
    assert set().union(*(set(compiled[name]) for name in tiers)) == set(FACTORS)
    assert sum(len(compiled[name]) for name in tiers) == len(FACTORS)


def test_omitted_factors_take_registered_defaults() -> None:
    compiled = compile_style_profile(_profile({"via_cost": 44.0}))
    assert compiled["explicit_factors"] == ["via_cost"]
    assert compiled["local_routing_costs"]["via_cost"] == 44.0
    assert compiled["local_routing_costs"]["length_cost"] == FACTORS["length_cost"].default


@pytest.mark.parametrize("factors, message", [
    ({"invented_cost": 1.0}, "unregistered factors"),
    ({"via_cost": -1.0}, "below its registered minimum"),
    ({"via_cost": 10_000.0}, "above its registered maximum"),
    ({"clearance_mm": 0.1}, "hard constraints"),
    ({"allow_via": "yes"}, "expects a boolean"),
    ({"front_layer_direction": "diagonal"}, "expects one of"),
    ({"via_in_pad_policy": "sometimes"}, "expects one of"),
    ({"right_angle_policy": "aggressive"}, "expects one of"),
    ({"max_via_count": 1.5}, "expects an integer"),
])
def test_profile_compilation_fails_closed(factors: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        compile_style_profile(_profile(factors))


@pytest.mark.parametrize(("factor", "default", "choices"), [
    ("via_in_pad_policy", "forbid", ("allow", "forbid")),
    ("right_angle_policy", "chamfer", ("chamfer", "strict")),
])
def test_policy_defaults_compile(factor: str, default: str, choices: tuple[str, ...]) -> None:
    # Omitted factors take the registered default, so a no-profile call gets it too.
    assert compile_style_profile()["search_actions"][factor] == default
    for value in choices:
        assert compile_style_profile(_profile({factor: value}))["search_actions"][factor] == value


@pytest.mark.parametrize("profile", [
    {"schema_version": "style_profile.v2", "profile_id": "a", "version": "1",
     "source": {"kind": "user_request", "reference": "x"}},
    {"schema_version": "style_profile.v1", "profile_id": "", "version": "1",
     "source": {"kind": "user_request", "reference": "x"}},
    {"schema_version": "style_profile.v1", "profile_id": "a", "version": "1",
     "source": {"kind": "made_up", "reference": "x"}},
    {"schema_version": "style_profile.v1", "profile_id": "a", "version": "1",
     "source": {"kind": "user_request", "reference": ""}},
])
def test_profile_identity_and_provenance_are_required(profile: dict) -> None:
    with pytest.raises(ValueError):
        compile_style_profile(profile)


# --- A* cost terms ----------------------------------------------------------

# --- board-level route quality ---------------------------------------------

def _routed_board(tmp_path: Path, name: str, factors: dict) -> Path:
    board = tmp_path / f"{name}.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    # The router prices by routing role; the style profile's `allow_diagonal` is the one
    # factor it takes, as a request parameter.
    plan = route_two_pad_signal(board, "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", rules=routing_rules(board, 0.25, 0.2), grid_mm=0.25,
                                allow_diagonal=factors.get("allow_diagonal", True))
    assert plan["success"]
    write_board_operations(board, plan["operations"])
    return board


def test_route_quality_separates_right_angles_from_octilinear_bends(tmp_path: Path) -> None:
    cardinal_factors = {"allow_via": False, "allow_diagonal": False}
    octilinear_factors = {"allow_via": False, "allow_diagonal": True}
    cardinal = evaluate_route_quality(
        _routed_board(tmp_path, "q-cardinal", cardinal_factors),
        style_profile=_profile(cardinal_factors, "q-cardinal"))
    octilinear = evaluate_route_quality(
        _routed_board(tmp_path, "q-octilinear", octilinear_factors),
        style_profile=_profile(octilinear_factors, "q-octilinear"))

    schema = _schema("pcb-generation", "pcb_route_quality.v1")
    validator = jsonschema.Draft202012Validator(schema)
    validator.validate(cardinal)
    validator.validate(octilinear)

    assert cardinal["metrics"]["right_angle_count"] == 2
    assert cardinal["metrics"]["bends_by_angle"]["90"] == 2
    assert octilinear["metrics"]["right_angle_count"] == 0
    # The clean-shape resolver routes up-and-over with two 45-degree diagonals
    # plus the pad-b fan-out corner: three 45-degree bends, no right angles.
    assert octilinear["score"] < cardinal["score"]
    assert cardinal["score_direction"] == "lower_is_better"


def test_quality_reasons_map_back_to_registered_factors(tmp_path: Path) -> None:
    factors = {"allow_via": False, "allow_diagonal": False}
    quality = evaluate_route_quality(_routed_board(tmp_path, "q-map", factors),
                                     style_profile=_profile(factors, "q-map"))
    bend = next(item for item in quality["review_reasons"]
                if item["reason"] == "right_angle_bend")
    assert "turn_cost_90" in bend["maps_to"]
    assert all(name in FACTORS for item in quality["review_reasons"]
               for name in item["maps_to"])
    # The projected items must satisfy the published review contract. Routing
    # style is a gate (routing_style_gate is the one pass/fail verdict on track
    # geometry), so a surviving right angle under the default chamfer policy is
    # a `must` finding that blocks release; every other style metric stays
    # advisory (`non_blocking`).
    published = _schema("pcb-review", "pcb_review.v1")
    validator = jsonschema.Draft202012Validator(
        {"$ref": "#/$defs/review_item", "$defs": published["$defs"]})
    for item in quality["review_items"]:
        validator.validate(item)
    bend_item = next(item for item in quality["review_items"]
                     if item["review_id"] == "pcb.route_quality.right_angle_bend")
    assert bend_item["level"] == "must"
    assert bend_item["blocking_level"] == "blocks_release"
    assert all(item["blocking_level"] == "non_blocking"
               for item in quality["review_items"]
               if item["review_id"] != "pcb.route_quality.right_angle_bend")


def test_quality_attributes_every_finding_to_the_net_that_owns_it(tmp_path: Path) -> None:
    factors = {"allow_via": False, "allow_diagonal": False}
    quality = evaluate_route_quality(_routed_board(tmp_path, "q-per-net", factors),
                                     style_profile=_profile(factors, "q-per-net"))
    jsonschema.Draft202012Validator(
        _schema("pcb-generation", "pcb_route_quality.v1")).validate(quality)
    entry = next(item for item in quality["per_net"] if item["net_name"] == "SIG")
    assert entry["net_name"] == "SIG"
    # Per-net counts must add back up to the board totals they were split from.
    assert (sum(item["right_angle_count"] for item in quality["per_net"]) ==
            quality["metrics"]["right_angle_count"])
    assert entry["right_angle_count"] == 2 and len(entry["objects"]["right_angles"]) >= 2
    assert entry["detour_ratio"] > 1.0
    # Confidence is itemised, so every point deducted is traceable to a symptom.
    assert 0.0 <= entry["confidence"] <= 1.0
    assert entry["confidence"] == round(
        1.0 - sum(entry["confidence_deductions"].values()), 6)
    # Layer-direction preference is opt-in, so the default profile never
    # deducts for the axis a run happens to take.
    assert set(entry["confidence_deductions"]) == {"detour", "right_angle"}
    assert entry["confidence_band"] in {"high", "medium", "low"}


def test_quality_scores_an_unrouted_board_at_zero(tmp_path: Path) -> None:
    board = tmp_path / "bare.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    quality = evaluate_route_quality(board)
    assert quality["score"] == 0
    assert quality["metrics"]["segment_count"] == 0
    assert quality["review_reasons"] == []
    assert quality["style_profile"]["applied"] is False
