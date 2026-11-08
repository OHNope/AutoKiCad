"""Block planner: declared pin-attached parts move beside their pin together, nets unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.connectivity import graph_connectivity_findings, mergeable_joint_labels, schematic_wire_groups
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import point_key, read_graph
from kicad_auto_mcp.sch.connectivity import net_partition as _net_partition
from kicad_auto_mcp.tools.schematic_logical_reflow_tools import compile_chip_centric_logical_reflow_plan
from kicad_auto_mcp.tools.schematic_block_planner import _strip, compile_block_attached_plan, place_block_attached_parts
from kicad_auto_mcp.sch.schematic_scene import Removal

_OUTWARD = {0: (2.54, 0.0), 90: (0.0, -2.54), 180: (-2.54, 0.0), 270: (0.0, 2.54)}


def test_near_island_accepts_only_declared_moving_peer_pins() -> None:
    island = {"pins": [{"reference": "R4", "number": "2"}, {"reference": "R5", "number": "1"}],
              "wires": [], "labels": [], "junctions": [], "no_connects": []}
    detach = {"deletes": [], "removed": Removal()}
    _strip(island, "R4", None, {}, "near", detach, {("R5", "1")})
    with pytest.raises(KicadAutoError, match="R5:1"):
        _strip(island, "R4", None, {}, "near", detach, {("R5", "2")})


def _symbol(lib_id: str, reference: str, position: list[float], value: str, angle: float = 0) -> dict:
    return {"op": "add_symbol", "arguments": {
        "lib_id": lib_id, "reference": reference, "position": position, "value": value,
        "footprint": "", "properties": {}, "unit": 1, "angle": angle}}


def _pin(path: Path, reference: str, number: str) -> dict:
    return next(pin for pin in list_pin_locations(path, reference) if pin["number"] == number)


def _stub_label(path: Path, reference: str, number: str, text: str) -> list[dict]:
    """A Stage 4 boundary label: a 2.54 mm stub out of the pin, the label at its end."""
    pin = _pin(path, reference, number)
    angle = int(pin["outward_angle"]) % 360
    dx, dy = _OUTWARD[angle]
    end = [round(pin["position"][0] + dx, 4), round(pin["position"][1] + dy, 4)]
    return [{"op": "add_wire", "arguments": {"start": pin["position"], "end": end}},
            {"op": "add_label", "arguments": {"text": text, "position": end, "angle": angle}}]


def _power(path: Path, lib_id: str, reference: str, owner: str, number: str) -> dict:
    return _symbol(lib_id, reference, _pin(path, owner, number)["position"], lib_id.split(":")[1])


def _board(path: Path) -> None:
    """J1's pins face left.  R1 pulls SIG (J1.2) up, R2 sits in series on SIG2 (J1.3), R3-R5 all
    pull J1.4 up; every part starts far away, joined to J1 only through labels."""
    create_schematic_file(path, "attached")
    apply_operations(path, [
        _symbol("Connector_Generic:Conn_01x04", "J1", [76.2, 76.2], "Conn"),
        _symbol("Device:R", "R1", [152.4, 50.8], "10k"),
        _symbol("Device:R", "R2", [152.4, 101.6], "22"),
        _symbol("Device:R", "R3", [177.8, 50.8], "10k"),
        _symbol("Device:R", "R4", [190.5, 50.8], "10k"),
        _symbol("Device:R", "R5", [203.2, 50.8], "10k"),
        _symbol("Device:R", "R6", [177.8, 101.6], "10k"),
    ], dry_run=False)
    operations = [*_stub_label(path, "J1", "2", "SIG"), *_stub_label(path, "R1", "2", "SIG"),
                  *_stub_label(path, "J1", "3", "SIG2"), *_stub_label(path, "R2", "1", "SIG2"),
                  *_stub_label(path, "R2", "2", "SIG2_MCU"),
                  *_stub_label(path, "J1", "4", "SIG3"),
                  *(item for ref in ("R3", "R4", "R5") for item in _stub_label(path, ref, "2", "SIG3")),
                  *_stub_label(path, "J1", "1", "SIG4"), *_stub_label(path, "R6", "1", "SIG4")]
    apply_operations(path, operations, dry_run=False)
    apply_operations(path, [
        _power(path, "power:+3V3", "#PWR001", "R1", "1"),
        _power(path, "power:+3V3", "#PWR002", "R3", "1"),
        _power(path, "power:+3V3", "#PWR003", "R4", "1"),
        _power(path, "power:+3V3", "#PWR004", "R5", "1"),
        _power(path, "power:+3V3", "#PWR005", "R6", "2"),
    ], dry_run=False)


def _joined(path: Path, first: tuple[str, str], second: tuple[str, str]) -> bool:
    graph, pins = read_graph(path), list_pin_locations(path)
    groups = schematic_wire_groups(graph, pins)
    return (groups.find(point_key(_pin(path, *first)["position"]))
            == groups.find(point_key(_pin(path, *second)["position"])))


@pytest.mark.kicad
def test_a_declared_pullup_and_series_part_are_wired_beside_their_pin(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _board(path)
    before = _net_partition(read_graph(path), list_pin_locations(path))
    requests = [{"part": "R1", "owner_pin": {"reference": "J1", "pin": "2"}, "role": "pullup"},
                {"part": "R2", "owner_pin": {"reference": "J1", "pin": "3"}, "role": "series"}]

    preview = place_block_attached_parts(str(path), requests, dry_run=True, response_profile="full")
    assert preview["success"], preview.get("message")
    applied = place_block_attached_parts(str(path), plan_id=preview["plan_id"], dry_run=False)
    assert applied["success"], applied.get("message")

    after = _net_partition(read_graph(path), list_pin_locations(path))
    assert after["signature"] == before["signature"]
    assert _joined(path, ("R1", "2"), ("J1", "2")) and _joined(path, ("R2", "1"), ("J1", "3"))
    tip = _pin(path, "J1", "2")["position"]
    for reference in ("R1", "R2"):
        moved = _pin(path, reference, "1")["position"]
        assert abs(moved[0] - tip[0]) + abs(moved[1] - tip[1]) <= 40.0, (reference, moved)
    # The pull-up's rail symbol rides on the moved far pin and never points down.
    assert _pin(path, "#PWR001", "1")["position"] == _pin(path, "R1", "1")["position"]
    assert _pin(path, "R1", "1")["position"][1] <= _pin(path, "R1", "2")["position"][1]
    # The series part's far label is redrawn once, on a stub at its moved far pin.
    graph = read_graph(path)
    far_labels = [label for label in graph["labels"] if label["text"] == "SIG2_MCU"]
    assert len(far_labels) == 1
    groups = schematic_wire_groups(graph, list_pin_locations(path))
    assert groups.find(point_key(far_labels[0]["position"])) == groups.find(
        point_key(_pin(path, "R2", "2")["position"]))
    # The owner labels keep their own stub ends: a wire continuing straight on from one would be
    # merged with the stub by the KiCad editor, which then disconnects the label.
    assert mergeable_joint_labels(graph, list_pin_locations(path)) == []
    decisions = preview["outcome"]["detail"]["checks"]["block_attached_parts"]["decisions"]
    assert [item["status"] for item in decisions] == ["planned", "planned"]
    assert preview["outcome"]["detail"]["checks"]["block_attached_parts"]["local_connection_requirements"]


@pytest.mark.kicad
def test_pullups_on_a_dense_labelled_pin_row_redraw_the_owner_label_stub(tmp_path: Path) -> None:
    # Every J1 pin carries a label on a 2.54 mm stub; the pull-ups serve neighbouring middle pins,
    # so with the stubs as drawn one of them has no legal join.
    path = tmp_path / "row.kicad_sch"
    create_schematic_file(path, "row")
    apply_operations(path, [_symbol("Connector_Generic:Conn_01x08", "J1", [76.2, 76.2], "Conn"),
                            *(_symbol("Device:R", f"R{n}", [152.4 + 12.7 * n, 50.8], "10k") for n in (1, 2, 3))],
                     dry_run=False)
    apply_operations(path, [*(item for n in range(1, 9) for item in _stub_label(path, "J1", str(n), f"SD_D{n}")),
                            *(item for n in (1, 2, 3) for item in _stub_label(path, f"R{n}", "2", f"SD_D{n + 3}"))],
                     dry_run=False)
    apply_operations(path, [_power(path, "power:+3V3", f"#PWR00{n}", f"R{n}", "1") for n in (1, 2, 3)],
                     dry_run=False)
    before = _net_partition(read_graph(path), list_pin_locations(path))
    requests = [{"part": f"R{n}", "owner_pin": {"reference": "J1", "pin": str(n + 3)}, "role": "pullup"}
                for n in (1, 2, 3)]

    preview = place_block_attached_parts(str(path), requests, dry_run=True, response_profile="full")
    assert preview["success"], preview.get("message")
    decisions = preview["outcome"]["detail"]["checks"]["block_attached_parts"]["decisions"]
    assert [item["status"] for item in decisions] == ["planned"] * 3
    assert any("owner_label_moved" in item for item in decisions)
    applied = place_block_attached_parts(str(path), plan_id=preview["plan_id"], dry_run=False)
    assert applied["success"], applied.get("message")

    graph, pins = read_graph(path), list_pin_locations(path)
    assert _net_partition(graph, pins)["signature"] == before["signature"]
    assert mergeable_joint_labels(graph, pins) == []
    assert all(_joined(path, (f"R{n}", "2"), ("J1", str(n + 3))) for n in (1, 2, 3))


@pytest.mark.kicad
def test_a_signal_pin_with_three_parts_keeps_its_labels_as_an_advisory(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _board(path)
    snapshot = file_sha256(path)
    requests = [{"part": ref, "owner_pin": {"reference": "J1", "pin": "4"}, "role": "pullup"}
                for ref in ("R3", "R4", "R5")]

    result = place_block_attached_parts(str(path), requests, dry_run=False,
                                         expected_snapshot_ref=snapshot, response_profile="full")

    assert result["success"] and result["changed"] is False, result.get("message")
    advisories = result["outcome"]["detail"]["checks"]["block_attached_parts"]["advisories"]
    assert {item["part"] for item in advisories} == {"R3", "R4", "R5"}
    assert {item["reason"] for item in advisories} == {"pin_attachment_budget_exceeded"}
    assert file_sha256(path) == snapshot


@pytest.mark.kicad
def test_a_role_that_contradicts_the_far_attachment_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _board(path)

    with pytest.raises(KicadAutoError) as refused:
        place_block_attached_parts(str(path), [
            {"part": "R6", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "pulldown"}])

    assert refused.value.code == "far_power_mismatch"


@pytest.mark.kicad
def test_an_unplaceable_part_is_an_advisory_not_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _board(path)

    plan = compile_block_attached_plan(path, [
        {"part": "R1", "owner_pin": {"reference": "J1", "pin": "2"}, "role": "pullup"}],
        search_radius_mm=1.27)

    assert plan["operations"] == []
    assert plan["advisories"][0]["reason"] == "no_legal_local_placement"


@pytest.mark.kicad
def test_reflow_keeps_the_rail_reason_and_ignores_rails_for_owner_choice(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _board(path)

    plan = compile_chip_centric_logical_reflow_plan(path)

    rails = [item for item in plan["preserved_nets"] if item["net"] == "+3V3"]
    assert rails and rails[0]["reason"] == "power_net_uses_symbols_or_labels"


@pytest.mark.kicad
def test_a_switch_whose_name_sits_inside_its_outline_is_still_placed(tmp_path: Path) -> None:
    """SW_Push draws its plunger round its Reference; that is the part's own text, not a collision."""
    path = tmp_path / "button.kicad_sch"
    create_schematic_file(path, "button")
    apply_operations(path, [_symbol("Connector_Generic:Conn_01x02", "J1", [76.2, 76.2], "Conn"),
                            _symbol("Switch:SW_Push", "SW1", [152.4, 50.8], "RESET")], dry_run=False)
    apply_operations(path, [*_stub_label(path, "J1", "1", "EN"), *_stub_label(path, "SW1", "1", "EN")],
                     dry_run=False)
    apply_operations(path, [_power(path, "power:GND", "#PWR001", "SW1", "2")], dry_run=False)

    plan = compile_block_attached_plan(path, [
        {"part": "SW1", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "shunt"}])

    assert plan["decisions"][0]["status"] == "planned", plan["decisions"][0]


