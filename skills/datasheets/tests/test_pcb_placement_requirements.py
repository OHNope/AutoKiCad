import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_global_library(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))


SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
FIXTURES_DIR = Path(__file__).parent / "fixtures"
sys.path.insert(0, str(SCRIPTS_DIR))

from datasheet_extract_cache import (  # noqa: E402
    EXTRACTION_VERSION,
    _sanitize_mpn,
    cache_extraction,
    get_cached_extraction,
    is_extraction_stale,
    validate_extraction,
)
from datasheet_features import (  # noqa: E402
    extraction_coverage,
    get_pcb_placement_requirements,
    is_extraction_available,
    pcb_placement_availability,
)
from datasheet_score import score_extraction  # noqa: E402


def _fixture(name):
    return json.loads((FIXTURES_DIR / name).read_text())


def _cache(tmp_path, extraction):
    extract_dir = tmp_path / "datasheets" / "extracted"
    cache_extraction(extract_dir, extraction["mpn"], deepcopy(extraction))
    return extract_dir


def test_project_cache_miss_reuses_global_exact_mpn(tmp_path):
    extraction = _fixture("esp32-s3-wroom-1.json")
    producer_dir = tmp_path / "producer" / "extracted"
    cache_extraction(producer_dir, extraction["mpn"], deepcopy(extraction))

    reused = get_cached_extraction(tmp_path / "consumer" / "extracted", extraction["mpn"])

    extraction_files = [path for path in producer_dir.glob("*.json")
                        if path.name != "manifest.json"]
    assert len(extraction_files) == 1
    assert extraction_files[0].is_symlink()
    assert extraction_files[0].resolve().is_relative_to(tmp_path / "global-library")
    assert reused["mpn"] == extraction["mpn"]
    consumer_files = [path for path in (tmp_path / "consumer" / "extracted").glob("*.json")
                      if path.name != "manifest.json"]
    assert len(consumer_files) == 1 and consumer_files[0].is_symlink()
    consumer_manifest = json.loads(
        (tmp_path / "consumer" / "extracted" / "manifest.json").read_text(encoding="utf-8")
    )
    assert next(iter(consumer_manifest["extractions"].values()))["resource_owner"] == "global_library"


def _ordinary_regulator(mpn="GENERIC-LDO-1"):
    return {
        "mpn": mpn,
        "manufacturer": "Example",
        "category": "linear_regulator",
        "topology": "ldo",
        "pins": [
            {"number": "1", "name": "VIN", "function": "VIN", "description": "Input"},
            {"number": "2", "name": "GND", "function": "GND", "description": "Ground"},
            {"number": "3", "name": "VOUT", "function": "VOUT", "description": "Output"},
        ],
        "features": {"has_pg": False, "has_soft_start": None, "iss_time_us": None},
        "absolute_maximum_ratings": {"vin_max_v": 6.0, "junction_temp_max_c": 150},
        "recommended_operating_conditions": {
            "vin_min_v": 2.0, "vin_max_v": 5.5,
            "temp_min_c": -40, "temp_max_c": 85,
        },
        "electrical_characteristics": {
            "vref_v": 3.3, "quiescent_current_ua": 50,
            "dropout_mv": 200, "output_current_max_ma": 500,
        },
        "application_circuit": {
            "topology": "ldo",
            "input_cap_recommended": "1uF",
            "output_cap_recommended": "1uF",
            "notes": ["Place capacitors close to the device"],
        },
        "spice_specs": {"vref": 3.3, "dropout_mv": 200},
        "extraction_metadata": {
            "extraction_version": EXTRACTION_VERSION,
            "extraction_score": 9.0,
            "retry_count": 0,
        },
    }


def test_wroom_1_fixture_returns_onboard_pcb_antenna(tmp_path):
    extraction = _fixture("esp32-s3-wroom-1.json")
    assert validate_extraction(extraction) == []
    placement = get_pcb_placement_requirements(
        extraction["mpn"], extract_dir=_cache(tmp_path, extraction)
    )
    assert placement["antenna_type"] == "onboard_pcb"
    assert placement["coordinate_system"]["kind"] == "footprint_local"


def test_wroom_1u_fixture_does_not_inherit_wroom_1_keepout(tmp_path):
    extract_dir = _cache(tmp_path, _fixture("esp32-s3-wroom-1.json"))
    cache_extraction(
        extract_dir,
        "ESP32-S3-WROOM-1U",
        _fixture("esp32-s3-wroom-1u.json"),
    )

    onboard = get_pcb_placement_requirements(
        "ESP32-S3-WROOM-1", extract_dir=extract_dir
    )
    external = get_pcb_placement_requirements(
        "ESP32-S3-WROOM-1U", extract_dir=extract_dir
    )
    assert onboard["antenna_type"] == "onboard_pcb"
    assert external["antenna_type"] == "external_connector"
    assert external["antenna_physical_region"]["status"] == "not_applicable"
    assert external["antenna_keepout_region"]["status"] == "not_applicable"
    assert external["clearance_requirements"] == []
    assert external["applies_to_mpns"] == ["ESP32-S3-WROOM-1U"]
    assert get_pcb_placement_requirements(
        "ESP32-S3-WROOM", extract_dir=extract_dir
    ) is None


