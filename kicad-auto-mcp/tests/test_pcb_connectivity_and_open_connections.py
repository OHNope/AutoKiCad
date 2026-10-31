"""Regression coverage for three MCP-API connectivity gaps.

1. ``check_pcb_target_pad_connectivity`` false-negative on redundant / overlapping
   same-net copper.  The Rust sidecar union-find unions straight tracks and vias but
   never a pad, so a net whose continuous path relies on a through-hole pad bridging
   two copper layers (or on overlapping same-layer copper KiCad merged) is reported
   not-connected even though DRC shows no ratsnest.  The MCP tool now re-runs a
   pad-aware corrected traversal and reports ``connected: true`` when that finds a
   continuous same-net path.

2. ``report_pcb_open_connections`` enumerates the required pad-to-pad connections
   that are still open per net, so an agent does not have to call the per-pair
   connectivity tool for every candidate pair.

3. ``read_pcb_drc_report`` ``unconnected_items`` carries the actual ``netname`` and
   human pad aliases (the modern kicad-cli shape stores the cited pair in
   ``items[]`` with descriptions like ``Pad B9 [/USB_5V] of J1 on F.Cu``).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from board_fixtures import board_text, pad_footprint, track
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_connectivity_analysis import net_open_connection_components
from kicad_auto_mcp.pcb.pcb_routing_review import check_pad_connectivity
from kicad_auto_mcp.pcb.pcb_object_refs import resolve_pad_id
from kicad_auto_mcp.tools.pcb_connectivity_tools import check_pcb_target_pad_connectivity, report_pcb_open_connections
from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_drc_report


def _write(tmp_path: Path, body: str, name: str = "candidate.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _bridge_board(tmp_path: Path) -> Path:
    """EN-like net: F.Cu track to a through-hole pad, B.Cu track on the far side.

    The through-hole pad bridges the two copper layers.  The sidecar traversal never
    treats pads as nodes, so it reports not-connected; the corrected traversal joins
    the pad to both tracks and finds the continuous same-net path.  A duplicate F.Cu
    track exercises the redundant/overlapping same-net copper case too.
    """
    body = "\n".join([
        pad_footprint("a", "C2", 5, 5, 1, "EN"),                      # start, F.Cu SMD
        pad_footprint("b", "J3", 10, 5, 1, "EN", layers="*.Cu", pad_type="thru_hole"),  # bridge pad
        pad_footprint("c", "SW1", 15, 5, 1, "EN", layers="*.Cu", pad_type="thru_hole"),  # end pad
        track(1, "F.Cu", (5, 5), (10, 5)),
        track(1, "B.Cu", (10, 5), (15, 5)),
        track(1, "F.Cu", (5, 5), (10, 5), tag="dup"),
    ])
    return _write(tmp_path, board_text({1: "EN"}, body))


def _stitch_board(tmp_path: Path) -> Path:
    """A net whose chain is continuous copper through a sub-0.1 mm stitch segment
    and an off-centre pad entry.

    The first track's endpoint falls inside pad C1's copper rectangle but 0.35 mm
    off the pad centre; a 0.099 mm stitch segment then joins the main run to R1.
    KiCad/DRC merge the track endpoint inside the pad.  The old connectivity
    traversals only merged a pad whose *centre* lay on a track centreline (or
    within the track width), so they dropped the pad, split the net into two
    phantom components and reported C1-R1 disconnected even though DRC sees a
    closed net.
    """
    body = "\n".join([
        pad_footprint("a", "C1", 5, 5, 1, "NET"),
        pad_footprint("b", "R1", 10, 5, 1, "NET"),
        track(1, "F.Cu", (5.3, 5.4), (5.25, 5.25), width=0.2, tag="t1"),
        track(1, "F.Cu", (5.25, 5.25), (5.18, 5.18), width=0.2, tag="t2"),  # 0.099 mm stitch
        track(1, "F.Cu", (5.18, 5.18), (10, 5), width=0.2, tag="t3"),
    ])
    return _write(tmp_path, board_text({1: "NET"}, body))


def test_check_pcb_target_pad_connectivity_agrees_with_sidecar_on_copper_bridge(
        tmp_path: Path) -> None:
    board = _bridge_board(tmp_path)
    # The sidecar owns the copper-connectivity verdict; the MCP surface should preserve it.
    sidecar_result = check_pad_connectivity(
        board, resolve_pad_id(board, "C2.1"), resolve_pad_id(board, "SW1.1"))
    assert sidecar_result["connected"] is True

    result = check_pcb_target_pad_connectivity(str(board), "C2.1", "SW1.1")
    assert result["success"] is True
    assert result["connected"] is True
    assert result["net"] == 1

    # The corrected traversal resolves the same single component across repeated reads.
    from kicad_auto_mcp.pcb.pcb_connectivity_analysis import net_open_connection_components
    assert len(net_open_connection_components(read_pcb_graph(board), 1)) == 1
    assert len(net_open_connection_components(read_pcb_graph(board), 1)) == 1


def test_sub_0_1mm_stitch_segment_chain_is_one_connected_component(tmp_path: Path) -> None:
    """A sub-0.1 mm stitch segment plus an off-centre pad entry stays one net.

    Regression: the per-pair connectivity traversal behind
    ``check_pcb_target_pad_connectivity``, ``report_pcb_open_connections`` and the
    routing apply gate dropped a pad whose copper overlaps a track endpoint
    off-centre (the centreline-only pad merge), splitting a continuous net into
    phantom components -- the router emits fine-grid tracks whose endpoints land
    inside pads away from the centre.  The chain here is continuous through a
    0.099 mm stitch segment, so all three structured checks must report it
    connected.
    """
    board = _stitch_board(tmp_path)
    sidecar_result = check_pad_connectivity(
        board, resolve_pad_id(board, "C1.1"), resolve_pad_id(board, "R1.1"))
    assert sidecar_result["connected"] is True

    result = check_pcb_target_pad_connectivity(str(board), "C1.1", "R1.1")
    assert result["success"] is True
    assert result["connected"] is True

    from kicad_auto_mcp.pcb.pcb_connectivity_analysis import net_open_connection_components
    assert len(net_open_connection_components(read_pcb_graph(board), 1)) == 1


def test_check_pcb_target_pad_connectivity_genuinely_disconnected_pair(tmp_path: Path) -> None:
    body = "\n".join([
        pad_footprint("a", "J1", 5, 5, 1, "A"),
        pad_footprint("b", "J2", 15, 5, 1, "A"),
        track(1, "F.Cu", (5, 5), (10, 5)),   # only reaches half way
    ])
    board = _write(tmp_path, board_text({1: "A"}, body))
    result = check_pcb_target_pad_connectivity(str(board), "J1.1", "J2.1")
    assert result["success"] is True
    assert result["connected"] is False


def test_report_pcb_open_connections_lists_only_open_connections(tmp_path: Path) -> None:
    # Two nets: EN fully joined by a straight track; USB_5V with three isolated pads
    # (three copper components -> a spanning tree needs two open connections).
    body = "\n".join([
        pad_footprint("a", "C2", 5, 5, 1, "EN", layers="*.Cu", pad_type="thru_hole"),
        pad_footprint("b", "SW1", 15, 5, 1, "EN", layers="*.Cu", pad_type="thru_hole"),
        track(1, "F.Cu", (5, 5), (15, 5)),
        pad_footprint("c", "J1", 5, 15, 2, "USB_5V"),
        pad_footprint("d", "J2", 15, 15, 2, "USB_5V"),
        pad_footprint("e", "J3", 10, 20, 2, "USB_5V"),
    ])
    board = _write(tmp_path, board_text({1: "EN", 2: "USB_5V"}, body))
    result = report_pcb_open_connections(str(board))
    assert result["success"] is True
    by_net = {item["net"]: item for item in result["by_net"]}
    # EN is fully connected -> no opens.
    assert 1 not in by_net
    # USB_5V: three isolated pads -> three components -> two spanning edges.
    assert by_net[2]["open_count"] == 2
    open_nets = {item["net"] for item in result["open_connections"]}
    assert open_nets == {2}
    for connection in result["open_connections"]:
        assert connection["from"] and connection["to"]
        assert connection["net_name"] == "USB_5V"
        assert connection["reason"] in ("no_copper", "partial")

    # The nets filter drops the open USB_5V net entirely.
    filtered = report_pcb_open_connections(str(board), nets=["EN"])
    assert filtered["by_net"] == [] and filtered["open_connections"] == []


def test_report_pcb_open_connections_gnd_zone_is_not_reported_open(tmp_path: Path) -> None:
    # GND pads inside a filled GND zone outline are one component (the pour joins
    # them), so a plane net closed by a zone reports zero opens instead of spurious
    # pad pairs.
    zone = ('(zone (net 8 "GND") (layer "F.Cu") (hatch edge 0.508) '
            '(polygon (pts (xy 3 3) (xy 17 3) (xy 17 9) (xy 3 9))) '
            '(uuid "zone-1"))')
    body = "\n".join([
        pad_footprint("a", "J1", 5, 5, 8, "GND", layers="*.Cu", pad_type="thru_hole"),
        pad_footprint("b", "J2", 10, 6, 8, "GND", layers="*.Cu", pad_type="thru_hole"),
        pad_footprint("c", "J3", 15, 5, 8, "GND", layers="*.Cu", pad_type="thru_hole"),
        zone,
    ])
    board = _write(tmp_path, board_text({8: "GND"}, body))
    result = report_pcb_open_connections(str(board))
    assert result["open_connection_count"] == 0
    assert result["by_net"] == []


def _drc_report() -> dict:
    """A modern kicad-cli DRC report: unconnected items carry ``items[]`` with human
    descriptions plus UUIDs, not inline ``netname``/``pad1``/``pad2`` fields."""
    return {
        "success": True,
        "clean": False,
        "report": {
            "violations": [],
            "unconnected_items": [
                {
                    "description": "Missing connection between items",
                    "items": [
                        {"description": "Pad B9 [/USB_5V] of J1 on F.Cu",
                         "pos": {"x": 116.38, "y": 103.99},
                         "uuid": "fc21dac7-ccfd-4220-a164-a1b3f49f9db3"},
                        {"description": "Pad B4 [/USB_5V] of J1 on F.Cu",
                         "pos": {"x": 116.38, "y": 108.79},
                         "uuid": "d5c72b55-3873-4b85-96d5-2a93928d3ae8"},
                    ],
                    "severity": "warning",
                    "type": "unconnected_items",
                },
                {
                    "description": "Missing connection between items",
                    "items": [
                        {"description": "Pad 5 [/USB_5V] of U3 on F.Cu",
                         "pos": {"x": 122.9375, "y": 106.64},
                         "uuid": "e897778a-4711-4ddc-bca3-e8f8f14beebb"},
                        {"description": "Track [/USB_5V] on F.Cu, length 0.8438 mm",
                         "pos": {"x": 121.74375, "y": 103.29},
                         "uuid": "6c4d2f11-e8f9-4182-88cd-f8d8bf5256e8"},
                    ],
                    "severity": "warning",
                    "type": "unconnected_items",
                },
            ],
        },
    }


def _board_with_pads(tmp_path: Path) -> Path:
    # The DRC mock cites pads by these exact UUIDs; the board must carry them so the
    # uuid -> alias map resolves (mirroring a real board whose DRC cites its pads).
    body = "\n".join([
        pad_footprint("fc21dac7-ccfd-4220-a164-a1b3f49f9db3", "J1", 10, 10, 3, "/USB_5V", number="B9"),
        pad_footprint("d5c72b55-3873-4b85-96d5-2a93928d3ae8", "J1", 10, 12, 3, "/USB_5V", number="B4"),
        pad_footprint("e897778a-4711-4ddc-bca3-e8f8f14beebb", "U3", 14, 10, 3, "/USB_5V", number="5"),
        # The DRC mock's second item cites this exact track UUID; the board must carry it so
        # uuid -> compact track alias resolves (mirroring a real board whose DRC cites its copper).
        '(segment (start 121.74 103.29) (end 122.58 103.29) (width 0.25) (layer "F.Cu") '
        '(net 3) (uuid "6c4d2f11-e8f9-4182-88cd-f8d8bf5256e8"))',
    ])
    return _write(tmp_path, board_text({3: "/USB_5V"}, body))


def test_read_pcb_drc_report_unconnected_items_carry_netname_and_aliases(
        tmp_path: Path, monkeypatch) -> None:
    board = _board_with_pads(tmp_path)
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _board: _drc_report())

    result = read_pcb_drc_report(str(board))
    assert result["success"] is True
    items = result["unconnected_items"]
    assert len(items) == 2

    first = items[0]
    assert first["netname"] == "/USB_5V"
    assert first["pad1"] == {"reference": "J1", "pin": "B9",
                             "net": "/USB_5V", "alias": "J1.B9"}
    assert first["pad2"] == {"reference": "J1", "pin": "B4",
                             "net": "/USB_5V", "alias": "J1.B4"}

    second = items[1]
    assert second["netname"] == "/USB_5V"
    assert second["pad1"]["reference"] == "U3" and second["pad1"]["pin"] == "5"
    assert second["pad1"]["alias"] == "U3.5"
    assert second["pad2"]["net"] == "/USB_5V"
    assert second["pad2"]["alias"].startswith("track:")
    # The raw UUID never surfaces in the model-facing digest.
    serialized = json.dumps(items)
    assert "fc21dac7" not in serialized and "e897778a" not in serialized





def _round_pad(object_id: str, x: float, y: float, size: float) -> dict:
    return {"object_id": object_id, "footprint_id": "fp:J1", "pad_type": "smd", "shape": "circle",
            "position": {"x_mm": x, "y_mm": y}, "size": {"x_mm": size, "y_mm": size},
            "rotation_deg": 0.0, "layers": ["F.Cu"], "net": 1}


def _wire(start: tuple[float, float], end: tuple[float, float],
          mid: tuple[float, float] | None = None) -> dict:
    point = lambda value: {"x_mm": value[0], "y_mm": value[1]}  # noqa: E731
    return {"layer": "F.Cu", "width_mm": 0.1, "net": 1, "start": point(start), "end": point(end),
            **({"mid": point(mid)} if mid else {})}


def _component_count(pads: list[dict], tracks: tuple[dict, ...] = (),
                     arcs: tuple[dict, ...] = ()) -> int:
    graph = {"board": {"copper_layers": ["F.Cu", "B.Cu"]},
             "objects": {"pads": pads, "tracks": list(tracks), "arcs": list(arcs), "vias": [],
                         "zones": []}}
    return len(net_open_connection_components(graph, 1))


def test_whole_net_components_join_a_round_pad_at_its_copper_not_its_box() -> None:
    pads = [_round_pad("A", 0.0, 0.0, 2.0), _round_pad("B", 3.0, 0.0, 2.0)]
    assert _component_count(pads, tracks=(_wire((1.05, 0.0), (1.95, 0.0)),)) == 1
    assert _component_count(pads, tracks=(_wire((0.9, 0.9), (2.1, 0.9)),)) == 2


def test_whole_net_components_follow_the_arc_not_its_chords() -> None:
    arc = _wire((-5.0, 0.0), (5.0, 0.0), mid=(0.0, 5.0))
    on_chord = [_round_pad("A", -5.0, 0.0, 0.5), _round_pad("B", -2.5, 2.5, 0.5)]
    assert _component_count(on_chord, arcs=(arc,)) == 2
    half = 5.0 * math.sqrt(0.5)
    on_curve = [_round_pad("A", -5.0, 0.0, 0.5), _round_pad("B", -half, half, 0.5)]
    assert _component_count(on_curve, arcs=(arc,)) == 1