@pytest.mark.kicad
def test_a_series_led_chain_and_a_rail_pin_with_three_caps_are_planned_together(tmp_path: Path) -> None:
    """J1.2 drives R1 -> D1 -> GND; J1.1 is a +3V3 pin with three bypass caps (rail pins are not
    counted against the per-pin budget)."""
    path = tmp_path / "chain.kicad_sch"
    create_schematic_file(path, "chain")
    apply_operations(path, [
        _symbol("Connector_Generic:Conn_01x04", "J1", [76.2, 76.2], "Conn"),
        _symbol("Device:R", "R1", [152.4, 50.8], "1k"),
        _symbol("Device:LED", "D1", [177.8, 50.8], "Green"),
        *(_symbol("Device:C", f"C{index}", [127.0 + 12.7 * index, 101.6], "100nF") for index in (1, 2, 3)),
    ], dry_run=False)
    apply_operations(path, [*_stub_label(path, "J1", "2", "LED_CTL"), *_stub_label(path, "R1", "1", "LED_CTL"),
                            *_stub_label(path, "R1", "2", "LED_A"), *_stub_label(path, "D1", "2", "LED_A")],
                     dry_run=False)
    apply_operations(path, [_power(path, "power:GND", "#PWR001", "D1", "1"),
                            _power(path, "power:+3V3", "#PWR002", "J1", "1"),
                            *(_power(path, "power:+3V3", f"#PWR{10 + index}", f"C{index}", "1") for index in (1, 2, 3)),
                            *(_power(path, "power:GND", f"#PWR{20 + index}", f"C{index}", "2") for index in (1, 2, 3))],
                     dry_run=False)
    before = _net_partition(read_graph(path), list_pin_locations(path))
    requests = [{"part": "D1", "owner_pin": {"reference": "R1", "pin": "2"}, "role": "shunt"},
                {"part": "R1", "owner_pin": {"reference": "J1", "pin": "2"}, "role": "series"},
                *({"part": f"C{index}", "owner_pin": {"reference": "J1", "pin": "1"}, "role": "decoupling"}
                  for index in (1, 2, 3))]

    result = place_block_attached_parts(str(path), requests, expected_snapshot_ref=file_sha256(path),
                                        dry_run=False, response_profile="full")

    assert result["success"], result.get("message")
    decisions = {item["part"]: item for item in result["outcome"]["detail"]["checks"]["block_attached_parts"]["decisions"]}
    assert {part: item["status"] for part, item in decisions.items()} == dict.fromkeys(
        ("D1", "R1", "C1", "C2", "C3"), "planned"), decisions
    assert decisions["D1"]["chained_to"] == "R1"
    assert _net_partition(read_graph(path), list_pin_locations(path))["signature"] == before["signature"]
    assert _joined(path, ("D1", "2"), ("R1", "2")) and _joined(path, ("R1", "1"), ("J1", "2"))
    assert all(_joined(path, (f"C{index}", "1"), ("J1", "1")) for index in (1, 2, 3))
    led, far = _pin(path, "D1", "2")["position"], _pin(path, "R1", "2")["position"]
    assert abs(led[0] - far[0]) + abs(led[1] - far[1]) <= 25.4


