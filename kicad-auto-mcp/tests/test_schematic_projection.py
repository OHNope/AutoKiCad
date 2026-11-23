from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from kicad_auto_mcp.core.cli import generate_netlist
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.hash_utils import file_sha256, sha256_ref
from kicad_auto_mcp.core.sexpr_lite import child, children, dumps, loads
from kicad_auto_mcp.tools.read_tools import _schematic_at_git_ref, diff_schematic_files
from kicad_auto_mcp.pcb.pcb_sch_review_gate import inspect_sch_review_gate
from kicad_auto_mcp.pcb.pcb_semantic_inputs import (
    derive_object_binding_receipt,
    _only_adds_symbols, handoff_circuit_status, inspect_semantic_analysis_handoff,
)
from kicad_auto_mcp.sch.review import static_schematic_checks
from kicad_auto_mcp.sch.schematic import read_graph
from kicad_auto_mcp.tools.schematic_label_tools import apply_atomic_schematic_patch
from kicad_auto_mcp.sch.component_roles import component_facts
from kicad_auto_mcp.sch.schematic_projection import (
    PROJECTION_FILE, diff_schematic_projections, project_netlist, projection_bytes,
    schematic_projection,
)
from kicad_auto_mcp.tools.workflow_tools import (
    rebind_semantic_handoff, validate_existing_semantic_handoff,
)


pytestmark = pytest.mark.kicad

FIXTURE = Path(__file__).parent / "fixtures" / "native_kicad10.kicad_sch"
LABEL = '(label "VIN"\n\t\t(at 50.8 41.91 0)'
C1_WIRE = "(xy 76.2 41.91) (xy 76.2 46.99)"
R1_FIRST_PIN = '\t\t(pin "1"\n\t\t\t(uuid "e3783a8a'
# No-connect markers on the two floating pins make the fixture ERC- and static-clean.
NO_CONNECTS = ('\t(no_connect\n\t\t(at 76.2 54.61)\n\t\t(uuid "11111111-1111-4111-8111-111111111111")\n'
               '\t)\n\t(no_connect\n\t\t(at 50.8 54.61)\n'
               '\t\t(uuid "22222222-2222-4222-8222-222222222222")\n\t)\n')
MPN_FIELD = ('\t\t(property "MPN" "RC0603FR-0710KL"\n\t\t\t(at 50.8 50.8 0)\n\t\t\t(hide yes)\n'
             '\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1.27 1.27)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n')


