"""``remove_net_copper {dangling_only}`` follows KiCad's track_dangling / via_dangling rules.

Each board is a minimal reproduction of one leftover the island-only implementation kept on the
sc035hgs camera board (2026-10-08): a stub chain hanging off connected copper, a via whose only
connection is an inner plane once its stub is gone, a chain hanging off another track's body that
ends in a dangling via, and a track dangling only beyond a T.
"""

from __future__ import annotations

from pathlib import Path

from board_fixtures import gnd_plane_four_layer_board, pad_footprint, track, write_board
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_patch_macros import expand_remove_net_copper

NETS = {1: "SIG"}


def _expand(board: Path, net: str = "SIG") -> tuple[list[dict], dict, dict]:
    graph = read_pcb_graph(board)
    operations, receipt = expand_remove_net_copper(board, graph, {"net": net, "dangling_only": True})
    ids = {item["object_id"]: item for kind in ("tracks", "vias")
           for item in graph["objects"][kind]}
    return operations, receipt, ids


def _removed_uuids(operations: list[dict], ids: dict) -> set[str]:
    return {ids[op["target"]["object_id"]]["kicad_uuid"] for op in operations
            if op["op"].startswith("remove")}


def test_stub_chain_on_connected_copper_is_pruned_back_to_the_pad(tmp_path: Path) -> None:
    body = "\n  ".join([
        pad_footprint("a", "J1", 2, 5, 1, "SIG"), pad_footprint("b", "J2", 12, 5, 1, "SIG"),
        track(1, "F.Cu", (2, 5), (12, 5), tag="main"),
        track(1, "F.Cu", (12, 5), (14, 7), tag="stub"), track(1, "F.Cu", (14, 7), (16, 7), tag="stub")])
    operations, receipt, ids = _expand(write_board(tmp_path, NETS, body))
    assert _removed_uuids(operations, ids) == {"stub-1-12-5", "stub-1-14-7"}
    assert receipt["removed"] == {"tracks": 2, "arcs": 0, "vias": 0}


def test_via_left_with_only_an_inner_plane_is_dangling(tmp_path: Path) -> None:
    pads = [(pad, ref, x) for pad, ref, x in (("g1", "C1", 3), ("g2", "C2", 9))]
    body = [pad_footprint(pad, ref, x, 5, 1, "GND") for pad, ref, x in pads]
    body += [track(1, "F.Cu", (3, 5), (9, 5), tag="main"),
             track(1, "F.Cu", (14, 6), (15, 8), tag="stub"),
             '(via (at 15 8) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "plane-via"))',
             '(via (at 9 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "kept-via"))']
    board = gnd_plane_four_layer_board(tmp_path, *body)
    operations, receipt, ids = _expand(board, "GND")
    # The stub dangles; once it is gone the via touches only the In1 plane: one layer.
    # The via under C2 joins F.Cu copper to the plane and stays.
    assert _removed_uuids(operations, ids) == {"stub-1-14-6", "plane-via"}
    assert receipt["removed"] == {"tracks": 1, "arcs": 0, "vias": 1}


def test_chain_hanging_off_a_track_body_and_ending_in_a_via_is_pruned_to_the_t(tmp_path: Path) -> None:
    body = "\n  ".join([
        pad_footprint("a", "J1", 2, 5, 1, "SIG"), pad_footprint("b", "J2", 12, 5, 1, "SIG"),
        track(1, "F.Cu", (2, 5), (12, 5), tag="main"),
        track(1, "F.Cu", (7, 5), (7, 8), tag="chain"),
        '(via (at 7 8) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "end-via"))'])
    operations, receipt, ids = _expand(write_board(tmp_path, NETS, body))
    assert _removed_uuids(operations, ids) == {"end-via", "chain-1-7-5"}
    assert receipt["trimmed_count"] == 0


