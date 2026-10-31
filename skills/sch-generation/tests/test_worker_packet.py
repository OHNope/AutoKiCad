from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from kicad_auto_mcp.api import file_sha256


SCRIPT_DIR = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
SPEC = importlib.util.spec_from_file_location("sch_generation_worker_packet", SCRIPT_DIR / "worker_packet.py")
worker_packet = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(worker_packet)


def digest(path: Path) -> str:
    return file_sha256(path)


def valid_packet(root: Path) -> dict:
    source = root / "sources" / "u1.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"source":"datasheet"}', encoding="utf-8")
    evidence = root / "scratch" / "u1-extract.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"page":17}', encoding="utf-8")
    return {
        "schema_version": "component_decision_packet.v1", "packet_id": "worker.power.u1",
        "scope": "power tree", "input_artifacts": [{"path": "sources/u1.json", "sha256": digest(source)}],
        "status": "complete", "confidence": "high",
        "decisions": [{"id": "u1", "exact_mpn": "DEMO-1", "outcome": "package and pin count match", "confidence": "high", "evidence_refs": [0]}],
        "failures": [], "evidence": [{"artifact_path": "scratch/u1-extract.json", "artifact_sha256": digest(evidence), "locator": "page:17"}],
    }


def test_worker_packet_accepts_hash_bound_compact_packet(tmp_path: Path) -> None:
    assert worker_packet.validate_packet(valid_packet(tmp_path), tmp_path) == []


def test_worker_packet_rejects_raw_result_and_stale_evidence(tmp_path: Path) -> None:
    packet = valid_packet(tmp_path)
    packet["decisions"][0]["raw_mcp_output"] = "very large provider result"
    packet["evidence"][0]["artifact_sha256"] = "sha256:" + "0" * 64

    errors = worker_packet.validate_packet(packet, tmp_path)

    assert any("raw or unknown fields" in error for error in errors)
    assert any("hash mismatch" in error for error in errors)