def _edit(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1
    return text.replace(old, new)


def test_projection_compares_part_fields_no_code_names(tmp_path: Path) -> None:
    """Default-include: an MPN field nobody listed must still make the parts layer differ."""
    schematic = tmp_path / "board.kicad_sch"
    base = FIXTURE.read_text(encoding="utf-8")
    schematic.write_text(base, encoding="utf-8")
    before = schematic_projection(schematic)
    toggle = base.replace("(in_bom yes)", "(in_bom no)").replace("(in_pos_files yes)", "(in_pos_files no)")
    schematic.write_text(toggle, encoding="utf-8")
    assembly = schematic_projection(schematic)
    diff = diff_schematic_projections(before, assembly, "semantic_handoff")
    assert diff["fresh"] and any("in_bom" in fields for fields in diff["unread_changes"].values())
    assert assembly["fingerprints"]["electrical"] == before["fingerprints"]["electrical"]
    schematic.write_text(_edit(base, R1_FIRST_PIN, MPN_FIELD + R1_FIRST_PIN), encoding="utf-8")
    diff = diff_schematic_projections(before, schematic_projection(schematic), "semantic_handoff")

    assert not diff["fresh"]
    assert [layer for layer in diff["changed_layers"] if layer != "presentation"] == ["parts"]
    [change] = diff["parts"]["changed"]["items"]
    assert change["reference"] == "R1"
    assert change["fields"]["field:MPN"] == [None, "RC0603FR-0710KL"]


def _grouped(*members: str) -> dict:
    body = " ".join(f'(member (uuid "{uuid}"))' for uuid in members)
    raw = f'(export (version "E") (groups (group (name "") (uuid "g1") (members {body}))))'
    return project_netlist(raw, {"wires": [], "labels": [], "symbols": []}, [])


def test_group_member_order_is_not_a_circuit_change() -> None:
    """kicad-cli writes a group's members in an order that changes between exports."""
    def presentation(*members: str) -> str:
        return _grouped(*members)["fingerprints"]["presentation"]

    assert presentation("a", "b", "c") == presentation("c", "a", "b")
    assert presentation("a", "b") != presentation("a", "b", "c")


def test_group_membership_is_presentation_not_circuit() -> None:
    """Presentation frames each semantic block in a group after the analysis; that must rebind."""
    diff = diff_schematic_projections(_grouped("a", "b"), _grouped("a", "b", "c"), "semantic_handoff")

    assert diff["fresh"]
    assert diff["changed_layers"] == ["presentation"]
    assert diff["presentation"]["groups"] == {"added": 1, "removed": 1}


def _published_review(project: Path, schematic: Path) -> Path:
    """A passing review published with its projection, as review_bundle.py writes it."""
    schematic.with_suffix(".kicad_pro").write_text(json.dumps({
        "meta": {"filename": schematic.with_suffix(".kicad_pro").name, "version": 1},
    }), encoding="utf-8")
    # KiCad 11 ERC checks configured library links.  Supply independent project libraries
    # matching the embedded symbols, including the mechanical symbols used after review.
    embedded = child(loads(schematic.read_text(encoding="utf-8")), "lib_symbols")
    mechanical = loads("(lib_symbols " + MOUNTING_HOLE_LIB + ")")
    libraries = {"Device": [], "Mechanical": []}
    for symbol in [*children(embedded, "symbol"), *children(mechanical, "symbol")]:
        prefix, name = symbol[1].split(":", 1)
        symbol[1] = name
        libraries[prefix].append(dumps(symbol))
    for prefix, symbols in libraries.items():
        (project / f"{prefix}.kicad_sym").write_text(
            '(kicad_symbol_lib (version 20231120) (generator "test")\n' +
            "\n".join(symbols) + ")\n", encoding="utf-8")
    (project / "sym-lib-table").write_text(
        '(sym_lib_table ' + ' '.join(
            f'(lib (name "{name}") (type "KiCad") (uri "${{KIPRJMOD}}/{name}.kicad_sym") '
            '(options "") (descr ""))' for name in libraries) + ')', encoding="utf-8")
    footprints = {"Resistor_SMD": "R_0603_1608Metric",
                  "Capacitor_SMD": "C_0603_1608Metric",
                  "MountingHole": "MountingHole_3.2mm_M3"}
    for library, name in footprints.items():
        folder = project / f"{library}.pretty"
        folder.mkdir()
        pads = ('(pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) '
                '(drill 3.2) (layers "*.Cu" "*.Mask"))' if library == "MountingHole" else
                '(pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")) '
                '(pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))')
        (folder / f"{name}.kicad_mod").write_text(
            f'(footprint "{name}" (version 20240108) (generator "test") (layer "F.Cu") {pads})\n',
            encoding="utf-8")
    (project / "fp-lib-table").write_text(
        '(fp_lib_table ' + ' '.join(
            f'(lib (name "{name}") (type "KiCad") (uri "${{KIPRJMOD}}/{name}.pretty") '
            '(options "") (descr ""))' for name in footprints) + ')', encoding="utf-8")
    review_dir = project / ".kicad-auto" / "reviews" / "review-test"
    review_dir.mkdir(parents=True)
    data = projection_bytes(schematic_projection(schematic))
    (review_dir / PROJECTION_FILE).write_bytes(data)
    review = review_dir / "sch_review.json"
    review.write_text(json.dumps({
        "schema_version": "sch_review.v1",
        "project": {"review_id": "review-test", "schematic_path": str(schematic)},
        "gate_result": {"status": "pass", "sch2pcb_allowed": True, "required_check_coverage": 1.0,
                        "input_hashes": {"schematic": file_sha256(schematic),
                                         "schematic_projection": sha256_ref(data)}},
        "review_items": [],
    }), encoding="utf-8")
    return review


@pytest.mark.slow
def test_sch_review_gate_admits_presentation_edits_and_names_circuit_changes(
        tmp_path: Path) -> None:
    base = _edit(FIXTURE.read_text(encoding="utf-8"), '\t(label "VIN"', NO_CONNECTS + '\t(label "VIN"')
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text(base, encoding="utf-8")
    review = _published_review(tmp_path, schematic)

    schematic.write_text(_edit(base, LABEL, '(label "VIN"\n\t\t(at 63.5 41.91 0)'),
                         encoding="utf-8")
    moved = inspect_sch_review_gate(schematic, review)
    assert moved["ok"], moved
    assert moved["equivalence"]["basis"] == "field_projection"
    assert moved["equivalence"]["presentation"]["labels"]["changed"]["items"] == ["VIN"]

    # Same circuit, but the label left the grid: the re-run static check must catch it.
    schematic.write_text(_edit(base, LABEL, '(label "VIN"\n\t\t(at 63 41.91 0)'),
                         encoding="utf-8")
    off_grid = inspect_sch_review_gate(schematic, review)
    assert not off_grid["ok"]
    assert off_grid["equivalence"]["recheck_failures"] == {"static": ["off_grid_object"]}

    schematic.write_text(_edit(base, C1_WIRE, "(xy 76.2 41.91) (xy 76.2 45.72)"),
                         encoding="utf-8")
    rewired = inspect_sch_review_gate(schematic, review)
    assert not rewired["ok"]
    assert "connectivity" in rewired["reason"]
    changed = rewired["equivalence"]["diff"]["connectivity"]["nets_changed"]["items"]
    assert changed[0]["pins_removed"] == ["C1.1"]


def test_mpn_swap_after_analysis_needs_reanalysis_not_rebind(tmp_path: Path) -> None:
    """An MPN swap used to rebind and carry the old datasheet evidence forward."""
    schematic = tmp_path / "board.kicad_sch"
    base = FIXTURE.read_text(encoding="utf-8")
    schematic.write_text(base, encoding="utf-8")
    bundle = tmp_path / ".kicad-auto" / "design-data" / "semantics" / "sem-1"
    bundle.mkdir(parents=True)
    data = projection_bytes(schematic_projection(schematic))
    (bundle / PROJECTION_FILE).write_bytes(data)
    refs = bundle / "object_refs.json"
    refs.write_text(json.dumps({
        "schema_version": "semantic_object_refs.v1", "analysis_id": "sem-1", "items": [
            {"object_ref_id": "object.r1", "uuid": "f5f19ea3-d921-4d69-9a57-4f507f4137b9",
             "reference": "R1"}]}), encoding="utf-8")
    handoff = bundle / "handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1", "analysis_id": "sem-1",
        "state": "ready",
        "project": {"schematic_path": schematic.name, "schematic_sha256": file_sha256(schematic),
                    "schematic_projection_sha256": sha256_ref(data)},
        "artifacts": [{"kind": "object_refs", "path": refs.name, "sha256": file_sha256(refs),
                       "schema_version": "semantic_object_refs.v1"}],
    }), encoding="utf-8")

    schematic.write_text(_edit(base, R1_FIRST_PIN, MPN_FIELD + R1_FIRST_PIN), encoding="utf-8")
    result = validate_existing_semantic_handoff(str(schematic), str(handoff))

    assert result["classification"] == "reanalysis_needed"
    assert result["affected_object_refs"] == ["object.r1"]
    refused = rebind_semantic_handoff(str(handoff), str(schematic), str(refs))
    assert not refused["success"] and "reanalysis_needed" in refused["message"]


