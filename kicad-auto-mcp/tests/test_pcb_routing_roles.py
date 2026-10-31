"""Routing roles: user setting first, then board evidence, then netclass name, else default."""

from __future__ import annotations

import json
from pathlib import Path

from kicad_auto_mcp.pcb.pcb_routing_roles import resolve_routing_roles


def test_roles_come_from_user_then_board_then_netclass_name(tmp_path: Path) -> None:
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    names = ["+3V3", "/CAM_MCLK", "/USB_DP", "/USB_DN", "/CAN_H", "/CAN_L", "/RX", "/SDA", "/LED"]
    (tmp_path / "b.kicad_pro").write_text(json.dumps({
        "net_settings": {"classes": [{"name": "Default"}, {"name": "Analog"}, {"name": "Slow"}],
                         "netclass_assignments": {"/SDA": "Analog", "/LED": "Slow", "/RX": "Default"}},
        "kicad_auto": {"routing_roles": {"Slow": "low_speed"}},
    }), encoding="utf-8")
    graph = {"board": {"copper_layers": ["F.Cu", "B.Cu"]},
             "objects": {"nets": [{"code": i + 1, "name": n} for i, n in enumerate(names)],
                         "pads": [], "zones": []}}
    roles = resolve_routing_roles(board, graph)["roles"]
    by_name = {names[int(code) - 1]: role for code, role in roles.items()}
    assert by_name == {"+3V3": "power_trunk", "/CAM_MCLK": "clock", "/USB_DP": "high_speed_pair",
                       "/USB_DN": "high_speed_pair", "/CAN_H": "low_speed", "/CAN_L": "low_speed",
                       "/RX": "signal_default", "/SDA": "analog_sensitive", "/LED": "low_speed"}
