"""``report_pcb_open_connections`` compares itself against the recorded DRC and states a
disagreement, naming DRC as the authority.
"""

from __future__ import annotations

from pathlib import Path


from board_fixtures import pad_footprint, write_board
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_routing_gates import (
    drc_cross_check, latest_drc_evidence, record_drc_evidence,
)
from kicad_auto_mcp.tools.pcb_connectivity_tools import adjudicate_pcb_connectivity, report_pcb_open_connections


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


# ---------------------------------------------------------------------------
# 3. Computed default route order
# ---------------------------------------------------------------------------
