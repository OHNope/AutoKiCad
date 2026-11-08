"""Coverage for the three routing rules the server now enforces itself.

These used to live only in ``skills/pcb-generation/references/routing.md`` and in whatever the dispatch
prompt pasted, which made them skippable:

1. **Checker-vs-DRC divergence is announced.**  ``report_pcb_open_connections`` compares
   itself against the recorded DRC and states the disagreement, naming DRC as the
   authority, instead of leaving the model to remember the known false-positive mode.
2. **The pilot pass is an API precondition.**  A negotiated solve over more than three
   nets is refused when no pilot has been recorded for the board hash.
3. **``route_order`` has a computed default** derived from footprint span and channel
   competition, not hand-applied by the caller from two separate rules.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from board_fixtures import pad_footprint, write_board
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_routing_gates import (PILOT_MAX_NETS, PilotPassRequired,
                                              default_route_order, drc_cross_check,
                                              latest_drc_evidence, pilot_records,
                                              record_drc_evidence, record_pilot,
                                              require_pilot)
from kicad_auto_mcp.tools.pcb_connectivity_tools import adjudicate_pcb_connectivity, report_pcb_open_connections
from kicad_auto_mcp.tools.pcb_routing_plan_tools import plan_pcb_negotiated_routes

#: Every net ordinary: the order falls back to the geometric score.
NO_ROLES = {"roles": {}, "tiers": {}}


def _two_open_nets(tmp_path: Path) -> Path:
    """Two nets, each two isolated pads: both report one open connection."""
    body = "\n".join([
        pad_footprint("a", "J1", 5, 5, 1, "A"),
        pad_footprint("b", "J2", 15, 5, 1, "A"),
        pad_footprint("c", "J3", 5, 15, 2, "B"),
        pad_footprint("d", "J4", 15, 15, 2, "B"),
    ])
    return write_board(tmp_path, {1: "A", 2: "B"}, body, width=40, height=40)


def _hash(board: Path) -> str:
    return str(read_pcb_graph(board).get("source", {}).get("sha256", ""))


# ---------------------------------------------------------------------------
# 1. Checker vs DRC divergence
# ---------------------------------------------------------------------------


def test_open_connections_reports_no_drc_evidence_when_none_recorded(tmp_path: Path) -> None:
    board = _two_open_nets(tmp_path)
    result = report_pcb_open_connections(str(board))
    assert result["success"] is True
    assert result["drc_cross_check"]["status"] == "no_drc_evidence"
    assert "warning" not in result


def test_open_connections_agrees_with_matching_drc(tmp_path: Path) -> None:
    board = _two_open_nets(tmp_path)
    record_drc_evidence(board.parent, _hash(board),
                        [{"netname": "A"}, {"netname": "B"}])
    result = report_pcb_open_connections(str(board))
    assert result["drc_cross_check"]["status"] == "agree"
    assert result["drc_cross_check"]["drc_board_sha256_matches"] is True
    assert "warning" not in result


def test_drc_ledger_counts_a_zone_cited_against_itself_as_an_open(tmp_path: Path) -> None:
    # One pour split into islands of its net: kicad-cli counts it, so the ledger does too.
    board = _two_open_nets(tmp_path)
    zone = {"uuid": "zone-gnd", "description": "Zone [GND] on F.Cu"}
    record_drc_evidence(board.parent, _hash(board), [
        {"items": [zone, dict(zone)], "netname": "GND"},
        {"netname": "A"},
    ])

    evidence = latest_drc_evidence(board.parent)
    assert evidence["unconnected_count"] == 2
    assert evidence["unconnected_nets"] == ["A", "GND"]
    assert evidence["zone_fragment_unconnected_count"] == 1


def test_drc_ledger_preserves_native_copper_open_net(tmp_path: Path) -> None:
    board = _two_open_nets(tmp_path)
    record_drc_evidence(board.parent, _hash(board), [{"items": [
        {"uuid": "track-a", "description": "Track [A] on F.Cu"},
        {"uuid": "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "description": "Pad 1 [A] of J2 on F.Cu"},
    ]}])
    assert latest_drc_evidence(board.parent)["unconnected_nets"] == ["A"]
    result = adjudicate_pcb_connectivity(str(board), nets=["A"])
    assert result["validation"]["verdict"] == "rejected"
    assert result["checker_false_positive_nets"] == []


def test_unknown_native_drc_net_cannot_prove_connectivity(tmp_path: Path) -> None:
    board = _two_open_nets(tmp_path)
    record_drc_evidence(board.parent, _hash(board), [{"items": [
        {"uuid": "unknown-a", "description": "unidentified copper"},
        {"uuid": "unknown-b", "description": "unidentified copper"},
    ]}])
    assert drc_cross_check(board.parent, _hash(board), ["A"])["status"] == "no_drc_evidence"
    assert adjudicate_pcb_connectivity(str(board), nets=["A"])["validation"]["checks"]["drc_cross_check"]["status"] == "unavailable"


def test_open_connections_warns_when_drc_does_not_confirm_an_open(tmp_path: Path) -> None:
    """The measured false-positive direction: the traversal says open, DRC does not.

    This is the sub-0.1 mm-segment phantom-component mode.  The tool must say so and
    name DRC as the authority rather than leaving the model to recall the rule.
    """
    board = _two_open_nets(tmp_path)
    record_drc_evidence(board.parent, _hash(board), [{"netname": "A"}])
    result = report_pcb_open_connections(str(board))
    check = result["drc_cross_check"]
    assert check["status"] == "disagree"
    assert check["checker_only_nets"] == ["B"]
    assert check["drc_only_nets"] == []
    assert check["authority"] == "drc"
    assert result["warning"] == check["warning"]


def test_open_connections_warns_when_drc_reports_an_open_the_checker_missed(
        tmp_path: Path) -> None:
    board = _two_open_nets(tmp_path)
    record_drc_evidence(board.parent, _hash(board),
                        [{"netname": "A"}, {"netname": "B"}, {"netname": "GND"}])
    check = report_pcb_open_connections(str(board))["drc_cross_check"]
    assert check["status"] == "disagree"
    assert check["drc_only_nets"] == ["GND"]


def test_cross_check_refuses_to_adjudicate_on_a_stale_board_hash(tmp_path: Path) -> None:
    board = _two_open_nets(tmp_path)
    record_drc_evidence(board.parent, "sha-of-some-other-board", [{"netname": "A"}])
    result = report_pcb_open_connections(str(board))
    check = result["drc_cross_check"]
    assert check["status"] == "stale_drc_evidence"
    assert check["drc_board_sha256_matches"] is False
    # A stale record must not produce a divergence claim in either direction.
    assert "checker_only_nets" not in check
    assert "warning" not in result


def test_cross_check_survives_a_corrupt_ledger(tmp_path: Path) -> None:
    board = _two_open_nets(tmp_path)
    ledger = board.parent / ".kicad-auto" / "routing-evidence" / "drc-latest.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("{not json", encoding="utf-8")
    assert latest_drc_evidence(board.parent) == {}
    assert drc_cross_check(board.parent, _hash(board), ["A"])["status"] == "no_drc_evidence"


# ---------------------------------------------------------------------------
# 2. Pilot pass as an API precondition
# ---------------------------------------------------------------------------


def test_pilot_gate_refuses_a_full_solve_with_no_recorded_pilot(tmp_path: Path) -> None:
    with pytest.raises(PilotPassRequired) as raised:
        require_pilot(tmp_path, "sha", PILOT_MAX_NETS + 1)
    assert raised.value.code == "pilot_pass_required"
    assert raised.value.reason["pilot_max_nets"] == PILOT_MAX_NETS

    # A solve at or under the threshold is itself a pilot.
    assert require_pilot(tmp_path, "sha", PILOT_MAX_NETS)["required"] is False


def test_a_rejected_pilot_still_satisfies_the_gate(tmp_path: Path) -> None:
    """The pilot's value is that the parameters were measured, not that they passed."""
    record_pilot(tmp_path, "sha", net_count=2, parameters={"grid_mm": 0.1},
                 verdict="viable", artifact_id="artifact:plan.json")
    block = require_pilot(tmp_path, "sha", 10)
    assert block["satisfied"] is True
    assert block["pilot_verdict"] == "viable"
    assert block["satisfied_by"] == "artifact:plan.json"

    record_pilot(tmp_path, "sha", net_count=3, parameters={}, verdict="rejected")
    assert require_pilot(tmp_path, "sha", 9)["pilot_verdict"] == "rejected"

    # The audit ledger view is scoped by board hash.
    record_pilot(tmp_path, "sha-a", net_count=1, parameters={}, verdict="viable")
    record_pilot(tmp_path, "sha-b", net_count=3, parameters={}, verdict="rejected")
    assert [item["net_count"] for item in pilot_records(tmp_path, "sha-a")] == [1]
    assert [item["verdict"] for item in pilot_records(tmp_path, "sha-b")] == ["rejected"]


