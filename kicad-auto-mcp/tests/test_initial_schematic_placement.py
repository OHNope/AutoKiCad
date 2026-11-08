from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256

pytestmark = pytest.mark.slow
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.sch.schematic_placement import (
    GRID,
    preflight_initial_symbol_layout,
    symbol_half_extents,
)
from kicad_auto_mcp.tools.schematic_authoring_tools import add_schematic_symbol, batch_add_schematic_symbols, preflight_batch_symbol_layout


def _item(reference: str, block_id: str, row: int, order: int,
          member_order: int, *, half_width: float = 7.62,
          half_height: float = 6.35) -> dict:
    return {
        "reference": reference,
        "half_width": half_width,
        "half_height": half_height,
        "placement_intent": {
            "block_id": block_id,
            "row": row,
            "order": order,
            "member_order": member_order,
            "flow": "left_to_right",
        },
    }


def test_initial_layout_compiles_semantic_order_to_deterministic_grid_positions() -> None:
    items = [
        _item("U1", "controller", 0, 1, 0),
        _item("J1", "usb", 0, 0, 0),
        _item("D1", "usb", 0, 0, 1, half_width=5.08),
        _item("U2", "sensor", 1, 0, 0),
    ]

    first = preflight_initial_symbol_layout(items)["layout"]
    second = preflight_initial_symbol_layout(list(reversed(items)))["layout"]

    assert first == second
    positions = {item["reference"]: item["position"] for item in first["placements"]}
    assert positions["J1"][0] < positions["D1"][0] < positions["U1"][0]
    assert positions["U2"][1] > positions["U1"][1]
    assert all(
        abs(coordinate / GRID - round(coordinate / GRID)) < 1e-6
        for position in positions.values()
        for coordinate in position
    )


def test_initial_layout_rejects_caller_authored_coordinates() -> None:
    item = _item("U1", "controller", 0, 0, 0)
    item["position"] = [140, 100]

    with pytest.raises(ValueError, match="caller-authored symbol coordinates are forbidden"):
        preflight_initial_symbol_layout([item])


def test_initial_layout_preflight_automatically_reflows_a_wide_semantic_row() -> None:
    items = [
        _item(f"U{index}", f"block-{index}", 0, index, 0,
              half_width=30.48, half_height=6.35)
        for index in range(6)
    ]

    report = preflight_initial_symbol_layout(items)

    assert report["success"] is True
    assert len(report["blocks"]) == 6
    assert len(report["rows"]) == 2
    assert report["reflow_applied"] is True
    assert all(row["height"] >= 12.7 for row in report["rows"])


def test_tall_block_expands_its_physical_row_without_coordinates() -> None:
    report = preflight_initial_symbol_layout([
        _item("U1", "rf", 0, 0, 0, half_height=40.64),
        _item("J1", "usb", 1, 0, 0, half_height=6.35),
    ])

    assert report["success"] is True
    assert report["out_of_bounds"] == []
    assert report["rows"][0]["height"] > 40.64
    first, second = report["layout"]["block_regions"]
    assert first["end"][1] < second["start"][1]
    assert all(abs(value / GRID - round(value / GRID)) < 1e-6
               for item in report["layout"]["placements"] for value in item["position"])


def test_incremental_layout_first_fits_a_blank_sheet_region_before_extending_below_blocks() -> None:
    report = preflight_initial_symbol_layout(
        [_item("U2", "can", 3, 0, 0, half_width=30.48, half_height=12.7)],
        existing_obstacles={
            "obstacles": [{"kind": "locked_left_side", "bbox": [12.7, 12.7, 170.18, 197.0]}],
            "block_regions": [{"block_id": "legacy", "bbox": [12.7, 12.7, 170.18, 197.0]}],
        },
    )

    region = _block_region(report, "can")
    assert report["success"] is True
    assert report["layout"]["incremental_placement_strategy"] == "first_fit_existing_sheet"
    assert region["start"][0] >= 170.18
    assert region["end"][1] <= 197.0


def _module_block(flow: str) -> list[dict]:
    """A module plus nine dependents: wider than A4 left-to-right, taller than A4 top-to-bottom."""
    items = [_item(f"P{index}", "stamp_p4", 0, 0, index, half_width=8.89, half_height=8.89)
             for index in range(10)]
    for item in items:
        item["placement_intent"]["flow"] = flow
    return items


@pytest.mark.parametrize("flow", ["left_to_right", "top_to_bottom"])
def test_auto_expand_chooses_a_larger_sheet_for_an_oversized_block(flow: str) -> None:
    report = preflight_initial_symbol_layout(_module_block(flow))

    assert report["success"] is True, report["out_of_bounds"]
    assert report["out_of_bounds"] == []
    assert report["layout"]["sheet_size"] in {"A3", "A2"}
    region = _block_region(report, "stamp_p4")
    bounds = report["layout"]["sheet_bounds"]
    assert region["end"][0] <= bounds[2] and region["end"][1] <= bounds[3]


