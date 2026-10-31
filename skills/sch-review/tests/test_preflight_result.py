from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import jsonschema


ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "sch_review_preflight_result", ROOT / "scripts" / "preflight_result.py"
)
preflight = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(preflight)


def digest(seed: str) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def result() -> dict:
    return {
        "schema_version": "preflight_result.v1",
        "result_id": "preflight.semantic.usb",
        "packet_sha256": digest("packet"),
        "snapshot_sha256": digest("snapshot"),
        "scope_kind": "semantic_review",
        "worker_status": "complete",
        "assessment": "pass",
        "source_registry": {
            "src.usb": {"sha256": digest("source"), "local_path": None,
                         "kind": "datasheet", "components": ["J1"],
                         "source_ref": "profile:usb.v1"},
        },
        "object_registry": {"obj.j1": {"mcp_ref": "mcp:J1", "reference": "J1", "kind": "symbol"}},
        "scopes": [
            {"scope_id": "interface_protocol_roles", "status": "pass",
             "source_ids": ["src.usb"], "object_ids": ["obj.j1"], "evidence_ids": []},
        ],
        "findings": [],
        "evidence": [],
        "failures": [],
    }


def test_preflight_result_uses_deduplicated_source_and_object_registries() -> None:
    value = result()
    value["scopes"].append({
        "scope_id": "requirements_traceability", "status": "pass",
        "source_ids": ["src.usb"], "object_ids": ["obj.j1"], "evidence_ids": [],
    })
    value["evidence"] = [{"evidence_id": "ev.usb", "ref": "src.usb", "locator": "page:1"}]
    value["findings"] = [{
        "finding_id": "usb.native",
        "rule_id": "usb.native_usb",
        "status": "pass",
        "level": "should",
        "category": "interface",
        "message": "native USB role is covered",
        "source_ids": ["src.usb"],
        "object_ids": ["obj.j1"],
        "evidence_ids": ["ev.usb"],
    }]

    assert preflight.validate_result(value) == []
    schema = json.loads((ROOT / "references/schemas/preflight_result.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(value)


def test_preflight_result_rejects_repeated_registry_entries_and_raw_scope_refs() -> None:
    value = result()
    value["source_registry"]["src.usb.duplicate"] = {
        "sha256": digest("source-2"), "local_path": None, "kind": "datasheet",
        "components": ["J2"], "source_ref": "profile:usb.v1",
    }
    assert any("source_ref" in error and "duplicated" in error
               for error in preflight.validate_result(value))

    value = result()
    value["scopes"][0]["source_refs"] = ["profile:usb.v1"]
    assert any("unknown fields" in error for error in preflight.validate_result(value))

    value = result()
    value["findings"] = [{
        "finding_id": "usb.native", "rule_id": "usb.native_usb", "status": "pass",
        "level": "should", "category": "interface", "message": "role",
        "source_ids": ["src.usb"], "object_ids": ["obj.j1"],
        "evidence_ids": ["ev.unknown"],
    }]
    assert any("unknown IDs" in error for error in preflight.validate_result(value))


def test_list_shaped_registries_are_rejected_not_emptied() -> None:
    value = result()
    value["source_registry"] = [{"source_id": "src.usb", **value["source_registry"]["src.usb"]}]
    normalized = preflight.normalize_result(value)

    assert normalized["source_registry"] == value["source_registry"]
    assert "source_registry must be an object keyed by source ID" in preflight.validate_result(normalized)
