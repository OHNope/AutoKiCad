import json
import os
from pathlib import Path

import pytest

from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.hash_utils import file_sha256

pytestmark = pytest.mark.slow
from kicad_auto_mcp.sch.edits import apply_operations
import kicad_auto_mcp.sch.library as library
import kicad_auto_mcp.sch.library_index as library_index
from kicad_auto_mcp.sch.library import (consume_footprint_resolution_receipt,
                                    create_footprint_resolution_receipt,
                                    footprint_assignment_evidence, footprint_info,
                                    resolve_footprint_candidates, resolve_footprints_batch,
                                    symbol_info)
from kicad_auto_mcp.sch.library_index import (refresh_footprint_index, refresh_symbol_index,
                                          search_footprints)
from kicad_auto_mcp.core.library_tables import resolve_effective_library_tables
from kicad_auto_mcp.tools.schematic_authoring_tools import batch_add_schematic_symbols
from kicad_auto_mcp.tools.schematic_label_tools import apply_schematic_patch, edit_schematic_symbol_properties
from kicad_auto_mcp.app.sch_edits import write_schematic
from kicad_auto_mcp.sch.generation_artifact_schemas import load_public_schema, schema_errors
from kicad_auto_mcp.tools.library_authoring import create_project_symbol_from_pin_table


def _use_global_test_tables(project: Path, monkeypatch) -> None:
    """Make these fixtures global tables, so publishing and trusted reuse are exercised."""
    config = project.parent / (project.name + "-global-tables")
    config.mkdir()
    for name in ("sym-lib-table", "fp-lib-table"):
        source = project / name
        (config / name).write_text(
            source.read_text(encoding="utf-8").replace("${KIPRJMOD}", str(project)),
            encoding="utf-8")
        source.unlink()
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(config))
    monkeypatch.setattr("kicad_auto_mcp.core.library_tables._global_table_candidates",
                        lambda kind, major: [config / ("sym-lib-table" if kind == "symbol" else "fp-lib-table")])


def test_effective_tables_expand_project_and_nested_custom_libraries(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    symbol = project / "custom.kicad_sym"
    symbol.write_text('(kicad_symbol_lib\n  (version 20231120)\n  (symbol "Part")\n)', encoding="utf-8")
    footprints = project / "custom.pretty"
    footprints.mkdir()
    (footprints / "Package.kicad_mod").write_text(
        '(footprint "Package" (version 20240108) (generator pcbnew))', encoding="utf-8"
    )
    (project / "nested-sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Custom") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.kicad_sym") (options "") (descr "")))', encoding="utf-8"
    )
    (project / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Nested") (type "Table") '
        '(uri "${KIPRJMOD}/nested-sym-lib-table") (options "") (descr "")))', encoding="utf-8"
    )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8"
    )

    resolved = resolve_effective_library_tables(project, 10)
    custom = next(item for item in resolved["tables"]["symbol"] if item["nickname"] == "Custom")
    assert custom["found_on_disk"] and custom["table_resolvable"]
    assert custom["table_source"] == "nested"
    assert custom["resolved_uri"] == str(symbol)
    assert any(item["nickname"] == "CustomPkg" and item["table_source"] == "project"
               for item in resolved["tables"]["footprint"])

    symbol_index = refresh_symbol_index(project, 10)
    footprint_index = refresh_footprint_index(project, 10)
    assert any(item["lib_id"] == "Custom:Part" for item in symbol_index["items"])
    assert any(item["lib_id"] == "CustomPkg:Package" for item in footprint_index["items"])


def test_library_index_status_reuses_process_cache_until_explicit_refresh(
    tmp_path: Path, monkeypatch,
) -> None:
    calls = 0

    def stable_entries(kind, project_path, major):
        nonlocal calls
        calls += 1
        return [], "stable-signature"

    monkeypatch.setattr(library_index, "library_entries", stable_entries)

    refreshed = library_index._build_index("footprint", tmp_path, 10, force=True)
    cached = library_index.library_index_status("footprint", tmp_path, 10)

    assert calls == 1
    assert cached["library_index_hash"] == refreshed["library_index_hash"]

    refreshed_again = library_index.refresh_footprint_index(tmp_path, 10)

    assert calls == 2
    assert refreshed_again["library_index_hash"] == refreshed["library_index_hash"]


def _write_symbol_library(path: Path) -> None:
    path.write_text(
        '(kicad_symbol_lib (version 20231120) (generator "kicad_symbol_editor")\n'
        '\t(symbol "Base"\n'
        '\t\t(property "Reference" "U" (at 0 0 0))\n'
        '\t\t(property "Value" "Base" (at 0 0 0))\n'
        '\t\t(symbol "Base_1_1"\n'
        '\t\t\t(pin power_in line (at -5 0 0) (length 2)\n'
        '\t\t\t\t(name "VDD" (effects (font (size 1 1))))\n'
        '\t\t\t\t(number "1" (effects (font (size 1 1))))\n'
        '\t\t\t)\n'
        '\t\t)\n'
        '\t)\n'
        '\t(symbol "Alias" (extends "Base")\n'
        '\t\t(property "Value" "Alias" (at 0 0 0))\n'
        '\t)\n'
        '\t(symbol "Other"\n'
        '\t\t(property "Reference" "R" (at 0 0 0))\n'
        '\t\t(symbol "Other_1_1"\n'
        '\t\t\t(pin passive line (at -5 0 0) (length 2)\n'
        '\t\t\t\t(name "~" (effects (font (size 1 1))))\n'
        '\t\t\t\t(number "1" (effects (font (size 1 1))))\n'
        '\t\t\t)\n'
        '\t\t)\n'
        '\t)\n'
        ')\n',
        encoding="utf-8",
    )


