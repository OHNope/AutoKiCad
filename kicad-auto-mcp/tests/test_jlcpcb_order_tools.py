"""JLCPCB order tools: part resolution, placement fit, decision file guards, package build."""

from __future__ import annotations

import asyncio
import csv
import io
import shutil
from pathlib import Path

import pytest

from kicad_auto_mcp.sch import component_preferences as preferences
from kicad_auto_mcp.tools import jlcpcb_order_tools as tools
from kicad_auto_mcp.pcb import jlcpcb_vendor as vendor
from kicad_auto_mcp.pcb.pcb_assembly import (find_correction, fit_footprint, placed_vendor_body,
                                         vendor_body_overhang)
from kicad_auto_mcp.pcb.pcb_assembly_order import apply_decisions, empty_order, load_order
from kicad_auto_mcp.pcb.pcb_body_spacing import body_spacing
from kicad_auto_mcp.server import mcp

from board_fixtures import HEADER, edge_cuts_rectangle

REAL_GERBERS = tools._gerbers


def _plan_id(project):
    return tools.plan_jlcpcb_order(str(project))["plan"]["plan_id"]


def _footprint(lib_id, ref, value, at, pads, *, attr="smd", extra=""):
    body = " ".join(f'(pad "{number}" smd rect (at {x} {y}) (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") '
                    f'(uuid "{ref}-p{number}"))' for number, x, y in pads)
    return (f'(footprint "{lib_id}" (layer "F.Cu") (uuid "fp-{ref}") (at {at})'
            f' (property "Reference" "{ref}") (property "Value" "{value}") {extra} (attr {attr}) {body})')


# KiCad file frame (y down); pin 1 bottom-left as drawn.
SOT_PADS = [("1", -0.95, 1.3), ("2", 0, 1.3), ("3", 0.95, 1.3), ("4", 0.95, -1.3), ("5", -0.95, -1.3)]


def _board(tmp_path):
    body = "\n".join([
        _footprint("T:SOT23-5", "U1", "SN74LVC1G07DBVR", "10 5 90", SOT_PADS,
                   extra='(property "MPN" "SN74LVC1G07DBVR") (property "LCSC" "C7829")'),
        _footprint("T:R0402", "R1", "10K(1%)", "4 4", [("1", -0.5, 0), ("2", 0.5, 0)]),
        _footprint("T:C0402", "C1", "100nF/50V", "6 6", [("1", -0.5, 0), ("2", 0.5, 0)], attr="smd dnp"),
    ])
    (tmp_path / "demo.kicad_pcb").write_text(f"{HEADER}\n  {body}\n{edge_cuts_rectangle(20, 10)})",
                                             encoding="utf-8")
    return tmp_path


def _vendor_pads(pads, rotation):
    """Vendor pads (y up) that need ``rotation`` added to land on ``pads`` (file frame)."""
    turn = {0: (1, 0), 180: (-1, 0)}[rotation]
    return [{"number": number, "x_mm": turn[0] * x, "y_mm": turn[0] * -y, "width_mm": 0.6,
             "height_mm": 0.6, "rotation_deg": 0.0, "layer": "top", "plated_hole": False}
            for number, x, y in pads]