@pytest.mark.kicad
def test_parts_already_wired_to_their_pin_are_replanned_with_the_block(tmp_path: Path) -> None:
    path = tmp_path / "board.kicad_sch"
    _board(path)
    request = [{"part": "R1", "owner_pin": {"reference": "J1", "pin": "2"}, "role": "pullup"}]
    first = place_block_attached_parts(str(path), request, expected_snapshot_ref=file_sha256(path),
                                       dry_run=False)
    assert first["success"], first.get("message")
    before = _net_partition(read_graph(path), list_pin_locations(path))

    again = compile_block_attached_plan(path, request + [
        {"part": "R2", "owner_pin": {"reference": "J1", "pin": "3"}, "role": "series"}])

    assert [item["status"] for item in again["decisions"]] == ["planned", "planned"]
    assert again["decisions"][0].get("replanned") is True
    assert _net_partition(read_graph(path), list_pin_locations(path))["signature"] == before["signature"]


def test_the_text_gate_counts_only_overlaps_a_candidate_adds(tmp_path: Path) -> None:
    """An overlap that moves with its parts is not new; a fresh one is."""
    from kicad_auto_mcp.sch.presentation import new_text_overlaps, text_overlaps

    def sheet(name: str, labels: list[tuple[str, list[float]]]) -> Path:
        path = tmp_path / f"{name}.kicad_sch"
        create_schematic_file(path, name)
        apply_operations(path, [{"op": "add_label", "arguments": {"text": text, "position": position}}
                                for text, position in labels], dry_run=False)
        return path

    before = sheet("before", [("ALPHA_NET", [50.8, 50.8]), ("BETA_NET", [53.34, 50.8])])
    after = sheet("after", [("ALPHA_NET", [101.6, 76.2]), ("BETA_NET", [104.14, 76.2]),
                            ("GAMMA_NET", [50.8, 101.6]), ("DELTA_NET", [53.34, 101.6])])

    new = new_text_overlaps(text_overlaps(before), text_overlaps(after))

    assert [item["between"] for item in new] == [[["label", "", "DELTA_NET"], ["label", "", "GAMMA_NET"]]]