def test_symbol_info_parses_each_library_once_across_lib_ids(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    symbols = project / "custom.kicad_sym"
    _write_symbol_library(symbols)
    (project / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Custom") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.kicad_sym") (options "") (descr "")))', encoding="utf-8"
    )
    refresh_symbol_index(project, 10)
    scans = 0
    original_spans = library.top_level_symbol_spans

    def counted_spans(text):
        nonlocal scans
        scans += 1
        return original_spans(text)

    monkeypatch.setattr(library, "top_level_symbol_spans", counted_spans)

    alias = symbol_info("Custom:Alias", project)
    other = symbol_info("Custom:Other", project)

    # Every lib_id used to pay for a full parse of its whole library; the document is now scanned
    # once and only the requested block is parsed.
    assert scans == 1
    assert alias["inheritance_chain"] == ["Base", "Alias"]
    assert alias["extends"] == "Base"
    assert [pin["number"] for pin in alias["pins"]] == ["1"]
    assert alias["properties"]["Value"] == "Alias"
    assert other["inheritance_chain"] == ["Other"]

    os.utime(symbols, ns=(symbols.stat().st_atime_ns, symbols.stat().st_mtime_ns + 1_000_000_000))
    symbol_info("Custom:Other", project)

    assert scans == 2


def _write_footprint_library(project: Path, names: list[str]) -> None:
    footprints = project / "custom.pretty"
    footprints.mkdir(exist_ok=True)
    for name in names:
        (footprints / f"{name}.kicad_mod").write_text(
            f'(footprint "{name}" (version 20240108) (generator pcbnew))', encoding="utf-8"
        )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8"
    )


def test_search_finds_every_footprint_a_package_selector_resolves(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_footprint_library(project, [
        "USB_C_Receptacle_HCTL_HC-TYPE-C-16P-01A", "USB_C_Receptacle_GCT_USB4105-xx-A_16P",
        "USB_C_Plug_Molex_105444",
    ])
    (project / "custom.kicad_sym").write_text(
        '(kicad_symbol_lib\n  (version 20231120)\n  (symbol "Part")\n)', encoding="utf-8")
    (project / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Custom") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.kicad_sym") (options "") (descr "")))', encoding="utf-8"
    )
    refresh_footprint_index(project, 10)
    refresh_symbol_index(project, 10)

    # A partial, ordered package description is the documented resolver selector.  Search used to
    # require it verbatim, so the caller had no way to reach the full name except by listing the
    # library directory.
    found = {item["lib_id"] for item in search_footprints("USB_C_Receptacle_16P", 100, project)
             if item["library"] == "CustomPkg"}
    resolved = {item["footprint_lib_id"] for item in resolve_footprint_candidates(
        "Custom:Part", {"package_family": "USB_C_Receptacle_16P", "library": "CustomPkg"}, project,
    )["candidates"]}

    assert found == {"CustomPkg:USB_C_Receptacle_GCT_USB4105-xx-A_16P",
                     "CustomPkg:USB_C_Receptacle_HCTL_HC-TYPE-C-16P-01A"}
    assert resolved == found


def test_search_ranks_the_contiguous_match_above_its_token_matches() -> None:
    items = [{"lib_id": f"{library_name}:{name}", "name": name}
             for library_name, name in (("Capacitor_SMD", "C_0603_1608Metric"),
                                        ("Resistor_SMD", "R_0603_1608Metric"),
                                        ("Inductor_SMD", "L_0201_0603Metric"))]

    matches = [item["lib_id"]
               for item in library_index._search_index({"items": items}, "R_0603", 20)]

    # "r" legitimately matches inside "Capacitor" and "Inductor" once terms are tokens, so those
    # stay reachable but must not displace the resistor the caller spelled out.
    assert matches[0] == "Resistor_SMD:R_0603_1608Metric"
    assert set(matches) == {item["lib_id"] for item in items}


def test_exact_footprint_info_does_not_build_the_full_index(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    footprints = project / "custom.pretty"
    footprints.mkdir()
    (footprints / "Exact.kicad_mod").write_text(
        '(footprint "Exact" (version 20240108) (generator pcbnew) '
        '(fp_poly (pts (xy -1 -2) (xy 1 -2) (xy 1 2) (xy -1 2)) (layer "F.Fab")) '
        '(pad "" smd rect (at 0 0) (size 1 1) (layers "F.Paste")) '
        '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))',
        encoding="utf-8",
    )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8"
    )
    monkeypatch.setattr("kicad_auto_mcp.sch.library._build_index",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("full index built")))

    info = footprint_info("CustomPkg:Exact", project)

    assert info["pad_count"] == 1
    assert info["physical_pad_primitive_count"] == 2
    assert info["body_size_mm"] == [2.0, 4.0]
    assert info["lib_id"] == "CustomPkg:Exact"