@pytest.fixture
def offline_vendor(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    parts = {"C7829": "SN74LVC1G07DBVR", "C25744": "0402WGF1002TCE"}

    def lookup(code, offline=False):
        return {"code": code, "mpn": parts[code], "library_type": "extended" if code == "C7829" else "basic",
                "preferred": False, "stock": 1000, "prices": [{"min_qty": 1, "max_qty": -1, "unit_price_usd": 0.1}],
                "fetched_at": "2026-10-05T00:00:00+00:00"}

    footprints = {"C7829": _vendor_pads(SOT_PADS, 180), "C25744": _vendor_pads([("1", -0.5, 0), ("2", 0.5, 0)], 0)}

    def easyeda(code, offline=False):
        return {"code": code, "source": "easyeda", "package": code, "sha256": f"sha256:{code}",
                "pads": footprints[code], "body_polygons": []}

    monkeypatch.setattr(vendor, "lookup_part", lookup)
    monkeypatch.setattr(vendor, "easyeda_footprint", easyeda)
    monkeypatch.setattr(vendor, "search_parts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("search")))
    monkeypatch.setattr(tools, "_gerbers", lambda board: b"gerbers")


def test_plan_record_build_round_trip(tmp_path, offline_vendor):
    project = tmp_path / "project"
    project.mkdir()
    _board(project)
    plan = tools.plan_jlcpcb_order(str(project))
    assert plan["success"] is True
    assert [row["ref"] for row in plan["excluded"]] == ["C1"]
    sources = {line["refs"][0]: (line["source"], line["vendor_part"]) for line in plan["lines"]}
    assert sources == {"R1": ("preference:global", "C25744"), "U1": ("board_field", "C7829")}
    assert [item["check"] for item in plan["blockers"]] == ["order_quantities_missing"]

    recorded = tools.record_jlcpcb_order_decisions(str(project), [
        {"op": "set_order", "fields": {"pcb_quantity": 5, "assembly_quantity": 2}}])
    assert recorded["applied"] is True
    stale = tools.record_jlcpcb_order_decisions(str(project), [
        {"op": "set_order", "fields": {"pcb_quantity": 10}}], expected_order_sha256="sha256:old")
    assert stale["error_code"] == "stale_snapshot"

    built = tools.build_jlcpcb_order_package(str(project), _plan_id(project),
                                             output_dir=str(tmp_path / "out"))
    assert built["success"] is True, built
    cpl = list(csv.reader(io.StringIO((tmp_path / "out" / "demo-CPL-JLC.csv").read_text())))
    assert cpl[1:] == [["R1", "4.0000mm", "-4.0000mm", "Top", "0"],
                       ["U1", "10.0000mm", "-5.0000mm", "Top", "270"]]
    bom = list(csv.reader(io.StringIO((tmp_path / "out" / "demo-BOM-JLC.csv").read_text())))
    assert bom[1:] == [["10K(1%)", "R1", "R0402", "C25744"],
                       ["SN74LVC1G07DBVR", "U1", "SOT23-5", "C7829"]]

    # The SOT23-5 correction is now a global-library record the next board reuses.
    refit = tools.fit_jlcpcb_placement(str(project))
    row = next(item for item in refit["corrections"] if item["refs"] == ["U1"])
    assert row["rotation_offset_deg"] == 180 and row["library_audit"] == "match"
    assert find_correction(row["library_record_key"])["rotation_offset_deg"] == 180


def test_order_guard_round_trips_over_default_mcp_responses(tmp_path, offline_vendor):
    _board(tmp_path)

    async def call(tool, **arguments):
        return await mcp.call_tool_as_client(tool, {"project_dir": str(tmp_path), **arguments})

    async def record(quantity, **arguments):
        return await call("record_jlcpcb_order_decisions",
                          decisions=[{"op": "set_order", "fields": {"pcb_quantity": quantity}}],
                          **arguments)

    async def exchange():
        first = await record(5)
        assert not first.isError and first.structuredContent["applied"]
        first_digest = first.structuredContent["order_sha256"]
        planned = await call("plan_jlcpcb_order", offline=True)
        assert not planned.isError and planned.structuredContent["order_sha256"] == first_digest

        preview = await record(10, expected_order_sha256=planned.structuredContent["order_sha256"],
                               dry_run=True)
        assert not preview.isError and not preview.structuredContent["applied"]
        assert load_order(tmp_path)[0]["order"]["pcb_quantity"] == 5
        changed = await record(10, expected_order_sha256=preview.structuredContent["order_sha256"])
        assert not changed.isError and changed.structuredContent["applied"]
        digest = changed.structuredContent["order_sha256"]
        assert digest == load_order(tmp_path)[1] != first_digest

        stale = await record(15, expected_order_sha256=first_digest)
        assert stale.isError and stale.structuredContent["error_code"] == "stale_snapshot"
        assert stale.structuredContent["reason"]["order_sha256"] == digest
        assert load_order(tmp_path)[1] == digest

    asyncio.run(exchange())


def test_build_refuses_unbound_or_blocked_order(tmp_path, offline_vendor):
    project = tmp_path / "project"
    project.mkdir()
    _board(project)
    planned = _plan_id(project)
    tools.record_jlcpcb_order_decisions(str(project), [
        {"op": "exclude", "refs": ["R1"], "reason": "hand_solder"}])
    unbound = tools.build_jlcpcb_order_package(str(project), planned, output_dir=str(tmp_path / "out"))
    assert unbound["error_code"] == "plan_stale"
    blocked = tools.build_jlcpcb_order_package(str(project), _plan_id(project),
                                               output_dir=str(tmp_path / "out"))
    assert blocked["error_code"] == "order_blocked"
    assert not (tmp_path / "out").exists()


def _order_with_quantities(tmp_path, pcb_quantity=5):
    project = tmp_path / "project"
    if not project.exists():
        project.mkdir()
        _board(project)
    return project, tools.record_jlcpcb_order_decisions(str(project), [
        {"op": "set_order", "fields": {"pcb_quantity": pcb_quantity, "assembly_quantity": 2}}],
        expected_order_sha256=load_order(project)[1])["order_sha256"]


def test_gerbers_changed_under_the_export_never_reach_the_package(tmp_path, offline_vendor, monkeypatch):
    project, _ = _order_with_quantities(tmp_path)
    board = project / "demo.kicad_pcb"
    exported = []

    def kicad_cli(stage, args, timeout_s):
        exported.append(args[-1])
        Path(args[args.index("-o") + 1], f"demo-{stage}.gbr").write_bytes(b"G04*")
        if stage == "drill":
            board.write_text(board.read_text(encoding="utf-8").replace("(at 4 4)", "(at 4 3)"),
                             encoding="utf-8")

    monkeypatch.setattr(tools, "_gerbers", REAL_GERBERS)
    monkeypatch.setattr(tools, "run_kicad_cli", kicad_cli)
    built = tools.build_jlcpcb_order_package(str(project), _plan_id(project),
                                             output_dir=str(tmp_path / "out"))
    assert exported == [str(board), str(board)]
    assert built["error_code"] == "stale_snapshot", built
    assert not (tmp_path / "out").exists()


def test_package_write_is_all_or_nothing(tmp_path, offline_vendor, monkeypatch):
    project, _ = _order_with_quantities(tmp_path)
    out = tmp_path / "out"
    assert tools.build_jlcpcb_order_package(str(project), _plan_id(project), output_dir=str(out))["success"]
    first = {path.name: path.read_bytes() for path in out.iterdir()}

    _order_with_quantities(tmp_path, pcb_quantity=10)
    planned = _plan_id(project)
    writes = []

    def failing_write(path, data):
        writes.append(path)
        if len(writes) == 3:
            raise OSError("disk full")
        real_write(path, data)

    real_write = tools.write_bytes_atomic
    monkeypatch.setattr(tools, "write_bytes_atomic", failing_write)
    failed = tools.build_jlcpcb_order_package(str(project), planned, output_dir=str(out))
    assert failed["success"] is False and "disk full" in failed["message"]
    assert {path.name: path.read_bytes() for path in out.iterdir()} == first
    assert sorted(path.name for path in tmp_path.iterdir()) == ["global-library", "out", "project"]

    (out / "notes.txt").write_text("mine", encoding="utf-8")
    monkeypatch.setattr(tools, "write_bytes_atomic", real_write)
    refused = tools.build_jlcpcb_order_package(str(project), planned, output_dir=str(out))
    assert "not part of an order package" in refused["message"]
    assert (out / "notes.txt").read_text(encoding="utf-8") == "mine"


def test_substitution_needs_evidence_and_user_confirmation():
    base = {"op": "substitute_part", "refs": ["Y1"], "vendor_part": "C717686",
            "original_mpn": "A", "replacement_mpn": "B",
            "evidence": [{"source": "datasheet", "finding": "same pinout and supply range"}]}
    with pytest.raises(ValueError, match="user_confirmed"):
        apply_decisions(empty_order("jlcpcb"), [base])
    with pytest.raises(ValueError, match="evidence"):
        apply_decisions(empty_order("jlcpcb"), [{**base, "evidence": [], "user_confirmed": True}])
    order = apply_decisions(empty_order("jlcpcb"), [{**base, "user_confirmed": True}])
    assert order["assignments"][0]["substitution"]["user_confirmed"] is True


def test_fit_matches_renumbered_mounting_pads_and_keeps_origin():
    # An FPC-like part: two signal rows plus mounting pads whose numbers are swapped in the
    # vendor footprint, with lands 0.1 mm longer (land difference, not an origin move).
    signal = [(str(i + 1), -2 + i, 1.0) for i in range(5)]
    board = {"side": "top", "pads": [
        {"number": n, "pad_type": "smd", "x_up": x, "y_up": y, "size": {"x_mm": 0.3, "y_mm": 1.0},
         "local_rotation_deg": 0.0} for n, x, y in [*signal, ("6", -4, -1), ("7", 4, -1)]]}
    vendor_pads = [{"number": n, "x_mm": x, "y_mm": y + 0.05, "layer": "top"}
                   for n, x, y in [*signal, ("7", -4, -1), ("6", 4, -1)]]
    fit = fit_footprint(board, vendor_pads)
    assert fit["status"] == "ok" and fit["rotation_offset_deg"] == 0
    assert fit["renumbered_pads"] == ["6->7", "7->6"]
    assert fit["snapped_to_origin"] is True and fit["offset_mm"] == {"x": 0.0, "y": 0.0}


@pytest.mark.parametrize(("ref", "value", "footprint", "code"), [
    ("C2", "0.1uF/50V(10%)", "Camera_Sub:C0402", "C307331"),
    ("C1", "10uF/6.3V(20%)", "Capacitor_SMD:C_0603_1608Metric", "C19702"),
    ("R7", "2.2K(1%)", "R0402", "C25879"),
    ("C9", "100nF/100V", "C0402", None),     # needs more voltage than the default part has
    ("R3", "10K(0.1%)", "R0402", None),     # tighter tolerance than the default part
    ("U1", "10K", "R0402", None),
])
def test_seeded_passive_preferences_respect_rating(ref, value, footprint, code):
    tiers = [("global", {"entries": preferences.seed_entries()})]
    found = tools.passive_preference(ref, value, footprint, tiers)
    assert (found or {}).get("vendor_part") == code


def test_plan_resolves_a_plain_passive_through_the_seeded_global_table(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    monkeypatch.setattr(vendor, "lookup_part", lambda code, offline=False: {
        "code": code, "mpn": None, "library_type": "basic", "preferred": False, "stock": 1000,
        "prices": [{"min_qty": 1, "max_qty": -1, "unit_price_usd": 0.01}], "fetched_at": "2026-10-07"})
    monkeypatch.setattr(vendor, "search_parts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("search")))
    project = tmp_path / "project"
    project.mkdir()
    body = _footprint("Capacitor_SMD:C_0402_1005Metric", "C1", "100nF", "4 4", [("1", -0.5, 0), ("2", 0.5, 0)])
    (project / "demo.kicad_pcb").write_text(f"{HEADER}\n  {body}\n{edge_cuts_rectangle(20, 10)})",
                                            encoding="utf-8")

    def resolved():
        [line] = tools.plan_jlcpcb_order(str(project))["lines"]
        return line["source"], line["vendor_part"]

    assert resolved() == ("preference:global", "C307331")
    seeded = preferences.load_global()[1]
    assert resolved() == ("preference:global", "C307331")
    assert preferences.load_global()[1] == seeded      # the seed is written once

    # A project entry for the same need beats the global seed.
    preferences.record(str(project), "project", [{"op": "add", "entry": {
        "category": "capacitor", "match": {"value": 100e-9, "package": "0402"},
        "parts": [{"vendor_parts": {"jlcpcb": "C1525"}}], "source": "user_request",
        "statement": "use C1525 for 100nF"}}], None)
    assert resolved() == ("preference:project", "C1525")


# The rejected SC035HGS v0.9.1-fab PCBA order: its CPL and the EasyEDA footprints JLCPCB placed.
FIXTURES = Path(__file__).parent / "fixtures" / "jlcpcb_body_spacing"
CAMERA_SOT_PADS = [("1", -1.5751, -0.95), ("2", -1.5751, 0), ("3", -1.5751, 0.95),
                   ("4", 1.5751, 0.95), ("5", 1.5751, -0.95)]
# U1/U2 were C236671/C53099, whose layer-99 body is C53100's; every 0402 capacitor is C307331.
SC035HGS_CODES = {"U1": "C53100", "U2": "C53100", "U3": "C53100",
                  "U4": "C7829", "U5": "C7829", "U6": "C7829",
                  **{ref: "C307331" for ref in ("C2", "C5", "C7", "C9", "C11", "C15", "C17", "C18",
                                                "C19", "C21", "C22", "C23")}}


@pytest.fixture
def easyeda_cache(tmp_path, monkeypatch):
    cache = tmp_path / "vendors"
    (cache / "easyeda" / "footprints").mkdir(parents=True)
    for path in FIXTURES.glob("C*.json"):
        shutil.copy(path, cache / "easyeda" / "footprints" / path.name)
    monkeypatch.setattr(vendor, "cache_root", lambda: cache)


def test_vendor_body_spacing_reproduces_the_rejected_sc035hgs_order(easyeda_cache):
    bodies = []
    with open(FIXTURES / "sc035hgs-adapter-v0.9.1-CPL-JLC.csv", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            code = SC035HGS_CODES.get(row["Designator"])
            if code is None:
                continue
            footprint = vendor.easyeda_footprint(code, offline=True)
            assert len(footprint["body_polygons"]) == 1 and footprint["body_ignored_shapes"] == 0
            pose = {"x_mm": float(row["Mid X"].removesuffix("mm")),
                    "y_mm": float(row["Mid Y"].removesuffix("mm")),
                    "rotation_deg": float(row["Rotation"])}
            placed = placed_vendor_body(pose, footprint["body_polygons"], row["Layer"] == "Bottom")
            bodies.append({"reference": row["Designator"], "side": row["Layer"].lower(),
                           "body_source": "vendor",
                           "polygons": [[(p["x_mm"], p["y_mm"]) for p in polygon] for polygon in placed]})
    spacing = body_spacing(bodies, 0.2)
    assert [(row["refs"], row["gap_mm"]) for row in spacing["violations"]] == [
        (["U5", "U6"], -0.05), (["U1", "U3"], 0.0), (["U2", "U3"], 0.0)]
    # 0.1999 mm in EasyEDA's 10 mil units: exactly the minimum, which passes.
    assert [(row["refs"], row["gap_mm"]) for row in spacing["closest_pairs"][:3]] == [
        (["C21", "U4"], 0.2), (["C21", "U6"], 0.2), (["C22", "U5"], 0.2)]


@pytest.fixture
def sot_order(tmp_path, monkeypatch, easyeda_cache):
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    monkeypatch.setattr(vendor, "lookup_part", lambda code, offline=False: {
        "code": code, "mpn": "SN74LVC1G07DBVR", "library_type": "extended", "preferred": False,
        "stock": 1000, "prices": [{"min_qty": 1, "max_qty": -1, "unit_price_usd": 0.1}],
        "fetched_at": "2026-10-05T00:00:00+00:00"})
    monkeypatch.setattr(vendor, "search_parts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("search")))
    monkeypatch.setattr(tools, "_gerbers", lambda board: b"gerbers")
    project = tmp_path / "project"
    project.mkdir()
    body = "\n".join(_footprint("Camera_Sub:SOT23-5", ref, "SN74LVC1G07DBVR", at, CAMERA_SOT_PADS,
                                 extra='(property "LCSC" "C7829")')
                     for ref, at in (("U1", "30 20"), ("U2", "30 22.9")))
    (project / "demo.kicad_pcb").write_text(f"{HEADER}\n  {body}\n{edge_cuts_rectangle(60, 40)})",
                                            encoding="utf-8")
    return project


def test_touching_vendor_bodies_block_the_package_until_the_minimum_changes(tmp_path, sot_order):
    recorded = tools.record_jlcpcb_order_decisions(str(sot_order), [
        {"op": "set_order", "fields": {"pcb_quantity": 5, "assembly_quantity": 2}}])
    fit = tools.fit_jlcpcb_placement(str(sot_order))
    [check] = [item for item in fit["checks"] if item["check"] == "vendor_body_spacing"]
    assert check["severity"] == "error" and check["refs"] == ["U1", "U2"]
    assert [(row["refs"], row["gap_mm"]) for row in check["details"]["violations"]] == [(["U1", "U2"], 0.0)]
    assert check["details"]["fallback_bodies"] == {}
    assert "blocks ordering" in check["message"] and "U1-U2 0.000 mm" in check["message"]
    assert "vendor_body_spacing" in {item["check"] for item in fit["blockers"]}

    blocked = tools.build_jlcpcb_order_package(str(sot_order), _plan_id(sot_order),
                                               output_dir=str(tmp_path / "out"))
    assert blocked["error_code"] == "order_blocked" and "vendor_body_spacing" in blocked["message"]
    [blocker] = [item for item in blocked["reason"]["blockers"] if item["check"] == "vendor_body_spacing"]
    assert blocker["pairs"][0]["refs"] == ["U1", "U2"]
    assert not (tmp_path / "out").exists()

    with pytest.raises(ValueError, match="non-negative"):
        apply_decisions(empty_order("jlcpcb"), [{"op": "set_order", "fields": {"min_body_gap_mm": -1}}])
    relaxed = tools.record_jlcpcb_order_decisions(str(sot_order), [
        {"op": "set_order", "fields": {"min_body_gap_mm": 0}}],
        expected_order_sha256=recorded["order_sha256"])
    assert relaxed["applied"]
    built = tools.build_jlcpcb_order_package(str(sot_order), _plan_id(sot_order),
                                             output_dir=str(tmp_path / "out"))
    assert built["success"] is True, built
    assert "[info] vendor_body_spacing: all 1 same-side body pairs are at least 0 mm apart" in \
        (tmp_path / "out" / "review.md").read_text()


def test_vendor_body_is_mirrored_on_the_bottom_and_overhang_follows_the_outline():
    body = [[{"x_mm": 0.5, "y_mm": -0.25}, {"x_mm": 1.5, "y_mm": -0.25},
             {"x_mm": 1.5, "y_mm": 0.25}, {"x_mm": 0.5, "y_mm": 0.25}]]
    pose = {"x_mm": 18.0, "y_mm": -1.0, "rotation_deg": 0.0}
    [top] = placed_vendor_body(pose, body)
    [bottom] = placed_vendor_body(pose, body, mirror=True)
    assert (min(p["x_mm"] for p in top), max(p["x_mm"] for p in bottom)) == (18.5, 17.5)
    # 20 x 10 board (y down) with a 2 x 2 mm notch in the top-right corner; the top body sits in it.
    box = {"min_x_mm": 0.0, "min_y_mm": 0.0, "max_x_mm": 20.0, "max_y_mm": 10.0}
    notched = [{"x_mm": x, "y_mm": y} for x, y in ((0, 0), (18, 0), (18, 2), (20, 2), (20, 10), (0, 10))]
    assert vendor_body_overhang(pose, body, box) == 0.0
    assert vendor_body_overhang(pose, body, box, outline_polygon=notched) == pytest.approx(1.25)
    assert vendor_body_overhang(pose, body, box, mirror=True, outline_polygon=notched) == 0.0


def test_easyeda_body_keeps_each_layer_99_region_apart():
    # Two separate 1.27 mm squares and a round body; merged into one point list they read as
    # one box spanning the gap between them.
    data = {"head": {"x": 4000, "y": 3000}, "shape": [
        "SOLIDREGION~99~~M 3990 2990 L 3995 2990 L 3995 2995 L 3990 2995 Z~solid~g1~~~~0",
        "SOLIDREGION~99~~M 4005 3005 L 4010 3005 L 4010 3010 L 4005 3010 Z~solid~g2~~~~0",
        "CIRCLE~4000~3000~2~0.5~99~g3~0~~",
        "TRACK~0.5~99~~3990 2990 4010 2990~g4~0",
        "SOLIDREGION~100~~M 3990 2990 L 4010 2990 L 4010 3010 Z~solid~g5~~~~0"]}
    polygons, ignored = vendor._easyeda_body(data)
    assert (len(polygons), ignored) == (3, 1)
    first, second, circle = polygons
    assert {(round(p["x_mm"], 3), round(p["y_mm"], 3)) for p in first} == {
        (-2.54, 2.54), (-1.27, 2.54), (-1.27, 1.27), (-2.54, 1.27)}
    assert max(p["x_mm"] for p in first) < min(p["x_mm"] for p in second)
    assert len(circle) == 36
    assert max(abs(p["x_mm"]) for p in circle) == pytest.approx(0.508)