def test_fixed_policy_reports_only_the_current_paper_and_honours_a_widened_file() -> None:
    fixed = preflight_initial_symbol_layout(_module_block("left_to_right"), sheet_size_policy="fixed")
    assert [issue["code"] for issue in fixed["out_of_bounds"]] == ["block_width_exceeded"]
    assert fixed["out_of_bounds"][0]["available_width"] == pytest.approx(284.48 - 12.7)

    widened = preflight_initial_symbol_layout(_module_block("left_to_right"), sheet_size_policy="fixed",
                                              existing_obstacles={"paper": "A3"})
    assert widened["success"] is True
    assert widened["layout"]["sheet_size"] == "A3"


def test_auto_expand_reaches_a0_before_reporting_capacity() -> None:
    items = [_item(f"U{index}", f"block-{index}", index, 0, 0, half_width=20.32, half_height=50.8)
             for index in range(8)]

    report = preflight_initial_symbol_layout(items)

    assert report["success"] is False
    capacity = [issue for issue in report["out_of_bounds"] if issue["code"] == "sheet_capacity_exceeded"]
    assert len(capacity) == 1 and capacity[0]["sheet_size"] == "A0"
    assert not any(issue["code"] == "block_width_exceeded" for issue in report["out_of_bounds"])


def test_symbol_extents_are_grid_quantized_and_rotate_orthogonally() -> None:
    info = {"pins": [
        {"x": -10.16, "y": 2.54, "length": 2.54},
        {"x": 7.62, "y": -5.08, "length": 2.54},
    ]}

    normal = symbol_half_extents(info, 0)
    rotated = symbol_half_extents(info, 90)

    assert rotated == (normal[1], normal[0])
    assert all(abs(value / GRID - round(value / GRID)) < 1e-6 for value in normal)


def test_symbol_tools_block_raw_physical_symbol_coordinates(tmp_path: Path) -> None:
    schematic = tmp_path / "raw-position.kicad_sch"
    create_schematic_file(schematic, "Raw position guard")

    with pytest.raises(ValueError, match="caller-authored final coordinates are forbidden"):
        add_schematic_symbol(str(schematic), "Device:R", "R1", [50.8, 50.8],
                             footprint="Resistor_SMD:R_0603_1608Metric", dry_run=True)


def test_batch_symbol_preflight_and_write_return_all_blocked_items(tmp_path: Path) -> None:
    schematic = tmp_path / "batch-preflight.kicad_sch"
    create_schematic_file(schematic, "Batch preflight")
    symbols = [
        {
            "reference": "R1", "lib_id": "Device:R", "position": [50.8, 50.8],
            "footprint": "Resistor_SMD:R_0603_1608Metric", "locked_exact_footprint": True,
            "placement_intent": {"block_id": "passives", "row": 0, "order": 0,
                                 "member_order": 0, "flow": "left_to_right"},
        },
        {
            "reference": "R1", "lib_id": "Unknown:Missing",
            "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "locked_exact_footprint": True,
            "placement_intent": {"block_id": "controller", "row": 0, "order": 1,
                                 "member_order": 0, "flow": "left_to_right"},
        },
    ]

    preflight = preflight_batch_symbol_layout(str(schematic), symbols)
    with pytest.raises(KicadAutoError) as rejected:
        batch_add_schematic_symbols(str(schematic), symbols, response_profile="full", dry_run=True)

    assert preflight["success"] is False
    assert "plan_id" not in preflight
    assert {item["code"] for item in preflight["blocked_items"]} >= {
        "caller_coordinates_forbidden", "symbol_resolution_failed",
        "duplicate_reference",
    }
    assert rejected.value.code in {"batch_preflight_failed", "invalid_batch_item"}
    assert {item["code"] for item in rejected.value.reason["blocked_items"]} >= {
        "caller_coordinates_forbidden", "symbol_resolution_failed",
        "duplicate_reference",
    }


def _physical(reference: str, lib_id: str, block_id: str, row: int, order: int,
              member_order: int = 0) -> dict:
    return {
        "reference": reference, "lib_id": lib_id,
        "footprint": "Resistor_SMD:R_0603_1608Metric", "locked_exact_footprint": True,
        "placement_intent": {"block_id": block_id, "row": row, "order": order,
                             "member_order": member_order, "flow": "left_to_right"},
    }


def _block_region(report: dict, block_id: str) -> dict:
    layout = report.get("layout", report)
    return next(item for item in layout["block_regions"] if item["block_id"] == block_id)