def test_candidate_resolution_validates_symbol_default_without_full_index(
    tmp_path: Path, monkeypatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    symbol = project / "custom.kicad_sym"
    symbol.write_text(
        '(kicad_symbol_lib\n  (version 20231120)\n  (symbol "Part" '
        '(property "Footprint" "CustomPkg:ESP32-S3-WROOM-1"))\n)', encoding="utf-8"
    )
    footprints = project / "custom.pretty"
    footprints.mkdir()
    (footprints / "ESP32-S3-WROOM-1.kicad_mod").write_text(
        '(footprint "ESP32-S3-WROOM-1" (version 20240108) (generator pcbnew))', encoding="utf-8"
    )
    # This file proves the resolver parses only the exact default, not unrelated footprints.
    (footprints / "Unrelated.kicad_mod").write_text("not valid s-expression )", encoding="utf-8")
    (project / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Custom") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.kicad_sym") (options "") (descr "")))', encoding="utf-8"
    )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8"
    )
    monkeypatch.setattr("kicad_auto_mcp.sch.library._build_index",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("full index built")))

    result = resolve_footprint_candidates(
        "Custom:Part", {"exact_mpn": "ESP32-S3-WROOM-1"}, project,
    )

    assert [item["footprint_lib_id"] for item in result["candidates"]] == [
        "CustomPkg:ESP32-S3-WROOM-1"
    ]
    assert result["candidates"][0]["symbol_default"] is True
    assert result["resolution_mode"] == "validated_symbol_default"
    assert result["library_index_hash"] is None
    assert result["candidates"][0]["contract"]["valid"] is True
    assert result["candidates"][0]["hard_constraints"]["passed"] is True
    assert result["candidates"][0]["package_evidence"]["pad_count"] == 0


def test_candidate_resolution_hard_filters_resistor_category_and_package(monkeypatch) -> None:
    index = {"library_index_hash": "index", "items": [
        {"lib_id": "Fuse:Fuse_0603_1608Metric", "table_source": "global", "resolved_uri": "fuse"},
        {"lib_id": "Resistor_SMD:R_0603_1608Metric", "table_source": "global", "resolved_uri": "resistor"},
    ]}

    def info(lib_id, *args, **kwargs):
        return {"lib_id": lib_id, "pads": [{"number": "1"}, {"number": "2"}],
                "pad_count": 2, "pitch_candidates_mm": [1.5], "body_size_mm": [1.6, 0.8],
                "has_exposed_pad": False}

    monkeypatch.setattr("kicad_auto_mcp.sch.library.footprint_info", info)
    result = resolve_footprint_candidates(
        "Device:R", {"category": "resistor", "package_family": "0603", "pad_count": 2,
                     "pitch_mm": 1.5, "body_size_mm": [1.6, 0.8]},
        _footprint_index=index,
    )

    assert [item["footprint_lib_id"] for item in result["candidates"]] == [
        "Resistor_SMD:R_0603_1608Metric"
    ]


def test_missing_exact_mpn_does_not_trigger_full_library_footprint_scan(monkeypatch) -> None:
    index = {"library_index_hash": "index", "items": [
        {"lib_id": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "table_source": "global", "resolved_uri": "soic"},
        {"lib_id": "Resistor_SMD:R_0603_1608Metric", "table_source": "global", "resolved_uri": "resistor"},
    ]}
    reads: list[str] = []
    monkeypatch.setattr("kicad_auto_mcp.sch.library.symbol_info", lambda *args, **kwargs: {
        "properties": {}, "pins": [],
    })

    def info(lib_id, *args, **kwargs):
        reads.append(lib_id)
        raise AssertionError("an unmatched MPN must not open arbitrary footprints")

    monkeypatch.setattr("kicad_auto_mcp.sch.library.footprint_info", info)
    result = resolve_footprint_candidates(
        "Custom:Part", {"exact_mpn": "NOT-A-KICAD-FOOTPRINT"},
        _footprint_index=index, _symbol_index_data={"items": []},
    )

    assert result["candidates"] == []
    assert result["performance"]["shortlist_candidates"] == 0
    assert reads == []


