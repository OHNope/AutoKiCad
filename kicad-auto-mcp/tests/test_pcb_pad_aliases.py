from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_pad_aliases import (PadAliasError, build_pcb_object_alias_registry,
                                            build_pcb_pad_alias_registry,
                                            pcb_object_alias_for_object_id,
                                            pad_alias_for_object_id, resolve_pad_ref,
                                            resolve_pad_ref_results, resolve_pcb_object_ref,
                                            resolve_pcb_patch_operation_targets)
from kicad_auto_mcp.pcb.pcb_object_refs import resolve_footprint_ids, resolve_object_ids, resolve_pad_id
from kicad_auto_mcp.tools.pcb_read_tools import resolve_pcb_pad_refs
from kicad_auto_mcp.pcb.pcb_routing_policy import resolve_groups
from kicad_auto_mcp.pcb.pcb_spatial_diagnostics import _shape_obstacle_result, _shape_spatial_context_result
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.tools.pcb_workspace_tools import apply_pcb_workspace_patch, create_pcb_generation_workspace, resume_pcb_generation_workspace
from board_fixtures import routing_board
from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_drc_report

# The pad-alias registry is pure backend state resolved against a board graph, so
# these tests are fast and run in the default subset (not marked ``slow``).


def _pad(reference: str, number: str, uuid: str, net: str = "SIG",
         x: float = 1.0, y: float = 2.0) -> dict:
    return {"reference": reference, "number": number, "object_id": f"pad:{uuid}",
            "kicad_uuid": uuid, "net_name": net,
            "position": {"x_mm": x, "y_mm": y}}


def _graph(*pads: dict) -> dict:
    return {"objects": {"pads": list(pads)}}


U1_1 = "11111111-1111-4111-8111-111111111111"
U1_2 = "22222222-2222-4222-8222-222222222222"
U1_41_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
U1_41_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
SH_1 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
SH_2 = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def test_unique_alias_resolves_to_object_id() -> None:
    graph = _graph(_pad("R1", "1", U1_1), _pad("R1", "2", U1_2))
    assert resolve_pad_ref(graph, "R1.1") == f"pad:{U1_1}"
    assert resolve_pad_ref(graph, "R1.2") == f"pad:{U1_2}"
    # Canonical ids and bare uuids pass through.
    assert resolve_pad_ref(graph, f"pad:{U1_1}") == f"pad:{U1_1}"
    assert resolve_pad_ref(graph, U1_1) == f"pad:{U1_1}"


def test_reference_with_no_footprint_is_typed_error() -> None:
    graph = _graph(_pad("R1", "1", U1_1), _pad("R1", "2", U1_2))
    with pytest.raises(PadAliasError) as exc:
        resolve_pad_ref(graph, "C1.1")
    assert exc.value.code == "no_footprint_on_board"
    assert "C1" in str(exc.value)


def test_no_such_pad_number_lists_available() -> None:
    graph = _graph(_pad("R1", "1", U1_1), _pad("R1", "2", U1_2))
    with pytest.raises(PadAliasError) as exc:
        resolve_pad_ref(graph, "R1.99")
    assert exc.value.code == "no_such_pad"
    assert "1, 2" in str(exc.value)


def test_ambiguous_pad_number_fails_closed_with_candidates() -> None:
    graph = _graph(_pad("U1", "41", U1_41_A, "GND"), _pad("U1", "41", U1_41_B, "GND"))
    with pytest.raises(PadAliasError) as exc:
        resolve_pad_ref(graph, "U1.41")
    assert exc.value.code == "ambiguous_pad"
    assert "matches 2 pads" in str(exc.value)
    registry = build_pcb_pad_alias_registry(graph)
    # The ambiguous number has no alias, but each pad still gets a deterministic
    # per-reference ordinal alias so it stays addressable by the AI.
    assert pad_alias_for_object_id(registry, f"pad:{U1_41_A}") == "U1.obj1"
    assert pad_alias_for_object_id(registry, f"pad:{U1_41_B}") == "U1.obj2"
    assert resolve_pad_ref(graph, "U1.obj1") == f"pad:{U1_41_A}"
    assert resolve_pad_ref(graph, "U1.obj2") == f"pad:{U1_41_B}"

    # Duplicated shield pads stay ambiguous without poisoning a named sibling's alias.
    shield = _graph(_pad("J1", "SH", SH_1, "GND"), _pad("J1", "SH", SH_2, "GND"),
                    _pad("J1", "A1", U1_1, "GND"))
    assert resolve_pad_ref(shield, "J1.A1") == f"pad:{U1_1}"
    with pytest.raises(PadAliasError) as shield_exc:
        resolve_pad_ref(shield, "J1.SH")
    assert shield_exc.value.code == "ambiguous_pad"


