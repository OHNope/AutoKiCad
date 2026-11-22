import pytest
from pathlib import Path

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.review import static_schematic_checks
from kicad_auto_mcp.sch.schematic import read_graph


def test_virtual_power_symbols_are_explicitly_footprint_exempt(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "virtual.kicad_sch"
    path.write_text("(kicad_sch (version 20250114))", encoding="utf-8")
    symbol_ref = {"kind": "symbol", "uuid": "power-uuid", "locator": {"reference": "#FLG01"}}
    graph = {
        "schematic_path": str(path),
        "symbols": [{"reference": "#FLG01", "lib_id": "power:PWR_FLAG", "footprint": "",
                     "position": [50.8, 50.8], "mcp_ref": symbol_ref}],
        "wires": [], "labels": [], "junctions": [], "no_connects": [], "rectangles": [],
    }
    monkeypatch.setattr("kicad_auto_mcp.sch.review.read_graph", lambda value: graph)
    monkeypatch.setattr("kicad_auto_mcp.sch.review.load", lambda value: ["kicad_sch", ["version", 20250114]])
    monkeypatch.setattr("kicad_auto_mcp.sch.review.list_pin_locations", lambda value: [])
    monkeypatch.setattr("kicad_auto_mcp.sch.review.library_index_status",
                        lambda kind, value: {"library_index_hash": kind})
    monkeypatch.setattr("kicad_auto_mcp.sch.review.resolve_effective_library_tables",
                        lambda value: {"tables": {"symbol": [], "footprint": []}})
    monkeypatch.setattr("kicad_auto_mcp.sch.review.symbol_info",
                        lambda *args, **kwargs: {"table_resolvable": True})
    monkeypatch.setattr("kicad_auto_mcp.sch.review.footprint_info",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("virtual footprint resolved")))
    monkeypatch.setattr("kicad_auto_mcp.sch.review.lint_schematic_presentation",
                        lambda value, graph=None: {"findings": []})
    monkeypatch.setattr("kicad_auto_mcp.sch.review.graph_connectivity_findings",
                        lambda value: {"success": True, "findings": [], "counts": {}})
    monkeypatch.setattr("kicad_auto_mcp.sch.review.schematic_format_version", lambda: 20250114)

    result = static_schematic_checks(path)

    assert not any(item["code"] in {"missing_footprint", "unresolved_footprint_link"}
                   for item in result["findings"])


@pytest.mark.kicad
def test_visual_rectangle_does_not_create_an_electrical_label_scope(tmp_path: Path) -> None:
    """Presentation frames may overlap unrelated labels without creating a fake net error."""
    path = tmp_path / "visual-frame.kicad_sch"
    create_schematic_file(path, "Visual frame")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }} for reference, position in (("R1", [50.8, 50.8]), ("R2", [76.2, 50.8]))], dry_run=False)
    pins = {(item["reference"], item["number"]): item["position"]
            for item in list_pin_locations(path)}
    apply_operations(path, [
        {"op": "add_label", "arguments": {"text": "USB_D+", "position": pins[("R1", "2")]}},
        {"op": "add_label", "arguments": {"text": "USB_D+", "position": pins[("R2", "1")]}},
        {"op": "add_rectangle", "arguments": {"start": [45.72, 45.72], "end": [81.28, 55.88]}},
    ], dry_run=False)

    result = static_schematic_checks(path)

    assert not any(item["code"] == "label_only_local_net" for item in result["findings"])


@pytest.mark.kicad
def test_repeated_labels_grouped_with_a_block_frame_are_a_blocking_error(tmp_path: Path) -> None:
    """Inside a grouped block, a repeated label is not a substitute for a wire."""
    path = tmp_path / "grouped-named-net.kicad_sch"
    create_schematic_file(path, "Grouped named net")
    apply_operations(path, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": reference, "position": position, "value": "10k",
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }} for reference, position in (("R1", [50.8, 50.8]), ("R2", [76.2, 50.8]))], dry_run=False)
    pins = {(item["reference"], item["number"]): item["position"]
            for item in list_pin_locations(path)}
    apply_operations(path, [
        {"op": "add_label", "arguments": {"text": "VALID_NET", "position": pins[("R1", "2")]}},
        {"op": "add_label", "arguments": {"text": "VALID_NET", "position": pins[("R2", "1")]}},
        {"op": "add_rectangle", "arguments": {"start": [45.72, 45.72], "end": [81.28, 55.88]}},
    ], dry_run=False)
    graph = read_graph(path)
    labels = [item["uuid"] for item in graph["labels"]]
    frame = graph["rectangles"][0]["uuid"]
    apply_operations(path, [{"op": "add_group", "arguments": {
        "name": "block.named_net", "members": [*labels, frame],
    }}], dry_run=False)

    result = static_schematic_checks(path)

    finding, = [item for item in result["findings"] if item["code"] == "label_only_local_net"]
    assert not finding["blocking"] and finding["severity"] == "warning"
    assert finding["text"] == "VALID_NET" and finding["remediation"] == "join_block_local_labels"
