import json
from pathlib import Path

from kicad_auto_mcp.tools.read_tools import get_symbol_info, refresh_footprint_index, resolve_footprints_batch, validate_symbol_footprint_contract


def test_get_symbol_info_defaults_to_artifact_backed_summary(tmp_path: Path, monkeypatch) -> None:
    pins = [{"number": str(index), "name": f"PIN_{index}", "electrical_type": "input"}
            for index in range(1, 38)]
    monkeypatch.setattr("kicad_auto_mcp.tools.read_tools.symbol_info", lambda *args, **kwargs: {
        "lib_id": "Demo:Large", "properties": {"Value": "Large", "Footprint": "Demo:QFN"},
        "extends": None, "pins": pins, "path": "/library/demo.kicad_sym",
    })

    summary = get_symbol_info("Demo:Large", str(tmp_path))
    scoped = get_symbol_info(
        "Demo:Large", str(tmp_path), response_profile="scoped", pin_numbers=["2", "37"],
    )
    full = get_symbol_info("Demo:Large", str(tmp_path), response_profile="full")

    assert summary["selected"]["pin_count"] == 37
    assert "pins" not in summary["selected"]
    assert summary["response_hash"].startswith("sha256:")
    artifact = Path(summary["artifact_path"])
    assert artifact.is_file()
    assert len(json.loads(artifact.read_text(encoding="utf-8"))["symbol"]["pins"]) == 37
    assert [pin["number"] for pin in scoped["selected"]["pins"]] == ["2", "37"]
    assert len(full["symbol"]["pins"]) == 37


def test_resolve_footprints_batch_summary_keeps_only_selections(tmp_path: Path, monkeypatch) -> None:
    detailed = {
        "success": True, "count": 37, "library_index_hash": "index-hash",
        "library_table_hash": "table-hash", "results": [
            {
                "component_id": f"U{index}", "symbol_lib_id": "Demo:Part",
                "exact_mpn": f"MPN-{index}", "binding_key": f"binding-{index}",
                "best_candidate": {"footprint_lib_id": "Demo:QFN", "package_evidence": {
                    "pads": [{"number": str(pad)} for pad in range(64)],
                }},
                "global_library": {"very_large": list(range(200))},
                "resolution_id": f"receipt-{index}", "receipt_error": None,
                "acquisition_mode": "indexed_candidate_scan", "error": None,
            }
            for index in range(37)
        ],
    }
    monkeypatch.setattr("kicad_auto_mcp.tools.read_tools.library_resolve_footprints_batch",
                        lambda *args, **kwargs: detailed)

    summary = resolve_footprints_batch([], str(tmp_path))
    scoped = resolve_footprints_batch(
        [], str(tmp_path), response_profile="scoped", component_ids=["U7"],
    )

    assert summary["count"] == 37
    assert summary["blockers"] == []
    assert summary["selected"][0] == {
        "component_id": "U0", "symbol_lib_id": "Demo:Part",
        "exact_mpn": "MPN-0", "footprint_lib_id": "Demo:QFN",
        "binding_key": "binding-0", "resolution_id": "receipt-0",
        "acquisition_mode": "indexed_candidate_scan",
    }
    assert summary["artifact_path"]
    assert scoped["count"] == 1 and scoped["selected"][0]["component_id"] == "U7"


def test_library_index_and_contract_reads_follow_response_profiles(
        tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("kicad_auto_mcp.tools.read_tools.library_refresh_footprint_index", lambda *args, **kwargs: {
        "library_index_hash": "sha256:index", "count": 2,
        "items": [{"lib_id": "Demo:A", "path": "/a"},
                  {"lib_id": "Demo:B", "path": "/b"}],
    })
    monkeypatch.setattr("kicad_auto_mcp.tools.read_tools.library_validate_contract", lambda *args, **kwargs: {
        "valid": False,
        "issues": [{"code": "extra_pad", "blocking": True, "pads": list(range(40))}],
    })

    index = refresh_footprint_index(str(tmp_path))
    scoped_index = refresh_footprint_index(
        str(tmp_path), response_profile="scoped", lib_ids=["Demo:B"],
    )
    contract = validate_symbol_footprint_contract("Demo:S", "Demo:F")

    assert "items" not in index and index["artifact_path"]
    assert scoped_index["selected"] == [{"lib_id": "Demo:B", "path": "/b"}]
    assert contract["selected"]["valid"] is False
    assert contract["selected"]["issue_count"] == 1
    assert contract["blockers"][0]["code"] == "extra_pad"