def test_negotiated_plan_is_refused_without_a_pilot_and_solves_nothing(
        tmp_path: Path) -> None:
    body = "\n".join([
        pad_footprint(f"p{index}", f"J{index}", 5 + index, 5, 1 + index // 2, f"N{index // 2}")
        for index in range(8)
    ])
    nets = {1 + index: f"N{index}" for index in range(4)}
    board = write_board(tmp_path, nets, body, width=40, height=40)
    result = plan_pcb_negotiated_routes(str(board), nets=list(nets.values()))
    assert result["success"] is False
    assert result["error_code"] == "pilot_pass_required"
    assert result["reason"]["net_count"] == 4
    assert "plan" not in result


# ---------------------------------------------------------------------------
# 3. Computed default route order
# ---------------------------------------------------------------------------


def test_default_route_order_puts_the_multi_footprint_contested_net_first(
        tmp_path: Path) -> None:
    """A net spanning four footprints across the contested middle outranks a local pair.

    Net 1 touches four footprints and overlaps net 2's region; net 3 is an isolated
    two-pad signal in a corner that competes with nobody.
    """
    body = "\n".join([
        pad_footprint("a", "U1", 5, 20, 1, "SPAN"),
        pad_footprint("b", "R1", 15, 20, 1, "SPAN"),
        pad_footprint("c", "C1", 25, 20, 1, "SPAN"),
        pad_footprint("d", "SW1", 35, 20, 1, "SPAN"),
        pad_footprint("e", "U1", 10, 18, 2, "MID", number="2"),
        pad_footprint("f", "C1", 30, 22, 2, "MID", number="2"),
        pad_footprint("g", "J9", 2, 38, 3, "CORNER"),
        pad_footprint("h", "J8", 4, 38, 3, "CORNER"),
    ])
    board = write_board(tmp_path, {1: "SPAN", 2: "MID", 3: "CORNER"}, body, width=40, height=40)
    resolution = default_route_order(read_pcb_graph(board), [1, 2, 3], NO_ROLES)
    assert resolution["source"] == "computed_default"
    assert resolution["route_order"][0] == 1
    assert resolution["route_order"][-1] == 3
    by_net = {item["net"]: item for item in resolution["nets"]}
    assert by_net[1]["footprint_count"] == 4
    assert by_net[3]["competitor_count"] == 0
    # The derivation is reported, so the order is auditable rather than trusted.
    assert by_net[1]["score"] > by_net[3]["score"]


def test_default_route_order_is_reproducible_for_tied_nets(tmp_path: Path) -> None:
    body = "\n".join([
        pad_footprint("a", "J1", 5, 5, 1, "A"),
        pad_footprint("b", "J2", 15, 5, 1, "A"),
        pad_footprint("c", "J3", 5, 25, 2, "B"),
        pad_footprint("d", "J4", 15, 25, 2, "B"),
    ])
    board = write_board(tmp_path, {1: "A", 2: "B"}, body, width=40, height=40)
    graph = read_pcb_graph(board)
    first = default_route_order(graph, [1, 2], NO_ROLES)["route_order"]
    second = default_route_order(graph, [2, 1], NO_ROLES)["route_order"]
    assert first == second


def test_explicit_route_order_wins_over_the_computed_default(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_routing_policy import resolve_negotiated_route_order

    body = "\n".join([
        pad_footprint("a", "J1", 5, 5, 1, "A"),
        pad_footprint("b", "J2", 15, 5, 1, "A"),
        pad_footprint("c", "J3", 5, 25, 2, "B"),
        pad_footprint("d", "J4", 15, 25, 2, "B"),
    ])
    board = write_board(tmp_path, {1: "A", 2: "B"}, body, width=40, height=40)
    graph = read_pcb_graph(board)
    groups = [["pad:a", "pad:b"], ["pad:c", "pad:d"]]
    explicit = resolve_negotiated_route_order(board, graph, groups, ["B", "A"], "auto")
    assert explicit == {"route_order": [2, 1], "source": "explicit"}
    planner = resolve_negotiated_route_order(board, graph, groups, None, "planner")
    assert planner["route_order"] == []
    assert planner["source"] == "planner"
    with pytest.raises(ValueError):
        resolve_negotiated_route_order(board, graph, groups, None, "nonsense")


def test_bus_groups_resolve_against_the_routing_request(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_net_selection import resolve_bus_groups

    board = _two_open_nets(tmp_path)
    assert resolve_bus_groups(board, [["A", "B"]], {1, 2}) == [[1, 2]]
    with pytest.raises(ValueError, match="outside the routing request"):
        resolve_bus_groups(board, [["A", "B"]], {1})
    with pytest.raises(ValueError, match="unknown net"):
        resolve_bus_groups(board, [["A", "NO_SUCH_NET"]], {1, 2})


def _bus_split_by_the_default_order(tmp_path: Path) -> Path:
    """A (3 footprints), X (2, long) and B (2, short), no shared extents: auto ranks A, X, B."""
    body = "\n".join([
        pad_footprint("a1", "J1", 5, 5, 1, "A"),
        pad_footprint("a2", "J2", 15, 5, 1, "A"),
        pad_footprint("a3", "J3", 25, 5, 1, "A"),
        pad_footprint("x1", "J4", 5, 15, 2, "X"),
        pad_footprint("x2", "J5", 35, 15, 2, "X"),
        pad_footprint("b1", "J6", 5, 25, 3, "B"),
        pad_footprint("b2", "J7", 10, 25, 3, "B"),
    ])
    return write_board(tmp_path, {1: "A", 2: "X", 3: "B"}, body, width=40, height=40)


_BUS_SPLIT_GROUPS = [["pad:a1", "pad:a2", "pad:a3"], ["pad:x1", "pad:x2"], ["pad:b1", "pad:b2"]]


def test_auto_order_routes_a_bus_group_contiguously(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_routing_policy import resolve_negotiated_route_order

    board = _bus_split_by_the_default_order(tmp_path)
    graph = read_pcb_graph(board)
    assert default_route_order(graph, [1, 2, 3], NO_ROLES)["route_order"] == [1, 2, 3]
    resolution = resolve_negotiated_route_order(
        board, graph, _BUS_SPLIT_GROUPS, None, "auto", [["A", "B"]])
    assert resolution["route_order"] == [1, 3, 2]
    assert resolution["route_order_groups"] == [[1, 3]]


def test_planner_order_routes_a_bus_group_contiguously(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.pcb_routing_policy import resolve_negotiated_route_order

    board = _bus_split_by_the_default_order(tmp_path)
    graph = read_pcb_graph(board)
    # The engine's own order is the request order (A, X, B); the bus pulls B up behind A.
    resolution = resolve_negotiated_route_order(
        board, graph, _BUS_SPLIT_GROUPS, None, "planner", [["B", "A"]])
    assert resolution["source"] == "planner"
    assert resolution["route_order"] == [1, 3, 2]
