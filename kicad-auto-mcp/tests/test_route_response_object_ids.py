from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kicad_auto_mcp.pcb.pcb_pad_aliases import build_pcb_object_alias_registry
from kicad_auto_mcp.pcb.pcb_route_responses import routing_mutation_response, routing_plan_response, shape_route_response_object_ids
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from board_fixtures import routing_board

#: A board whose aliases the synthetic payload can resolve against: J1/J2 pads on
#: ``SIG``, a ``segment`` and a ``via`` so track/via compact ids resolve.
_TRACK_ALIAS = "track:SIG:F.Cu:2.000,5.000->18.000,5.000"


def _board() -> str:
    return routing_board().replace(
        '(net 0 "") (net 1 "SIG") (net 2 "BLOCK")',
        '(net 0 "") (net 1 "SIG") (net 2 "BLOCK") (net 3 "GND")',
    ).replace(
        '(gr_line (start 0 0)',
        '(segment (start 2 5) (end 18 5) (width 0.25) (layer "F.Cu") (net 1 "SIG") (uuid "tr-1"))\n'
        '      (via (at 10 5) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 3 "GND") (uuid "v-1"))\n'
        '      (gr_line (start 0 0)',
    )


def _write_board(tmp_path: Path) -> Path:
    board = tmp_path / "routing.kicad_pcb"
    board.write_text(_board(), encoding="utf-8")
    return board


def _raw_plan() -> dict[str, Any]:
    """A synthetic negotiated-plan payload carrying raw ids at several depths.

    ``segment:tr-1``/``via:v-1`` are on the board and alias; ``route:0:t0`` is copper the
    run placed for another net, *not* on the board, so its raw id is dropped rather than
    leaked.
    """
    blocker = {"object_id": "segment:tr-1", "kind": "track", "net": 2, "net_name": "BLOCK"}
    via_blocker = {"object_id": "via:v-1", "kind": "via", "net": 3, "net_name": "GND"}
    candidate = {"object_id": "route:0:t0", "kind": "track", "net": 2, "net_name": "BLOCK"}
    return {
        "success": False,
        "status": "not_found",
        "failure_kind": "blocked",
        "partial": False,
        "planner": "negotiated",
        "unrouted_connections": [
            {
                "net": 1, "net_name": "SIG", "status": "not_found", "failure_kind": "blocked",
                "start_pad_id": "pad:pad-a", "end_pad_id": "pad:pad-b",
                "failure_evidence": {"blockers": [{"kind": "clearance", "against": blocker},
                                                  {"kind": "hole_clearance", "against": via_blocker},
                                                  {"kind": "clearance", "against": candidate}],
                                     "proven_unroutable": False},
            },
        ],
        "operations": [
            {"op": "remove_track", "target": {"object_id": "segment:tr-1", "kicad_uuid": "tr-1"}},
            {"op": "remove_via", "target": {"object_id": "via:v-1", "kicad_uuid": "v-1"}},
        ],
        "ripup_operations": [
            {"op": "remove_track", "target": {"object_id": "segment:tr-1", "kicad_uuid": "tr-1"}},
        ],
        "context": {"board_hash": "abc123"},
        "metrics": {"detailed_iterations": 1, "ripup_object_count": 1},
        "routed_connections": [],
        "routes": [],
        "nets": [],
    }


