from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.tools import workflow_tools
from kicad_auto_mcp.sch.confirmation_projection import (
    confirmation_partition_dependencies,
    confirmation_projection_sha256,
    confirmation_state_projection,
    confirmation_state_sha256,
)


SAME_CIRCUIT = {"equivalent": True, "electrical_fingerprint": "sha256:" + "c" * 64}
PARTITIONS = [
    "requirements_traceability", "power_and_decoupling",
    "reset_enable_and_boot_straps", "interface_protocol_roles",
    "datasheet_profile_required_support",
]


def _queue_item(option: str, partitions: list[str]) -> dict:
    return {
        "confirmation_id": "conf.unowned",
        "objects": ["object.U1"],
        "input_hash": "sha256:" + "1" * 64,
        "decision": {"option_id": option},
        "semantic_partitions": partitions,
    }


def _write_handoff(root: Path, queue: dict) -> Path:
    semantic = root / ".kicad-auto/design-data/semantics/sem-test"
    semantic.mkdir(parents=True)
    handoff = semantic / "handoff.json"
    handoff.write_text(json.dumps({
        "schema_version": "sch_semantic_analysis_handoff.v1",
        "analysis_id": "sem-test", "state": "partial",
        "project": {"schematic_sha256": "sha256:" + "2" * 64},
        "input_hashes": {},
        "confirmation_state_sha256": confirmation_state_sha256(queue),
        "confirmation_state_projection": confirmation_state_projection(queue),
        "confirmation_partition_dependencies": confirmation_partition_dependencies(queue, PARTITIONS),
    }), encoding="utf-8")
    return handoff


def test_normalized_projection_hash_matches_confirmation_queue_hash() -> None:
    queue = {"schema_version": "confirmation_queue.v1",
             "items": [_queue_item("keep", [])]}

    projection = confirmation_state_projection(queue)

    assert confirmation_projection_sha256(projection) == confirmation_state_sha256(queue)


@pytest.mark.parametrize("with_partitioned_item", [False, True])
def test_unowned_confirmation_change_only_requires_rebind(
        monkeypatch, tmp_path: Path, with_partitioned_item: bool) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    (tmp_path / ".kicad-auto/confirmations").mkdir(parents=True)
    items = [_queue_item("keep", [])]
    if with_partitioned_item:
        # An unchanged partitioned item must not drag the unowned change into a re-run.
        items.append({**_queue_item("power-keep", ["power_and_decoupling"]),
                      "confirmation_id": "conf.power", "input_hash": "sha256:" + "2" * 64})
    queue = {"schema_version": "confirmation_queue.v1", "items": items}
    queue_path = tmp_path / ".kicad-auto/confirmations/items.json"
    queue_path.write_text(json.dumps(queue), encoding="utf-8")
    handoff = _write_handoff(tmp_path, queue)
    queue["items"][0]["decision"]["option_id"] = "reject"
    queue_path.write_text(json.dumps(queue), encoding="utf-8")
    monkeypatch.setattr(workflow_tools, "handoff_circuit_status", lambda *args: SAME_CIRCUIT)
    monkeypatch.setattr(workflow_tools, "inspect_semantic_analysis_handoff",
                        lambda *args, **kwargs: {"validated": True})

    result = workflow_tools.validate_existing_semantic_handoff(str(schematic), str(handoff))

    assert result["classification"] == "rebind_needed"
    assert result["confirmation_state"]["affected_partitions"] == []
    assert result["confirmation_state"]["changed_confirmation_ids"] == ["conf.unowned"]


def test_partitioned_confirmation_change_scopes_reanalysis(monkeypatch, tmp_path: Path) -> None:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    (tmp_path / ".kicad-auto/confirmations").mkdir(parents=True)
    queue = {"schema_version": "confirmation_queue.v1",
             "items": [_queue_item("keep", ["power_and_decoupling"])]}
    queue_path = tmp_path / ".kicad-auto/confirmations/items.json"
    queue_path.write_text(json.dumps(queue), encoding="utf-8")
    handoff = _write_handoff(tmp_path, queue)
    queue["items"][0]["decision"]["option_id"] = "reject"
    queue_path.write_text(json.dumps(queue), encoding="utf-8")
    monkeypatch.setattr(workflow_tools, "handoff_circuit_status", lambda *args: SAME_CIRCUIT)
    monkeypatch.setattr(workflow_tools, "inspect_semantic_analysis_handoff",
                        lambda *args, **kwargs: {"validated": True})

    result = workflow_tools.validate_existing_semantic_handoff(str(schematic), str(handoff))

    assert result["classification"] == "scoped_reanalysis"
    assert result["confirmation_state"]["affected_partitions"] == ["power_and_decoupling"]


def test_queue_lookup_passes_a_sub_sheet_directory_that_has_its_own_state(tmp_path: Path) -> None:
    """Every consumer resolves the project's queue even when the schematic's directory has its
    own .kicad-auto (workflow state lives beside the schematic)."""
    from kicad_auto_mcp.sch.confirmation_projection import CONFIRMATION_QUEUE, confirmation_queue_path

    queue = tmp_path / CONFIRMATION_QUEUE
    queue.parent.mkdir(parents=True)
    queue.write_text('{"items": []}', encoding="utf-8")
    schematic = tmp_path / "sub" / "board.kicad_sch"
    (schematic.parent / ".kicad-auto" / "generation-workflows").mkdir(parents=True)

    assert confirmation_queue_path(schematic) == queue


