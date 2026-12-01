from pathlib import Path
from uuid import UUID

import pytest

from kicad_auto_mcp.core.schematic_files import schematic_snapshot_sha256
from kicad_auto_mcp.sch import review
from kicad_auto_mcp.sch.connectivity import marked_no_connect_pins
from kicad_auto_mcp.sch.review import map_erc_objects
from kicad_auto_mcp.sch.review_slices import review_evidence_slice, review_evidence_slices
from kicad_auto_mcp.tools.read_tools import (
    get_schematic_pin_locations, read_schematic_components, read_schematic_graph,
)


def uid(number: int) -> str:
    return str(UUID(int=number))


def sheet(name: str, file: str, number: int) -> str:
    return f'''(sheet (uuid "{uid(number)}") (at 10.16 10.16) (size 12.7 12.7)
        (property "Sheetname" "{name}") (property "Sheetfile" "{file}")
        (pin "SENSE" input (at 10.16 15.24 0) (uuid "{uid(30 + number)}"))
        (pin "CH{{LINES}}" input (at 10.16 12.7 0) (uuid "{uid(10 + number)}")))'''


def test_reused_sheet_keeps_its_annotation_buses_and_local_geometry(tmp_path: Path, monkeypatch):
    project = tmp_path / "device.kicad_sch"
    child = tmp_path / "sheets" / "channel.kicad_sch"
    child.parent.mkdir()
    project.write_text(f'''(kicad_sch (uuid "{uid(1)}")
        (bus_alias "LINES" (members "D[1..0]" "~{{EN}}" "EN" "~{{BE[0..1]}}"))
        (label "ROOT_NET" (at 7.62 15.24 0) (uuid "{uid(40)}"))
        (wire (pts (xy 7.62 15.24) (xy 10.16 15.24)) (uuid "{uid(41)}"))
        (no_connect (at 25.4 25.4) (uuid "{uid(21)}"))
        {sheet("Left", "sheets/channel.kicad_sch", 2)}
        {sheet("Right", "sheets/channel.kicad_sch", 3)})''')
    left, right = "/" + uid(2), "/" + uid(3)
    child.write_text(f'''(kicad_sch (uuid "{uid(4)}")
        (lib_symbols (symbol "Test:Probe"
            (symbol "Probe_1_1" (pin passive line (at 0 0 0) (length 2.54) (name "IN") (number "1")))
            (symbol "Probe_2_1" (pin passive line (at 0 0 0) (length 2.54) (name "OUT") (number "2")))))
        (symbol (lib_id "Test:Probe") (at 25.4 25.4 0) (unit 1) (uuid "{uid(5)}")
            (property "Reference" "U?") (property "Value" "Probe")
            (instances (project "device"
                (path "/{uid(1)}{left}" (reference "U1") (unit 1))
                (path "/{uid(1)}{right}" (reference "U2") (unit 2)))))
        (hierarchical_label "SENSE" (at 25.4 25.4 0) (uuid "{uid(42)}"))
        (hierarchical_label "CH{{LINES}}" (at 22.86 17.78 0) (uuid "{uid(6)}"))
        (bus (pts (xy 22.86 17.78) (xy 22.86 22.86)) (uuid "{uid(7)}"))
        (bus_entry (at 25.4 25.4) (size -2.54 -2.54) (uuid "{uid(8)}"))
        (wire (pts (xy 25.4 25.4) (xy 30.48 25.4)) (uuid "{uid(9)}"))
        (label "CH.D0" (at 30.48 25.4 0) (uuid "{uid(20)}")))''')

    graph = read_schematic_graph(str(project), response_profile="full")
    assert {(s["name_path"], s["sheet_path"]) for s in graph["sheet_instances"]} == {
        ("/", "/"), ("/Left", left), ("/Right", right)}
    assert [(s["reference"], s["sheet_path"]) for s in read_schematic_components(str(project))["components"]] == [
        ("U1", left), ("U2", right)]
    pins = get_schematic_pin_locations(str(project), response_profile="full")["pins"]
    assert {(p["reference"], p["number"], p["mcp_ref"]["sheet_path"]) for p in pins} == {
        ("U1", "1", left), ("U2", "2", right)}
    assert marked_no_connect_pins(graph, pins) == set()
    port, = [pin for pin in graph["sheet_pins"] if pin["child_sheet_path"] == left and pin["name"] == "CH{LINES}"]
    assert port["bus_members"] == ["CH.D0", "CH.D1", "CH.~{EN}", "CH.EN", "CH.~{BE0}", "CH.~{BE1}"]
    assert port["hierarchical_label_uuids"] == [uid(6)]
    bus, = [segment for segment in graph["buses"] if segment["sheet_path"] == right]
    assert bus["declaration_uuids"] == [uid(6)]
    entry, = [row for row in graph["bus_entries"] if row["sheet_path"] == right]
    assert entry["bus_uuids"] == [uid(7)] and entry["wire_uuids"] == [uid(9)]

    # Isolate drawing checks from the installed library index and the native ERC executable.
    monkeypatch.setattr(review, "schematic_format_version", lambda: 0)
    monkeypatch.setattr(review, "resolve_effective_library_tables", lambda path: {"tables": {"symbol": [], "footprint": []}})
    monkeypatch.setattr(review, "library_index_status", lambda *args: {"library_index_hash": None})
    monkeypatch.setattr(review, "symbol_info", lambda *args, **kwargs: {"table_resolvable": True})
    static = review.static_schematic_checks(project, netlist={"success": True, "topology": {"nets": []}})
    assert not {"orphan_wire_endpoint", "floating_label", "multiple_net_names", "no_connect_collision"} & static["counts"].keys()

    erc = {"report": {"sheets": [{"path": "/Right/", "uuid_path": f"/{uid(1)}{right}", "violations": [
        {"type": "test", "items": [{"uuid": uid(6)}, {"uuid": uid(5), "description": "Symbol U1"}]}]}]}}
    mapped = map_erc_objects(project, erc)
    violation, = mapped["violations"]
    assert [ref["sheet_path"] for ref in violation["object_refs"]] == [right, left]
    assert not violation["ambiguous_target"]
    evidence = {"snapshot": {"sha256": graph["snapshot_ref"]}, "graph": graph, "pins": {"pins": pins},
                "mapped_erc": mapped}
    scoped = review_evidence_slice(evidence, references=["U1"], object_kinds=["wires"])
    assert [wire["sheet_path"] for wire in scoped["items"]["wires"]] == [left]
    batch = review_evidence_slices(evidence, [{"scope": {"kind": "sheet", "value": "/Right"},
                                              "object_kinds": ["pins"]}])
    scoped, = batch["slices"]
    assert [pin["reference"] for pin in scoped["items"]["pins"]] == ["U2"]

    child.write_text(child.read_text().replace("(lib_symbols", '(bus_alias "LINES" (members "OTHER")) (lib_symbols'))
    refreshed = read_schematic_graph(str(project), response_profile="full")
    assert {row["unresolved_bus_alias"] for row in refreshed["sheet_pins"] if row["name"] == "CH{LINES}"} == {"LINES"}
    assert refreshed["file_sha256"] == graph["file_sha256"]
    assert refreshed["snapshot_ref"] == schematic_snapshot_sha256(project) != graph["snapshot_ref"]


@pytest.mark.parametrize(("target", "reason"), [("missing.kicad_sch", "sheet_file_missing"),
                                                 ("root.kicad_sch", "recursive_sheet")])
def test_unreadable_sheet_is_not_a_partial_project(tmp_path: Path, target: str, reason: str):
    root = tmp_path / "root.kicad_sch"
    root.write_text(f'(kicad_sch (uuid "{uid(1)}") {sheet("Channel", target, 2)})')
    result = read_schematic_graph(str(root), response_profile="full")
    assert not result["success"] and result["error_code"] == reason
