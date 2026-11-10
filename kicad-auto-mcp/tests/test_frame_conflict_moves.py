"""Stage 6: one compile proposes every block move that clears the frame conflicts."""

from kicad_auto_mcp.tools.presentation_tools import _frame_conflict_moves, _frame_conflicts


def test_moves_clear_every_conflict_in_one_pass() -> None:
    # rec10: J2 and J3 frames sat 6.35 mm inside U1's.
    frames = [("block.u1", (0.0, 0.0, 100.0, 80.0)), ("block.j2", (93.65, 10.0, 130.0, 30.0)),
              ("block.j3", (93.65, 40.0, 130.0, 60.0))]
    result = _frame_conflict_moves(frames)
    assert result["cleared"] is True
    moves = {row["block_id"]: row["delta"] for row in result["moves"]}
    assert set(moves) == {"block.j2", "block.j3"}
    moved = [(key, (box[0] + moves.get(key, [0, 0])[0], box[1] + moves.get(key, [0, 0])[1],
                    box[2] + moves.get(key, [0, 0])[0], box[3] + moves.get(key, [0, 0])[1]))
             for key, box in frames]
    assert _frame_conflicts(moved) == []
    assert all(abs(value / 1.27 - round(value / 1.27)) < 1e-6 for delta in moves.values() for value in delta)


def test_a_gap_moved_to_exactly_the_minimum_clears() -> None:
    # rec11: J1's move to exactly 5.08 mm read as 5.0799..., so the loop kept re-picking that pair
    # with a zero step and never reached J2 and J3.
    frames = [("block.j1", (21.59, 21.59, 58.42, 39.37)), ("block.j2", (349.25, 12.7, 430.53, 69.85)),
              ("block.j3", (11.43, 123.19, 91.44, 167.64)), ("block.u1", (54.61, 20.32, 355.6, 129.54))]
    result = _frame_conflict_moves(frames)
    assert result["cleared"] is True
    assert {row["block_id"] for row in result["moves"]} == {"block.j1", "block.j2", "block.j3"}
