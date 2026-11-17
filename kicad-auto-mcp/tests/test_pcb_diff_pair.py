"""Differential-pair identification tiers, geometry and blocking discipline.

The fixtures are deliberately small boards written by hand: the point of every
test here is which *evidence* a claim rests on, not whether a router produces
pretty copper, so the geometry is chosen to make one measurement unambiguous at
a time.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.pcb.pcb_routing_review import (evaluate_differential_pairs,
                                               evaluate_route_quality)
from board_fixtures import skew_window


CONTRACTS = Path(__file__).parents[2] / "docs/contracts"


def _schema(area: str, name: str) -> dict:
    return json.loads((CONTRACTS / area / "schemas" / f"{name}.schema.json")
                      .read_text(encoding="utf-8"))


# --- fixtures ---------------------------------------------------------------

def _track(net: int, name: str, layer: str, start: tuple[float, float],
           end: tuple[float, float], uuid: str, width: float = 0.2) -> str:
    return (f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) '
            f'(width {width}) (layer "{layer}") (net {net}) (uuid "{uuid}"))')


def _board(tmp_path: Path, name: str, nets: dict[int, str], body: str,
           stackup: str = "", extra: str = "") -> Path:
    declared = " ".join(f'(net {code} "{net_name}")' for code, net_name in sorted(nets.items()))
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(
        f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0){stackup})
      (net 0 "") {declared}
      {body}
      {extra}
      (gr_line (start 0 0) (end 30 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 30 0) (end 30 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 30 20) (end 0 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 20) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))''',
        encoding="utf-8")
    return path


#: One clean coupled pair, one supply pair that KiCad's suffix rule would also
#: match, and one lowercase pair that it would not.
MIXED_NETS = {1: "USB_DP", 2: "USB_DN", 3: "VIN+", 4: "VIN-", 5: "DATA_p", 6: "DATA_n"}

MIXED_BODY = "\n      ".join([
    _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
    _track(2, "USB_DN", "F.Cu", (2, 5.4), (20, 5.4), "t-dn"),
    _track(3, "VIN+", "F.Cu", (2, 12), (20, 12), "t-vp"),
    _track(4, "VIN-", "F.Cu", (2, 12.4), (20, 12.4), "t-vn"),
    _track(5, "DATA_p", "F.Cu", (2, 16), (20, 16), "t-lp"),
    _track(6, "DATA_n", "F.Cu", (2, 16.4), (20, 16.4), "t-ln"),
])

TWO_LAYER_STACKUP = '''
        (stackup
          (layer "F.Cu" (type "copper") (thickness 0.035))
          (layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4") (epsilon_r 4.5))
          (layer "B.Cu" (type "copper") (thickness 0.035))
        )'''


def _pair(result: dict, pair_id: str) -> dict:
    return next(item for item in result["pairs"] if item["pair_id"] == pair_id)


def _items(result: dict, reason: str) -> list[dict]:
    return [item for item in result["review_items"]
            if item["review_id"] == f"pcb.diff_pair.{reason}"]


# --- identification ---------------------------------------------------------

def test_name_convention_tier_excludes_power_rails_and_lowercase_names(tmp_path: Path) -> None:
    board = _board(tmp_path, "mixed", MIXED_NETS, MIXED_BODY)
    result = evaluate_differential_pairs(board)
    jsonschema.Draft202012Validator(
        _schema("pcb-generation", "pcb_diff_pair_quality.v1")).validate(result)

    assert [item["pair_id"] for item in result["pairs"]] == ["diff_pair:USB_DP/USB_DN"]
    assert result["pairs"][0]["identification"]["tier"] == "name_convention"
    # The rejected suffix match is recorded with its reason, not silently dropped.
    excluded = result["identification"]["excluded_nets"]
    assert [item["net_names"] for item in excluded] == [["VIN+", "VIN-"]]
    assert excluded[0]["reason"] == "power_or_plane_net_name"
    # Lowercase never matched at all, so it is neither a pair nor an exclusion.
    assert all("DATA" not in name for item in excluded for name in item["net_names"])
    assert result["metrics"]["name_convention_pair_count"] == 1
    # ...but "matched no tier" is reported rather than dropped: DATA_p/DATA_n is
    # a pair to every human reader and to no rule KiCad owns.
    near = result["identification"]["near_miss_suffix_pairs"]
    assert [item["net_names"] for item in near] == [["DATA_p", "DATA_n"]]
    assert near[0]["suffix_convention"] == "_p/_n"
    assert result["metrics"]["near_miss_suffix_pair_count"] == 1
    # A board that did identify a pair does not get the hint: it is only there to
    # stop a bare pair_count of 0 from reading as "this board has no pairs".
    assert result["identification"]["near_miss_hint"] is None

    # A name-convention pair discloses its tier and stays advisory.
    disclosure = _items(result, "identification_unverified")[0]
    assert disclosure["evidence"]["identification_tier"] == "name_convention"
    assert all(item["blocking_level"] == "non_blocking" for item in result["review_items"])
    # No item claims a factor it cannot be repaired through.
    assert all("maps_to" not in item for item in result["review_items"])


#: The failure this exists for: KiCad's suffix rule matches neither name, so the
#: tool used to answer "0 pairs" with no error and no way to tell that apart from
#: a board that genuinely has none.
LOWERCASE_M_NETS = {1: "/usb_p", 2: "/usb_m"}


def test_a_non_kicad_suffix_convention_is_named_instead_of_silently_unmeasured(
        tmp_path: Path) -> None:
    board = _board(tmp_path, "near-miss", LOWERCASE_M_NETS, "\n      ".join([
        _track(1, "/usb_p", "F.Cu", (2, 5), (20, 5), "t-p"),
        _track(2, "/usb_m", "F.Cu", (2, 5.4), (20, 5.4), "t-m"),
    ]))
    result = evaluate_differential_pairs(board)
    jsonschema.Draft202012Validator(
        _schema("pcb-generation", "pcb_diff_pair_quality.v1")).validate(result)

    assert result["metrics"]["pair_count"] == 0
    near = result["identification"]["near_miss_suffix_pairs"]
    assert [item["net_names"] for item in near] == [["/usb_p", "/usb_m"]]
    assert near[0]["nets"] == [1, 2]
    assert near[0]["reason"] == "suffix_not_matched_by_kicad"
    assert near[0]["suffix_convention"] == "_p/_m"
    hint = result["identification"]["near_miss_hint"]
    assert "/usb_p + /usb_m" in hint and "declared_pairs" in hint


def test_a_declared_pair_takes_a_near_miss_out_of_the_candidate_list(tmp_path: Path) -> None:
    board = _board(tmp_path, "near-miss-declared", LOWERCASE_M_NETS, "\n      ".join([
        _track(1, "/usb_p", "F.Cu", (2, 5), (20, 5), "t-p"),
        _track(2, "/usb_m", "F.Cu", (2, 5.4), (20, 5.4), "t-m"),
    ]))
    result = evaluate_differential_pairs(board, [{
        "nets": ["/usb_p", "/usb_m"],
        "profile": {"schema_version": "special_routing_profile.v1", "profile_id": "usb",
                    "kind": "differential_pair",
                    "evidence_refs": [{"kind": "datasheet", "reference": "USB2.0 spec 7.1.6"}],
                    "coupling": "continuous",
                    "skew": skew_window(0.5), "target_spacing_mm": 0.2,
                    "spacing_tolerance_mm": 0.05},
    }])
    assert result["metrics"]["declared_pair_count"] == 1
    assert result["identification"]["near_miss_suffix_pairs"] == []
    assert result["identification"]["near_miss_hint"] is None


def test_a_net_filled_as_a_zone_is_not_half_of_a_pair(tmp_path: Path) -> None:
    zone = '''(zone (net 2) (net_name "USB_DN") (layer "F.Cu") (uuid "z1")
        (hatch edge 0.5) (polygon (pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10))))'''
    board = _board(tmp_path, "zoned", {1: "USB_DP", 2: "USB_DN"},
                   _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"), extra=zone)
    result = evaluate_differential_pairs(board)
    assert result["pairs"] == []
    assert result["identification"]["excluded_nets"][0]["reason"] == "net_filled_as_zone"


def test_netclass_tier_reads_diff_pair_geometry_from_the_project(tmp_path: Path) -> None:
    board = _board(tmp_path, "netclass", MIXED_NETS, MIXED_BODY)
    board.with_suffix(".kicad_pro").write_text(json.dumps({"net_settings": {
        "classes": [{"name": "Default", "clearance": 0.2},
                    {"name": "USB", "diff_pair_gap": 0.2, "diff_pair_width": 0.2}],
        "netclass_patterns": [{"pattern": "USB_*", "netclass": "USB"}],
    }}), encoding="utf-8")
    result = evaluate_differential_pairs(board)

    pair = _pair(result, "diff_pair:USB_DP/USB_DN")
    assert pair["identification"]["tier"] == "netclass"
    assert pair["identification"]["evidence"]["netclass"] == "USB"
    assert pair["target"]["target_gap_mm"] == 0.2
    assert pair["target"]["authoritative"] is False
    # A netclass gap is intent, not a tolerance: it cannot produce a blocker.
    assert all(item["blocking_level"] == "non_blocking" for item in result["review_items"])
    assert result["metrics"]["blocking_finding_count"] == 0


def test_declared_tier_from_a_design_rule_leaves_the_gate_with_kicad(tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 5.4), (25, 5.4), "t-dn"),
    ])
    board = _board(tmp_path, "dru", {1: "USB_DP", 2: "USB_DN"}, body)
    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n'
        '(rule "usb skew" (condition "A.NetName == \'USB_DP\'")\n'
        '  (constraint skew (max 0.5mm)))\n', encoding="utf-8")
    result = evaluate_differential_pairs(board)

    pair = _pair(result, "diff_pair:USB_DP/USB_DN")
    assert pair["identification"]["tier"] == "declared"
    assert pair["target"]["source"] == "kicad_dru"
    assert pair["kicad_rule_coverage"]["covered_aspects"] == ["skew"]
    skew = _items(result, "length_skew")[0]
    # KiCad's own diff-pair DRC evaluates this rule, so a second gate here would
    # duplicate it.  The finding stays, the gate does not move.
    assert skew["blocking_level"] == "non_blocking"
    assert result["metrics"]["blocking_finding_count"] == 0


def test_unparseable_design_rule_conditions_are_reported_not_ignored(tmp_path: Path) -> None:
    board = _board(tmp_path, "opaque", {1: "USB_DP", 2: "USB_DN"}, MIXED_BODY.splitlines()[0])
    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n'
        '(rule "area gap" (condition "A.intersectsArea(\'rf\')")\n'
        '  (constraint diff_pair_gap (min 0.15mm) (opt 0.2mm) (max 0.25mm)))\n', encoding="utf-8")
    result = evaluate_differential_pairs(board)
    assert result["identification"]["design_rule_source"]["unattributed_rules"] == ["area gap"]


# --- geometry ---------------------------------------------------------------

def test_skew_is_measured_and_stays_non_blocking_without_a_declared_tolerance(
        tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 5.4), (24, 5.4), "t-dn"),
    ])
    board = _board(tmp_path, "skew", {1: "USB_DP", 2: "USB_DN"}, body)
    result = evaluate_differential_pairs(board)

    pair = _pair(result, "diff_pair:USB_DP/USB_DN")
    routed = pair["geometry"]["routed"]
    assert (routed["positive_length_mm"], routed["negative_length_mm"]) == (18.0, 22.0)
    assert pair["geometry"]["length_mismatch_mm"] == 4.0
    skew = _items(result, "length_skew")[0]
    assert skew["level"] == "should" and skew["blocking_level"] == "non_blocking"
    assert skew["evidence"]["limit_is_declared"] is False
    assert skew["evidence"]["limit_mm"] == 1.0


def test_a_declared_profile_tolerance_is_the_only_way_to_block(tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 5.4), (24, 5.4), "t-dn"),
    ])
    board = _board(tmp_path, "declared", {1: "USB_DP", 2: "USB_DN"}, body)
    declared = [{"nets": ["USB_DN", "USB_DP"], "profile": {
        "schema_version": "special_routing_profile.v1", "profile_id": "usb-hs",
        "kind": "differential_pair",
        "evidence_refs": [{"kind": "datasheet", "reference": "USB2.0 spec 7.1.6"}],
        "coupling": "continuous",
        "skew": skew_window(0.5), "target_spacing_mm": 0.4, "spacing_tolerance_mm": 0.05}}]
    result = evaluate_differential_pairs(board, declared)

    pair = _pair(result, "diff_pair:USB_DP/USB_DN")
    assert pair["identification"]["tier"] == "declared"
    assert pair["identification"]["evidence"]["polarity_source"] == "name_convention"
    assert pair["target"]["authoritative"] is True
    assert pair["status"] == "violation"
    skew = _items(result, "length_skew")[0]
    assert skew["level"] == "must" and skew["blocking_level"] == "blocks_release"
    assert pair["skew"]["basis"] == "limit" and pair["skew"]["verdict"] == "fail"
    assert result["metrics"]["blocking_finding_count"] == 1
    # Every emitted item still satisfies the published review contract.
    published = _schema("pcb-review", "pcb_review.v1")
    validator = jsonschema.Draft202012Validator(
        {"$ref": "#/$defs/review_item", "$defs": published["$defs"]})
    for item in result["review_items"]:
        validator.validate(item)


def test_a_slow_bus_pair_is_judged_against_its_time_budget(tmp_path: Path) -> None:
    # rec11's CAN pair (MCP2562, 1 Mbps): 1.31 mm of trunk skew is about 8 ps against a 1 us bit,
    # well inside the bit-rate budget, where a fixed 1.27 mm once failed it.
    body = "\n      ".join([
        _track(1, "CAN_H", "F.Cu", (2, 5), (20, 5), "t-h"),
        _track(2, "CAN_L", "F.Cu", (2, 5.45), (21.31, 5.45), "t-l"),
    ])
    board = _board(tmp_path, "can", {1: "CAN_H", 2: "CAN_L"}, body)
    profile = {"schema_version": "special_routing_profile.v2", "profile_id": "can",
               "kind": "differential_pair", "evidence_refs": [{"kind": "user_requirement"}],
               "coupling": "continuous", "target_spacing_mm": 0.45, "spacing_tolerance_mm": 0.05,
               "skew": {"timing": {"basis": "bit_rate", "bit_rate_mbps": 1.0,
                                   "internal_skew": {"ps": 0, "note": "not stated"}}},
               "pair_nodes": [["J3.1", "J3.2"], ["U3.7", "U3.6"]], "pair_legs": [[0, 1]]}

    pair = _pair(evaluate_differential_pairs(board, [{"nets": ["CAN_H", "CAN_L"],
                                                      "profile": profile}]),
                 "diff_pair:CAN_H/CAN_L")
    assert pair["geometry"]["length_mismatch_mm"] == pytest.approx(1.31, abs=1e-6)
    assert pair["skew"]["verdict"] == "pass" and pair["status"] != "violation"

    with pytest.raises(ValueError, match="max_skew_mm was removed"):
        evaluate_differential_pairs(board, [{"nets": ["CAN_H", "CAN_L"], "profile": {
            **{k: v for k, v in profile.items() if k != "skew"}, "max_skew_mm": 1.27}}])


def test_declared_spacing_is_evaluated_as_centerline_distance(tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 5.45), (20, 5.45), "t-dn"),
    ])
    board = _board(tmp_path, "centerline-spacing", {1: "USB_DP", 2: "USB_DN"}, body)
    declared = [{"nets": ["USB_DP", "USB_DN"], "profile": {
        "schema_version": "special_routing_profile.v1", "profile_id": "usb-centerline",
        "kind": "differential_pair",
        "evidence_refs": [{"kind": "datasheet", "reference": "USB2.0"}],
        "coupling": "continuous",
        "skew": skew_window(0.5), "target_spacing_mm": 0.45,
        "spacing_tolerance_mm": 0.02}}]

    result = evaluate_differential_pairs(board, declared)
    geometry = _pair(result, "diff_pair:USB_DP/USB_DN")["geometry"]

    assert geometry["gap_mm"]["measurement"] == "copper_edge_gap"
    assert geometry["gap_mm"]["centerline_mean"] == pytest.approx(0.45, abs=1e-6)
    assert geometry["gap_mm"]["centerline_target_deviation_mm"] == pytest.approx(0.0, abs=1e-6)
    # The profile's 0.45 mm is the pitch; the copper gap target is that less the 0.2 mm trace.
    assert geometry["gap_mm"]["target_mm"] == pytest.approx(0.25, abs=1e-6)
    assert geometry["gap_mm"]["target_deviation_mm"] == pytest.approx(0.0, abs=1e-6)
    assert not any(item["reason"] == "gap_deviation" for item in result["review_items"])


def test_declared_escape_and_coupled_regions_share_the_planner_spacing_semantics(
        tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 6), (6, 6), "t-dn-escape"),
        _track(2, "USB_DN", "F.Cu", (6, 6), (8, 5.4), "t-dn-fanin"),
        _track(2, "USB_DN", "F.Cu", (8, 5.4), (20, 5.4), "t-dn-coupled"),
    ])
    board = _board(tmp_path, "regional-spacing", {1: "USB_DP", 2: "USB_DN"}, body)
    declared = [{"nets": ["USB_DP", "USB_DN"], "profile": {
        "schema_version": "special_routing_profile.v2", "profile_id": "usb-regions",
        "kind": "differential_pair",
        "evidence_refs": [{"kind": "datasheet", "reference": "USB2.0"}],
        "coupling": "continuous",
        "skew": skew_window(2.0), "target_spacing_mm": 0.4,
        "spacing_tolerance_mm": 0.05,
        "escape_regions": [{"region_id": "connector", "bbox_mm": [0, 0, 7.99, 10]}],
        "coupled_regions": [{"region_id": "trunk", "bbox_mm": [8, 0, 30, 10]}],
        "pair_nodes": [["J1.1", "J1.2"], ["U1.1", "U1.2"]],
        "pair_legs": [[0, 1]],
    }}]

    result = evaluate_differential_pairs(board, declared)
    pair = _pair(result, "diff_pair:USB_DP/USB_DN")

    assert pair["geometry"]["escape_length_mm"] > 0
    assert pair["geometry"]["region_semantics"]["coupled_regions"]
    assert pair["geometry"]["gap_mm"]["centerline_mean"] == pytest.approx(0.4, abs=0.03)
    assert not any(item["reason"] == "gap_deviation" for item in result["review_items"])


def test_a_declared_pair_must_carry_its_evidence(tmp_path: Path) -> None:
    board = _board(tmp_path, "bad-declared", {1: "USB_DP", 2: "USB_DN"}, MIXED_BODY.splitlines()[0])
    with pytest.raises(KicadAutoError, match="evidence_refs"):
        evaluate_differential_pairs(board, [{"nets": ["USB_DP", "USB_DN"], "profile": {
            "schema_version": "special_routing_profile.v1", "profile_id": "usb",
            "kind": "differential_pair", "evidence_refs": [], "coupling": "continuous",
            "skew": skew_window(0.5), "target_spacing_mm": 0.2, "spacing_tolerance_mm": 0.05}}])
    with pytest.raises(KicadAutoError, match="absent from the board"):
        evaluate_differential_pairs(board, [{"nets": ["USB_DP", "NOPE_N"], "profile": {
            "schema_version": "special_routing_profile.v1", "profile_id": "usb",
            "kind": "differential_pair",
            "evidence_refs": [{"kind": "datasheet", "reference": "x"}],
            "coupling": "continuous",
            "skew": skew_window(0.5), "target_spacing_mm": 0.2, "spacing_tolerance_mm": 0.05}}])


def test_a_detour_is_reported_as_an_uncoupled_span(tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 5.4), (7, 5.4), "t-dn-1"),
        _track(2, "USB_DN", "F.Cu", (7, 5.4), (7, 13), "t-dn-2"),
        _track(2, "USB_DN", "F.Cu", (7, 13), (16, 13), "t-dn-3"),
        _track(2, "USB_DN", "F.Cu", (16, 13), (16, 5.4), "t-dn-4"),
        _track(2, "USB_DN", "F.Cu", (16, 5.4), (20, 5.4), "t-dn-5"),
    ])
    board = _board(tmp_path, "detour", {1: "USB_DP", 2: "USB_DN"}, body)
    result = evaluate_differential_pairs(board)

    geometry = _pair(result, "diff_pair:USB_DP/USB_DN")["geometry"]
    assert geometry["coupled_length_mm"] > 0
    assert geometry["longest_uncoupled_span_mm"] > 5.0
    assert geometry["uncoupled_length_mm"] >= geometry["longest_uncoupled_span_mm"]
    span = _items(result, "uncoupled_span")[0]
    assert span["blocking_level"] == "non_blocking"
    assert span["evidence"]["limit_is_declared"] is False
    # The gap statistic only describes the coupled run.
    assert geometry["gap_mm"]["min"] == pytest.approx(0.2, abs=1e-6)
    assert geometry["gap_mm"]["sample_count"] > 0


def test_asymmetric_vias_and_layer_sequences_are_detected(tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 5.4), (10, 5.4), "t-dn-1"),
        _track(2, "USB_DN", "B.Cu", (10, 5.4), (20, 5.4), "t-dn-2"),
        '(via (at 10 5.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "v1"))',
    ])
    board = _board(tmp_path, "asym", {1: "USB_DP", 2: "USB_DN"}, body)
    result = evaluate_differential_pairs(board)

    symmetry = _pair(result, "diff_pair:USB_DP/USB_DN")["geometry"]["symmetry"]
    assert symmetry["positive_via_count"] == 0 and symmetry["negative_via_count"] == 1
    assert symmetry["via_count_difference"] == 1
    assert symmetry["positive_layer_sequence"] == ["F.Cu"]
    assert symmetry["negative_layer_sequence"] == ["F.Cu", "B.Cu"]
    assert symmetry["layer_sequence_match"] is False
    assert _items(result, "asymmetric_vias")
    assert _items(result, "asymmetric_layers")
    # Half of the negative polarity left the layer, so half the run is uncoupled.
    assert _pair(result, "diff_pair:USB_DP/USB_DN")["geometry"]["uncoupled_length_mm"] > 8


def test_a_half_routed_pair_is_flagged_and_left_unknown(tmp_path: Path) -> None:
    board = _board(tmp_path, "half", {1: "USB_DP", 2: "USB_DN"},
                   _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"))
    result = evaluate_differential_pairs(board)

    pair = _pair(result, "diff_pair:USB_DP/USB_DN")
    assert pair["status"] == "unknown"
    assert [item["reason"] for item in pair["unknowns"]] == ["single_polarity_routed"]
    assert _items(result, "single_polarity_routed")[0]["blocking_level"] == "non_blocking"
    # No skew is claimed for a pair whose second half does not exist.
    assert not _items(result, "length_skew")
    assert result["metrics"]["unknown_pair_count"] == 1


def test_arc_and_zone_copper_produce_unknown_rather_than_a_silent_pass(tmp_path: Path) -> None:
    body = "\n      ".join([
        _track(1, "USB_DP", "F.Cu", (2, 5), (20, 5), "t-dp"),
        _track(2, "USB_DN", "F.Cu", (2, 5.4), (18, 5.4), "t-dn"),
        '(arc (start 18 5.4) (mid 19 5.6) (end 20 5.4) (width 0.2) (layer "F.Cu") '
        '(net 2) (uuid "a1"))',
    ])
    board = _board(tmp_path, "arc", {1: "USB_DP", 2: "USB_DN"}, body)
    result = evaluate_differential_pairs(board)

    pair = _pair(result, "diff_pair:USB_DP/USB_DN")
    assert pair["status"] == "unknown"
    assert [item["reason"] for item in pair["unknowns"]] == ["arc_copper_not_modelled"]
    unknown = _items(result, "geometry_unknown")[0]
    assert unknown["evidence"]["unknown_reason"] == "arc_copper_not_modelled"
    assert unknown["blocking_level"] == "non_blocking"


# --- parallel-run interaction ------------------------------------------------

def test_route_quality_exempts_identified_pairs_from_the_parallel_proxy(
        tmp_path: Path) -> None:
    board = _board(tmp_path, "parallel", MIXED_NETS, MIXED_BODY)
    exempted = evaluate_route_quality(board)
    raw = evaluate_route_quality(board, exempt_differential_pairs=False)
    jsonschema.Draft202012Validator(
        _schema("pcb-generation", "pcb_route_quality.v1")).validate(exempted)

    flagged = {tuple(item["nets"]) for item in exempted["evidence"]["parallel_runs"]}
    assert (1, 2) not in flagged, "the two polarities of USB_DP/USB_DN are not a crosstalk pair"
    assert (3, 4) in flagged, "VIN+/VIN- is a power pair, not a differential pair"
    assert exempted["metrics"]["parallel_exempt_diff_pair_count"] == 1
    assert exempted["metrics"]["parallel_risk_count"] == \
        raw["metrics"]["parallel_risk_count"] - 1
    assert exempted["differential_pairs"]["exempt_pairs"] == [[1, 2]]
    # A proximity proxy never gates, exemption or not.
    assert all(item["blocking_level"] == "non_blocking" for item in exempted["review_items"])


def test_the_stackup_relative_window_is_used_only_when_the_board_supplies_one(
        tmp_path: Path) -> None:
    with_stackup = _board(tmp_path, "stacked", MIXED_NETS, MIXED_BODY,
                          stackup=TWO_LAYER_STACKUP)
    without = _board(tmp_path, "flat", MIXED_NETS, MIXED_BODY)

    relative = evaluate_route_quality(with_stackup, parallel_criterion="stackup_relative")
    assert relative["parallel_criterion"]["stackup_status"] == "read"
    assert relative["parallel_criterion"]["dielectric_height_mm"] == {"F.Cu": 1.51,
                                                                     "B.Cu": 1.51}
    assert relative["parallel_criterion"]["layer_windows_mm"] == {"F.Cu": 3.02,
                                                                 "B.Cu": 3.02}
    assert relative["parallel_criterion"]["is_coupling_model"] is False

    missing = evaluate_route_quality(without, parallel_criterion="stackup_relative")
    assert missing["parallel_criterion"]["stackup_status"] == "absent"
    assert missing["parallel_criterion"]["layer_windows_mm"] == {}
    # Falling back is not the same as pretending: the fixed window still applies.
    assert missing["metrics"]["parallel_risk_count"] == \
        evaluate_route_quality(without)["metrics"]["parallel_risk_count"]
    assert evaluate_route_quality(without)["parallel_criterion"]["mode"] == "fixed"


def test_explicit_pair_codes_override_identification(tmp_path: Path) -> None:
    board = _board(tmp_path, "explicit", MIXED_NETS, MIXED_BODY)
    quality = evaluate_route_quality(board, differential_pairs=[[3, 4]])
    assert quality["differential_pairs"]["exemption_source"] == "caller"
    flagged = {tuple(item["nets"]) for item in quality["evidence"]["parallel_runs"]}
    assert (3, 4) not in flagged and (1, 2) in flagged