MOUNTING_HOLE_LIB = (
    '\t\t(symbol "Mechanical:MountingHole"\n'
    '\t\t\t(pin_names\n'
    '\t\t\t\t(offset 1.016)\n'
    '\t\t\t)\n'
    '\t\t\t(exclude_from_sim no)\n'
    '\t\t\t(in_bom no)\n'
    '\t\t\t(on_board yes)\n'
    '\t\t\t(in_pos_files yes)\n'
    '\t\t\t(duplicate_pin_numbers_are_jumpers no)\n'
    '\t\t\t(property "Reference" "H"\n'
    '\t\t\t\t(at 0 5.08 0)\n'
    '\t\t\t\t(show_name no)\n'
    '\t\t\t\t(do_not_autoplace no)\n'
    '\t\t\t\t(effects\n'
    '\t\t\t\t\t(font\n'
    '\t\t\t\t\t\t(size 1.27 1.27)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(property "Value" "MountingHole"\n'
    '\t\t\t\t(at 0 3.175 0)\n'
    '\t\t\t\t(show_name no)\n'
    '\t\t\t\t(do_not_autoplace no)\n'
    '\t\t\t\t(effects\n'
    '\t\t\t\t\t(font\n'
    '\t\t\t\t\t\t(size 1.27 1.27)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(property "Footprint" ""\n'
    '\t\t\t\t(at 0 0 0)\n'
    '\t\t\t\t(show_name no)\n'
    '\t\t\t\t(do_not_autoplace no)\n'
    '\t\t\t\t(hide yes)\n'
    '\t\t\t\t(effects\n'
    '\t\t\t\t\t(font\n'
    '\t\t\t\t\t\t(size 1.27 1.27)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(property "Datasheet" ""\n'
    '\t\t\t\t(at 0 0 0)\n'
    '\t\t\t\t(show_name no)\n'
    '\t\t\t\t(do_not_autoplace no)\n'
    '\t\t\t\t(hide yes)\n'
    '\t\t\t\t(effects\n'
    '\t\t\t\t\t(font\n'
    '\t\t\t\t\t\t(size 1.27 1.27)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(property "Description" "Mounting Hole without connection"\n'
    '\t\t\t\t(at 0 0 0)\n'
    '\t\t\t\t(show_name no)\n'
    '\t\t\t\t(do_not_autoplace no)\n'
    '\t\t\t\t(hide yes)\n'
    '\t\t\t\t(effects\n'
    '\t\t\t\t\t(font\n'
    '\t\t\t\t\t\t(size 1.27 1.27)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(property "ki_keywords" "mounting hole"\n'
    '\t\t\t\t(at 0 0 0)\n'
    '\t\t\t\t(show_name no)\n'
    '\t\t\t\t(do_not_autoplace no)\n'
    '\t\t\t\t(hide yes)\n'
    '\t\t\t\t(effects\n'
    '\t\t\t\t\t(font\n'
    '\t\t\t\t\t\t(size 1.27 1.27)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(property "ki_fp_filters" "MountingHole*"\n'
    '\t\t\t\t(at 0 0 0)\n'
    '\t\t\t\t(show_name no)\n'
    '\t\t\t\t(do_not_autoplace no)\n'
    '\t\t\t\t(hide yes)\n'
    '\t\t\t\t(effects\n'
    '\t\t\t\t\t(font\n'
    '\t\t\t\t\t\t(size 1.27 1.27)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(symbol "MountingHole_0_1"\n'
    '\t\t\t\t(circle\n'
    '\t\t\t\t\t(center 0 0)\n'
    '\t\t\t\t\t(radius 1.27)\n'
    '\t\t\t\t\t(stroke\n'
    '\t\t\t\t\t\t(width 1.27)\n'
    '\t\t\t\t\t\t(type default)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t\t(fill\n'
    '\t\t\t\t\t\t(type none)\n'
    '\t\t\t\t\t)\n'
    '\t\t\t\t)\n'
    '\t\t\t)\n'
    '\t\t\t(embedded_fonts no)\n'
    '\t\t)\n'
)