def test_batch_symbol_layout_is_whole_sheet_incremental_and_snapshot_bound(tmp_path: Path) -> None:
    schematic = tmp_path / "incremental-layout.kicad_sch"
    create_schematic_file(schematic, "Incremental layout")
    first_batch = [
        _physical("J1", "Device:R", "usb", 0, 0),
        _physical("U1", "Device:C", "power", 0, 1),
    ]
    first = batch_add_schematic_symbols(str(schematic), first_batch, response_profile="full",
                                        dry_run=False)
    assert first["success"] is True
    before = read_graph(schematic)
    first_symbols = {item["reference"]: (item["uuid"], item["position"], item["properties"])
                     for item in before["symbols"]}
    first_regions = first["outcome"]["detail"]["checks"]["initial_layout"]["block_regions"]

    second_batch = [
        _physical("U2", "Device:R", "mcu", 1, 0),
        _physical("SW1", "Device:R", "buttons", 1, 1),
        _physical("C1", "Device:C", "decoupling", 1, 2),
    ]
    dry = batch_add_schematic_symbols(str(schematic), second_batch, response_profile="full",
                                      dry_run=True)
    assert dry["success"] is True
    dry_layout = dry["outcome"]["detail"]["checks"]["initial_layout"]
    assert dry_layout["schema_version"] == "initial_schematic_layout.v2"
    assert dry_layout["input_snapshot_ref"] == file_sha256(schematic)
    # Positions are compiled by the backend and land on the schematic grid.
    assert all(abs(value / GRID - round(value / GRID)) < 1e-6
               for placement in dry_layout["placements"] for value in placement["position"])
    assert {item["kind"] for item in dry["batch_layout_report"]["existing_obstacles"]} >= {
        "symbol_body", "pin_endpoint", "field", "functional_block_region",
    }
    assert {item["block_id"] for item in dry["batch_layout_report"]["existing_block_regions"]} == {"usb", "power"}
    assert dry_layout["incremental_placement_strategy"] == "first_fit_existing_sheet"

    applied = batch_add_schematic_symbols(
        str(schematic), second_batch, expected_snapshot_ref=dry_layout["input_snapshot_ref"],
        response_profile="full", dry_run=False,
    )
    assert applied["success"] is True
    layout = applied["outcome"]["detail"]["checks"]["initial_layout"]
    assert layout == dry_layout
    assert layout["layout_plan_sha256"] == dry_layout["layout_plan_sha256"]
    second_regions = layout["block_regions"]
    for first_region in first_regions:
        for second_region in second_regions:
            assert (first_region["end"][0] <= second_region["start"][0] or
                    second_region["end"][0] <= first_region["start"][0] or
                    first_region["end"][1] <= second_region["start"][1] or
                    second_region["end"][1] <= first_region["start"][1])

    after = read_graph(schematic)
    assert {item["reference"]: (item["uuid"], item["position"], item["properties"])
            for item in after["symbols"] if item["reference"] in first_symbols} == first_symbols
    with pytest.raises(KicadAutoError) as stale:
        batch_add_schematic_symbols(
            str(schematic), [_physical("R99", "Device:R", "late", 2, 0)],
            expected_snapshot_ref=dry_layout["input_snapshot_ref"], dry_run=False)
    assert stale.value.code == "stale_snapshot"
    assert "R99" not in {item["reference"] for item in read_graph(schematic)["symbols"]}


def test_validated_symbol_batch_applies_by_plan_reference_exactly_once(tmp_path: Path) -> None:
    schematic = tmp_path / "plan-reference.kicad_sch"
    create_schematic_file(schematic, "Plan reference")
    symbols = [_physical("J1", "Device:R", "usb", 0, 0), _physical("U1", "Device:C", "power", 0, 1)]

    preflight = preflight_batch_symbol_layout(str(schematic), symbols)

    assert preflight["success"] is True
    assert preflight["operation_count"] == 2
    full = preflight_batch_symbol_layout(str(schematic), symbols, response_profile="full")
    assert len(full["layout_report"]["layout"]["placements"]) == 2
    assert full["plan_id"] == preflight["plan_id"]

    applied = batch_add_schematic_symbols(str(schematic), plan_id=preflight["plan_id"], dry_run=False,
                                          response_profile="full")

    assert applied["success"] is True and applied["changed"] is True
    assert applied["plan_id"] == preflight["plan_id"]
    assert applied["counts"]["operations"] == 2
    assert applied["checks"]["write_plan"]["layout_plan_sha256"]
    assert {item["reference"] for item in read_graph(schematic)["symbols"]} == {"J1", "U1"}

    with pytest.raises(KicadAutoError) as replayed:
        batch_add_schematic_symbols(str(schematic), plan_id=preflight["plan_id"], dry_run=False)
    assert replayed.value.code == "plan_stale"


def test_symbol_write_plan_is_refused_once_the_schematic_moves(tmp_path: Path) -> None:
    schematic = tmp_path / "stale-plan.kicad_sch"
    create_schematic_file(schematic, "Stale plan")
    dry = batch_add_schematic_symbols(
        str(schematic), [_physical("R1", "Device:R", "passives", 0, 0)], dry_run=True,
    )
    assert dry["success"] is True and dry["plan_id"]

    batch_add_schematic_symbols(
        str(schematic), [_physical("R2", "Device:R", "passives", 1, 0)], dry_run=False,
    )
    with pytest.raises(KicadAutoError) as stale:
        batch_add_schematic_symbols(str(schematic), plan_id=dry["plan_id"], dry_run=False)
    assert stale.value.code == "plan_stale"
    assert {item["reference"] for item in read_graph(schematic)["symbols"]} == {"R2"}


