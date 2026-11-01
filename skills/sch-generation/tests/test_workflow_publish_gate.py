import hashlib
import importlib.util
import json
from pathlib import Path

from kicad_auto_mcp.api import new_context, publish_gate_errors


SCRIPT = Path(__file__).parents[1] / "scripts" / "bundle.py"
SPEC = importlib.util.spec_from_file_location("sch_generation_bundle_workflow", SCRIPT)
bundle = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(bundle)


def test_active_hard_state_requires_fresh_immutable_publish_token(tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    verification_receipt = tmp_path / "verification_receipt.json"
    verification_receipt.write_text(
        json.dumps({"semantic_handoff_sha256": None}),
        encoding="utf-8",
    )
    closure_receipt = tmp_path / "evidence_closure_receipt.json"
    closure_receipt.write_text(json.dumps({
        "schema_version": "evidence_closure_receipt.v1",
        "status": "passed", "gate_passed": True,
        "schematic_sha256": bundle.sha256(schematic),
        "semantic_handoff": {"sha256": None},
    }), encoding="utf-8")
    token = "publish-token"
    phases = [
        "requirements", "source_mpn_evidence", "library_contract", "topology_write",
        "connectivity_contract", "power_flags", "semantic_analysis", "presentation",
        "erc_static_roundtrip",
    ]
    state = {
        "schema_version": "schematic_generation_workflow.v1",
        "phase": "immutable_publish", "status": "active",
        "phase_token_sha256": "sha256:" + hashlib.sha256(token.encode()).hexdigest(),
        "phase_input": {"schematic_sha256": bundle.sha256(schematic)},
        "receipts": [
            {
                "phase": phase,
                "output_snapshot": {
                    "artifacts": [{
                        "kind": "verification_receipt",
                        "path": str(verification_receipt),
                        "sha256": bundle.sha256(verification_receipt),
                    }, {
                        "kind": "evidence_closure_receipt",
                        "path": str(closure_receipt),
                        "sha256": bundle.sha256(closure_receipt),
                    }]
                } if phase == "erc_static_roundtrip" else {"artifacts": []},
            }
            for phase in phases
        ],
    }
    state_path = bundle.generation_workflow_path(schematic)
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps(state), encoding="utf-8")

    missing_errors = publish_gate_errors(new_context(), schematic, None)
    valid_errors = publish_gate_errors(new_context(), schematic, token)

    assert "missing, stale or invalid immutable_publish phase token" in missing_errors
    assert valid_errors == []


def test_publication_without_a_generation_workflow_fails_closed(tmp_path: Path) -> None:
    schematic = tmp_path / "unphased.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")

    errors = publish_gate_errors(new_context(), schematic, None)

    assert errors == ["candidate_ready publication requires the schematic generation workflow"]