def test_resolve_footprints_batch_builds_each_index_once_and_returns_best_summary(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    project = tmp_path / "project"
    project.mkdir()
    symbol = project / "custom.kicad_sym"
    symbol.write_text(
        '(kicad_symbol_lib (version 20231120) '
        '(symbol "PartA" (property "Footprint" "CustomPkg:Exact")) '
        '(symbol "PartB" (property "Footprint" "CustomPkg:Exact")))', encoding="utf-8",
    )
    footprints = project / "custom.pretty"
    footprints.mkdir()
    (footprints / "Exact.kicad_mod").write_text(
        '(footprint "Exact" (version 20240108) (generator pcbnew) '
        '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))',
        encoding="utf-8",
    )
    (project / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Custom") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.kicad_sym") (options "") (descr "")))', encoding="utf-8",
    )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8",
    )
    _use_global_test_tables(project, monkeypatch)
    from kicad_auto_mcp.sch import library, library_index
    original = library_index._build_index
    calls = {"symbol": 0, "footprint": 0}

    def counted(kind, *args, **kwargs):
        calls[kind] += 1
        return original(kind, *args, **kwargs)

    monkeypatch.setattr(library, "_build_index", counted)
    result = resolve_footprints_batch([
        {"reference": "U1", "symbol_lib_id": "Custom:PartA",
         "datasheet_evidence_hash": "sha256:" + "a" * 64,
         "intent": {"exact_mpn": "DEMO-A", "allowed_unconnected_pad_numbers": ["1"]}},
        {"reference": "U2", "symbol_lib_id": "Custom:PartB",
         "datasheet_evidence_hash": "sha256:" + "b" * 64,
         "intent": {"exact_mpn": "DEMO-B", "allowed_unconnected_pad_numbers": ["1"]}},
    ], project)

    assert calls == {"symbol": 1, "footprint": 1}
    errors = [item["error"] for item in result["results"] if item["error"]]
    assert not errors, errors
    assert [item["component_id"] for item in result["results"]] == ["U1", "U2"]
    assert all(item["best_candidate"]["footprint_lib_id"] == "CustomPkg:Exact"
               for item in result["results"])
    assert all(item["resolution_id"] and item["receipt_error"] is None
               for item in result["results"])
    first_receipt = consume_footprint_resolution_receipt(
        result["results"][0]["resolution_id"], project, "Custom:PartA",
    )
    assert first_receipt["footprint_lib_id"] == "CustomPkg:Exact"
    assert first_receipt["exact_mpn"] == "DEMO-A"
    assert first_receipt["binding_key"].startswith("component-binding.v1:")
    assert "package_evidence" not in result["results"][0]["best_candidate"]
    assert all(item["global_library"]["symbol_resource_id"].startswith("symbol.")
               for item in result["results"])
    global_manifest = json.loads(
        (tmp_path / "global-library" / "manifest.json").read_text(encoding="utf-8")
    )
    assert len(global_manifest["symbols"]) == 2
    assert len(global_manifest["footprints"]) == 1
    assert next(iter(global_manifest["footprints"].values()))["mpns"] == ["DEMO-A", "DEMO-B"]

    def unexpected_reparse(*args, **kwargs):
        raise AssertionError("an unchanged trusted binding must not reparse library content")

    monkeypatch.setattr(library, "symbol_info", unexpected_reparse)
    monkeypatch.setattr(library, "footprint_info", unexpected_reparse)
    calls.update(symbol=0, footprint=0)
    reused = resolve_footprints_batch([
        {"reference": "U1", "symbol_lib_id": "Custom:PartA",
         "datasheet_evidence_hash": "sha256:" + "a" * 64,
         "intent": {"exact_mpn": "DEMO-A", "allowed_unconnected_pad_numbers": ["1"]}},
        {"reference": "U2", "symbol_lib_id": "Custom:PartB",
         "datasheet_evidence_hash": "sha256:" + "b" * 64,
         "intent": {"exact_mpn": "DEMO-B", "allowed_unconnected_pad_numbers": ["1"]}},
    ], project)
    assert calls == {"symbol": 0, "footprint": 0}
    assert all(item["acquisition_mode"] == "global_hit" for item in reused["results"])
    assert reused["library_index_hash"] is None
    assert reused["performance"]["index_mode"] == "skipped_trusted_bindings"
    assert all(item["resolution_id"] for item in reused["results"])
    trusted = consume_footprint_resolution_receipt(
        reused["results"][0]["resolution_id"], project, "Custom:PartA",
    )
    assert trusted["validation_mode"] == "trusted_global_binding_fingerprint_v1"
    assert trusted["exact_mpn"] == "DEMO-A"
    assert calls == {"symbol": 0, "footprint": 0}

    (footprints / "Exact.kicad_mod").write_text(
        '(footprint "Exact" (version 20240108) (generator pcbnew) '
        '(pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))',
        encoding="utf-8",
    )
    try:
        consume_footprint_resolution_receipt(
            reused["results"][0]["resolution_id"], project, "Custom:PartA",
        )
    except ValueError as exc:
        assert getattr(exc, "diagnostic")["status"] == "resource_changed"
    else:
        raise AssertionError("trusted receipt accepted a changed footprint resource")
    assert calls == {"symbol": 0, "footprint": 0}