def _mounting_hole(reference: str, x: float, uuid: str) -> str:
    return (f'\t(symbol (lib_id "Mechanical:MountingHole") (at {x} 76.2 0) (unit 1)\n'
            '\t\t(exclude_from_sim no) (in_bom no) (on_board yes) (dnp no)\n'
            f'\t\t(uuid "{uuid}")\n'
            f'\t\t(property "Reference" "{reference}" (at {x} 71.12 0)\n'
            '\t\t\t(effects (font (size 1.27 1.27))))\n'
            f'\t\t(property "Value" "MountingHole" (at {x} 73.025 0)\n'
            '\t\t\t(effects (font (size 1.27 1.27))))\n'
            f'\t\t(property "Footprint" "MountingHole:MountingHole_3.2mm_M3" (at {x} 76.2 0)\n'
            '\t\t\t(hide yes) (effects (font (size 1.27 1.27))))\n'
            '\t\t(instances)\n\t)\n')


def _with_mounting_holes(base: str, *holes: str) -> str:
    text = _edit(base, "\t(lib_symbols\n", "\t(lib_symbols\n" + MOUNTING_HOLE_LIB)
    return _edit(text, "\t(sheet_instances", "".join(holes) + "\t(sheet_instances")


@pytest.mark.slow
def test_pinless_mounting_holes_are_mechanical_additions_not_a_circuit_change(
        tmp_path: Path) -> None:
    """Adding net-less mounting holes keeps the reviewed circuit; anything electrical does not."""
    base = _edit(FIXTURE.read_text(encoding="utf-8"), '\t(label "VIN"', NO_CONNECTS + '\t(label "VIN"')
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text(base, encoding="utf-8")
    review = _published_review(tmp_path, schematic)
    before = schematic_projection(schematic)
    holes = (_mounting_hole("H1", 101.6, "33333333-3333-4333-8333-333333333333"),
             _mounting_hole("H2", 111.76, "44444444-4444-4444-8444-444444444444"))

    schematic.write_text(_with_mounting_holes(base, *holes), encoding="utf-8")
    diff = diff_schematic_projections(before, schematic_projection(schematic), "semantic_handoff")
    assert not diff["fresh"]
    assert diff["mechanical_additions"]["references"] == ["H1", "H2"]
    assert _only_adds_symbols(diff, ["H1", "H2"])
    gate = inspect_sch_review_gate(schematic, review)
    assert gate["ok"], gate
    assert gate["equivalence"]["basis"] == "mechanical_additions"
    assert gate["equivalence"]["mechanical_additions"] == ["H1", "H2"]

    # A hole moved together with a label is more than the added symbols: a receipt must rebind.
    moved = _edit(_with_mounting_holes(base, *holes), LABEL, '(label "VIN"\n\t\t(at 63.5 41.91 0)')
    schematic.write_text(moved, encoding="utf-8")
    assert not _only_adds_symbols(
        diff_schematic_projections(before, schematic_projection(schematic), "semantic_handoff"), ["H1", "H2"])

    # Holes plus a changed part field are a circuit change.
    schematic.write_text(_edit(_with_mounting_holes(base, *holes), R1_FIRST_PIN,
                               MPN_FIELD + R1_FIRST_PIN), encoding="utf-8")
    changed = inspect_sch_review_gate(schematic, review)
    assert not changed["ok"]
    assert "mechanical_additions" not in changed["equivalence"]["diff"]


