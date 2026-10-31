from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path


MODULE = Path(__file__).parents[1] / "scripts" / "semantic_partition.py"
SPEC = importlib.util.spec_from_file_location("semantic_partition", MODULE)
semantic_partition = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(semantic_partition)


def _objects(*pairs: tuple[str, str | None]) -> list[dict]:
    return [{"object_ref_id": object_id, **({"anchor_kind": kind} if kind else {})}
            for object_id, kind in pairs]


def test_mcu_boot_reset_peripherals_recover_as_one_mcu_top_level_block() -> None:
    recovered = semantic_partition.recover_blocks(
        _objects(("object.u1", "mcu"), ("object.sw1", None), ("object.r1", None), ("object.c1", None)),
        [{"block_id": "boot_reset", "member_object_refs": ["object.sw1", "object.r1", "object.c1"],
          "service_relations": [{"kind": "strap_service", "served_object_ref": "object.u1",
                                 "served_pins": ["EN", "BOOT0"]}]}],
    )
    assert [item["anchor_object_ref"] for item in recovered["top_level_blocks"]] == ["object.u1"]
    assert recovered["subfunctions"][0]["parent_block_id"] == "block.object.u1"
    assert recovered["subfunctions"][0]["block_level"] == "subfunction"


def test_ldo_input_output_caps_recover_under_ldo_anchor() -> None:
    recovered = semantic_partition.recover_blocks(
        _objects(("object.u2", "ldo"), ("object.cin", None), ("object.cout", None)),
        [{"block_id": "power", "member_object_refs": ["object.u2", "object.cin", "object.cout"],
          "service_relations": [{"kind": "ldo_input_output_capacitor", "served_object_ref": "object.u2"}]}],
    )
    assert len(recovered["top_level_blocks"]) == 1
    assert recovered["top_level_blocks"][0]["anchor_kind"] == "ldo"
    assert recovered["subfunctions"] == []


def test_usb_c_cc_and_esd_use_connector_anchor_not_passive_peer_blocks() -> None:
    recovered = semantic_partition.recover_blocks(
        _objects(("object.j1", "external_interface_connector"), ("object.rcc1", None),
                 ("object.rcc2", None), ("object.d1", None)),
        [{"block_id": "native_usb", "member_object_refs": ["object.j1", "object.rcc1", "object.rcc2", "object.d1"],
          "service_relations": [{"kind": "usb_esd_service", "served_object_ref": "object.j1",
                                 "protected_object_ref": "object.j1", "downstream_endpoint": "object.u1.USB"}]}],
    )
    block = recovered["top_level_blocks"][0]
    assert block["anchor_object_ref"] == "object.j1"
    assert block["anchor_kind"] == "external_interface_connector"
    assert not recovered["shared_boundary"]


def test_multi_anchor_passive_network_is_a_shared_boundary_not_a_top_level_block() -> None:
    recovered = semantic_partition.recover_blocks(
        _objects(("object.u1", "mcu"), ("object.u2", "mcu"), ("object.r1", None)),
        [{"block_id": "shared_pullup", "member_object_refs": ["object.r1"],
          "service_relations": [{"kind": "strap_service", "served_object_ref": "object.u1"},
                                {"kind": "strap_service", "served_object_ref": "object.u2"}]}],
    )
    assert recovered["top_level_blocks"] == []
    assert recovered["shared_boundary"][0]["classification"] == "shared_boundary"


def test_user_confirmed_independent_passive_module_is_the_only_passive_exception() -> None:
    recovered = semantic_partition.recover_blocks(
        _objects(("object.sw1", None), ("object.r1", None)),
        [{"block_id": "user_control", "anchor_object_ref": "object.sw1",
          "member_object_refs": ["object.sw1", "object.r1"],
          "user_confirmed": {"reason": "User requested a separately documented service control module"},
          "service_relations": []}],
    )
    assert recovered["top_level_blocks"][0]["anchor_kind"] == "user_confirmed"
    assert recovered["top_level_blocks"][0]["user_confirmed"]["reason"]