def _validate_after(tmp_path: Path, monkeypatch, before: dict, after: dict,
                    *, dependencies: dict | None = None) -> dict:
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    (tmp_path / ".kicad-auto/confirmations").mkdir(parents=True)
    queue_path = tmp_path / ".kicad-auto/confirmations/items.json"
    handoff = _write_handoff(tmp_path, before)
    if dependencies is not None:
        document = json.loads(handoff.read_text(encoding="utf-8"))
        document["confirmation_partition_dependencies"] = dependencies
        handoff.write_text(json.dumps(document), encoding="utf-8")
    queue_path.write_text(json.dumps(after), encoding="utf-8")
    monkeypatch.setattr(workflow_tools, "handoff_circuit_status", lambda *args: SAME_CIRCUIT)
    monkeypatch.setattr(workflow_tools, "inspect_semantic_analysis_handoff",
                        lambda *args, **kwargs: {"validated": True})
    return workflow_tools.validate_existing_semantic_handoff(str(schematic), str(handoff))


def _publication(identifier: str, partitions: list[str] | None) -> dict:
    item = {"confirmation_id": identifier, "objects": ["board.kicad_pcb"],
            "input_hash": "sha256:" + "3" * 64, "decision": {"option_id": "publish"}}
    if partitions is not None:
        item["semantic_partitions"] = partitions
    return item


def test_a_new_confirmation_declared_unconsumed_only_requires_rebind(
        monkeypatch, tmp_path: Path) -> None:
    # sc035hgs: two PCB publication approvals added after the handoff forced a full semantic
    # re-analysis, although each declared ``semantic_partitions: []``.  An older map that lacks
    # partitions registered since must not drag them in either.
    before = {"schema_version": "confirmation_queue.v1", "items": [_queue_item("keep", ["power_and_decoupling"])]}
    after = {"schema_version": "confirmation_queue.v1",
             "items": [*before["items"], _publication("conf.publish-a", [])]}
    legacy_map = confirmation_partition_dependencies(before, PARTITIONS)
    legacy_map["partitions"] = {key: value for key, value in legacy_map["partitions"].items()
                                if key == "power_and_decoupling"}

    result = _validate_after(tmp_path, monkeypatch, before, after, dependencies=legacy_map)

    assert result["classification"] == "rebind_needed"
    assert result["confirmation_state"]["changed_confirmation_ids"] == ["conf.publish-a"]
    assert result["confirmation_state"]["affected_partitions"] == []


def test_a_new_confirmation_without_declared_partitions_stays_global(
        monkeypatch, tmp_path: Path) -> None:
    before = {"schema_version": "confirmation_queue.v1", "items": [_queue_item("keep", [])]}
    after = {"schema_version": "confirmation_queue.v1",
             "items": [*before["items"], _publication("conf.legacy", None)]}

    result = _validate_after(tmp_path, monkeypatch, before, after)

    assert result["classification"] == "scoped_reanalysis"
    assert sorted(result["confirmation_state"]["affected_partitions"]) == sorted(PARTITIONS)


def test_an_unassigned_confirmation_that_now_claims_a_partition_reanalyses_it(
        monkeypatch, tmp_path: Path) -> None:
    before = {"schema_version": "confirmation_queue.v1", "items": [_queue_item("keep", [])]}
    claimed = _queue_item("reject", ["power_and_decoupling"])
    after = {"schema_version": "confirmation_queue.v1", "items": [claimed]}

    result = _validate_after(tmp_path, monkeypatch, before, after)

    assert result["classification"] == "scoped_reanalysis"
    assert result["confirmation_state"]["affected_partitions"]


def _superseded_pair(old_partitions: list[str], new_partitions: list[str]) -> tuple[dict, dict]:
    old = {"confirmation_id": "conf.old", "objects": ["J3"], "input_hash": "sha256:" + "4" * 64,
           "status": "decided", "decision": {"option_id": "verify_later"},
           "semantic_partitions": old_partitions}
    new = {"confirmation_id": "conf.new", "objects": ["J3"], "input_hash": "sha256:" + "5" * 64,
           "status": "decided", "decision": {"option_id": "verified"},
           "semantic_partitions": new_partitions}
    before = {"schema_version": "confirmation_queue.v1", "items": [old]}
    after = {"schema_version": "confirmation_queue.v1",
             "items": [{**old, "status": "superseded", "superseded_by": "conf.new"},
                       {**new, "supersedes": ["conf.old"]}]}
    return before, after


def test_superseding_an_unassigned_confirmation_only_requires_rebind(
        monkeypatch, tmp_path: Path) -> None:
    # sc035hgs: a stale J3 decision with ``semantic_partitions: []`` was superseded by an equally
    # unconsumed one.  The superseded item leaves the unassigned list for
    # ``superseded_confirmation_ids``; that must not turn into a global dependency.
    before, after = _superseded_pair([], [])

    result = _validate_after(tmp_path, monkeypatch, before, after)

    assert result["classification"] == "rebind_needed"
    assert result["confirmation_state"]["changed_confirmation_ids"] == ["conf.new", "conf.old"]
    assert result["confirmation_state"]["affected_partitions"] == []


def test_superseding_with_a_successor_that_claims_a_partition_reanalyses_it(
        monkeypatch, tmp_path: Path) -> None:
    before, after = _superseded_pair([], ["power_and_decoupling"])

    result = _validate_after(tmp_path, monkeypatch, before, after)

    assert result["classification"] == "scoped_reanalysis"
    assert "power_and_decoupling" in result["confirmation_state"]["affected_partitions"]


def test_superseding_a_consumed_confirmation_reanalyses_its_partition(
        monkeypatch, tmp_path: Path) -> None:
    before, after = _superseded_pair(["power_and_decoupling"], [])

    result = _validate_after(tmp_path, monkeypatch, before, after)

    assert result["classification"] == "scoped_reanalysis"
    assert "power_and_decoupling" in result["confirmation_state"]["affected_partitions"]
