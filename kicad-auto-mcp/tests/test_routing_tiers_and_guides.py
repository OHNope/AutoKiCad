"""Routing tiers, unit order, role sources and the guide/plane request terms."""

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb import pcb_routing_roles
from kicad_auto_mcp.pcb.pcb_route_guides import corridors_from_reference, guides_request, planes_request
from kicad_auto_mcp.pcb.pcb_routing_gates import default_route_order


def _pad(net: int, ref: str, number: str, x: float, y: float) -> dict:
    return {"object_id": f"pad:{ref}-{number}", "net": net, "reference": ref, "number": number,
            "position": {"x_mm": x, "y_mm": y}}


GRAPH = {"objects": {
    "nets": [{"code": 1, "name": "CLK"}, {"code": 2, "name": "DATA"}, {"code": 3, "name": "USB_P"},
             {"code": 4, "name": "USB_N"}, {"code": 5, "name": "GND"}],
    "pads": [_pad(1, "U1", "1", 0, 0), _pad(1, "J1", "1", 5, 0),
             # The ordinary net spans more footprints: it would go first on score alone.
             _pad(2, "U1", "2", 0, 0), _pad(2, "U2", "1", 30, 0), _pad(2, "U3", "1", 30, 30),
             _pad(3, "U1", "3", 0, 1), _pad(3, "J2", "1", 10, 1),
             _pad(4, "U1", "4", 0, 2), _pad(4, "J2", "2", 10, 2)]}}

ROLES = {"roles": {"1": "clock", "2": "signal_default", "3": "high_speed_pair", "4": "high_speed_pair"},
         "tiers": {"1": 0, "2": 2, "3": 0, "4": 0}}


def test_a_clock_routes_before_an_ordinary_net_and_rows_name_role_and_tier() -> None:
    order = default_route_order(GRAPH, [1, 2], ROLES)
    assert order["route_order"] == [1, 2]
    assert [(row["role"], row["tier"]) for row in order["nets"]] == [("clock", 0), ("signal_default", 2)]


def test_a_pair_is_one_unit_and_can_precede_ordinary_nets() -> None:
    order = default_route_order(GRAPH, [2, 3, 4], ROLES, pairs=[[3, 4]])
    assert order["route_order"] == [3, 4, 2]
    assert order["nets"][0]["unit"] == "pair" and order["nets"][0]["pair_nets"] == [3, 4]


def _roles(tmp_path: Path, monkeypatch, user_map: dict, signal_paths: list) -> dict:
    project = tmp_path / "board.kicad_pro"
    project.write_text(json.dumps({"kicad_auto": {"routing_roles": user_map}}), encoding="utf-8")
    monkeypatch.setattr(pcb_routing_roles, "board_semantic_documents",
                        lambda board: {"pcb_guidance": {"signal_paths": signal_paths}})
    monkeypatch.setattr(pcb_routing_roles, "classify_pcb_net_rows", lambda graph: ([
        {"code": 2, "net_name": "DATA", "classification": "signal"},
        {"code": 1, "net_name": "CLK", "classification": "signal"}], None))
    monkeypatch.setattr(pcb_routing_roles, "_netclass_name_for_net",
                        lambda name, classes: "Slow" if name == "CLK" else "Default")
    return pcb_routing_roles.resolve_routing_roles(tmp_path / "board.kicad_pcb", GRAPH)


SD_PATH = {"path_id": "data", "class": "clock", "direction": "unidirectional", "driver": "U1.2",
           "receivers": ["U2.1"], "series_elements": [], "branches": [], "evidence_refs": ["prompt"]}


def test_a_signal_path_class_beats_the_net_name(tmp_path: Path, monkeypatch) -> None:
    roles = _roles(tmp_path, monkeypatch, {}, [SD_PATH])
    assert roles["roles"]["2"] == "clock" and roles["net_sources"]["2"] == "signal_path"
    assert roles["tiers"]["2"] == 0 and roles["findings"] == []


def test_the_user_netclass_map_beats_a_signal_path_and_reports_the_conflict(tmp_path: Path, monkeypatch) -> None:
    clk_path = {**SD_PATH, "path_id": "clk", "class": "data", "driver": "U1.1", "receivers": ["J1.1"]}
    roles = _roles(tmp_path, monkeypatch, {"Slow": "low_speed"}, [clk_path])
    assert roles["roles"]["1"] == "low_speed" and roles["net_sources"]["1"] == "user"
    [finding] = roles["findings"]
    assert finding["code"] == "routing_role_source_conflict" and finding["path_ids"] == ["clk"]


def test_guides_skip_pair_nets_and_refuse_unknown_nets() -> None:
    guides = {"corridors": [{"net": "DATA", "polyline_mm": [[0, 0], [30, 0]], "half_width_mm": 0.75},
                            {"net": "USB_P", "polyline_mm": [[0, 1], [10, 1]], "half_width_mm": 0.75}],
              "outside_factor": 2.0, "pad_exempt_radius_mm": 1.0, "include_pairs": False}
    request = guides_request(GRAPH, guides, pair_nets={3, 4})
    assert request["schema_version"] == "routing_guides.v1"
    assert [row["net"] for row in request["corridors"]] == [2]
    with pytest.raises(ValueError):
        guides_request(GRAPH, {**guides, "corridors": [{**guides["corridors"][0], "net": "NOPE"}]}, set())
    planes = planes_request(GRAPH, {"pour_net": "GND", "pour_layers": ["F.Cu", "B.Cu"], "track_factor": 0.5,
                                    "antipad_clearance_mm": 0.2, "min_web_mm": 0.3, "via_penalty_mm": 3.0})
    assert planes["pour_net"] == 5 and planes["schema_version"] == "routing_plane_damage.v1"


def test_reference_guide_preserves_a_bend_on_its_layer_and_checks_pad_registration() -> None:
    pad = {"kicad_uuid": None, "reference": "J1", "number": "1", "net_name": "CLK",
           "position": {"x_mm": 8, "y_mm": 8}, "rotation_deg": 0, "size": {"x_mm": 1, "y_mm": 1},
           "layers": ["F.Cu"], "shape": "circle"}
    bend = {"net_name": "CLK", "layer": "B.Cu", "start": {"x_mm": 1, "y_mm": 0},
            "mid": {"x_mm": 0, "y_mm": 1}, "end": {"x_mm": -1, "y_mm": 0}}
    ref = {"pads": [pad], "tracks": [], "arcs": [bend, {**bend, "layer": "F.Cu"}]}
    guide, = corridors_from_reference(ref, ref, {"CLK"}, ["B.Cu"], 0.75)
    assert guide["layers"] == ["B.Cu"]
    assert [0, 1] in guide["polyline_mm"]
    # A second pad without a UUID cannot disappear in a dictionary keyed by UUID.
    with pytest.raises(ValueError, match="pad"):
        corridors_from_reference({"pads": [pad, pad]}, ref, {"CLK"}, ["B.Cu"], 0.75)
