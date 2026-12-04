"""Targeted library-table views and natural multi-word symbol search.

Both are fast: the global KiCad tables are replaced by a temporary one, so no test reads the
developer's installed libraries.
"""

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.sch.library import symbol_info
import kicad_auto_mcp.sch.library_index as library_index
import kicad_auto_mcp.core.library_tables as library_tables
from kicad_auto_mcp.core.hash_utils import canonical_json_sha256
from kicad_auto_mcp.tools.read_tools import resolve_effective_library_tables, search_symbols


def _lib(name: str, uri: str) -> str:
    return f'(lib (name "{name}") (type "KiCad") (uri "{uri}") (options "") (descr ""))'


@pytest.fixture
def isolated_globals(tmp_path: Path, monkeypatch) -> Path:
    """Point KiCad's global sym/fp-lib-table at a temporary directory."""
    root = tmp_path / "global"
    root.mkdir()
    monkeypatch.setattr(library_tables, "_global_table_candidates", lambda kind, major: [
        root / ("sym-lib-table" if kind == "symbol" else "fp-lib-table")])
    library_index._INDEX_CACHE.clear()
    return root


def _write_tables(tmp_path: Path, global_root: Path) -> Path:
    for name in ("Device", "Power_Management", "Shared"):
        (global_root / f"{name}.kicad_sym").write_text("(kicad_symbol_lib (version 20231120))")
    (global_root / "sym-lib-table").write_text("(sym_lib_table " + " ".join(
        _lib(name, str(global_root / f"{name}.kicad_sym"))
        for name in ("Device", "Power_Management", "Shared")) + ")", encoding="utf-8")
    (global_root / "Package_SMD.pretty").mkdir()
    (global_root / "fp-lib-table").write_text(
        "(fp_lib_table " + _lib("Package_SMD", str(global_root / "Package_SMD.pretty")) + ")",
        encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    for name in ("custom", "shared", "nested"):
        (project / f"{name}.kicad_sym").write_text("(kicad_symbol_lib (version 20231120))")
    (project / "nested-sym-lib-table").write_text(
        "(sym_lib_table " + _lib("Nested", "${KIPRJMOD}/nested.kicad_sym") + ")", encoding="utf-8")
    (project / "sym-lib-table").write_text("(sym_lib_table " + " ".join([
        _lib("Custom", "${KIPRJMOD}/custom.kicad_sym"),
        _lib("Shared", "${KIPRJMOD}/shared.kicad_sym"),
        '(lib (name "NestedTable") (type "Table") (uri "${KIPRJMOD}/nested-sym-lib-table") '
        '(options "") (descr ""))']) + ")", encoding="utf-8")
    (project / "custom.pretty").mkdir()
    (project / "fp-lib-table").write_text(
        "(fp_lib_table " + _lib("CustomPkg", "${KIPRJMOD}/custom.pretty") + ")", encoding="utf-8")
    return project


def _nicknames(tables: dict, kind: str) -> set[str]:
    return {entry["nickname"] for entry in tables[kind]}


def test_filter_library_tables_by_scope_and_nickname(tmp_path: Path, isolated_globals: Path) -> None:
    project = _write_tables(tmp_path, isolated_globals)
    resolved = library_tables.resolve_effective_library_tables(project, 10)

    # The scope map is derived data kept out of the hash, so existing receipts stay bound.
    unscoped = {key: value for key, value in resolved.items()
                if key not in {"entry_scopes", "table_hash"}}
    assert resolved["table_hash"] == canonical_json_sha256(unscoped)

    project_view = library_tables.filter_library_tables(resolved, scope="project")
    # A project entry overriding a global nickname and a nested project table are project scope.
    assert _nicknames(project_view["tables"], "symbol") == {"Custom", "Shared", "Nested"}
    assert _nicknames(project_view["tables"], "footprint") == {"CustomPkg"}
    assert {entry["table_scope"] for entry in project_view["tables"]["symbol"]} == {"project"}
    assert [item["nickname"] for item in project_view["nickname_collisions"]] == ["Shared"]

    global_view = library_tables.filter_library_tables(resolved, scope="global",
                                                       table_kinds=["symbol"])
    assert _nicknames(global_view["tables"], "symbol") == {"Device", "Power_Management"}
    assert "footprint" not in global_view["tables"]
    assert global_view["nickname_collisions"] == []

    named = library_tables.filter_library_tables(resolved, names=["device"], name_prefix="Cust")
    assert _nicknames(named["tables"], "symbol") == {"Device", "Custom"}
    assert _nicknames(named["tables"], "footprint") == {"CustomPkg"}
    assert named["matched_counts"] == {"symbol": 2, "footprint": 1}
    assert named["counts"] == {"symbol": 5, "footprint": 2}

    with pytest.raises(ValueError):
        library_tables.filter_library_tables(resolved, scope="local")
    with pytest.raises(ValueError):
        library_tables.filter_library_tables(resolved, table_kinds=["model"])


def test_library_table_tool_filters_every_profile_and_keeps_the_complete_artifact(
        tmp_path: Path, isolated_globals: Path) -> None:
    project = _write_tables(tmp_path, isolated_globals)

    summary = resolve_effective_library_tables(str(project), 10, scope="project",
                                               table_kinds=["symbol"])
    assert summary["success"] and summary["response_profile"] == "summary"
    assert summary["matched_counts"] == {"symbol": 3}
    assert sorted(summary["matched_nicknames"]["symbol"]) == ["Custom", "Nested", "Shared"]
    assert summary["matched_nicknames_truncated"] is False
    assert "scope" in summary["available_filters"]
    assert summary["selected"] is None
    # The persisted artifact remains the complete, unfiltered resolution.
    artifact = json.loads(Path(summary["artifact_path"]).read_text(encoding="utf-8"))
    assert _nicknames(artifact["tables"], "symbol") == {"Device", "Power_Management", "Shared",
                                                        "Custom", "Nested"}
    assert artifact["table_hash"] == summary["table_hash"]

    unfiltered = resolve_effective_library_tables(str(project), 10)
    assert "matched_nicknames" not in unfiltered
    assert unfiltered["counts"] == unfiltered["matched_counts"] == {"symbol": 5, "footprint": 2}

    refused = resolve_effective_library_tables(str(project), 10, response_profile="scoped")
    assert not refused["success"] and refused["error_code"] == "scope_required"
    assert "scope" in refused["reason"]["available_filters"]
    scoped = resolve_effective_library_tables(str(project), 10, response_profile="scoped",
                                              names=["Device"])
    assert _nicknames(scoped["selected"], "symbol") == {"Device"}
    assert scoped["selected"]["footprint"] == []

    full = resolve_effective_library_tables(str(project), 10, response_profile="full",
                                            name_prefix="power")
    assert _nicknames(full["tables"], "symbol") == {"Power_Management"}
    assert full["tables"]["footprint"] == []
    assert full["filters"]["name_prefix"] == "power"
    assert full["table_hash"] == summary["table_hash"]
    complete = resolve_effective_library_tables(str(project), 10, response_profile="full")
    assert len(complete["tables"]["symbol"]) == 5 and "entry_scopes" not in complete
    assert len(json.dumps(full)) < len(json.dumps(complete))


_POWER_LIBRARY = """(kicad_symbol_lib
\t(version 20251024)
\t(generator "kicad_symbol_editor")
\t(symbol "AP2171W"
\t\t(property "Reference" "U"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "Footprint" "Package_TO_SOT_SMD:SOT-23-5"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "Description" "Current limited power switch, single channel, SOT-23-5"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "ki_keywords" "Limit USB Active High"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "ki_fp_filters" "SOT?23*"
\t\t\t(at 0 0 0)
\t\t)
\t\t(symbol "AP2171W_0_1"
\t\t\t(rectangle (start -5 5) (end 5 -5))
\t\t)
\t\t(symbol "AP2171W_1_1"
\t\t\t(pin power_out line (at 7 2 180) (length 2)
\t\t\t\t(name "OUT" (effects (font (size 1 1))))
\t\t\t\t(number "1" (effects (font (size 1 1))))
\t\t\t)
\t\t\t(pin open_collector line (at 7 0 180) (length 2)
\t\t\t\t(name "~{FLG}" (effects (font (size 1 1))))
\t\t\t\t(number "3" (effects (font (size 1 1))))
\t\t\t)
\t\t\t(pin input line (at -7 0 0) (length 2)
\t\t\t\t(name "EN" (effects (font (size 1 1))))
\t\t\t\t(number "4" (effects (font (size 1 1))))
\t\t\t)
\t\t)
\t)
\t(symbol "AP2161W"
\t\t(extends "AP2171W")
\t\t(property "Description" "Current limited power switch, active low enable"
\t\t\t(at 0 0 0)
\t\t)
\t)
\t(symbol "FilterOnly"
\t\t(property "Description" "load switch"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "ki_fp_filters" "SOT?23*"
\t\t\t(at 0 0 0)
\t\t)
\t)
\t(symbol "LM358"
\t\t(property "Footprint" "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "Description" "Low-Power, Dual Operational Amplifier"
\t\t\t(at 0 0 0)
\t\t)
\t)
)
"""


def _power_project(tmp_path: Path) -> Path:
    project = tmp_path / "power-project"
    project.mkdir()
    (project / "power.kicad_sym").write_text(_POWER_LIBRARY, encoding="utf-8")
    (project / "sym-lib-table").write_text(
        "(sym_lib_table " + _lib("Power", "${KIPRJMOD}/power.kicad_sym") + ")", encoding="utf-8")
    return project


def test_symbol_records_carry_description_package_and_pins() -> None:
    records = {name: (prose, package, pins)
               for name, prose, package, pins in library_index._symbol_records(_POWER_LIBRARY)}

    assert list(records) == ["AP2171W", "AP2161W", "FilterOnly", "LM358"]
    prose, package, pins = records["AP2171W"]
    # KiCad 8+ writes the description as "Description", not "ki_description".
    assert "power switch" in prose and "Limit USB" in prose
    assert package == "Package_TO_SOT_SMD:SOT-23-5 SOT?23*"
    # Unit pins belong to the symbol, without overbar markup.
    assert pins == "OUT FLG EN"
    # A derived symbol keeps its own description and inherits pins and package.
    assert records["AP2161W"] == ("Current limited power switch, active low enable",
                                  package, pins)


def test_natural_query_with_a_noise_word_returns_ranked_partial_matches(
        tmp_path: Path, isolated_globals: Path) -> None:
    project = _power_project(tmp_path)

    def lib_ids(query: str, **options) -> list[str]:
        return [item["lib_id"] for item in
                library_index.search_symbols(query, 20, project, **options)]

    # "flag" names no field (the pin is FLG), which used to empty the whole answer.
    results = library_index.search_symbols("power switch SOT-23-5 flag", 20, project)
    assert [item["lib_id"] for item in results[:2]] == ["Power:AP2161W", "Power:AP2171W"]
    assert results[0]["matched_terms"] == ["power", "switch", "sot-23-5"]
    assert results[0]["unmatched_terms"] == ["flag"]
    # AP2161W's own description names no package: it matches through the inherited Footprint.
    assert results[0]["match_fields"] == {"power": "library", "switch": "description",
                                          "sot-23-5": "package"}
    # FilterOnly matches the same three terms, but SOT-23-5 only through its SOT?23* glob, which
    # does not carry the "5" as a whole token.  More matched terms rank first: the op-amp shares
    # only the library nickname.
    assert results[2]["lib_id"] == "Power:FilterOnly"
    assert results[2]["match_fields"]["sot-23-5"] == "package"
    assert results[-1]["lib_id"] == "Power:LM358"
    assert results[-1]["matched_terms"] == ["power"]
    assert lib_ids("power switch SOT-23-5 flag", match_mode="all") == []

    # When complete matches exist, auto keeps only them; any appends the partial ones.
    complete = ["Power:AP2161W", "Power:AP2171W", "Power:FilterOnly"]
    assert lib_ids("power switch SOT-23-5") == complete
    assert lib_ids("power switch SOT-23-5", match_mode="any") == [*complete, "Power:LM358"]
    with pytest.raises(ValueError):
        library_index.search_symbols("power", 20, project, match_mode="some")


def test_package_terms_match_without_separators_and_through_fp_filters(
        tmp_path: Path, isolated_globals: Path) -> None:
    project = _power_project(tmp_path)

    hits = library_index.search_symbols("switch SOT23-5", 20, project)
    by_id = {item["lib_id"]: item["match_fields"] for item in hits}
    assert set(by_id) == {"Power:AP2171W", "Power:AP2161W", "Power:FilterOnly"}
    # FilterOnly has no Footprint and no package in its prose: only the SOT?23* glob carries it.
    assert by_id["Power:FilterOnly"]["sot23-5"] == "package"

    filtered = library_index.search_symbols("switch", 20, project, package="SOT-23-5")
    assert {item["lib_id"] for item in filtered} == set(by_id)
    soic = library_index.search_symbols("", 20, project, package="SOIC-8")
    assert [item["lib_id"] for item in soic] == ["Power:LM358"]


def test_pin_names_are_searchable_and_filterable(tmp_path: Path, isolated_globals: Path) -> None:
    project = _power_project(tmp_path)

    flg = library_index.search_symbols("FLG", 20, project)
    assert [item["lib_id"] for item in flg] == ["Power:AP2161W", "Power:AP2171W"]
    assert flg[0]["match_fields"] == {"flg": "pins"}
    # Pin names match exactly, never as a fragment of a longer pin.
    assert library_index.search_symbols("FL", 20, project, match_mode="all") == []

    with_pins = library_index.search_symbols("switch", 20, project, pin_names=["~{FLG}", "en"])
    assert [item["lib_id"] for item in with_pins] == ["Power:AP2161W", "Power:AP2171W"]
    assert library_index.search_symbols("switch", 20, project, pin_names=["VIN"]) == []


def test_whole_token_matches_rank_above_fragment_matches() -> None:
    items = [{"lib_id": f"{library}:{name}", "library": library, "name": name}
             for library, name in (("Connector", "SD_Card_Device"), ("Device", "R_US"),
                                   ("Device", "R"), ("Device", "Buzzer"))]

    ranked = [item["lib_id"] for item in
              library_index._search_index({"items": items}, "Device R", 20)]

    # "r" is only a fragment of "card" and "buzzer"; Device:R and Device:R_US carry it whole.
    assert ranked[:2] == ["Device:R", "Device:R_US"]
    assert set(ranked) == {item["lib_id"] for item in items}


def test_search_tool_reports_the_match_outcome_per_profile(
        tmp_path: Path, isolated_globals: Path) -> None:
    project = _power_project(tmp_path)
    query = "power switch SOT-23-5 flag"

    summary = search_symbols(query, 5, str(project))
    assert summary["selected"][:2] == ["Power:AP2161W", "Power:AP2171W"]
    assert summary["match"] == {"mode": "auto", "result": "partial",
                                "terms": ["power", "switch", "sot-23-5", "flag"],
                                "terms_matched_by_no_result": ["flag"]}
    assert "results" not in summary and "matches" not in summary

    scoped = search_symbols(query, 5, str(project), response_profile="scoped")
    assert scoped["results"][0] == {
        "lib_id": "Power:AP2161W", "matched_terms": ["power", "switch", "sot-23-5"],
        "unmatched_terms": ["flag"],
        "match_fields": {"power": "library", "switch": "description", "sot-23-5": "package"},
    }

    full = search_symbols(query, 5, str(project), response_profile="full", match_mode="all")
    assert full["count"] == 0 and full["match"]["result"] == "none"
    assert full["match_mode"] == "all"

    complete = search_symbols("power switch", 5, str(project), pin_names=["FLG"])
    assert complete["match"]["result"] == "all_terms"
    # The request is part of the content-addressed artifact, so filters never share one.
    assert complete["artifact_id"] != search_symbols("power switch", 5, str(project))["artifact_id"]


def test_symbol_index_cache_round_trips_search_fields_and_ignores_older_schemas(
        tmp_path: Path, isolated_globals: Path) -> None:
    project = _power_project(tmp_path)
    built = library_index.refresh_symbol_index(project, 10)
    assert built["pin_text"]["Power:AP2171W"] == "OUT FLG EN"
    key = ("symbol", str(project), library_tables.kicad_config_version(10))
    cache_path = library_index._index_cache_path(key)
    assert cache_path is not None and cache_path.is_file()

    library_index._INDEX_CACHE.clear()
    library_index._INDEX_BY_HASH.clear()
    restored = library_index.library_index_status("symbol", project, 10)
    assert restored is not built
    for field in ("search_text", "package_text", "pin_text"):
        assert restored[field] == built[field]

    stale = json.loads(cache_path.read_text(encoding="utf-8"))
    stale["schema_version"] = "kicad_auto_library_index.v1"
    cache_path.write_text(json.dumps(stale), encoding="utf-8")
    entries, signature = library_tables.library_entries("symbol", project, 10)
    assert library_index._load_index_from_disk(key, signature) is None


def test_unpacked_library_resolves_inherited_resources(tmp_path: Path, isolated_globals: Path,
                                                       monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = isolated_globals / "Power.kicad_symdir"
    directory.mkdir()
    (isolated_globals / "sym-lib-table").write_text(
        "(sym_lib_table " + _lib("Power", str(directory)) + ")")
    # KiCad resolves a symbol by its definition, even when its parent is in a
    # differently named, multi-symbol member of the library.
    base_file = directory / "family.kicad_sym"
    base_file.write_text(_POWER_LIBRARY)
    (directory / "Alias.kicad_sym").write_text(
        '(kicad_symbol_lib (version 20251024) (symbol "Alias" (extends "AP2171W")))')
    tables = library_tables.resolve_effective_library_tables(tmp_path)["tables"]["symbol"]
    assert library_tables.exact_library_item("symbol", "Power:Missing", tables) is None
    assert symbol_info("Power:LM358", tmp_path)["path"] == str(base_file)
    alias = symbol_info("Power:Alias", tmp_path)
    assert {pin["name"] for pin in alias["pins"]} == {"OUT", "~{FLG}", "EN"}
    index = library_index.refresh_symbol_index(tmp_path)
    library_index._INDEX_CACHE.clear()
    library_index._INDEX_BY_HASH.clear()
    restored = library_index.library_index_status("symbol", tmp_path)
    assert symbol_info("Power:Alias", tmp_path, restored)["path"] == alias["path"]
    assert "OUT" in index["pin_text"]["Power:Alias"]

    # ERC and resolution receipts hash this resource. A parent-only edit must
    # change the resource the exact lookup binds, including the inherited pin.
    base_file.write_text(_POWER_LIBRARY.replace('"OUT"', '"OUT2"'))
    updated = symbol_info("Power:Alias", tmp_path)
    assert updated["path"] != alias["path"]
    assert "OUT2" in {pin["name"] for pin in updated["pins"]}
