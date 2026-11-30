from pathlib import Path

from kicad_auto_mcp.pcb.pcb_drc_phase import assess_drc_phase, drc_delta_blocks


def _graph(*, filled: bool = True) -> dict:
    return {"objects": {"zones": [{
        "kicad_uuid": "zone-1",
        "filled_polygons": [{}] if filled else [],
    }]}}


def test_intermediate_drc_defers_only_zone_cited_findings() -> None:
    zone_finding = {"type": "clearance", "items": [{"uuid": "zone-1"}]}
    track_finding = {"type": "clearance", "items": [{"uuid": "track-1"}]}
    delta = {
        "newly_introduced_identity_count": 2,
        "newly_introduced_violations": [zone_finding, track_finding],
        "after_unconnected_count": 1,
    }
    after_drc = {"report": {"unconnected_items": [{"items": [{"uuid": "zone-1"}]}]}}

    assessed = assess_drc_phase(delta, after_drc, _graph(), [{"op": "add_track"}])

    assert assessed["drc_phase"] == "intermediate"
    assert assessed["deferred_zone_violation_count"] == 1
    assert assessed["blocking_newly_introduced_identity_count"] == 1
    assert assessed["deferred_zone_unconnected_count"] == 1
    assert assessed["blocking_after_unconnected_count"] == 0
    assert drc_delta_blocks(assessed) is True

    zone_only = assess_drc_phase(
        {
            "newly_introduced_identity_count": 1,
            "newly_introduced_violations": [zone_finding],
        },
        {"report": {}},
        _graph(),
        [{"op": "add_track"}],
    )
    assert zone_only["blocking_newly_introduced_identity_count"] == 0
    assert drc_delta_blocks(zone_only) is False


def test_final_fill_drc_never_defers_zone_findings() -> None:
    delta = {
        "newly_introduced_identity_count": 1,
        "newly_introduced_violations": [
            {"type": "clearance", "items": [{"uuid": "zone-1"}]},
        ],
    }

    assessed = assess_drc_phase(delta, {"report": {}}, _graph(), [{"op": "fill_zones"}])

    assert assessed["drc_phase"] == "final"
    assert assessed["deferred_zone_violation_count"] == 0
    assert drc_delta_blocks(assessed) is True


def test_unfilled_zone_does_not_enable_intermediate_filter() -> None:
    assessed = assess_drc_phase(
        {"newly_introduced_identity_count": 1},
        {"report": {}}, _graph(filled=False), [{"op": "add_track"}],
    )

    assert assessed["drc_phase"] == "full"
    assert drc_delta_blocks(assessed) is True


def test_board_wide_teardrop_edit_blocks_open_on_any_net() -> None:
    assessed = assess_drc_phase(
        {"unconnected_increase_by_net": {"SIG": 1}}, {"report": {}}, _graph(),
        [{"op": "fill_zones", "arguments": {"teardrops": False}}])
    assert drc_delta_blocks(assessed)


def test_phase_classifies_complete_delta_before_bounding_diagnostic_samples() -> None:
    from kicad_auto_mcp.pcb.pcb_drc_phase import _compact_drc_delta, _drc_delta, _drc_summary

    # Both copper and drill clearances against stale fill can exceed the display cap.
    zone_findings = [{
        "type": "clearance" if index < 23 else "hole_clearance",
        "items": [{"uuid": f"via-{index}"}, {"uuid": "zone-1"}],
    } for index in range(25)]
    baseline = _drc_summary({"report": {"violations": []}})
    for extra in ([], [{"type": "clearance", "items": [
        {"uuid": "other-object", "description": "Zone [GND] on F.Cu"},
        {"uuid": "track-1"},
    ]}]):
        after = {"report": {"violations": zone_findings + extra}}
        complete = _drc_delta(baseline, _drc_summary(after), after,
                              include_all_named=True)
        assessed = _compact_drc_delta(assess_drc_phase(
            complete, after, _graph(), [{"op": "add_via"}],
        ))
        assert assessed["newly_introduced_identity_count"] == 25 + len(extra)
        assert assessed["deferred_zone_violation_count"] == 25
        assert assessed["blocking_newly_introduced_identity_count"] == len(extra)
        assert drc_delta_blocks(assessed) is bool(extra)
        assert len(assessed["newly_introduced_violations"]) == 20
        assert len(assessed["deferred_zone_violations"]) == 20
        assert assessed["newly_introduced_violations_truncated"] is True
        assert assessed["deferred_zone_violations_truncated"] is True
        final = _compact_drc_delta(assess_drc_phase(
            complete, after, _graph(), [{"op": "fill_zones"}],
        ))
        assert final["deferred_zone_violation_count"] == 0
        assert final["blocking_newly_introduced_identity_count"] == 25 + len(extra)
        assert drc_delta_blocks(final) is True