def _walk(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def test_shape_route_response_object_ids_aliases_every_raw_reference(tmp_path: Path) -> None:
    board = _write_board(tmp_path)
    registry = build_pcb_object_alias_registry(read_pcb_graph(board))
    raw = _raw_plan()

    shaped = shape_route_response_object_ids(board, raw, registry)

    # No raw ``object_id`` / ``kicad_uuid`` key survives anywhere at any depth.
    for item in _walk(shaped):
        assert "object_id" not in item, item
        assert "kicad_uuid" not in item, item

    # Connection blockers become alias-carrying entries.
    blockers = shaped["unrouted_connections"][0]["failure_evidence"]["blockers"]
    assert blockers[0]["against"]["alias"] == _TRACK_ALIAS
    assert blockers[1]["against"]["alias"] == "via:GND:10.000,5.000"
    # Copper not on the board drops its raw id rather than leaking it.
    assert blockers[2]["against"] == {"kind": "track", "net": 2, "net_name": "BLOCK"}

    # Id lists (a placement repair's moved footprints) become lists of compact aliases.
    moved = shape_route_response_object_ids(
        board, {"moved_footprint_ids": ["footprint:fp-a"]}, registry)
    assert moved["moved_footprint_ids"] == ["J1"]

    # Inline operation targets lose their raw object_id/kicad_uuid and carry the alias.
    target = shaped["operations"][0]["target"]
    assert target == {"alias": _TRACK_ALIAS}
    assert shaped["ripup_operations"][0]["target"] == {"alias": _TRACK_ALIAS}


def test_route_plan_compact_has_no_raw_ids_and_artifact_stays_raw(tmp_path: Path) -> None:
    board = _write_board(tmp_path)
    response = routing_plan_response(board, _raw_plan(), "compact", True,
                                      kind="pcb-negotiated-route-plan")

    for item in _walk(response):
        assert "object_id" not in item, item
        assert "kicad_uuid" not in item, item
    assert response["unrouted_connections"][0]["blockers"] == [
        {"alias": _TRACK_ALIAS, "kind": "track", "violation": "clearance"},
        {"alias": "via:GND:10.000,5.000", "kind": "via", "violation": "hole_clearance"},
        {"kind": "track", "violation": "clearance"}]
    # Scalar pad-id fields alias to reference.number; never a raw pad:<uuid>.
    assert response["unrouted_connections"][0]["start_pad_id"] == "J1.1"
    assert response["unrouted_connections"][0]["end_pad_id"] == "J2.1"

    # The persisted plan artifact is the apply's replay source and must stay byte-identical:
    # it still carries the raw object_id/kicad_uuid the inline envelope dropped.
    artifact = response["plan_artifact"]
    assert "path" not in artifact
    # ``sha256`` is the documented exception to the hash-stripping rule for an applicable
    # plan (it is the apply's ``expected_plan_sha256``).  This plan failed with no routed
    # copper, so it is evidence only: no apply token, marked not applicable.
    assert artifact["applicable"] is False
    assert "sha256" not in artifact
    assert artifact["artifact_id"].startswith("artifact:")
    relative = artifact["artifact_id"].removeprefix("artifact:")
    persisted = json.loads(Path(board.parent / relative).read_text(encoding="utf-8"))
    assert persisted["unrouted_connections"][0]["failure_evidence"]["blockers"][0]["against"][
        "object_id"] == "segment:tr-1"
    assert persisted["operations"][0]["target"]["object_id"] == "segment:tr-1"

    # The summary profile inlines operations; their targets are aliased too.
    summary = routing_plan_response(board, _raw_plan(), "summary", True,
                                     kind="pcb-negotiated-route-plan")
    for item in _walk(summary):
        assert "object_id" not in item, item
        assert "kicad_uuid" not in item, item
    assert summary["operations"][0]["target"] == {"alias": _TRACK_ALIAS}


def test_route_plan_full_is_the_raw_escape_hatch(tmp_path: Path) -> None:
    board = _write_board(tmp_path)
    raw = _raw_plan()
    response = routing_plan_response(board, raw, "full", False,
                                      kind="pcb-negotiated-route-plan")
    # ``full`` explicitly returns the raw plan: object_id/kicad_uuid must survive.
    assert response["operations"][0]["target"]["kicad_uuid"] == "tr-1"
    assert response["unrouted_connections"][0]["failure_evidence"]["blockers"][0]["against"][
        "object_id"] == "segment:tr-1"


def _mutation_payload() -> dict[str, Any]:
    return {
        "success": True,
        "changed": True,
        "dry_run": False,
        "workspace": "/tmp/ws",
        "operations": [
            {"operation": "remove_track", "object_id": "segment:tr-1",
             "kicad_uuid": "tr-1", "status": "ok"},
            {"operation": "remove_via", "object_id": "via:v-1",
             "kicad_uuid": "v-1", "status": "ok"},
        ],
        "checks": {"drc": {"clean": True}},
    }


def test_mutation_summary_operation_results_are_aliased(tmp_path: Path) -> None:
    board = _write_board(tmp_path)
    response = routing_mutation_response(board, _mutation_payload(), "summary", False,
                                          kind="pcb-negotiated-route")
    for item in _walk(response):
        assert "object_id" not in item, item
        assert "kicad_uuid" not in item, item
    results = {item["operation"]: item for item in response["operation_results"]}
    assert results["remove_track"] == {"operation": "remove_track", "alias": _TRACK_ALIAS}
    assert results["remove_via"] == {"operation": "remove_via", "alias": "via:GND:10.000,5.000"}


def test_shape_route_scalar_aliases_ids_drops_sha_and_keeps_human_facts(tmp_path: Path) -> None:
    """A scalar leaf that is a raw id is aliased; sha refs and stale ids vanish.

    ``pad:<uuid>`` and ``net:<code>`` leaves become ``J1.1``/``net:SIG``; ``sha256:``/bare
    64-hex refs and stale canonical ids are dropped (not null); already-emitted compact
    aliases and plain human facts (reference, net name, layer) pass through untouched.
    """
    board = _write_board(tmp_path)
    registry = build_pcb_object_alias_registry(read_pcb_graph(board))
    payload = {
        "start_pad_id": "pad:pad-a",
        "end_pad_id": "pad:pad-b",
        "pad_ids": ["pad:pad-a", "pad:pad-b"],
        "root_pad_id": "pad:pad-a",
        "net_ref": "net:1",
        "empty_net": "net:0",
        "stale": "segment:not-on-board",
        "board_hash": "sha256:" + "a" * 64,
        "ref": f"sha256:{'b' * 64}",
        "alias_passthrough": _TRACK_ALIAS,
        "reference": "U1",
        "net_name": "SIG",
        "layer": "F.Cu",
    }
    shaped = shape_route_response_object_ids(board, payload, registry)
    assert shaped["start_pad_id"] == "J1.1"
    assert shaped["end_pad_id"] == "J2.1"
    assert shaped["pad_ids"] == ["J1.1", "J2.1"]
    assert shaped["root_pad_id"] == "J1.1"
    assert shaped["net_ref"] == "net:SIG"
    assert "empty_net" not in shaped
    assert "stale" not in shaped
    assert "board_hash" not in shaped
    assert "ref" not in shaped
    assert shaped["alias_passthrough"] == _TRACK_ALIAS
    assert shaped["reference"] == "U1"
    assert shaped["net_name"] == "SIG"
    assert shaped["layer"] == "F.Cu"
    # No sha256: reference and no raw kind:<uuid> / bare-64-hex value survives anywhere.
    for item in _walk(shaped):
        for key, value in item.items():
            if isinstance(value, str):
                assert not value.startswith("sha256:"), item
                assert not (len(value) == 64 and all(c in "0123456789abcdef" for c in value)), item
                assert not value.startswith(("pad:", "segment:", "via:", "zone:")), item