def test_retired_global_binding_is_never_resolved_again(tmp_path: Path, monkeypatch) -> None:
    """Retirement removes the global hit, hard-filters the scan and voids issued receipts."""
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    project = tmp_path / "project"
    footprints = project / "custom.pretty"
    footprints.mkdir(parents=True)
    (project / "custom.kicad_sym").write_text(
        '(kicad_symbol_lib (version 20231120) '
        '(symbol "PartA" (property "Footprint" "CustomPkg:Mirrored")))', encoding="utf-8",
    )
    for name in ("Mirrored", "Correct"):
        (footprints / f"{name}.kicad_mod").write_text(
            f'(footprint "{name}" (version 20240108) (generator pcbnew) '
            '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))',
            encoding="utf-8",
        )
    (project / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Custom") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.kicad_sym") (options "") (descr "")))', encoding="utf-8",
    )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8",
    )
    _use_global_test_tables(project, monkeypatch)
    request = {"reference": "J1", "symbol_lib_id": "Custom:PartA",
               "datasheet_evidence_hash": "sha256:" + "a" * 64,
               "intent": {"exact_mpn": "DEMO-J", "allowed_unconnected_pad_numbers": ["1"]}}
    first = resolve_footprints_batch([request], project)["results"][0]
    trusted = resolve_footprints_batch([request], project)["results"][0]
    assert first["footprint_lib_id"] == "CustomPkg:Mirrored"
    assert trusted["acquisition_mode"] == "global_hit"

    library.global_library.retire_kicad_binding(
        trusted["global_library"]["binding_id"], reason="pin numbering mirrored",
        actor="tester", retire_footprint=True, dry_run=False)

    for resolution_id in (first["resolution_id"], trusted["resolution_id"]):
        with pytest.raises(ValueError) as rejected:
            consume_footprint_resolution_receipt(resolution_id, project, "Custom:PartA")
        assert getattr(rejected.value, "diagnostic")["status"] == "binding_retired"
    with pytest.raises(ValueError, match="global_binding_retired"):
        create_footprint_resolution_receipt("Custom:PartA", "CustomPkg:Mirrored",
                                            "sha256:" + "a" * 64, project, ["1"], "DEMO-J")

    blocked = resolve_footprints_batch([request], project)["results"][0]
    assert blocked["acquisition_mode"] == "indexed_candidate_scan"
    assert blocked["footprint_lib_id"] is None
    diagnostics = blocked["resolution_diagnostics"]
    assert diagnostics["rejected_by"] == {"retired_global_binding": 1}
    assert diagnostics["retired_global_bindings"][0]["retired_reason"] == "pin numbering mirrored"

    rerouted = resolve_footprints_batch([{
        **request, "intent": {**request["intent"],
                              "candidate_lib_ids": ["CustomPkg:Mirrored", "CustomPkg:Correct"]},
    }], project)["results"][0]
    assert rerouted["footprint_lib_id"] == "CustomPkg:Correct"
    assert rerouted["error"] is None and rerouted["resolution_id"]


def test_generic_part_binds_without_mpn_and_mpn_comes_only_from_exact_mpn(
        tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global-library"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    project = tmp_path / "project"
    project.mkdir()
    schematic = project / "generic.kicad_sch"
    create_schematic_file(schematic, "Generic parts")
    evidence = "sha256:" + "f" * 64
    pad = "TestPoint:TestPoint_Pad_D1.0mm"

    with pytest.raises(ValueError, match="not_an_exact_mpn"):
        create_footprint_resolution_receipt("Connector:TestPoint", pad, evidence, project,
                                            exact_mpn="U0TXD")
    batch = resolve_footprints_batch([{
        "reference": "TP1", "symbol_lib_id": "Connector:TestPoint", "datasheet_evidence_hash": evidence,
        "intent": {"exact_mpn": "U0TXD", "candidate_lib_ids": [pad]},
    }], project)["results"][0]
    # A plain ValueError refusal is invalid_request; its reason leads the message.
    assert batch["error"] == "invalid_request"
    assert batch["error_message"].startswith("not_an_exact_mpn")
    assert not (global_root / "manifest.json").exists()

    receipt = create_footprint_resolution_receipt("Connector:TestPoint", pad, evidence, project)
    assert receipt["exact_mpn"] is None
    symbols = [{"reference": "TP1", "lib_id": "Connector:TestPoint", "value": "U0TXD",
                "footprint": pad, "footprint_resolution_id": receipt["resolution_id"],
                "datasheet_evidence_hash": evidence,
                "placement_intent": {"block_id": "debug", "row": 0, "order": 0,
                                     "member_order": 0, "flow": "left_to_right"}}]
    written = batch_add_schematic_symbols(str(schematic), symbols, dry_run=True)
    assert written["success"] is True, written

    # The receipt's exact MPN must equal the write's: never the Value, never a missing MPN.
    mpn_receipt = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", evidence, project, exact_mpn="MPN-A",
    )
    for written_mpn, receipt_id in ((None, mpn_receipt["resolution_id"]),
                                    ("MPN-A", receipt["resolution_id"])):
        with pytest.raises(ValueError) as mismatch:
            consume_footprint_resolution_receipt(receipt_id, project, expected_exact_mpn=written_mpn)
        assert getattr(mismatch.value, "diagnostic")["mismatch_field"] == "exact_mpn"
    with pytest.raises(KicadAutoError, match="exact_mpn"):
        batch_add_schematic_symbols(str(schematic), [{
            **symbols[0], "reference": "R1", "lib_id": "Device:R", "value": "MPN-A",
            "footprint": "Resistor_SMD:R_0603_1608Metric",
            "footprint_resolution_id": mpn_receipt["resolution_id"],
        }], dry_run=True)


def test_resolution_receipt_is_opaque_and_rejects_forgery() -> None:
    receipt = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", "sha256:" + "a" * 64
    )
    assert receipt["contract_valid"] is True
    assert receipt["table_source"] in {"global", "nested"}
    assert consume_footprint_resolution_receipt(
        receipt["resolution_id"], expected_symbol_lib_id="Device:R"
    )["footprint_lib_id"] == "Resistor_SMD:R_0603_1608Metric"
    try:
        consume_footprint_resolution_receipt("forged")
    except ValueError as exc:
        assert "forged" in str(exc)
    else:
        raise AssertionError("forged receipt was accepted")


