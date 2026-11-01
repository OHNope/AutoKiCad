import asyncio
from pathlib import Path

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.schematic_authoring_tools import apply_schematic_edit_transaction
from kicad_auto_mcp.tools.schematic_label_tools import add_schematic_net_label, apply_atomic_schematic_patch, apply_schematic_patch, batch_add_schematic_net_labels, resolve_net_label_anchors
from kicad_auto_mcp.server import mcp
from generation_workflow_support import fake_write
from kicad_auto_mcp.tools.schematic_label_tools import _resolve_net_label_anchors, batch_add_standard_power_symbols


def _resistor_schematic(path: Path) -> None:
    create_schematic_file(path, "Deterministic label placement")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric",
        "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)


def test_net_label_tool_schema_requires_anchor_and_exposes_no_position() -> None:
    tool = next(item for item in asyncio.run(mcp.list_tools())
                if item.name == "add_schematic_net_label")

    # ``anchor`` is optional only because applying a dry run's plan_id takes no payload.
    assert "anchor" in tool.inputSchema["properties"] and "plan_id" in tool.inputSchema["properties"]
    assert "position" not in tool.inputSchema["properties"]
    assert "angle" not in tool.inputSchema["properties"]


@pytest.mark.kicad
def test_pin_anchor_calculates_grid_stub_and_label_position(tmp_path: Path) -> None:
    path = tmp_path / "pin-label.kicad_sch"
    _resistor_schematic(path)
    pin = next(item for item in list_pin_locations(path, "R1") if item["number"] == "1")

    result = add_schematic_net_label(
        str(path), "PIN_NET", pin["mcp_ref"], dry_run=False,
    )

    assert result["status"] == "committed"
    placement = result["checks"]["net_label_placement"]
    assert placement["coordinate_provider"] == "deterministic_pin_stub_resolver"
    assert placement["stub"]["grid_steps"] == 2
    graph = read_graph(path)
    position = graph["labels"][-1]["position"]
    assert all(abs(value / 1.27 - round(value / 1.27)) < 1e-6 for value in position)
    assert graph["wires"][-1]["start"] == pin["position"]
    assert graph["wires"][-1]["end"] == position


@pytest.mark.kicad
def test_wire_anchor_resolves_selected_endpoint_and_direction(tmp_path: Path) -> None:
    path = tmp_path / "wire-label.kicad_sch"
    create_schematic_file(path, "Wire endpoint label")
    apply_operations(path, [{"op": "add_wire", "arguments": {
        "start": [50.8, 50.8], "end": [55.88, 50.8],
    }}], dry_run=False)
    wire = read_graph(path)["wires"][0]

    result = add_schematic_net_label(
        str(path), "WIRE_NET", wire["mcp_ref"], endpoint="end", dry_run=False,
    )

    assert result["status"] == "committed"
    placement = result["checks"]["net_label_placement"]
    assert placement["coordinate_provider"] == "deterministic_wire_endpoint_resolver"
    assert placement["angle"] == 0
    assert read_graph(path)["labels"][-1]["position"] == wire["end"]


@pytest.mark.kicad
def test_label_anchor_resolution_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "invalid-label.kicad_sch"
    create_schematic_file(path, "Invalid label anchors")

    with pytest.raises(KicadAutoError, match="missing or ambiguous"):
        add_schematic_net_label(str(path), "BAD", {"kind": "pin", "locator": {
            "reference": "U404", "pin_number": "1"}})
    with pytest.raises(ValueError, match="requires endpoint"):
        add_schematic_net_label(str(path), "BAD", {"kind": "wire", "uuid": "missing",
                                                   "locator": {}})


@pytest.mark.kicad
@pytest.mark.parametrize(("text", "rail"), [(" GND ", "GND"), (" +3v3 ", "+3V3")])
def test_standard_rail_label_is_rejected_in_favor_of_its_power_symbol(
        tmp_path: Path, text: str, rail: str) -> None:
    path = tmp_path / "rail-label.kicad_sch"
    _resistor_schematic(path)
    pin = next(item for item in list_pin_locations(path, "R1") if item["number"] == "1")

    with pytest.raises(KicadAutoError) as refused:
        add_schematic_net_label(str(path), text, pin["mcp_ref"], dry_run=False)

    assert refused.value.code == "standard_power_symbol_required"
    assert [item["required_rail"] for item in refused.value.reason["blocked_items"]] == [rail]
    assert read_graph(path)["labels"] == []

    custom_rail = add_schematic_net_label(str(path), "VBUS_5V", pin["mcp_ref"], dry_run=False)
    assert custom_rail["status"] == "committed"
    assert read_graph(path)["labels"][-1]["text"] == "VBUS_5V"