def test_track_dangling_beyond_a_t_is_trimmed_not_removed(tmp_path: Path) -> None:
    body = "\n  ".join([
        pad_footprint("a", "J1", 2, 5, 1, "SIG"), pad_footprint("b", "J2", 8, 8, 1, "SIG"),
        track(1, "F.Cu", (2, 5), (12, 5), tag="long"),       # free end at x=12
        track(1, "F.Cu", (6, 5), (8, 8), tag="branch")])     # ends on the long track's body
    operations, receipt, ids = _expand(write_board(tmp_path, NETS, body))
    assert _removed_uuids(operations, ids) == {"long-1-2-5"}
    added = [op["arguments"] for op in operations if op["op"] == "add_track"]
    assert len(added) == 1 and added[0]["start"] == [2.0, 5.0] and added[0]["end"] == [6.0, 5.0]
    assert added[0]["width_mm"] == 0.25 and added[0]["layer"] == "F.Cu"
    assert receipt["trimmed_count"] == 1 and receipt["removed"]["tracks"] == 0


def test_connected_copper_and_a_track_inside_a_pad_are_kept(tmp_path: Path) -> None:
    body = "\n  ".join([
        pad_footprint("a", "J1", 2, 5, 1, "SIG", size=1.5), pad_footprint("b", "J2", 12, 5, 1, "SIG"),
        track(1, "F.Cu", (2, 5), (12, 5), tag="main"),
        track(1, "F.Cu", (1.6, 4.8), (2.4, 4.8), tag="inpad")])
    operations, receipt, _ = _expand(write_board(tmp_path, NETS, body))
    assert operations == [] and receipt["removed_count"] == 0


def test_a_sliver_past_a_track_end_is_removed(tmp_path: Path) -> None:
    """rec8 CAN_L: the special router left a 0.032 mm segment around a track's end.  KiCad calls
    it dangling (one track serves both its ends); the track end on its body is that same track,
    so the sliver carries no T and goes."""
    body = "\n  ".join([
        pad_footprint("a", "J1", 2, 5, 1, "SIG"), pad_footprint("b", "J2", 12, 5, 1, "SIG"),
        track(1, "F.Cu", (2, 5), (12, 5), tag="main"), track(1, "F.Cu", (12, 5), (12, 8.016), tag="arm"),
        track(1, "F.Cu", (12, 8), (12, 8.032), tag="sliver")])
    operations, _receipt, ids = _expand(write_board(tmp_path, NETS, body))
    assert "sliver-1-12-8" in _removed_uuids(operations, ids)


def test_sliver_along_a_diagonal_body_is_dangling_by_kicads_nearer_end(tmp_path: Path) -> None:
    # rec9 CAN_L: the special router left a 0.032 mm sliver lying along a 45-degree track's
    # body.  Both of its ends touch that track and the next one; KiCad attributes each to the
    # end nearer the other track's end point, so the sliver's free end has nothing (DRC
    # track_dangling), while body distance credited both ends and the prune kept it.
    body = "\n  ".join([
        pad_footprint("a", "J1", 10.0625, 12.5, 1, "SIG"),
        pad_footprint("b", "J2", 9.2409, 9.0, 1, "SIG"),
        pad_footprint("c", "J3", 8.7875, 8.0, 1, "SIG"),
        track(1, "F.Cu", (10.0625, 12.5), (9.2409, 11.6784), tag="diag"),
        track(1, "F.Cu", (9.2409, 11.6784), (9.2409, 9.0), tag="up"),
        track(1, "F.Cu", (9.3534, 11.7909), (9.3216, 11.7909), tag="sliver"),
        track(1, "F.Cu", (9.3216, 11.7909), (8.7875, 11.2568), tag="next"),
        track(1, "F.Cu", (8.7875, 11.2568), (8.7875, 8.0), tag="tail")])
    operations, receipt, ids = _expand(write_board(tmp_path, NETS, body))
    assert _removed_uuids(operations, ids) == {"sliver-1-9.3534-11.7909"}
