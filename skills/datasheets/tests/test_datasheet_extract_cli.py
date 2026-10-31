"""datasheet_extract.py is the public writer: it scores, gates, publishes and links."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

REGULATOR = {
    "mpn": "TPX1-33", "category": "linear_regulator",
    "pins": [{"number": "1", "name": "VIN", "type": "power_in", "function": "VIN"},
             {"number": "2", "name": "GND", "type": "power_in", "function": "GND"},
             {"number": "3", "name": "VOUT", "type": "power_out", "function": "VOUT"}],
    "absolute_maximum_ratings": {"vin_max_v": 6.0},
    "recommended_operating_conditions": {"vin_min_v": 2.5, "vin_max_v": 5.5},
    "electrical_characteristics": {"vref_v": 1.2, "quiescent_current_ua": 50},
    "application_circuit": {"input_cap_uf": 1.0, "output_cap_uf": 1.0},
    "spice_specs": {"vref": 1.2, "dropout_mv": 200},
}


@pytest.fixture
def run(tmp_path: Path, monkeypatch):
    env = {**os.environ, "KICAD_AUTO_GLOBAL_LIBRARY_ROOT": str(tmp_path / "global")}

    def invoke(*args: str) -> tuple[int, dict]:
        completed = subprocess.run([sys.executable, str(SCRIPTS / "datasheet_extract.py"), *args],
                                   capture_output=True, text=True, env=env)
        return completed.returncode, json.loads(completed.stdout or "{}")
    return invoke


def test_publish_scores_links_and_locates(tmp_path: Path, run) -> None:
    project = tmp_path / "project"
    extraction = tmp_path / "extraction.json"
    extraction.write_text(json.dumps(REGULATOR), encoding="utf-8")
    pdf = tmp_path / "tpx1.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub")

    _, scored = run("score", "--extraction", str(extraction))
    code, published = run("publish", "--project-root", str(project), "--mpn", "TPX1-33",
                          "--extraction", str(extraction), "--source-pdf", str(pdf))

    assert code == 0 and published["published"] is True
    total = published["score"]["total"]
    assert total == scored["score"]["total"] and total >= published["min_score"]
    path = Path(published["path"])
    assert path.is_symlink() and (tmp_path / "global") in path.resolve().parents
    stored = json.loads(path.read_text(encoding="utf-8"))["extraction_metadata"]
    # Consumers gate on the stamped score, so an unstamped publish would read as unavailable.
    assert stored["extraction_score"] == total
    assert stored["source_pdf_hash"].startswith("sha256:")
    code, located = run("locate", "--project-root", str(project), "--mpn", "TPX1-33")
    assert code == 0 and located["available"] is True and located["path"] == str(path)


def test_publish_refusals_write_nothing(tmp_path: Path, run) -> None:
    project = tmp_path / "project"

    def publish(mpn: str, extraction: dict) -> tuple[int, dict]:
        path = tmp_path / "extraction.json"
        path.write_text(json.dumps(extraction), encoding="utf-8")
        return run("publish", "--project-root", str(project), "--mpn", mpn,
                   "--extraction", str(path))

    code, refused = publish("TPX1-33", {"mpn": "TPX1-33", "pins": []})
    assert code == 2 and refused["published"] is False and refused["score"]["issues"]
    code, _ = publish("TPX2", REGULATOR)
    assert code == 2
    provenance = {"source_pdf": "a.pdf", "source_hash": "sha256:" + "0" * 64, "pdf_page": 9,
                  "section": "Mounting", "revision": "v2", "revision_unavailable": True}
    code, refused = publish("TPX1-33", {**REGULATOR, "pcb_placement_requirements": {
        "variant_scope": "exact_mpn", "applies_to_mpns": ["TPX1-33"], "provenance": provenance}})
    assert code == 2
    assert any("revision_unavailable" in issue for issue in refused["validation_issues"])

    assert not (tmp_path / "global" / "manifest.json").exists()
    code, located = run("locate", "--project-root", str(project), "--mpn", "TPX1-33")
    assert code == 2 and located["reason"] == "extraction_not_cached"
