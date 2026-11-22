"""User-elected fine vias present in the board's custom rule."""

from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401
from kicad_auto_mcp.api import fine_via_assignment, fine_via_confirmations  # noqa: E402


def residual_risks(board: Path, board_graph: dict[str, Any]) -> list[str]:
    confirmations = fine_via_confirmations(board, board_graph)
    accepted = [row for row in confirmations if row["status"] == "accepted"]
    if not accepted:
        return []
    try:
        rule = fine_via_assignment(board)
    except ValueError:
        return []  # No readable assignment to attribute to an election.
    if not rule:
        return []
    elected = {row["net_name"] for row in rule["nets"] if row.get("source") == "user_elected"}
    via = rule["via"]
    size = f"{via['diameter_mm']:g}/{via['drill_mm']:g} mm"
    lines = []
    for row in accepted:
        nets = sorted(elected.intersection(row["nets"]))
        if nets:
            lines.append(f"User-elected fine via {size} on {', '.join(nets)} "
                         f"({row['confirmation_id']}): {row['reason']}")
    return lines
