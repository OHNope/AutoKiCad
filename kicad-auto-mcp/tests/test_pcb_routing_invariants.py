from kicad_auto_mcp.pcb.pcb_routing_invariants import (
    assert_no_new_via_in_pad,
    find_via_in_pad_violations,
)


def _graph(via_x: float) -> dict:
    return {
        "board": {"copper_layers": ["F.Cu", "B.Cu"]},
        "objects": {
            "pads": [{
                "object_id": "pad:p1", "reference": "J1", "number": "1",
                "pad_type": "smd", "layers": ["F.Cu"],
                "position": {"x_mm": 10.0, "y_mm": 10.0},
                "size": {"x_mm": 1.0, "y_mm": 1.0}, "net": 1,
            }],
            "vias": [{
                "object_id": "via:v1", "via_type": "through",
                "layers": ["F.Cu", "B.Cu"], "position": {"x_mm": via_x, "y_mm": 10.0},
                "size_mm": 0.6, "net": 2,
            }],
        },
    }


def test_only_a_new_via_in_pad_is_refused() -> None:
    violations = find_via_in_pad_violations(_graph(10.0))
    assert violations[0]["pad_alias"] == "J1.1"
    try:
        assert_no_new_via_in_pad(_graph(12.0), _graph(10.0))
    except ValueError as exc:
        assert "via_in_pad_forbidden" in str(exc)
    else:
        raise AssertionError("in-pad via was accepted")

    # An overlap the board came with does not block writes to it, nor does removing one.
    assert_no_new_via_in_pad(_graph(10.0), _graph(10.0))
    assert_no_new_via_in_pad(_graph(10.0), _graph(12.0))


def test_via_at_oval_pad_corner_uses_copper_outline_even_on_same_net() -> None:
    graph = _graph(11.047)
    pad = graph["objects"]["pads"][0]
    pad.update(shape="oval", rotation_deg=90, size={"x_mm": 2.4, "y_mm": 1.8})
    via = graph["objects"]["vias"][0]
    via.update(net=pad["net"], position={"x_mm": 11.047, "y_mm": 11.133})
    assert find_via_in_pad_violations(graph) == []
    via["position"]["x_mm"] = 10.8
    assert len(find_via_in_pad_violations(graph)) == 1


def test_route_quality_rejects_unknown_options(tmp_path) -> None:
    """Invalid evaluation options fail closed instead of scoring with a default."""
    import pytest
    from board_fixtures import routing_board
    from kicad_auto_mcp.core.errors import KicadAutoError
    from kicad_auto_mcp.pcb.pcb_routing_review import evaluate_route_quality

    board = tmp_path / "board.kicad_pcb"
    board.write_text(routing_board(), encoding="utf-8")
    with pytest.raises(KicadAutoError, match="parallel_criterion"):
        evaluate_route_quality(board, parallel_criterion="bogus")
    with pytest.raises(KicadAutoError, match="exactly two distinct net codes"):
        evaluate_route_quality(board, differential_pairs=[[1, 2, 3]])
