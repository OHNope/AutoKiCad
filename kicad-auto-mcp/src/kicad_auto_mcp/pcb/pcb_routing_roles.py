"""Routing roles: what kind of net each net is, for the router's cost model.

Every net gets one role: ``high_speed_pair`` (a differential pair), ``high_speed`` (a
single-ended fast signal), ``clock``, ``power_trunk``, ``switching``, ``analog_sensitive``, ``signal_default`` or
``low_speed``.  The role prices the net's vias, crowding and closeness to other kinds of nets
(the routing engine's ``cost`` module holds the numbers); it never changes a DRC rule.

Sources, first match wins:

1. ``user``: ``.kicad_pro`` ``kicad_auto.routing_roles``, ``{netclass name: role}``;
2. ``signal_path``: the class of a signal_path in the bound semantic handoff's
   ``pcb_guidance.signal_paths`` (driver/host, receivers and series-element pins give its
   nets).  A net on several paths (xSignals) takes the highest-tier class;
3. ``netclass_name``: the netclass name spelled like a role (``Power``, ``USB``, ``CLK``, ...);
4. ``net_name``: the board's own evidence -- a power rail (``classify_pcb_net_rows``), a
   differential pair of a high-speed interface (USB/MIPI/Ethernet/...), a low-speed bus (CAN,
   RS-485, LIN), a clock, a switch node or an analog input by net name;
5. ``default``: ``signal_default``.

When the user's netclass map and a signal_path disagree the user's role stands and a
``routing_role_source_conflict`` finding says so.  ``ROLE_TIERS`` orders routing: tier 0 nets
route first and are kept first when the negotiation does not converge (the engine's
``Role::tier`` is the same table).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .pcb_design_rules import _netclass_name_for_net, project_sibling, read_netclasses
from ..core.fileio import load_project_document
from .pcb_layer_roles import classify_pcb_net_rows
from .pcb_semantic_inputs import board_semantic_documents

ROLES = ("high_speed_pair", "high_speed", "clock", "power_trunk", "switching", "analog_sensitive",
         "signal_default", "low_speed")
PROJECT_KEY = "kicad_auto"

#: 0 = high-speed, clock, analog-sensitive; 1 = power trunk, switching; 2 = ordinary; 3 = low-speed.
ROLE_TIERS = {"high_speed_pair": 0, "high_speed": 0, "clock": 0, "analog_sensitive": 0, "power_trunk": 1,
              "switching": 1, "signal_default": 2, "low_speed": 3}

#: A signal_path ``class`` as a routing role.
SIGNAL_PATH_ROLES = {"clock": "clock", "high_speed": "high_speed", "data": "signal_default",
                     "low_speed": "low_speed", "analog": "analog_sensitive"}

_HIGH_SPEED = re.compile(r"USB|MIPI|CSI|DSI|ETH|RGMII|HDMI|PCIE|LVDS|SATA|SERDES|TMDS", re.I)
# Also a pin-named net (KiCad's ``Net-(U4-CANH)``): the bus line letter may follow the name.
_LOW_SPEED = re.compile(r"(^|[/_.\-(])(CAN(_?[HL])?|RS_?485(_?[AB])?|LIN)($|[_.\-)])", re.I)
_CLOCK = re.compile(r"(^|[/_.\-])(M|X|P|B|S|REF|SYS)?CLK|(^|[/_.\-])SCK($|[_.\-])|XTAL|OSC", re.I)
_SWITCHING = re.compile(r"(^|[/_.\-])(SW|LX|PHASE)\d*($|[_.\-])", re.I)
_ANALOG = re.compile(r"AIN|ADC|VREF|SENSE|AUDIO|MIC|ANALOG", re.I)
_CLASS_NAMES = (
    (re.compile(r"POWER|PWR|SUPPLY|VCC|VBUS", re.I), "power_trunk"),
    (re.compile(r"USB|MIPI|DIFF|ETH|HDMI|LVDS", re.I), "high_speed_pair"),
    (re.compile(r"(^|[_\-])HS($|[_\-])|HIGH.?SPEED", re.I), "high_speed"),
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


def _trunk_pads(path: dict[str, Any], pads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The pads a declared path runs through: its driver or host pin, its receivers and every
    pad of each series element (a pin alias the board lacks is skipped)."""
    pins = {path.get("driver") or path.get("host"), *path.get("receivers", [])}
    series = {str(element["ref"]) for element in path.get("series_elements", [])}
    return [pad for pad in pads
            if f"{pad['reference']}.{pad['number']}" in pins or str(pad["reference"]) in series]