def test_zone_fragment_open_is_counted_deferred_on_stale_fill_and_located_on_fresh(
        tmp_path: Path) -> None:
    # sc035hgs C14.2: KiCad cited "Zone [GND] on TOP" against itself for a pad-held pour island
    # with no via, and the gate used to drop that record as a provider self-reference.
    from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
    from kicad_auto_mcp.pcb.pcb_drc_phase import _drc_summary

    graph = read_pcb_graph(_split_pour_board(tmp_path))
    zone_citation = {"uuid": "z-top", "description": "Zone [GND] on F.Cu, priority 0"}
    fragment = {"items": [zone_citation, dict(zone_citation)]}
    real_open = {"items": [{"uuid": "f13c6230-5e77-5a4b-bd2d-89f6754b3fc1"}, {"uuid": "31225cc4-fb6f-5c5c-a3f1-961fc8b2d1ea"}]}
    after = {"report": {"unconnected_items": [fragment, real_open]}}
    summary = _drc_summary(after)
    assert (summary["unconnected_count"], summary["zone_fragment_unconnected_count"]) == (2, 1)
    assert summary["unconnected_by_net"] == {"GND": 1}

    stale = assess_drc_phase({"after_unconnected_count": 2}, after, graph, [{"op": "add_track"}])
    assert stale["drc_phase"] == "intermediate"
    assert stale["deferred_zone_unconnected_count"] == 1
    assert stale["blocking_after_unconnected_count"] == 1
    assert "zone_fragments" not in stale

    fresh = assess_drc_phase({"after_unconnected_count": 2}, after, graph, [{"op": "fill_zones"}])
    assert fresh["zone_fragment_unconnected_count"] == 1
    [located] = fresh["zone_fragments"]
    assert located["located"] is True and located["net_name"] == "GND"
    assert located["zone"].startswith("zone:GND:F.Cu")
    [island] = located["fragments"]
    assert island["pads"] == ["R1.2"] and island["via_count"] == 0
    assert island["fills"] == [{"layer": "F.Cu", "area_mm2": 16.0, "bounds_mm": [14.0, 8.0, 18.0, 12.0]}]


def _split_pour_board(tmp_path: Path) -> Path:
    from board_fixtures import gnd_plane_four_layer_board, pad_grid_footprint

    # An F.Cu GND pour filled as two islands: the body holds a through via and R2.2, the
    # fragment holds only R1.2.
    top = '''(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "z-top") (hatch edge 0.5)
    (connect_pads yes (clearance 0.2)) (min_thickness 0.25)
    (polygon (pts (xy 1 1) (xy 19 1) (xy 19 19) (xy 1 19)))
    (filled_polygon (layer "F.Cu") (pts (xy 1 1) (xy 12 1) (xy 12 19) (xy 1 19)))
    (filled_polygon (layer "F.Cu") (pts (xy 14 8) (xy 18 8) (xy 18 12) (xy 14 12))))
  (via (at 6 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v-body"))'''
    return gnd_plane_four_layer_board(
        tmp_path, top, pad_grid_footprint("R1", 16, 10, [("2", 0, 0, 1, "GND")]),
        pad_grid_footprint("R2", 4, 10, [("2", 0, 0, 1, "GND")]))