def test_parts_without_placement_remain_compatible(tmp_path):
    extraction = _ordinary_regulator()
    extract_dir = _cache(tmp_path, extraction)

    assert is_extraction_available(extraction["mpn"], extract_dir=extract_dir)
    assert get_pcb_placement_requirements(extraction["mpn"], extract_dir=extract_dir) is None
    result = score_extraction(extraction, expected_pin_count=3)
    assert result["pcb_placement"] is None
    assert result["sufficient"] is True

    resistor = {
        "mpn": "GENERIC-10K-RESISTOR",
        "manufacturer": "Example",
        "category": "resistor",
        "topology": "other",
        "pins": [
            {"number": "1", "name": "1", "type": "passive", "description": "Terminal"},
            {"number": "2", "name": "2", "type": "passive", "description": "Terminal"},
        ],
        "extraction_metadata": {
            "extraction_version": EXTRACTION_VERSION,
            "extraction_score": 8.0,
            "retry_count": 0,
        },
    }
    cache_extraction(extract_dir, resistor["mpn"], resistor)
    assert validate_extraction(resistor) == []
    assert is_extraction_available(resistor["mpn"], extract_dir=extract_dir)
    assert get_pcb_placement_requirements(resistor["mpn"], extract_dir=extract_dir) is None


def test_republished_extraction_reaches_a_project_that_already_used_the_part(tmp_path):
    skeleton = {
        "mpn": "REPUBLISH-MCU-1", "manufacturer": "Example", "category": "mcu",
        "topology": "mcu", "pins": [],
        "extraction_metadata": {"extraction_version": EXTRACTION_VERSION,
                                "extraction_score": 9.0, "retry_count": 0},
    }
    consumer_dir = tmp_path / "consumer" / "datasheets" / "extracted"
    cache_extraction(tmp_path / "producer" / "extracted", skeleton["mpn"], deepcopy(skeleton))
    assert get_cached_extraction(consumer_dir, skeleton["mpn"])["pins"] == []
    link = next(path for path in consumer_dir.glob("*.json") if path.name != "manifest.json")
    superseded = link.resolve()

    complete = deepcopy(skeleton)
    complete["pins"] = [{"number": "1", "name": "GND", "function": "GND"}]
    complete["extraction_metadata"]["extraction_score"] = 9.8
    cache_extraction(tmp_path / "producer" / "extracted", complete["mpn"], deepcopy(complete))

    # The project link still resolved, so nothing used to re-check it against the global
    # manifest and the project kept serving the superseded payload indefinitely.
    reread = get_cached_extraction(consumer_dir, skeleton["mpn"])
    assert [pin["number"] for pin in reread["pins"]] == ["1"]
    assert link.resolve() != superseded
    entry = json.loads((consumer_dir / "manifest.json").read_text())["extractions"]
    assert next(iter(entry.values()))["pin_count"] == 1
    assert next(iter(entry.values()))["extraction_score"] == 9.8


def test_a_project_owned_extraction_is_not_replaced_by_the_global_one(tmp_path):
    extraction = _ordinary_regulator("PROJECT-OWNED-1")
    extract_dir = tmp_path / "project" / "datasheets" / "extracted"
    extract_dir.mkdir(parents=True)
    key = _sanitize_mpn(extraction["mpn"])
    (extract_dir / f"{key}.json").write_text(json.dumps(extraction), encoding="utf-8")
    (extract_dir / "manifest.json").write_text(json.dumps({"extractions": {
        key: {"file": f"{key}.json", "mpn": extraction["mpn"],
              "resource_owner": "project"},
    }}), encoding="utf-8")
    # A different payload under the same MPN is what the refresh would pull in.
    cache_extraction(tmp_path / "elsewhere" / "extracted", extraction["mpn"],
                     {**deepcopy(extraction), "pins": []})

    assert get_cached_extraction(extract_dir, extraction["mpn"])["pins"] == extraction["pins"]
    assert not (extract_dir / f"{key}.json").is_symlink()