def test_verified_write_dry_run_executes_candidate_checks(tmp_path: Path) -> None:
    schematic = tmp_path / "candidate.kicad_sch"
    create_schematic_file(schematic, "Candidate")
    before = schematic.read_bytes()
    result = write_schematic(
        schematic,
        [{"op": "add_label", "arguments": {"text": "FLOAT", "position": [25.4, 25.4]}}],
        dry_run=True,
        preserve_topology=False,
    )
    assert result.status == "rejected"
    assert result.rejection.error_code == "validation_rejected"
    assert result.detail["checks"]["delta"]["new_fast_findings"] >= 1
    assert schematic.read_bytes() == before


def test_symbol_and_primitive_footprint_writes_require_validated_path(tmp_path: Path) -> None:
    schematic = tmp_path / "receipt.kicad_sch"
    create_schematic_file(schematic, "Receipt")
    with pytest.raises(KicadAutoError, match="footprint_resolution_id is required"):
        batch_add_schematic_symbols(str(schematic), [{
            "lib_id": "Device:R", "reference": "R1",
            "footprint": "Resistor_SMD:R_0603_1608Metric",
            "placement_intent": {"block_id": "passives", "row": 0, "order": 0,
                                 "member_order": 0, "flow": "left_to_right"},
        }], dry_run=True)
    with pytest.raises(KicadAutoError) as primitive:
        apply_schematic_patch(str(schematic), [{"op": "add_symbol", "arguments": {
            "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
            "footprint": "Resistor_SMD:R_0603_1608Metric",
        }}], dry_run=True)
    assert primitive.value.code == "validated_high_level_tool_required"


def test_placed_symbols_cannot_be_created_or_edited_without_a_footprint(tmp_path: Path) -> None:
    schematic = tmp_path / "missing-footprint.kicad_sch"
    create_schematic_file(schematic, "Missing footprint")
    with pytest.raises(KicadAutoError, match="footprint is required"):
        batch_add_schematic_symbols(str(schematic), [{
            "lib_id": "Device:R", "reference": "R1", "footprint": "",
            "placement_intent": {"block_id": "passives", "row": 0, "order": 0,
                                 "member_order": 0, "flow": "left_to_right"},
        }], dry_run=True)

    apply_operations(schematic, [{"op": "add_symbol", "arguments": {
        "lib_id": "Device:R", "reference": "R1", "position": [50.8, 50.8],
        "footprint": "Resistor_SMD:R_0603_1608Metric", "properties": {}, "unit": 1, "angle": 0,
    }}], dry_run=False)
    with pytest.raises(ValueError, match="cannot be empty"):
        edit_schematic_symbol_properties(
            str(schematic), {"locator": {"reference": "R1"}}, {"Footprint": ""}, dry_run=True)


def test_resolution_receipt_survives_restart_and_rejects_changed_binding(tmp_path: Path) -> None:
    """The receipt is disk-backed and validates the exact write binding after cache loss."""
    project = tmp_path / "project"
    project.mkdir()
    receipt = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", "sha256:" + "c" * 64, project,
    )
    receipt_file = project / ".kicad-auto" / "footprint-resolution-receipts" / f"{receipt['resolution_id']}.json"
    assert receipt_file.is_file()
    library._RESOLUTION_RECEIPTS.clear()  # Simulate a new MCP process.
    restored = consume_footprint_resolution_receipt(
        receipt["resolution_id"], project, "Device:R", "Resistor_SMD:R_0603_1608Metric",
        "sha256:" + "c" * 64,
    )
    assert restored["resolution_id"] == receipt["resolution_id"]
    try:
        consume_footprint_resolution_receipt(
            receipt["resolution_id"], project, "Device:C", "Resistor_SMD:R_0603_1608Metric",
            "sha256:" + "c" * 64,
        )
    except ValueError as exc:
        assert getattr(exc, "diagnostic")["status"] == "binding_mismatch"
    else:
        raise AssertionError("receipt accepted a different symbol binding")

    mpn_receipt = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", "sha256:" + "e" * 64,
        project, exact_mpn="MPN-A",
    )
    with pytest.raises(ValueError) as changed_mpn:
        consume_footprint_resolution_receipt(
            mpn_receipt["resolution_id"], project, "Device:R",
            "Resistor_SMD:R_0603_1608Metric", "sha256:" + "e" * 64,
            expected_exact_mpn="MPN-B",
        )
    assert getattr(changed_mpn.value, "diagnostic")["status"] == "binding_mismatch"


def test_assignment_evidence_revalidates_a_persisted_receipt(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    receipt = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", "sha256:" + "f" * 64,
        project, exact_mpn="MPN-A",
    )
    library._RESOLUTION_RECEIPTS.clear()

    evidence = footprint_assignment_evidence(receipt["resolution_id"], project)

    assert evidence["resolution_receipt"]["receipt_sha256"] == receipt["receipt_sha256"]
    assert evidence["binding_key"] == receipt["binding_key"]
    assert evidence["contract_result"]["valid"] is True
    assert [row["footprint_lib_id"] for row in evidence["candidates"]] == [
        "Resistor_SMD:R_0603_1608Metric"]
    assert evidence["package_evidence"]["pad_count"] == 2
    with pytest.raises(ValueError) as forged:
        footprint_assignment_evidence("forged", project)
    assert getattr(forged.value, "diagnostic")["status"] == "missing"