@pytest.mark.kicad
def test_ground_label_blocks_the_entire_batch(tmp_path: Path) -> None:
    path = tmp_path / "ground-label-batch.kicad_sch"
    _resistor_schematic(path)
    pins = list_pin_locations(path, "R1")

    with pytest.raises(KicadAutoError) as refused:
        batch_add_schematic_net_labels(
            str(path),
            [
                {"text": "SIGNAL", "anchor": pins[0]["mcp_ref"]},
                {"text": "GND", "anchor": pins[1]["mcp_ref"]},
            ],
            dry_run=False,
        )

    assert refused.value.code == "standard_power_symbol_required"
    assert len(refused.value.reason["blocked_items"]) == 1
    assert read_graph(path)["labels"] == []


@pytest.mark.kicad
def test_edit_transaction_cannot_bypass_standard_power_label_policy(tmp_path: Path) -> None:
    path = tmp_path / "transaction-voltage-label.kicad_sch"
    _resistor_schematic(path)

    result = apply_schematic_edit_transaction(
        str(path), "not-used-when-preflight-fails",
        [{"kind": "add_label", "text": "+3V3", "position": [50.8, 50.8]}],
    )

    assert result["success"] is False
    assert result["error_code"] == "invalid_batch_item"
    assert "standard power:+3V3 symbol" in result["message"]


@pytest.mark.kicad
def test_batch_migrates_wired_pin_to_its_remote_wire_endpoint(tmp_path: Path) -> None:
    path = tmp_path / "wired-pin-label.kicad_sch"
    _resistor_schematic(path)
    pin = next(item for item in list_pin_locations(path, "R1") if item["number"] == "1")
    remote = [pin["position"][0] - 5.08, pin["position"][1]]
    apply_operations(path, [{"op": "add_wire", "arguments": {
        "start": pin["position"], "end": remote,
    }}], dry_run=False)

    result = batch_add_schematic_net_labels(
        str(path), [{"text": "WIRED_NET", "anchor": pin["mcp_ref"]}], dry_run=False,
    )

    assert result["success"]
    # counts.selected reports what was written; only the verbose placement preview is dry-run-only.
    assert result["counts"]["selected"] == 1
    assert "selected_placements" not in result["snapshot"]
    assert read_graph(path)["labels"][-1]["position"] == remote


@pytest.mark.kicad
def test_batch_dry_run_returns_only_selected_placements(tmp_path: Path) -> None:
    path = tmp_path / "compact-dry-run-label.kicad_sch"
    _resistor_schematic(path)
    pin = next(item for item in list_pin_locations(path, "R1") if item["number"] == "1")

    result = batch_add_schematic_net_labels(
        str(path), [{"text": "NET", "anchor": pin["mcp_ref"]}], dry_run=True,
    )

    assert result["success"]
    assert len(result["snapshot"]["selected_placements"]) == 1
    assert "candidates" not in result["snapshot"]

    # The validated batch is applied by reference; the label payload is never sent twice.
    applied = batch_add_schematic_net_labels(str(path), plan_id=result["plan_id"], dry_run=False)
    assert applied["status"] == "committed"
    assert read_graph(path)["labels"][-1]["text"] == "NET"
    with pytest.raises(KicadAutoError) as replayed:
        batch_add_schematic_net_labels(str(path), plan_id=result["plan_id"], dry_run=False)
    assert replayed.value.code == "plan_stale"