def test_placement_availability_names_each_reason_the_accessor_answers_none(tmp_path):
    extract_dir = _cache(tmp_path, _fixture("esp32-s3-wroom-1.json"))
    family = _fixture("esp32-s3-wroom-1.json")
    family["mpn"] = "ESP32-S3-WROOM-1-FAMILY"
    family["pcb_placement_requirements"]["variant_scope"] = "family"
    cache_extraction(extract_dir, family["mpn"], family)
    other = _fixture("esp32-s3-wroom-1.json")
    other["mpn"] = "ESP32-S3-WROOM-1-ELSEWHERE"
    other["pcb_placement_requirements"]["applies_to_mpns"] = ["ESP32-S3-WROOM-1"]
    cache_extraction(extract_dir, other["mpn"], other)
    plain = _ordinary_regulator("GENERIC-LDO-NOPLACEMENT")
    cache_extraction(extract_dir, plain["mpn"], plain)

    def reason(mpn):
        report = pcb_placement_availability(mpn, extract_dir=extract_dir)
        # The accessor's None and the published reason have to agree, or the reason is fiction.
        assert report["available"] is (
            get_pcb_placement_requirements(mpn, extract_dir=extract_dir) is not None)
        return report["reason"]

    # One None used to stand for all of these, so the caller had to open the extraction JSON to
    # find out which repair applied.
    assert reason("ESP32-S3-WROOM-1") is None
    assert reason("NEVER-EXTRACTED-1") == "extraction_not_cached"
    assert reason(plain["mpn"]) == "placement_section_absent"
    assert reason(family["mpn"]) == "placement_variant_scope_not_exact_mpn"
    assert reason(other["mpn"]) == "mpn_not_in_placement_applies_to"

    # The report says where it looked.
    missing = pcb_placement_availability("NEVER-EXTRACTED-2", extract_dir=extract_dir)
    assert missing["extract_dir"] == str(extract_dir)
    assert missing["mpn"] == "NEVER-EXTRACTED-2"


def test_coverage_separates_an_unextracted_section_from_a_silent_datasheet(tmp_path):
    skeleton = {
        "mpn": "SKELETON-MCU-1", "manufacturer": "Example", "category": "mcu",
        "topology": "mcu", "package": "QFN", "pins": [],
        "extraction_metadata": {"extraction_version": EXTRACTION_VERSION,
                                "extraction_score": 9.0, "retry_count": 0},
    }
    extract_dir = _cache(tmp_path, skeleton)
    complete = _ordinary_regulator("GENERIC-LDO-COMPLETE")
    cache_extraction(extract_dir, complete["mpn"], complete)

    # A skeleton clears MIN_SCORE, so every field accessor answers None for a part whose datasheet
    # documents all of them.  Coverage is what tells the two apart.
    skeleton_coverage = extraction_coverage(skeleton["mpn"], extract_dir=extract_dir)
    assert is_extraction_available(skeleton["mpn"], extract_dir=extract_dir)
    assert skeleton_coverage["is_skeleton"] is True
    assert skeleton_coverage["present_sections"] == []
    assert "peripherals" in skeleton_coverage["absent_sections"]

    complete_coverage = extraction_coverage(complete["mpn"], extract_dir=extract_dir)
    assert complete_coverage["is_skeleton"] is False
    assert complete_coverage["pin_count"] == 3
    assert "features" in complete_coverage["present_sections"]

    missing = extraction_coverage("NEVER-EXTRACTED-3", extract_dir=extract_dir)
    assert missing["available"] is False and missing["reason"] == "extraction_not_cached"


def test_must_without_page_hash_revision_is_not_authoritative(tmp_path):
    extraction = _fixture("esp32-s3-wroom-1.json")
    hard_rule = extraction["pcb_placement_requirements"]["clearance_requirements"][0]
    hard_rule["guidance_strength"] = "must"
    hard_rule["provenance"].pop("pdf_page")
    hard_rule["provenance"].pop("source_hash")
    hard_rule["provenance"].pop("revision")

    placement = get_pcb_placement_requirements(
        extraction["mpn"], extract_dir=_cache(tmp_path, extraction)
    )
    published = placement["clearance_requirements"][0]
    assert published["guidance_strength"] == "must"
    assert published["provenance_complete"] is False
    assert published["authoritative"] is False
    assert published["publication_status"] == "needs_confirmation"

    score = score_extraction(extraction)
    assert "Must constraint lacks authoritative provenance" in score["issues"]


def test_v2_cache_is_stale_after_a_schema_upgrade(tmp_path):
    extraction = _ordinary_regulator("OLD-CACHE-LDO")
    extraction["extraction_metadata"]["extraction_version"] = 2
    extract_dir = _cache(tmp_path, extraction)

    stale, _reason = is_extraction_stale(extract_dir, extraction["mpn"])
    assert stale is True
    assert is_extraction_available(extraction["mpn"], extract_dir=extract_dir) is False


def test_schema_rejects_final_board_coordinates_and_mislabeled_file_facts():
    extraction = _fixture("esp32-s3-wroom-1.json")
    extraction["pcb_placement_requirements"]["board_position"] = {"x_mm": 10, "y_mm": 20}
    region = extraction["pcb_placement_requirements"]["physical_body_region"]
    region["fact_type"] = "file_fact"

    issues = validate_extraction(extraction)
    assert any("final board coordinates are forbidden" in issue for issue in issues)
    assert any("file_fact cannot use datasheet provenance" in issue for issue in issues)