def test_batch_writer_consumes_persisted_resolution_after_restart(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    schematic = project / "resumed.kicad_sch"
    create_schematic_file(schematic, "Resumed")
    evidence = "sha256:" + "d" * 64
    receipt = create_footprint_resolution_receipt(
        "Device:R", "Resistor_SMD:R_0603_1608Metric", evidence, project,
    )
    library._RESOLUTION_RECEIPTS.clear()
    symbols = [{"reference": "R1", "lib_id": "Device:R",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
                "footprint_resolution_id": receipt["resolution_id"],
                "datasheet_evidence_hash": evidence,
                "placement_intent": {"block_id": "passives", "row": 0, "order": 0,
                                     "member_order": 0, "flow": "left_to_right"}}]
    dry = batch_add_schematic_symbols(str(schematic), symbols, dry_run=True)
    assert dry["success"] is True
    applied = batch_add_schematic_symbols(
        str(schematic), symbols, expected_snapshot_ref=file_sha256(schematic), dry_run=False,
    )
    assert applied["success"] is True


def _described_library(project: Path) -> None:
    """A project library whose parts are only findable by the prose they publish."""
    footprints = project / "custom.pretty"
    footprints.mkdir()
    (footprints / "SW_Push_1TS009.kicad_mod").write_text(
        '(footprint "SW_Push_1TS009" (version 20240108) (generator pcbnew)\n'
        '  (descr "tactile push button, 6x6mm, height=5mm")\n'
        '  (tags "SPST tact switch")\n)', encoding="utf-8"
    )
    (footprints / "SW_Slide_2P.kicad_mod").write_text(
        '(footprint "SW_Slide_2P" (version 20240108) (generator pcbnew)\n'
        '  (descr "slide switch, 6x6mm")\n)', encoding="utf-8"
    )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8"
    )


def _custom_hits(query: str, project: Path, match_mode: str = "auto") -> list[str]:
    return [item["lib_id"] for item in search_footprints(query, 100, project, match_mode=match_mode)
            if item["library"] == "CustomPkg"]


