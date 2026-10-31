from kicad_auto_mcp.pcb.pcb_special_route_cleanup import (
    duplicate_special_route_ripup_operations,
    filter_existing_special_route_additions,
    special_route_net_scope,
)


def _track(object_id: str, net: int, start: tuple[float, float], end: tuple[float, float]) -> dict:
    return {
        "object_id": f"segment:{object_id}",
        "kicad_uuid": object_id,
        "net": net,
        "layer": "F.Cu",
        "width_mm": 0.2,
        "start": {"x_mm": start[0], "y_mm": start[1]},
        "end": {"x_mm": end[0], "y_mm": end[1]},
    }


def test_partial_special_route_removes_only_duplicate_tracks() -> None:
    graph = {"objects": {"pads": [
        {"object_id": "pad:a", "net": 1}, {"object_id": "pad:b", "net": 1},
        {"object_id": "pad:c", "net": 1},
    ], "tracks": [
        _track("keep", 1, (0, 0), (1, 0)),
        _track("duplicate", 1, (1, 0), (0, 0)),
    ], "vias": []}}
    selected, replaceable = special_route_net_scope(graph, [["pad:a", "pad:b"]])
    assert selected == {1}
    assert replaceable == set()
    operations = duplicate_special_route_ripup_operations(graph, selected, replaceable)
    assert [item["target"]["object_id"] for item in operations] == ["segment:duplicate"]


def test_partial_special_route_does_not_append_existing_geometry() -> None:
    graph = {"objects": {"pads": [
        {"object_id": "pad:a", "net": 1}, {"object_id": "pad:b", "net": 1},
        {"object_id": "pad:c", "net": 1},
    ], "tracks": [_track("keep", 1, (0, 0), (1, 0))], "vias": []}}
    selected, replaceable = special_route_net_scope(graph, [["pad:a", "pad:b"]])
    operations = [
        {"op": "add_track", "arguments": {
            "start": [1, 0], "end": [0, 0], "layer": "F.Cu",
            "width_mm": 0.2, "net": 1,
        }},
        {"op": "add_track", "arguments": {
            "start": [1, 0], "end": [2, 0], "layer": "F.Cu",
            "width_mm": 0.2, "net": 1,
        }},
    ]
    filtered = filter_existing_special_route_additions(
        graph, operations, selected, replaceable,
    )
    assert len(filtered) == 1
    assert filtered[0]["arguments"]["end"] == [2, 0]


def test_mixed_complete_and_partial_scope_cleans_only_partial_duplicates() -> None:
    graph = {"objects": {"pads": [
        {"object_id": "pad:a", "net": 1}, {"object_id": "pad:b", "net": 1},
        {"object_id": "pad:e", "net": 1}, {"object_id": "pad:c", "net": 2},
        {"object_id": "pad:d", "net": 2},
    ], "tracks": [
        _track("partial-keep", 1, (0, 0), (1, 0)),
        _track("partial-duplicate", 1, (1, 0), (0, 0)),
        _track("complete-keep", 2, (2, 0), (3, 0)),
        _track("complete-duplicate", 2, (3, 0), (2, 0)),
    ], "vias": []}}
    selected, replaceable = special_route_net_scope(
        graph, [["pad:a", "pad:b"], ["pad:c", "pad:d"]],
    )
    operations = duplicate_special_route_ripup_operations(
        graph, selected, replaceable,
    )
    assert replaceable == {2}
    assert [item["target"]["object_id"] for item in operations] == [
        "segment:partial-duplicate",
    ]