def _signal_paths(board: Path) -> list[dict[str, Any]]:
    """The bound handoff's ``pcb_guidance.signal_paths``; ``[]`` for a board outside a workspace
    with no handoff, and an invalid bound handoff raises (never ``[]``)."""
    return list((board_semantic_documents(board).get("pcb_guidance") or {}).get("signal_paths", []))


def _signal_path_roles(board: Path, graph: dict[str, Any]) -> dict[int, tuple[str, list[str]]]:
    """``{net code: (role, path_ids)}`` from the bound handoff's signal paths.

    A path's nets are the nets of its trunk pads (:func:`_trunk_pads`); a net on several paths
    keeps the highest-tier role.
    """
    pads = graph["objects"]["pads"]
    out: dict[int, tuple[str, list[str]]] = {}
    for path in _signal_paths(board):
        role = SIGNAL_PATH_ROLES[path["class"]]
        nets = {int(pad.get("net") or 0) for pad in _trunk_pads(path, pads)}
        for net in nets - {0}:
            current = out.get(net)
            if current is None or ROLE_TIERS[role] < ROLE_TIERS[current[0]]:
                out[net] = (role, [*(current[1] if current else []), path["path_id"]])
            else:
                current[1].append(path["path_id"])
    return out


def signal_path_trunks(board: Path, graph: dict[str, Any]) -> dict[int, set[str]]:
    """``{net code: pad object ids}``: per net on a declared signal path, the pads of its trunk
    (:func:`_trunk_pads`) -- what the router joins first, before it attaches the net's other
    pads (branches) onto that copper.  A net on several paths takes the union."""
    out: dict[int, set[str]] = {}
    for path in _signal_paths(board):
        for pad in _trunk_pads(path, graph["objects"]["pads"]):
            if int(pad.get("net") or 0) > 0:
                out.setdefault(int(pad["net"]), set()).add(str(pad["object_id"]))
    return out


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
    """Every net's routing role, where it came from, its tier and any source conflict.

    ``{"roles": {str(code): role}, "tiers": {str(code): tier}, "net_sources": {str(code): source},
    "sources": {source: count}, "findings": [...]}``.
    """
    project = project_sibling(Path(board), ".kicad_pro")
    user = _user_roles(project)
    netclasses = read_netclasses(project)
    declared = _signal_path_roles(Path(board), graph)
    rows, _ = classify_pcb_net_rows(graph)
    roles: dict[str, str] = {}
    net_sources: dict[str, str] = {}
    sources: dict[str, int] = {}
    findings: list[dict[str, Any]] = []
    for row in rows:
        code = int(row["code"])
        if code <= 0:
            continue
        netclass = _netclass_name_for_net(str(row["net_name"]), netclasses)
        role, source = None, None
        if netclass in user:
            role, source = user[netclass], "user"
            if code in declared and declared[code][0] != role:
                findings.append({"code": "routing_role_source_conflict", "net": code,
                                 "net_name": row["net_name"], "kept": "user", "user_role": role,
                                 "signal_path_role": declared[code][0],
                                 "path_ids": declared[code][1]})
        if role is None and code in declared:
            role, source = declared[code][0], "signal_path"
        if role is None and netclass and netclass != "Default":
            role = next((r for pattern, r in _CLASS_NAMES if pattern.search(netclass)), None)
            source = "netclass_name"
        if role is None:
            role, source = _semantic(row), "net_name"
        if role is None:
            role, source = "signal_default", "default"
        roles[str(code)] = role
        net_sources[str(code)] = source
        sources[source] = sources.get(source, 0) + 1
    return {"roles": roles, "tiers": {code: ROLE_TIERS[role] for code, role in roles.items()},
            "net_sources": net_sources, "sources": sources, "findings": findings}