def test_search_matches_terms_the_library_id_cannot_carry(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _described_library(project)

    assert _custom_hits("SW_Push tactile 6mm", project) == ["CustomPkg:SW_Push_1TS009"]
    # A term present only in tags is a filter like any other.
    assert _custom_hits("tact switch", project) == ["CustomPkg:SW_Push_1TS009"]
    # Prose is additive: a term the id does carry still selects on the id alone.
    assert set(_custom_hits("SW 6mm", project)) == {"CustomPkg:SW_Push_1TS009",
                                                    "CustomPkg:SW_Slide_2P"}
    # No footprint is both: the strict filter finds nothing, while the default falls back to the
    # partial matches instead of an empty answer.
    assert _custom_hits("tactile slide", project, "all") == []


def test_search_falls_back_to_partial_matches_when_no_footprint_matches_every_term(
        tmp_path: Path, monkeypatch) -> None:
    # Only the project library is visible, so no installed footprint is both tactile and slide.
    monkeypatch.setattr("kicad_auto_mcp.core.library_tables._global_table_candidates",
                        lambda kind, major: [])
    project = tmp_path / "project"
    project.mkdir()
    _described_library(project)

    assert _custom_hits("tactile slide", project, "all") == []
    hits = {item["lib_id"]: item["matched_terms"]
            for item in search_footprints("tactile slide", 100, project)}
    assert hits == {"CustomPkg:SW_Push_1TS009": ["tactile"],
                    "CustomPkg:SW_Slide_2P": ["slide"]}


def test_search_ranks_library_id_matches_above_prose_matches(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    footprints = project / "custom.pretty"
    footprints.mkdir()
    (footprints / "Tactile_SW.kicad_mod").write_text(
        '(footprint "Tactile_SW" (version 20240108) (generator pcbnew))', encoding="utf-8"
    )
    (footprints / "SW_Push_1TS009.kicad_mod").write_text(
        '(footprint "SW_Push_1TS009" (version 20240108) (generator pcbnew)\n'
        '  (descr "tactile push button"))', encoding="utf-8"
    )
    (project / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "CustomPkg") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.pretty") (options "") (descr "")))', encoding="utf-8"
    )

    assert _custom_hits("tactile", project) == ["CustomPkg:Tactile_SW",
                                                "CustomPkg:SW_Push_1TS009"]


def test_symbol_search_matches_ki_keywords_and_description(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "custom.kicad_sym").write_text(
        '(kicad_symbol_lib (version 20231120)\n'
        '  (symbol "MP1470"\n'
        '    (property "ki_keywords" "buck regulator")\n'
        '    (property "ki_description" "synchronous step-down converter")\n'
        '    (symbol "MP1470_0_1")\n  )\n'
        '  (symbol "LM358"\n'
        '    (property "ki_description" "dual operational amplifier")\n  )\n)',
        encoding="utf-8",
    )
    (project / "sym-lib-table").write_text(
        '(sym_lib_table (lib (name "Custom") (type "KiCad") '
        '(uri "${KIPRJMOD}/custom.kicad_sym") (options "") (descr "")))', encoding="utf-8"
    )

    def hits(query: str, match_mode: str = "all") -> list[str]:
        return [item["lib_id"] for item in library_index.search_symbols(
            query, 100, project, match_mode=match_mode) if item["library"] == "Custom"]

    # The name term selects the symbol; the second term exists only in its published prose.
    assert hits("MP1470 buck") == ["Custom:MP1470"]
    assert hits("MP1470 step-down") == ["Custom:MP1470"]
    assert hits("LM358 amplifier") == ["Custom:LM358"]
    # Each symbol keeps its own prose: MP1470's keywords must not describe LM358.
    assert hits("LM358 buck") == []
    assert hits("MP1470 amplifier") == []


def test_library_index_survives_a_server_restart_without_rescanning(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _described_library(project)

    built = library_index._build_index("footprint", project)
    library_index._INDEX_CACHE.clear()
    library_index._INDEX_BY_HASH.clear()

    def refuse(*args, **kwargs):
        raise AssertionError("library directories rescanned despite a valid on-disk index")

    original = Path.glob
    try:
        Path.glob = refuse  # type: ignore[method-assign]
        restored = library_index._build_index("footprint", project)
    finally:
        Path.glob = original  # type: ignore[method-assign]

    assert restored["items"] == built["items"]
    assert restored["search_text"] == built["search_text"]
    assert restored["library_index_hash"] == built["library_index_hash"]


def test_library_index_cache_is_dropped_when_the_library_changes(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _described_library(project)
    built = library_index._build_index("footprint", project)

    (project / "custom.pretty" / "SW_Rotary.kicad_mod").write_text(
        '(footprint "SW_Rotary" (version 20240108) (generator pcbnew))', encoding="utf-8"
    )
    library_index._INDEX_CACHE.clear()
    library_index._INDEX_BY_HASH.clear()
    rebuilt = library_index._build_index("footprint", project)

    assert rebuilt["count"] == built["count"] + 1
    assert rebuilt["library_index_hash"] != built["library_index_hash"]
    assert "CustomPkg:SW_Rotary" in {item["lib_id"] for item in rebuilt["items"]}


def test_global_binding_installs_instead_of_reauthoring(tmp_path: Path, monkeypatch) -> None:
    """2026-11-23 (rec12): a module already bound in the global library was rebuilt from its pin
    table and its footprint hand-copied in every run. With a binding present the authoring tool
    refuses, and install-component makes the next project resolve the part as a global hit."""
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))

    def board(name: str) -> tuple[Path, dict]:
        project = tmp_path / name
        (project / "sources").mkdir(parents=True)
        (project / f"{name}.kicad_pro").write_text("{}", encoding="utf-8")
        source = project / "sources" / "pins.md"
        source.write_text("| 1 | 3V3 |\n| 2 | GND |\n", encoding="utf-8")
        return project, {"source_id": "source.test", "sha256": file_sha256(source),
                         "local_path": "sources/pins.md"}

    first, source = board("first")
    pretty = first / "libraries" / "Stamp.pretty"
    pretty.mkdir(parents=True)
    (pretty / "Stamp.kicad_mod").write_text(
        '(footprint "Stamp"\n\t(version 20241229)\n\t(layer "F.Cu")\n'
        '\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n'
        '\t(pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu"))\n)\n', encoding="utf-8")
    authoring = dict(
        library_nickname="Stamp", symbol_name="Stamp", footprint_lib_id="Stamp:Stamp",
        pins=[{"number": "1", "name": "3V3", "electrical_type": "power_in"},
              {"number": "2", "name": "GND", "electrical_type": "power_in"}],
        user_lock_id="lock.stamp", properties={"MPN": "DEMO-STAMP"},
        footprint_library={"nickname": "Stamp", "path": "libraries/Stamp.pretty"}, dry_run=False)
    assert create_project_symbol_from_pin_table(
        project_dir=str(first), vendor_source=source, **authoring)["success"]
    # Publishing happens when the part resolves through a global table.
    _use_global_test_tables(first, monkeypatch)
    request = {"reference": "U1", "symbol_lib_id": "Stamp:Stamp",
               "intent": {"exact_mpn": "DEMO-STAMP", "datasheet_evidence_hash": "sha256:" + "a" * 64}}
    assert resolve_footprints_batch([request], first)["results"][0]["error"] is None
    monkeypatch.setattr("kicad_auto_mcp.core.library_tables._global_table_candidates",
                        lambda kind, major: [])

    second, source = board("second")
    refused = create_project_symbol_from_pin_table(
        project_dir=str(second), vendor_source=source, **authoring)
    assert refused["error_code"] == "global_binding_exists"
    assert refused["recovery_action"]["kind"] == "run_command"
    assert not (second / "libraries").exists()

    install = library.global_library.install_component
    assert install("DEMO-STAMP", second)["dry_run"] and not (second / "libraries").exists()
    installed = install("DEMO-STAMP", second, dry_run=False)
    assert installed["status"] == "installed"
    for relative in ("Stamp.kicad_sym", "Stamp.pretty/Stamp.kicad_mod"):
        assert (second / "libraries" / relative).read_bytes() == \
            (first / "libraries" / relative).read_bytes()
    manifest = json.loads((second / "libraries" / "manifest.json").read_text(encoding="utf-8"))
    assert not schema_errors(manifest, load_public_schema("project_library_manifest.v1"))
    assert manifest["installed_bindings"][0]["binding_id"] == installed["binding_id"]

    hit = resolve_footprints_batch([request], second)["results"][0]
    assert (hit["acquisition_mode"], hit["footprint_lib_id"]) == ("global_hit", "Stamp:Stamp")
    assert install("DEMO-STAMP", second, dry_run=False)["status"] == "unchanged"