def test_a_label_on_a_collinear_two_wire_joint_is_a_blocking_finding(tmp_path: Path) -> None:
    """The shape KiCad 10's editor disconnects (rec3): only two collinear wire ends at the label.
    A third wire at the point makes it a junction the editor keeps."""
    path = tmp_path / "joint.kicad_sch"
    create_schematic_file(path)
    wire = lambda start, end: {"op": "add_wire", "arguments": {"start": start, "end": end}}
    apply_operations(path, [wire([50.8, 50.8], [53.34, 50.8]), wire([53.34, 50.8], [63.5, 50.8]),
                            {"op": "add_label", "arguments": {"text": "JOINT", "position": [53.34, 50.8]}},
                            wire([50.8, 60.96], [53.34, 60.96]), wire([53.34, 60.96], [63.5, 60.96]),
                            wire([53.34, 60.96], [53.34, 66.04]),
                            {"op": "add_junction", "arguments": {"position": [53.34, 60.96]}},
                            {"op": "add_label", "arguments": {"text": "TEE", "position": [53.34, 60.96]}}],
                     dry_run=False)
    findings = [item for item in graph_connectivity_findings(path)["findings"]
                if item["code"] == "label_on_collinear_wire_joint"]
    assert [(item["label"], item["blocking"]) for item in findings] == [("JOINT", True)]
