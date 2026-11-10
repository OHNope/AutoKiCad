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