def test_existing_pinless_footprint_and_value_revision_needs_rebind(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    hole = _mounting_hole("H1", 101.6, "33333333-3333-4333-8333-333333333333")
    base = FIXTURE.read_text(encoding="utf-8")
    schematic.write_text(_with_mounting_holes(base, hole), encoding="utf-8")
    handoff = _full_handoff(tmp_path, schematic)
    before = schematic_projection(schematic)
    revised = hole.replace('"Value" "MountingHole"', '"Value" "4mm"').replace(
        'MountingHole_3.2mm_M3', 'MountingHole_4mm')
    schematic.write_text(_with_mounting_holes(base, revised), encoding="utf-8")
    verdict = validate_existing_semantic_handoff(str(schematic), str(handoff))
    assert verdict["classification"] == "rebind_needed", verdict
    assert verdict["mechanical_revisions"] == {"H1": {
        "Value": ["MountingHole", "4mm"],
        "Footprint": ["MountingHole:MountingHole_3.2mm_M3", "MountingHole:MountingHole_4mm"]}}
    schematic.write_text(_with_mounting_holes(base.replace("R_0603_1608Metric", "R_0402_1005Metric"),
                                              revised), encoding="utf-8")
    mixed = diff_schematic_projections(before, schematic_projection(schematic), "semantic_handoff")
    assert "mechanical_revisions" not in mixed
    pinned = next(key for key, ref in before["references"].items() if ref == "R1")
    assert "Footprint" in mixed["read_changes"][pinned]


def test_added_part_with_pins_is_not_mechanical() -> None:
    """A part with a pin joins a net node in the export, so it can never pass as mechanical."""
    def projection(comp: str = "", libpart: str = "", net: str = "") -> dict:
        raw = ('(export (version "E") (components (comp (ref "R1") (value "10k") '
               '(libsource (lib "Device") (part "R")) (tstamps "a"))' + comp + ')'
               ' (libparts (libpart (lib "Device") (part "R") (pins (pin (num "1"))))'
               + libpart + ')'
               ' (nets (net (code "1") (name "N1") (node (ref "R1") (pin "1")))' + net + '))')
        return project_netlist(raw, {"wires": [], "labels": [], "symbols": []}, [])

    def hole(part: str) -> str:
        return (f'(comp (ref "H1") (value "MountingHole") (libsource (lib "Mechanical") '
                f'(part "{part}")) (tstamps "h"))')

    base = projection()
    pinless = projection(hole("MountingHole"),
                         '(libpart (lib "Mechanical") (part "MountingHole"))')
    padded = projection(hole("MountingHole_Pad"),
                        '(libpart (lib "Mechanical") (part "MountingHole_Pad") '
                        '(pins (pin (num "1"))))',
                        ' (net (code "2") (name "unconnected-(H1-Pad1)") '
                        '(node (ref "H1") (pin "1")))')

    assert diff_schematic_projections(base, pinless, "semantic_handoff")["mechanical_additions"]["references"] == ["H1"]
    assert "mechanical_additions" not in diff_schematic_projections(base, padded, "semantic_handoff")


OFF_GRID_FRAME = ('\t(rectangle\n\t\t(start 190.5 52.578)\n\t\t(end 272.542 100.838)\n'
                  '\t\t(stroke\n\t\t\t(width 0)\n\t\t\t(type default)\n\t\t)\n'
                  '\t\t(fill\n\t\t\t(type none)\n\t\t)\n'
                  '\t\t(uuid "33333333-3333-4333-8333-333333333333")\n\t)\n')
R1_UUID = "f5f19ea3-d921-4d69-9a57-4f507f4137b9"


def _full_handoff(root: Path, schematic: Path, *, projection: bool = True) -> Path:
    """A handoff that passes the full inspector, bound to ``schematic`` as it is now."""
    from test_pcb_generation import semantic_handoff

    handoff = semantic_handoff(root, schematic)
    refs = handoff.parent / "object_refs.json"
    refs.write_text(json.dumps({"schema_version": "semantic_object_refs.v1", "analysis_id": "sem-test",
                                "items": [{"object_ref_id": "object.R1", "uuid": R1_UUID,
                                           "reference": "R1"}]}), encoding="utf-8")
    document = json.loads(handoff.read_text(encoding="utf-8"))
    for artifact in document["artifacts"]:
        if artifact["kind"] == "object_refs":
            artifact["sha256"] = file_sha256(refs)
    project = document["project"]
    project.pop("schematic_projection_sha256")
    if projection:
        data = projection_bytes(schematic_projection(schematic))
        (handoff.parent / PROJECTION_FILE).write_bytes(data)
        project["schematic_projection_sha256"] = sha256_ref(data)
    else:
        project["topology_fingerprint"] = generate_netlist(schematic)["topology_fingerprint"]
    handoff.write_text(json.dumps(document), encoding="utf-8")
    return handoff


def test_off_grid_frame_is_presentation_and_its_snap_keeps_the_handoff_fresh(
        tmp_path: Path) -> None:
    """2026-10-15 nose-camera run: an off-grid block frame blocked sch-review, could not be
    snapped through MCP, and the snap then forced bind-final, rebind and a new review."""
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text(_edit(FIXTURE.read_text(encoding="utf-8"), "\t(sheet_instances",
                               NO_CONNECTS + OFF_GRID_FRAME + "\t(sheet_instances"),
                         encoding="utf-8")
    handoff = _full_handoff(tmp_path, schematic)

    findings = [item for item in static_schematic_checks(schematic)["findings"]
                if item["code"].startswith("off_grid")]
    assert [(item["code"], item["blocking"]) for item in findings] == [("off_grid_graphic", False)]

    snapped = apply_atomic_schematic_patch(
        str(schematic), [{"op": "set_graphic_geometry", "target": {"alias": "rectangle:1"},
                          "arguments": {"snap_to_grid": True}}],
        expected_snapshot_ref=file_sha256(schematic), request_id="snap-frame", dry_run=False)
    assert snapped["success"] is True and snapped["applied"] is True, snapped
    [frame] = read_graph(schematic)["rectangles"]
    assert (frame["start"], frame["end"]) == ([190.5, 52.07], [273.05, 100.33])
    assert not [item for item in static_schematic_checks(schematic)["findings"]
                if item["code"].startswith("off_grid")]

    result = validate_existing_semantic_handoff(str(schematic), str(handoff))
    assert result["classification"] == "fresh", result
    assert result["freshness_basis"] == "field_projection"
    inspected = inspect_semantic_analysis_handoff(schematic, handoff)
    assert inspected["freshness_basis"] == "field_projection"
    # R1 from object_refs plus C1 and R1 from their component role records.
    assert inspected["derived_object_binding_count"] == 2
    assert inspected["final_object_binding_receipt"] is None

    # Publication binds the final bytes itself: no rebind, no bind-final.
    receipt = derive_object_binding_receipt(schematic, handoff)
    assert receipt["schematic_sha256"] == file_sha256(schematic)
    assert receipt["semantic_handoff_sha256"] == file_sha256(handoff)
    assert len(receipt["bindings"]) == 2


def test_unknown_patch_op_names_the_supported_ones(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(ValueError, match="supported operations: .*set_graphic_geometry"):
        apply_operations(schematic, [{"op": "update_rectangle"}])


def test_handoff_without_a_projection_needs_reanalysis_even_on_its_bytes(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    legacy = _full_handoff(tmp_path, schematic, projection=False)

    same = validate_existing_semantic_handoff(str(schematic), str(legacy))
    assert same["classification"] == "reanalysis_needed", same
    assert not rebind_semantic_handoff(str(legacy), str(schematic))["success"]


def test_a_handoff_path_that_does_not_exist_is_a_coded_input_error(tmp_path: Path) -> None:
    # rec12: a missing file read as internal_error / "corrupt", i.e. a defect, not a wrong path.
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    verdict = validate_existing_semantic_handoff(str(schematic), str(tmp_path / "none.json"))
    assert (verdict["error_code"], verdict["classification"]) == ("semantic_handoff_missing",
                                                                  "missing")


def _commit_all(directory: Path) -> None:
    git = ["git", "-C", str(directory), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)


def test_diff_tool_reads_the_before_schematic_from_git(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    base = FIXTURE.read_text(encoding="utf-8")
    schematic.write_text(base, encoding="utf-8")
    _commit_all(tmp_path)
    schematic.write_text(_edit(base, R1_FIRST_PIN, MPN_FIELD + R1_FIRST_PIN), encoding="utf-8")

    result = diff_schematic_files(str(schematic), before_git_ref="HEAD")

    assert result["success"] and result["before"] == "HEAD:board.kicad_sch"
    assert not result["fresh"]
    assert result["affected_references"] == ["R1"]
    assert diff_schematic_files(str(schematic))["success"] is False


def test_git_ref_extraction_follows_sub_sheets_relative_to_their_parent(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "sheets").mkdir(parents=True)
    (project / "top.kicad_sch").write_text(
        '(kicad_sch (sheet (property "Sheetfile" "sheets/child.kicad_sch")))', encoding="utf-8")
    (project / "sheets" / "child.kicad_sch").write_text(
        '(kicad_sch (sheet (property "Sheetfile" "leaf.kicad_sch")))', encoding="utf-8")
    (project / "sheets" / "leaf.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
    _commit_all(project)
    (project / "sheets" / "leaf.kicad_sch").write_text("(kicad_sch edited)", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()

    root = _schematic_at_git_ref(project / "top.kicad_sch", "HEAD", out)

    assert root == out / "top.kicad_sch"
    assert (out / "sheets" / "leaf.kicad_sch").read_text(encoding="utf-8") == "(kicad_sch)"


def test_component_facts_expose_pins_nets_and_reach_without_classifying() -> None:
    facts = component_facts(FIXTURE)
    by_reference = {item["reference"]: item for item in facts["components"]}
    assert sorted(by_reference) == ["C1", "R1"]
    for item in by_reference.values():
        assert "role" not in item and item["object_ref_id"] == f"object.{item['reference']}"
        assert item["pins"] and all({"net", "other_references", "net_ends_here"} <= set(pin)
                                    for pin in item["pins"])


@pytest.mark.slow
def test_netclass_from_published_project_rules_does_not_stale_pcb_entry(tmp_path: Path) -> None:
    """rec11: publishing PWR_* netclass patterns to the .kicad_pro staled the review and handoff."""
    base = _edit(FIXTURE.read_text(encoding="utf-8"), '\t(label "VIN"', NO_CONNECTS + '\t(label "VIN"')
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text(base, encoding="utf-8")
    review = _published_review(tmp_path, schematic)
    before = schematic_projection(schematic)
    project = tmp_path / "board.kicad_pro"
    published = json.loads(project.read_text(encoding="utf-8"))
    published["net_settings"] = {"classes": [{"name": "Default"}, {"name": "PWR"}],
                                 "netclass_patterns": [{"netclass": "PWR", "pattern": "/VIN"}]}
    project.write_text(json.dumps(published), encoding="utf-8")
    # KiCad rewrites the schematic on save; any byte change makes the gate compare projections.
    schematic.write_text(base + "\n", encoding="utf-8")

    diff = diff_schematic_projections(before, schematic_projection(schematic), "semantic_handoff")
    assert diff["fresh"] and diff["changed_layers"] == ["net_naming"], diff
    gate = inspect_sch_review_gate(schematic, review)
    assert gate["ok"], gate