def test_empty_number_pads_get_deterministic_npth_alias() -> None:
    graph = _graph(_pad("U1", "", U1_1), _pad("U1", "", U1_2), _pad("U1", "1", U1_41_A))
    registry = build_pcb_pad_alias_registry(graph)
    # Empty-number (NPTH/mounting) pads get reference.NPTH<i>, not reference.number.
    assert pad_alias_for_object_id(registry, f"pad:{U1_1}") == "U1.NPTH1"
    assert pad_alias_for_object_id(registry, f"pad:{U1_2}") == "U1.NPTH2"
    assert pad_alias_for_object_id(registry, f"pad:{U1_41_A}") == "U1.1"
    assert resolve_pad_ref(graph, "U1.NPTH1") == f"pad:{U1_1}"
    assert resolve_pad_ref(graph, "U1.NPTH2") == f"pad:{U1_2}"
    with pytest.raises(PadAliasError) as exc:
        resolve_pad_ref(graph, "U1.99")
    assert exc.value.code == "no_such_pad"
    assert "NPTH1..NPTH2" in str(exc.value)


def test_resolve_pad_ref_results_never_raises_per_item() -> None:
    graph = _graph(_pad("R1", "1", U1_1), _pad("R1", "2", U1_2))
    rows = {row["requested"]: row for row in resolve_pad_ref_results(graph, ["R1.1", "C1.1", "R1.9"])}
    assert rows["R1.1"]["status"] == "ok"
    assert rows["R1.1"]["object_id"] == f"pad:{U1_1}"
    assert rows["C1.1"]["error_code"] == "no_footprint_on_board"
    assert rows["R1.9"]["error_code"] == "no_such_pad"


def test_bare_reference_lists_pads() -> None:
    graph = _graph(_pad("R1", "1", U1_1), _pad("R1", "2", U1_2))
    rows = {row["requested"]: row for row in resolve_pad_ref_results(graph, ["R1"])}
    assert rows["R1"]["status"] == "ok"
    assert rows["R1"]["pad_count"] == 2


def _write_routing_board(tmp_path: Path) -> Path:
    board = tmp_path / "routing.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    return board