def test_small_single_sheet_plan_uses_one_semantic_worker() -> None:
    objects = _objects(
        ("object.j1", "external_interface_connector"),
        ("object.d1", None),
        ("object.u3", "ldo"),
        ("object.cin", None),
        ("object.cout", None),
        ("object.u1", "mcu"),
        ("object.cdec", None),
        ("object.sw1", None),
    )
    for item in objects:
        item["reference"] = item["object_ref_id"].split(".")[-1].upper()
    recovered = semantic_partition.recover_blocks(objects, [
        {"block_id": "usb", "member_object_refs": ["object.j1", "object.d1"],
         "service_relations": []},
        {"block_id": "power", "member_object_refs": ["object.u3", "object.cin", "object.cout"],
         "service_relations": []},
        {"block_id": "mcu", "member_object_refs": ["object.u1", "object.cdec", "object.sw1"],
         "service_relations": []},
    ])

    plan = semantic_partition.plan_anchor_workers(
        recovered,
        objects,
        ["semantic.functional_blocks", "semantic.interfaces", "pcb_guidance.compile"],
    )

    assert plan["scale"]["mode"] == "single_semantic_worker"
    assert len(plan["partitions"]) == 1
    combined = plan["partitions"][0]
    assert combined["scope_id"] == "semantic.scope.all"
    assert {item["reference"] for item in combined["anchor_refs"]} == {"J1", "U1", "U3"}
    assert "interfaces" in combined["responsibilities"]
    assert "semantic.interfaces" in combined["gap_scopes"]
    all_owned = [
        member for partition in plan["partitions"] for member in partition["owned_object_refs"]
    ]
    assert len(all_owned) == len(set(all_owned))
    assert plan["unplanned_anchors"] == []


def test_large_or_multi_interface_plan_splits_by_anchor() -> None:
    objects = [
        {"object_ref_id": "object.j1", "reference": "J1", "anchor_kind": "external_interface_connector"},
        {"object_ref_id": "object.j2", "reference": "J2", "anchor_kind": "external_interface_connector"},
    ] + [
        {"object_ref_id": f"object.r{index}", "reference": f"R{index}"}
        for index in range(1, 31)
    ]
    recovery = {"top_level_blocks": [
        {"block_id": "block.j1", "anchor_object_ref": "object.j1", "anchor_kind": "external_interface_connector",
         "block_level": "top_level", "member_object_refs": ["object.j1", "object.r1"], "service_relations": []},
        {"block_id": "block.j2", "anchor_object_ref": "object.j2", "anchor_kind": "external_interface_connector",
         "block_level": "top_level", "member_object_refs": ["object.j2", "object.r2"], "service_relations": []},
    ], "shared_boundary": []}

    plan = semantic_partition.plan_anchor_workers(recovery, objects)

    assert plan["scale"]["mode"] == "anchor_workers"
    assert [item["anchor"]["reference"] for item in plan["partitions"]] == ["J1", "J2"]

    # The same 32-part, two-interface design in a generated run recovers serially.
    serial = semantic_partition.plan_anchor_workers(
        recovery, objects, analysis_mode="generated_compile")
    assert serial["scale"]["mode"] == "serial_orchestrator"
    assert serial["partitions"] == []
    assert [item["anchor"]["reference"] for item in serial["serial_scopes"]] == ["J1", "J2"]


def test_worker_plan_reports_anchor_without_unique_reference_instead_of_dropping_it() -> None:
    objects = _objects(("object.u1", "mcu"))
    recovered = semantic_partition.recover_blocks(
        objects,
        [{"block_id": "mcu", "member_object_refs": ["object.u1"], "service_relations": []}],
    )

    plan = semantic_partition.plan_anchor_workers(recovered, objects)

    assert plan["partitions"] == []
    assert plan["unplanned_anchors"] == [{
        "block_id": "block.object.u1",
        "anchor_object_ref": "object.u1",
        "reason": "anchor has no uniquely rebound reference",
    }]


def test_plan_workers_cli_emits_anchor_partition_packet(tmp_path: Path) -> None:
    recovery = tmp_path / "recovery.json"
    objects = tmp_path / "objects.json"
    recovery.write_text(json.dumps({
        "schema_version": "semantic_block_recovery.v1",
        "top_level_blocks": [{
            "block_id": "block.object.j1",
            "anchor_object_ref": "object.j1",
            "anchor_kind": "external_interface_connector",
            "parent_block_id": None,
            "block_level": "top_level",
            "member_object_refs": ["object.j1", "object.d1"],
            "service_relations": [],
        }],
        "subfunctions": [],
        "shared_boundary": [],
    }), encoding="utf-8")
    objects.write_text(json.dumps({"items": [
        {"object_ref_id": "object.j1", "reference": "J1"},
        {"object_ref_id": "object.d1", "reference": "D1"},
    ]}), encoding="utf-8")

    result = subprocess.run([
        sys.executable, str(MODULE), "plan-workers",
        "--recovery", str(recovery), "--objects", str(objects),
        "--gap-scope", "semantic.interfaces",
    ], check=True, capture_output=True, text=True)

    plan = json.loads(result.stdout)
    assert plan["schema_version"] == "semantic_anchor_worker_plan.v1"
    assert plan["scale"]["mode"] == "single_semantic_worker"
    assert plan["partitions"][0]["scope_id"] == "semantic.scope.all"