@pytest.mark.kicad
def test_batch_label_preview_is_bounded_and_anchor_resolution_uses_one_snapshot(
        tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "bounded-label-batch.kicad_sch"
    _resistor_schematic(path)
    pins = list_pin_locations(path, "R1")
    pin = next(item for item in pins if item["number"] == "1")
    resolution = _resolve_net_label_anchors(path, [
        {"text": f"NET_{index}", "anchor": pin["mcp_ref"]} for index in range(3)
    ])

    assert len(resolution["labels"]) == 3

    result = batch_add_schematic_net_labels(
        str(path), [
            {"text": "NET_1", "anchor": pins[0]["mcp_ref"]},
            {"text": "NET_2", "anchor": pins[1]["mcp_ref"]},
        ],
        dry_run=True, max_returned=1,
    )

    assert result["counts"]["selected"] == 2
    assert len(result["snapshot"]["selected_placements"]) == 1
    assert result["snapshot"]["selected_placements_truncated"] is True

    monkeypatch.setattr("kicad_auto_mcp.sch.schematic_pin_anchors.symbol_info",
                        lambda lib_id, project_path=None: {"pins": [{"angle": 0}]})
    monkeypatch.setattr("kicad_auto_mcp.tools.schematic_label_tools.write_schematic", lambda *args, **kwargs: fake_write("previewed"))
    power = batch_add_standard_power_symbols(
        str(path), [
            {"rail": "GND", "anchor": pins[0]["mcp_ref"]},
            {"rail": "GND", "anchor": pins[1]["mcp_ref"]},
        ],
    )

    assert power["success"]


@pytest.mark.kicad
def test_power_symbol_batch_applies_its_dry_run_plan_by_reference(tmp_path: Path) -> None:
    path = tmp_path / "power-plan-reference.kicad_sch"
    _resistor_schematic(path)
    pin = next(item for item in list_pin_locations(path, "R1") if item["number"] == "1")

    preview = batch_add_standard_power_symbols(
        str(path), [{"rail": "GND", "anchor": pin["mcp_ref"]}], dry_run=True,
    )

    assert preview["plan_id"].startswith("plan:sch-batch-add-standard-power-symbols:")

    # Like the label and decoupling plans, a power plan applies by plan_id alone: it is bound to
    # its snapshot and single-use, so request_id is optional.
    applied = batch_add_standard_power_symbols(
        str(path), plan_id=preview["plan_id"], dry_run=False,
    )

    assert applied["status"] == "committed"
    assert applied["counts"]["selected"] == 1
    assert "power:GND" in {item["lib_id"] for item in read_graph(path)["symbols"]}


@pytest.mark.kicad
def test_resolver_rebinds_stale_wire_and_reports_stub_fallbacks(tmp_path: Path) -> None:
    path = tmp_path / "stale-wire-label.kicad_sch"
    create_schematic_file(path, "Stale wire label")
    apply_operations(path, [{"op": "add_wire", "arguments": {
        "start": [50.8, 50.8], "end": [55.88, 50.8],
    }}], dry_run=False)
    wire = read_graph(path)["wires"][0]
    stale_ref = {**wire["mcp_ref"], "uuid": "00000000-0000-0000-0000-000000000000"}

    resolved = resolve_net_label_anchors(
        str(path), [{"text": "REBOUND", "anchor": stale_ref, "endpoint": "end"}],
    )

    report = resolved["labels"][0]
    assert resolved["success"]
    assert report["anchor_rebound"]
    assert report["anchor"] == wire["mcp_ref"]
    assert report["candidates"][0]["position"] == wire["end"]


@pytest.mark.kicad
def test_batch_uses_next_stub_length_and_rejects_stale_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "stub-fallback-label.kicad_sch"
    _resistor_schematic(path)
    pin = next(item for item in list_pin_locations(path, "R1") if item["number"] == "1")
    snapshot = read_graph(path)["file_sha256"]

    result = batch_add_schematic_net_labels(
        str(path), [{"text": "FALLBACK", "anchor": pin["mcp_ref"]}],
        expected_snapshot_sha256=snapshot, dry_run=False,
    )

    assert result["success"]
    assert result["counts"]["selected"] == 1
    with pytest.raises(KicadAutoError) as stale:
        batch_add_schematic_net_labels(
            str(path), [{"text": "STALE", "anchor": pin["mcp_ref"]}],
            expected_snapshot_sha256=snapshot,
        )
    assert stale.value.code == "stale_snapshot"


@pytest.mark.kicad
def test_public_patch_tools_reject_raw_label_coordinates(tmp_path: Path) -> None:
    path = tmp_path / "raw-label.kicad_sch"
    create_schematic_file(path, "Raw label rejection")
    operation = {"op": "add_label", "arguments": {
        "text": "RAW", "position": [25.4, 25.4],
    }}

    for call in (lambda: apply_schematic_patch(str(path), [operation]),
                 lambda: apply_atomic_schematic_patch(
                     str(path), [operation], read_graph(path)["file_sha256"],
                     "raw-label-request")):
        with pytest.raises(KicadAutoError) as refused:
            call()
        assert refused.value.code == "validated_high_level_tool_required"