def test_resolve_pad_id_and_groups_against_real_board(tmp_path: Path) -> None:
    board = _write_routing_board(tmp_path)
    assert resolve_pad_id(board, "J1.1") == "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"
    assert resolve_pad_id(board, "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea") == "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"
    assert resolve_groups(board, [["J1.1", "J2.1"]], None) == [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]]
    # Canonical groups resolve to themselves unchanged; they are still validated
    # against the board so a stale id fails closed instead of leaking to the
    # sidecar as an opaque provider error.
    canonical = [["pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]]
    assert resolve_groups(board, canonical, None) == canonical
    with pytest.raises(PadAliasError) as exc:
        resolve_groups(board, [["C1.1"]], None)
    assert exc.value.code == "no_footprint_on_board"
    # A canonical-format ``pad:`` id that is not on the board is the stale-id
    # case: it must be ``no_such_pad`` (distinct from a geometry seal), never a
    # pass-through that surfaces as `pad target ... matched 0 objects`.
    with pytest.raises(PadAliasError) as exc:
        resolve_pad_id(board, "pad:00000000-0000-0000-0000-000000000000")
    assert exc.value.code == "no_such_pad"
    with pytest.raises(PadAliasError) as exc:
        resolve_groups(board, [["pad:00000000-0000-0000-0000-000000000000", "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"]], None)
    assert exc.value.code == "no_such_pad"


def test_resolve_pcb_pad_refs_tool(tmp_path: Path) -> None:
    board = _write_routing_board(tmp_path)
    out = resolve_pcb_pad_refs(str(board), ["J1.1", "C1.1", "U1.9"])
    assert out["success"] is True
    assert out["schema_version"] == "pcb_pad_resolution.v1"
    rows = {row["requested"]: row for row in out["refs"]}
    assert rows["J1.1"]["status"] == "ok"
    assert rows["J1.1"]["object_id"] == "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"
    assert rows["C1.1"]["error_code"] == "no_footprint_on_board"
    assert rows["U1.9"]["error_code"] == "no_such_pad"


def test_workspace_create_resume_do_not_ship_manifest(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(routing_board(), encoding="utf-8")
    created = create_pcb_generation_workspace(str(active), str(tmp_path / "runs"), "t1")
    assert "manifest" not in created
    assert created["state"] == "candidate_ready"
    assert {"active_board", "candidate_board"} <= set(created["boards"])
    resumed = resume_pcb_generation_workspace(created["workspace"])
    assert "manifest" not in resumed
    assert resumed["status"] == "candidate_ready"


# ---------------------------------------------------------------------------
# Board-wide compact aliases (the "no long UUID to the AI" contract).
# ---------------------------------------------------------------------------


def _object_graph() -> dict:
    return {"objects": {
        "pads": [_pad("J1", "1", U1_1, "SIG", 2.0, 5.0), _pad("J1", "", U1_2, "", 4.0, 5.0)],
        "footprints": [
            {"object_id": "footprint:fp-j1", "kicad_uuid": "fp-j1", "reference": "J1"},
            {"object_id": "footprint:fp-u1", "kicad_uuid": "fp-u1", "reference": "U1"},
        ],
        "tracks": [{"object_id": "segment:seg-1", "kicad_uuid": "seg-1", "net_name": "SIG",
                    "layer": "F.Cu", "start": {"x_mm": 2.0, "y_mm": 5.0},
                    "end": {"x_mm": 18.0, "y_mm": 5.0}}],
        "arcs": [],
        "vias": [{"object_id": "via:via-1", "kicad_uuid": "via-1", "net_name": "GND",
                  "position": {"x_mm": 10.0, "y_mm": 5.0}}],
        "zones": [{"object_id": "zone:z-1", "kicad_uuid": "z-1", "net_name": "GND",
                   "layer": "B.Cu"}],
        "keepouts": [{"object_id": "keepout:k-1", "kicad_uuid": "k-1", "layer": "F.Cu"}],
        "board_edges": [{"object_id": "board_edge:e-1", "kicad_uuid": "e-1"}],
        "nets": [{"object_id": "net:1", "name": "SIG"}],
    }}


def test_board_wide_aliases_round_trip_to_canonical_object_ids() -> None:
    graph = _object_graph()
    cases = {
        "J1.1": "pad:{}".format(U1_1),
        "J1.NPTH1": "pad:{}".format(U1_2),
        "J1": "footprint:fp-j1",
        "U1": "footprint:fp-u1",
        "track:SIG:F.Cu:2.000,5.000->18.000,5.000": "segment:seg-1",
        "via:GND:10.000,5.000": "via:via-1",
        "zone:GND:B.Cu:1": "zone:z-1",
        "keepout:F.Cu:1": "keepout:k-1",
        "board_edge:1": "board_edge:e-1",
        "net:SIG": "net:1",
    }
    registry = build_pcb_object_alias_registry(graph)
    for alias, expected in cases.items():
        assert resolve_pcb_object_ref(graph, alias) == expected, alias
        assert pcb_object_alias_for_object_id(registry, expected) == alias, expected
    # Bare uuids and canonical object ids also pass through.
    assert resolve_pcb_object_ref(graph, "seg-1") == "segment:seg-1"
    assert resolve_pcb_object_ref(graph, "via:via-1") == "via:via-1"


def test_board_wide_unknown_reference_fails_closed() -> None:
    graph = _object_graph()
    with pytest.raises(PadAliasError) as exc:
        resolve_pcb_object_ref(graph, "track:SIG:F.Cu:99.0,99.0->18.0,5.0")
    assert exc.value.code == "unknown_object_reference"
    with pytest.raises(PadAliasError) as exc:
        resolve_pcb_object_ref(graph, "NOPE")
    assert exc.value.code == "unknown_object_reference"


def test_patch_target_reference_resolves_to_kicad_uuid() -> None:
    graph = _object_graph()
    operations = [
        {"op": "move_footprint", "target": {"reference": "J1"},
         "arguments": {"position": [1.0, 1.0]}},
        {"op": "remove_track", "target": {"object_id": "track:SIG:F.Cu:2.000,5.000->18.000,5.000"}},
        # A canonical object id passes through untouched.
        {"op": "remove_via", "target": {"object_id": "via:via-1"}},
        {"op": "remove_zone", "target": {"kicad_uuid": "z-1"}},
    ]
    resolved = resolve_pcb_patch_operation_targets(graph, operations)
    assert resolved[0]["target"] == {"kicad_uuid": "fp-j1"}
    assert resolved[1]["target"] == {"kicad_uuid": "seg-1"}
    assert resolved[2]["target"] == {"kicad_uuid": "via-1"}
    assert resolved[3]["target"] == {"kicad_uuid": "z-1"}


def _spatial_raw() -> dict:
    """A synthetic sidecar-shaped ``explain_connection_spatial_context`` result."""
    return {
        "context": {
            "start_pad": {"object_id": "pad:f13c6230-5e77-5a4b-bd2d-89f6754b3fc1", "reference": "J1", "number": "1",
                          "net_name": "SIG", "position_mm": [2.0, 5.0], "size_mm": [1.0, 1.0],
                          "layers": ["F.Cu"], "role": "start"},
            "end_pad": {"object_id": "pad:31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea", "reference": "J2", "number": "1",
                        "net_name": "SIG", "position_mm": [18.0, 5.0], "size_mm": [1.0, 1.0],
                        "layers": ["F.Cu"], "role": "end"},
            "corridor_rect_mm": {"min_x": 1.0, "min_y": 4.5, "max_x": 19.0, "max_y": 5.5},
            "centerline_length_mm": 16.0,
        },
        "intersecting_objects": [
            {"object_id": "pad:8b229e20-fdc9-5d93-be89-d97fede7b391", "kind": "pad", "net_name": "BLOCK", "layer": "F.Cu",
             "geometry": {"kind": "rect"}, "width_mm": 4.0, "is_connection_pad": False,
             "same_net_as_connection": False, "owner_footprint_reference": "U1",
             "distance_from_centerline_mm": 0.0},
        ],
        "truncated": False,
        "max_objects_cap": 40,
        "analysis": {
            "required_width_mm": 0.65, "available_window_mm": 0.0, "verdict": "sealed",
            "min_clearance_mm": -2.0,
            "primary_blockers": [
                {"object_id": "pad:8b229e20-fdc9-5d93-be89-d97fede7b391", "kind": "pad", "reference": "U1", "net_name": "BLOCK"},
            ],
            "placement_variable_hint": True,
        },
        "design_rules": {"track_width_mm": "explicit"},
    }


def test_spatial_context_shaping_emits_aliases_and_no_raw_ids(tmp_path: Path) -> None:
    board = _write_routing_board(tmp_path)
    shaped = _shape_spatial_context_result(board, _spatial_raw())
    assert shaped["context"]["start_pad"]["alias"] == "J1.1"
    assert shaped["context"]["end_pad"]["alias"] == "J2.1"
    assert "object_id" not in shaped["context"]["start_pad"]
    assert shaped["intersecting_objects"][0]["alias"] == "U1.1"
    assert "object_id" not in shaped["intersecting_objects"][0]
    assert shaped["analysis"]["primary_blockers"][0]["alias"] == "U1.1"
    assert "object_id" not in shaped["analysis"]["primary_blockers"][0]
    # The compact response carries no raw pad:/footprint: object id at all.
    assert "pad:pad-" not in json.dumps(shaped)


def test_obstacle_shaping_emits_alias_and_owner_reference(tmp_path: Path) -> None:
    board = _write_routing_board(tmp_path)
    raw = {
        "object_id": "pad:8b229e20-fdc9-5d93-be89-d97fede7b391",
        "modelled": True,
        "shapes": [{"layer": "F.Cu", "kind": "pad", "net": 2, "reference": "U1",
                    "owner_footprint_id": "footprint:651fc0e7-d29d-58af-aed8-2379be508f3f", "shape": "rect",
                    "blocked_rect_mm": {"min_x_mm": 8.0, "min_y_mm": 3.0,
                                        "max_x_mm": 12.0, "max_y_mm": 7.0}}],
        "clearance_mm": 0.325, "edge_clearance_mm": None, "zones_block": False,
        "layers": ["F.Cu", "B.Cu"],
    }
    shaped = _shape_obstacle_result(board, raw, "pad:8b229e20-fdc9-5d93-be89-d97fede7b391")
    assert shaped["alias"] == "U1.1"
    assert "object_id" not in shaped
    assert shaped["shapes"][0]["owner_footprint_reference"] == "U1"
    assert "owner_footprint_id" not in shaped["shapes"][0]


def _track_board() -> str:
    return routing_board().replace(
        '(footprint "Test:Obstacle" (layer "F.Cu") (uuid "651fc0e7-d29d-58af-aed8-2379be508f3f") (at 10 5)',
        '(segment (start 2 5) (end 18 5) (width 0.25) (layer "F.Cu") (net 1 "SIG") (uuid "b9116f0a-15bf-5e20-8b32-c15c1f5d338b"))\n      '
        '(footprint "Test:Obstacle" (layer "F.Cu") (uuid "651fc0e7-d29d-58af-aed8-2379be508f3f") (at 10 5)',
    )


def test_ripup_compact_track_id_resolves_to_canonical_segment(tmp_path: Path) -> None:
    """Blocker evidence names copper by its compact id; the rip-up path resolves it."""
    board = tmp_path / "ripup.kicad_pcb"
    board.write_text(_track_board(), encoding="utf-8")
    resolved = resolve_object_ids(board, ["track:SIG:F.Cu:2.000,5.000->18.000,5.000"])
    assert resolved == ["segment:b9116f0a-15bf-5e20-8b32-c15c1f5d338b"]
    # A canonical object id passes through without a graph re-read.
    assert resolve_object_ids(board, ["segment:b9116f0a-15bf-5e20-8b32-c15c1f5d338b"]) == ["segment:b9116f0a-15bf-5e20-8b32-c15c1f5d338b"]


def test_apply_patch_accepts_reference_target(tmp_path: Path) -> None:
    """A footprint ``reference`` target round-trips: the apply resolves it to the UUID."""
    board = tmp_path / "patch.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    workspace = create_workspace(board, tmp_path / "runs", "alias-patch")["workspace"]
    out = apply_pcb_workspace_patch(
        workspace,
        [{"op": "place_footprint", "target": {"reference": "U1"},
          "arguments": {"position": [12.0, 5.0]}}],
        dry_run=True, run_drc=False,
    )
    assert out["status"] == "previewed" and out["effects"]["operations"] == {"place_footprint": 1}


def test_displacement_footprint_references_resolve(tmp_path: Path) -> None:
    """Displacement ``footprint_ids`` accept the reference alias the diagnostics emit."""
    board = _write_routing_board(tmp_path)
    assert resolve_footprint_ids(board, ["J1", "U1"]) == ["footprint:f0e385e5-5c19-58c1-8556-108ef67956ce", "footprint:651fc0e7-d29d-58af-aed8-2379be508f3f"]
    assert resolve_footprint_ids(board, ["footprint:f0e385e5-5c19-58c1-8556-108ef67956ce"]) == ["footprint:f0e385e5-5c19-58c1-8556-108ef67956ce"]
    assert resolve_footprint_ids(board, None) is None
    with pytest.raises(ValueError, match="does not name a footprint"):
        resolve_footprint_ids(board, ["J1.1"])


def test_drc_digest_names_cited_objects_by_alias(tmp_path: Path, monkeypatch) -> None:
    """DRC evidence cites pads by reference.number, never by a raw uuid."""

    board = _write_routing_board(tmp_path)
    report = {"success": True, "clean": False, "report": {
        "violations": [{"type": "clearance", "severity": "error", "description": "c",
                        "items": [{"uuid": "8b229e20-fdc9-5d93-be89-d97fede7b391", "pos": {"x": 1, "y": 2},
                                   "description": "U1 pad vs track"}]}],
        "unconnected_items": [
            {"description": "u", "items": [
                {"description": "Pad 1 [SIG] of J1 on F.Cu", "uuid": "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"},
                {"description": "Pad 1 [SIG] of J2 on F.Cu", "uuid": "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"}]},
        ],
    }}
    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_read_tools.run_pcb_drc", lambda _b: report)
    result = read_pcb_drc_report(str(board))
    assert result["violations"][0]["alias"] == "U1.1"
    assert "uuid" not in result["violations"][0]
    assert "uuid" not in json.dumps(result["violations"])
