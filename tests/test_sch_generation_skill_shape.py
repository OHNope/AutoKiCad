import json
import subprocess
import sys
from pathlib import Path

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = REPOSITORY_ROOT / "skills" / "sch-generation"


def test_sch_generation_main_skill_stays_compact_and_routes_all_stages() -> None:
    text = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert len(text.splitlines()) <= 220
    for stage in range(1, 8):
        assert f"references/stage-{stage}-" in text
    assert text.count("## Public Contract Boundary") == 1


def test_atomic_topology_reference_uses_aggregate_validation_chain() -> None:
    text = (SKILL_ROOT / "references" / "stage-4-topology.md").read_text(encoding="utf-8")

    for tool in ("prepare_connectivity_contract", "commit_connectivity_gate", "close_power_flags"):
        assert f"`{tool}`" in text
    assert "Do not call `validate_schematic_functional_block_connectivity` per block" in text


_COMPLETE_CONNECTIVITY_MANIFEST = {
    "schema_version": "connectivity_contract.v1",
    "ground_net": "GND",
    "power_rails": ["VIN"],
    "functional_blocks": [
        {
            "block_id": "input",
            "kind": "connector",
            "member_references": ["J1"],
            "assertions": [
                {
                    "kind": "pin_set",
                    "net": "VIN",
                    "pins": [{"reference": "J1", "pin": "1"}],
                }
            ],
        }
    ],
    "required_block_kinds": ["connector"],
    "devices": [],
    "decoupling_capacitors": [],
    "required_pins": [
        {"reference": "J1", "pin": "1", "expected_net": "VIN"}
    ],
    "power_flags": [],
}
_PARTIAL_CONNECTIVITY_MANIFEST = {
    "schema_version": "connectivity_contract.v1",
    "ground_net": "GND",
    "power_rails": ["VIN"],
    "functional_blocks": [],
}


@pytest.mark.parametrize(("manifest", "accepted"), [
    (_COMPLETE_CONNECTIVITY_MANIFEST, True),
    (_PARTIAL_CONNECTIVITY_MANIFEST, False),
], ids=["complete_atomic", "partial_incremental"])
def test_connectivity_contract_schema_rejects_partial_incremental_manifest(
    tmp_path: Path, manifest: dict, accepted: bool,
) -> None:
    document = tmp_path / "connectivity_contract.json"
    document.write_text(json.dumps(manifest), encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(SKILL_ROOT / "scripts" / "schema_validate.py"),
            str(document),
            str(
                SKILL_ROOT
                / "references"
                / "schemas"
                / "connectivity_contract.v1.schema.json"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    if accepted:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "required" in result.stderr


_POWER_TREE = {
    "schema_version": "power_tree.v1",
    "status": "confirmed",
    "ground_net": "GND",
    "rails": [{
        "rail_id": "rail.vin", "net": "VIN", "nominal_voltage": 5.0, "direction": "source",
        "source_pins": [{"reference": "J1", "pin": "1", "role": "external_supply"}],
        "sink_pins": [], "decoupling": [], "evidence_refs": ["source.datasheet.0123456789ab"],
    }],
    "forbidden_bridges": [],
}


_LOCAL_CONNECTIONS = {"local_connection_requirements": [{
    "id": "local.c1", "net": "VIN", "connectivity_mode": "direct_local_wires",
    "pins": [{"reference": "C1", "pin": "1"}, {"reference": "U1", "pin": "3"}],
}]}


@pytest.mark.parametrize(("power_tree", "accepted"), [
    (None, True),
    (_POWER_TREE, True),
    # Local "#/$defs/..." refs must still resolve after following power_tree's external $ref.
    ({**_POWER_TREE, "_with": _LOCAL_CONNECTIONS}, True),
    # A source pin without its role and a bridge keyed by net name are not power_tree.v1.
    ({**_POWER_TREE, "rails": [{**_POWER_TREE["rails"][0],
                                "source_pins": [{"reference": "J1", "pin": "1"}]}]}, False),
    ({**_POWER_TREE, "forbidden_bridges": [{"from": "VIN", "to": "3V3", "reason": "x",
                                            "evidence_refs": ["source.a"]}]}, False),
], ids=["null", "power_tree_v1", "power_tree_and_local_connections", "pin_without_role",
         "bridge_without_rail_ids"])
def test_connectivity_contract_power_tree_is_power_tree_v1(
    tmp_path: Path, power_tree: dict | None, accepted: bool,
) -> None:
    extra = power_tree.pop("_with", {}) if power_tree else {}
    document = tmp_path / "connectivity_contract.json"
    document.write_text(json.dumps({**_COMPLETE_CONNECTIVITY_MANIFEST, **extra,
                                    "power_tree": power_tree}), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SKILL_ROOT / "scripts" / "schema_validate.py"), str(document),
         "connectivity_contract.v1.schema.json"],
        check=False, capture_output=True, text=True,
    )
    assert (result.returncode == 0) is accepted, result.stderr


def test_stage_docs_point_power_tree_at_its_schema() -> None:
    schema = json.loads((SKILL_ROOT / "references" / "schemas"
                         / "connectivity_contract.v1.schema.json").read_text(encoding="utf-8"))
    target = (REPOSITORY_ROOT / "docs" / "contracts" / "pcb-generation" / "schemas"
              / "power_tree.v1.schema.json")
    referenced = schema["properties"]["power_tree"]["anyOf"][0]["$ref"]
    assert referenced == json.loads(target.read_text(encoding="utf-8"))["$id"]
    stage_four = (SKILL_ROOT / "references" / "stage-4-topology.md").read_text(encoding="utf-8")
    assert "docs/contracts/pcb-generation/schemas/power_tree.v1.schema.json" in stage_four
