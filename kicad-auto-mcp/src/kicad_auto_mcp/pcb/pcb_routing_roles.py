"""Routing roles: what kind of net each net is, for the router's cost model.

Every net gets one role: ``high_speed_pair``,
``clock``, ``power_trunk``, ``switching``, ``analog_sensitive``, ``signal_default`` or
``low_speed``.  The role prices the net's vias, crowding and closeness to other kinds of nets
(the routing engine's ``cost`` module holds the numbers); it never changes a DRC rule.

Sources, first match wins:

1. ``user``: ``.kicad_pro`` ``kicad_auto.routing_roles``, ``{netclass name: role}``;
2. ``semantic``: the board's own evidence -- a power rail (``classify_pcb_net_rows``), a
   differential pair of a high-speed interface (USB/MIPI/Ethernet/...), a low-speed bus (CAN,
   RS-485, LIN), a clock, a switch node or an analog input by net name;
3. ``netclass_name``: the netclass name spelled like a role (``Power``, ``USB``, ``CLK``, ...);
4. ``default``: ``signal_default``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .pcb_design_rules import _netclass_name_for_net, project_sibling, read_netclasses
from ..core.fileio import load_project_document
from .pcb_layer_roles import classify_pcb_net_rows

ROLES = ("high_speed_pair", "clock", "power_trunk", "switching", "analog_sensitive",
         "signal_default", "low_speed")
PROJECT_KEY = "kicad_auto"

_HIGH_SPEED = re.compile(r"USB|MIPI|CSI|DSI|ETH|RGMII|HDMI|PCIE|LVDS|SATA|SERDES|TMDS", re.I)
# Also a pin-named net (KiCad's ``Net-(U4-CANH)``): the bus line letter may follow the name.
_LOW_SPEED = re.compile(r"(^|[/_.\-(])(CAN(_?[HL])?|RS_?485(_?[AB])?|LIN)($|[_.\-)])", re.I)
_CLOCK = re.compile(r"(^|[/_.\-])(M|X|P|B|S|REF|SYS)?CLK|(^|[/_.\-])SCK($|[_.\-])|XTAL|OSC", re.I)
_SWITCHING = re.compile(r"(^|[/_.\-])(SW|LX|PHASE)\d*($|[_.\-])", re.I)
_ANALOG = re.compile(r"AIN|ADC|VREF|SENSE|AUDIO|MIC|ANALOG", re.I)
_CLASS_NAMES = (
    (re.compile(r"POWER|PWR|SUPPLY|VCC|VBUS", re.I), "power_trunk"),
    (re.compile(r"USB|MIPI|DIFF|HS|HIGH.?SPEED|ETH|HDMI|LVDS", re.I), "high_speed_pair"),
    (re.compile(r"CLK|CLOCK", re.I), "clock"),
    (re.compile(r"ANALOG|AUDIO", re.I), "analog_sensitive"),
    (re.compile(r"SWITCH|SW_NODE", re.I), "switching"),
    (re.compile(r"LOW.?SPEED|SLOW|CAN|485", re.I), "low_speed"),
)


def _user_roles(project: Path | None) -> dict[str, str]:
    if project is None or not project.is_file():
        return {}
    owned = load_project_document(project).get(PROJECT_KEY)
    raw = owned.get("routing_roles") if isinstance(owned, dict) else None
    if raw is None:
        return {}
    if not isinstance(raw, dict) or any(role not in ROLES for role in raw.values()):
        raise ValueError(f"{PROJECT_KEY}.routing_roles must map netclass names to one of {ROLES}")
    return {str(name): str(role) for name, role in raw.items()}


def _semantic(row: dict[str, Any]) -> str | None:
    name = str(row["net_name"])
    if name.startswith("unconnected-"):
        return None
    if row["classification"] == "plane":
        return "power_trunk"
    if row["classification"] == "differential_pair" and _HIGH_SPEED.search(name):
        return "high_speed_pair"
    if _LOW_SPEED.search(name):
        return "low_speed"
    if _CLOCK.search(name):
        return "clock"
    if _SWITCHING.search(name):
        return "switching"
    if _ANALOG.search(name):
        return "analog_sensitive"
    return None


def resolve_routing_roles(board: Path, graph: dict[str, Any]) -> dict[str, Any]:
    """``{"roles": {str(code): role}, "sources": {source: count}}`` for every net of ``graph``."""
    project = project_sibling(Path(board), ".kicad_pro")
    user = _user_roles(project)
    netclasses = read_netclasses(project)
    rows, _ = classify_pcb_net_rows(graph)
    roles: dict[str, str] = {}
    sources: dict[str, int] = {}
    for row in rows:
        code = int(row["code"])
        if code <= 0:
            continue
        netclass = _netclass_name_for_net(str(row["net_name"]), netclasses)
        role, source = None, None
        if netclass in user:
            role, source = user[netclass], "user"
        if role is None:
            role, source = _semantic(row), "semantic"
        if role is None and netclass and netclass != "Default":
            role = next((r for pattern, r in _CLASS_NAMES if pattern.search(netclass)), None)
            source = "netclass_name"
        if role is None:
            role, source = "signal_default", "default"
        roles[str(code)] = role
        sources[source] = sources.get(source, 0) + 1
    return {"roles": roles, "sources": sources}


def skew_enforced(board: Path, graph: dict[str, Any], net_pad_groups: list[list[str]]) -> bool:
    """Whether a pair's skew past its limit fails it: a low-speed pair (CAN, RS-485, LIN) only
    reports it."""
    roles = resolve_routing_roles(board, graph)["roles"]
    wanted = {pad_id for group in net_pad_groups for pad_id in group}
    nets = {str(pad["net"]) for pad in graph["objects"]["pads"] if pad["object_id"] in wanted}
    return not nets or any(roles.get(code) != "low_speed" for code in nets)
