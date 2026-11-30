"""Copper-layer roles, via span legality, and the routing layer policy.

A fresh kicad-auto board is four-layer: ``F.Cu``/``B.Cu`` carry signals,
``In1.Cu`` is the ground plane and ``In2.Cu`` the power plane, so ``F.Cu`` signals
reference ground.  This module is
the single place that

* renders that default board/stackup (fresh projects) and the stackup used by
  the explicit two-to-four-layer migration,
* derives a board's layer roles from KiCad's own layer table (``power`` typed
  inner layers are planes) plus zone evidence,
* classifies the board's nets as plane, differential pair or signal
  (:func:`classify_pcb_net_rows`; rail and polarity spellings are ``net_names``'),
* classifies a via by the copper span it connects, and
* decides which copper layers a routing request may search.

Ordinary signals never enter a plane layer: omitting ``selected_layers`` keeps
them on the signal layers, and naming a plane layer explicitly fails closed
unless every routed net belongs to that plane (or the request is a special
route).  A batch made only of one plane role's nets automatically gains that
plane as a routing target.  Boards without plane-typed layers keep the legacy
behaviour byte-for-byte.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable
from ..core.errors import KicadAutoError
from ..core.net_names import (complementary_net_name, is_ground_net_name, is_rail_net_name,
                              net_polarity)
from ..core.sexpr_lite import atom, child, children, number
from .pcb_board import load_board
from .pcb_zones import pour_zones


DEFAULT_FOUR_LAYER_COPPER = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
DEFAULT_FOUR_LAYER_ROLES = {
    "F.Cu": "signal",
    "In1.Cu": "ground_plane",
    "In2.Cu": "power_plane",
    "B.Cu": "signal",
}
PLANE_ROLES = frozenset({"power_plane", "ground_plane", "plane"})
VIA_TYPES = ("through", "blind_buried", "microvia")

# Provisional 1.6 mm prototype stackup.  A fabrication profile replaces the
# dielectric dimensions/materials before ordering; the numbers only make the
# board structurally complete for KiCad and stackup-aware analysis.
DEFAULT_FOUR_LAYER_STACKUP: tuple[dict[str, Any], ...] = (
    {"name": "F.SilkS", "type": "Top Silk Screen"},
    {"name": "F.Paste", "type": "Top Solder Paste"},
    {"name": "F.Mask", "type": "Top Solder Mask", "thickness_mm": 0.01},
    {"name": "F.Cu", "type": "copper", "thickness_mm": 0.035},
    {"name": "dielectric 1", "type": "prepreg", "thickness_mm": 0.2, "material": "FR4",
     "epsilon_r": 4.5, "loss_tangent": 0.02},
    {"name": "In1.Cu", "type": "copper", "thickness_mm": 0.0175},
    {"name": "dielectric 2", "type": "core", "thickness_mm": 1.075, "material": "FR4",
     "epsilon_r": 4.5, "loss_tangent": 0.02},
    {"name": "In2.Cu", "type": "copper", "thickness_mm": 0.0175},
    {"name": "dielectric 3", "type": "prepreg", "thickness_mm": 0.2, "material": "FR4",
     "epsilon_r": 4.5, "loss_tangent": 0.02},
    {"name": "B.Cu", "type": "copper", "thickness_mm": 0.035},
    {"name": "B.Mask", "type": "Bottom Solder Mask", "thickness_mm": 0.01},
    {"name": "B.Paste", "type": "Bottom Solder Paste"},
    {"name": "B.SilkS", "type": "Bottom Silk Screen"},
)

# KiCad 8 ordinals; KiCad 9+ reads layers by name and renumbers on save.
_DEFAULT_LAYER_TABLE = (
    (0, "F.Cu", "signal", None),
    (1, "In1.Cu", "power", None),
    (2, "In2.Cu", "power", None),
    (31, "B.Cu", "signal", None),
    (32, "B.Adhes", "user", "B.Adhesive"),
    (33, "F.Adhes", "user", "F.Adhesive"),
    (34, "B.Paste", "user", None),
    (35, "F.Paste", "user", None),
    (36, "B.SilkS", "user", "B.Silkscreen"),
    (37, "F.SilkS", "user", "F.Silkscreen"),
    (38, "B.Mask", "user", None),
    (39, "F.Mask", "user", None),
    (40, "Dwgs.User", "user", "User.Drawings"),
    (41, "Cmts.User", "user", "User.Comments"),
    (42, "Eco1.User", "user", "User.Eco1"),
    (43, "Eco2.User", "user", "User.Eco2"),
    (44, "Edge.Cuts", "user", None),
    (45, "Margin", "user", None),
    (46, "B.CrtYd", "user", "B.Courtyard"),
    (47, "F.CrtYd", "user", "F.Courtyard"),
    (48, "B.Fab", "user", None),
    (49, "F.Fab", "user", None),
)

class PlaneLayerReservedError(KicadAutoError, ValueError):
    """An ordinary signal asked for copper reserved for a power/ground plane."""

    def __init__(self, message: str) -> None:
        super().__init__("plane_layer_reserved", message)


def render_stackup(present_layers: Iterable[str] | None = None, indent: str = "\t") -> str:
    """Render the default four-layer ``(stackup ...)`` form.

    Non-copper process layers are emitted only when ``present_layers`` declares
    them: KiCad renames a stackup entry whose layer is not enabled into a
    dielectric, which silently corrupts the stackup.
    """
    present = None if present_layers is None else set(present_layers)
    rows = []
    for layer in DEFAULT_FOUR_LAYER_STACKUP:
        name = layer["name"]
        if present is not None and not name.startswith("dielectric") and \
                name not in DEFAULT_FOUR_LAYER_COPPER and name not in present:
            continue
        parts = [f'(layer "{name}"', f'(type "{layer["type"]}")']
        if "thickness_mm" in layer:
            parts.append(f'(thickness {layer["thickness_mm"]:g})')
        if "material" in layer:
            parts.append(f'(material "{layer["material"]}")')
        for key in ("epsilon_r", "loss_tangent"):
            if key in layer:
                parts.append(f"({key} {layer[key]:g})")
        rows.append(" ".join(parts) + ")")
    rows += ['(copper_finish "NONE")', "(dielectric_constraints no)"]
    return "(stackup\n" + "".join(f"{indent}\t{row}\n" for row in rows) + f"{indent})"


def default_four_layer_board_text() -> str:
    """A minimal, KiCad-loadable blank board with the default four-layer roles."""
    table = "\n".join(
        f'    ({ordinal} "{name}" {kind}' + (f' "{user}")' if user else ")")
        for ordinal, name, kind, user in _DEFAULT_LAYER_TABLE
    )
    return ("(kicad_pcb (version 20240108) (generator pcbnew)\n"
            "  (general (thickness 1.6))\n"
            '  (paper "A4")\n'
            f"  (layers\n{table}\n  )\n"
            "  (setup\n"
            f"    {render_stackup(indent='    ')}\n"
            "  )\n"
            ")\n")


def classify_via_span(copper_layers: list[str], first: str, second: str) -> str:
    """Return the only via class that legally connects two copper layers.

    Outer-to-outer is ``through``; an outer layer to its adjacent inner layer is
    ``microvia``; every other span (outer to a deeper inner layer, or inner to
    inner) is ``blind_buried``.
    """
    a, b = sorted((copper_layers.index(first), copper_layers.index(second)))
    if a == b:
        raise ValueError("a via must connect two different copper layers")
    last = len(copper_layers) - 1
    if a == 0 and b == last:
        return "through"
    if b - a == 1 and (a == 0 or b == last):
        return "microvia"
    return "blind_buried"


def validate_via_span(copper_layers: list[str], layers: list[str], via_type: str) -> None:
    """Fail closed when ``via_type`` cannot physically realize the layer span."""
    if via_type not in VIA_TYPES:
        raise ValueError("via_type must be through, blind_buried or microvia")
    legal = classify_via_span(copper_layers, layers[0], layers[1])
    if via_type == "through" and legal != "through":
        raise ValueError("through via must span the outer copper layers")
    if via_type == "microvia" and legal != "microvia":
        raise ValueError("microvia must connect an outer copper layer to its adjacent inner layer")
    if via_type == "blind_buried" and legal == "through":
        raise ValueError("an outer-to-outer via is a through via, not blind_buried")


def copper_layer_set(declared: Iterable[str] | None, copper: Iterable[str]) -> set[str]:
    """Declared layer names restricted to the board's copper; ``*.Cu`` means every copper layer."""
    stack = [str(name) for name in copper]
    names = {str(name) for name in declared or ()}
    return set(stack) if "*.Cu" in names else names & set(stack)


def board_stackup(board: Path) -> dict[str, Any]:
    """The board's declared stackup, in file order (top to bottom).

    ``{status: read|absent, layers: [{name, kind, thickness_mm, epsilon_r}], board_thickness_mm}``;
    a copper row has ``kind == "copper"``, a dielectric ``core``/``prepreg``.  ``absent`` means the board
    declares no stackup, so dielectric distances and via barrel lengths have no source.
    """
    root = load_board(Path(board))
    setup = child(root, "setup")
    stackup = child(setup, "stackup") if setup else None
    general = child(root, "general")
    thickness = (number(atom(general, "thickness"), default=None)  # type: ignore[arg-type]
                 if general is not None and child(general, "thickness") is not None else None)
    if stackup is None:
        return {"status": "absent", "layers": [], "board_thickness_mm": thickness}
    layers = [{"name": str(layer[1]) if len(layer) > 1 else "",
               "kind": str(atom(layer, "type")).lower(),
               "thickness_mm": (number(atom(layer, "thickness"), default=None)  # type: ignore[arg-type]
                                if child(layer, "thickness") is not None else None),
               "epsilon_r": (number(atom(layer, "epsilon_r"), default=None)  # type: ignore[arg-type]
                             if child(layer, "epsilon_r") is not None else None)}
              for layer in children(stackup, "layer")]
    return {"status": "read", "layers": layers, "board_thickness_mm": thickness}


def occupied_copper_layers(item: dict[str, Any], copper: Iterable[str]) -> set[str]:
    """Copper layers a graph pad, via, track, zone or keepout physically occupies.

    Through-hole pads and through vias occupy every copper layer.  A blind, buried or micro via
    occupies every layer between its two ends in stack order, not only the two it names, so an
    inner-layer pad or track between them is in its way.
    """
    stack = [str(name) for name in copper]
    if item.get("pad_type") in ("thru_hole", "np_thru_hole") or item.get("via_type") == "through":
        return set(stack)
    declared = item.get("layers") or ([item["layer"]] if item.get("layer") else [])
    layers = copper_layer_set(declared, stack)
    if item.get("via_type") in ("blind_buried", "microvia") and len(layers) >= 2:
        indexes = sorted(stack.index(name) for name in layers)
        return set(stack[indexes[0]:indexes[-1] + 1])
    return layers


def plane_net_role(name: str) -> str:
    """Split a plane-classified net into ``ground_plane`` or ``power_plane``."""
    return "ground_plane" if is_ground_net_name(name) else "power_plane"


def classify_pcb_net_rows(
    graph: dict[str, Any], selected: set[int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Classify graph nets once for both the public classifier and routing scope audit."""
    nets_by_code = {
        int(item.get("code", 0) or 0): str(item.get("name", ""))
        for item in graph.get("objects", {}).get("nets", [])
    }
    zone_nets = {
        int(item.get("net", 0) or 0)
        for item in pour_zones(graph)
        if int(item.get("net", 0) or 0) > 0
    }
    codes_by_name = {name: code for code, name in nets_by_code.items()}

    pairs: dict[int, int] = {}
    for name, code in codes_by_name.items():
        if net_polarity(name) == 0:
            continue
        complement = complementary_net_name(name)
        if not complement or complement == name or complement not in codes_by_name:
            continue
        complement_code = codes_by_name[complement]
        if is_rail_net_name(name) or is_rail_net_name(complement):
            continue
        if code in zone_nets or complement_code in zone_nets:
            continue
        positive, negative = (
            (code, complement_code)
            if net_polarity(name) > 0
            else (complement_code, code)
        )
        pairs[positive] = negative
        pairs[negative] = positive

    # A regulator output pin makes its net a power rail whatever it is called: a
    # hierarchical ``/1V8_DOVDD`` matches no rail spelling and was routed as a 0.2 mm signal.
    power_out_nets = {
        int(pad.get("net", 0) or 0)
        for pad in graph.get("objects", {}).get("pads", []) or []
        if pad.get("pin_type") == "power_out" and int(pad.get("net", 0) or 0) > 0
    }

    roles = board_layer_roles(graph)
    typed_planes = {layer for layer, role in roles.items() if role in PLANE_ROLES}
    fanout_pours = fanout_pour_layers(graph, roles)
    plane_pours = fanout_pours if typed_planes else {}

    rows: list[dict[str, Any]] = []
    by_class = {"plane": 0, "differential_pair": 0, "signal": 0}
    for code in sorted(nets_by_code):
        if selected is not None and code not in selected:
            continue
        name = nets_by_code[code]
        evidence = None
        if is_rail_net_name(name):
            classification, evidence = "plane", "name_pattern"
        elif code in power_out_nets:
            classification, evidence = "plane", "power_out_pin"
        elif code in plane_pours:
            classification, evidence = "plane", "plane_zone"
        elif code in pairs:
            classification = "differential_pair"
        else:
            classification = "signal"
        by_class[classification] += 1
        row = {"code": code, "net_name": name, "classification": classification}
        if evidence is not None:
            row["power_evidence"] = evidence
        if classification == "plane":
            # ``classification: "plane"`` stays the stage bucket every caller reads; the mode
            # retains the explicit-track routing contract. Deferred rails can also use their
            # actual pours on an imported stack with no typed plane.
            if code in fanout_pours:
                row["fanout_layers"] = fanout_pours[code]
            if code in plane_pours:
                row["plane_mode"] = "plane_connected"
                row["plane_layers"] = plane_pours[code]
            else:
                row["plane_mode"] = "power_track"
        if classification == "differential_pair":
            row["paired_net"] = nets_by_code.get(pairs[code])
        rows.append(row)
    return rows, by_class


def fanout_pour_layers(graph: dict[str, Any], roles: dict[str, str]) -> dict[int, list[str]]:
    """Pour targets accepted by the fan-out planner. Untyped stacks use actual copper zones."""
    layers = {layer for layer, role in roles.items() if role in PLANE_ROLES} or set(roles)
    pours: dict[int, set[str]] = {}
    for zone in pour_zones(graph):
        code = int(zone.get("net", 0) or 0)
        if code <= 0:
            continue
        for layer in zone.get("layers") or [zone.get("layer")]:
            if layer in layers:
                pours.setdefault(code, set()).add(str(layer))
    return {code: sorted(layers) for code, layers in pours.items()}


def board_layer_roles(graph: dict[str, Any]) -> dict[str, str]:
    """Derive ``{copper layer: role}`` from the board itself.

    Outer copper is ``signal``.  An inner layer is a plane only when KiCad's
    layer table types it ``power``; otherwise it is ``signal``.  A plane layer's
    net role comes from its zones when they are unanimous.  A plane layer with no
    zone at all takes the default four-layer convention (``In1.Cu`` ground,
    ``In2.Cu`` power); one whose zones mix nets stays a generic ``plane`` that any
    power/ground net may use, never the default.
    """
    board = graph.get("board", {})
    layers = [str(layer) for layer in board.get("copper_layers") or []]
    types = board.get("copper_layer_types") or {}
    roles: dict[str, str] = {}
    for index, layer in enumerate(layers):
        inner = 0 < index < len(layers) - 1
        roles[layer] = "plane" if inner and types.get(layer) == "power" else "signal"
    zone_roles: dict[str, set[str]] = {}
    for zone in pour_zones(graph):
        name = str(zone.get("net_name") or "")
        if not name:
            continue
        for layer in zone.get("layers") or [zone.get("layer")]:
            if roles.get(layer) == "plane":
                zone_roles.setdefault(layer, set()).add(plane_net_role(name))
    for layer, found in zone_roles.items():
        if len(found) == 1:
            roles[layer] = next(iter(found))
    if tuple(layers) == DEFAULT_FOUR_LAYER_COPPER:
        for layer in ("In1.Cu", "In2.Cu"):
            if roles[layer] == "plane" and layer not in zone_roles:
                roles[layer] = DEFAULT_FOUR_LAYER_ROLES[layer]
    return roles


def _net_plane_roles(graph: dict[str, Any], net_codes: Iterable[int]) -> dict[int, str | None]:
    codes = {int(code) for code in net_codes}
    rows, _ = classify_pcb_net_rows(graph, codes)
    return {int(row["code"]): (plane_net_role(row["net_name"])
                               if row["classification"] == "plane" else None)
            for row in rows}


def _pad_net_codes(graph: dict[str, Any], pad_ids: Iterable[str]) -> set[int]:
    wanted = set(pad_ids)
    return {int(pad["net"]) for pad in graph.get("objects", {}).get("pads", [])
            if pad.get("object_id") in wanted and int(pad.get("net") or 0) > 0}


def _role_accepts(layer_role: str, net_role: str | None) -> bool:
    if net_role is None:
        return False
    return layer_role == "plane" or layer_role == net_role


def _plane_zone_nets(graph: dict[str, Any]) -> dict[str, set[int]]:
    """``{layer: net codes owning a zone there}`` -- a poured plane belongs to its own nets."""
    owners: dict[str, set[int]] = {}
    for zone in pour_zones(graph):
        code = int(zone.get("net") or 0)
        if code <= 0:
            continue
        for layer in zone.get("layers") or [zone.get("layer")]:
            owners.setdefault(str(layer), set()).add(code)
    return owners


def _plane_accepts(layer: str, layer_role: str, code: int, net_role: str | None,
                   owners: dict[str, set[int]]) -> bool:
    """A net may use a plane layer when its role fits and, once poured, it owns that pour.

    Role alone let a 1V8 rail track onto the +3V3 pour (both ``power_plane``) and split it.
    """
    if not _role_accepts(layer_role, net_role):
        return False
    poured = owners.get(layer)
    return not poured or code in poured


def resolve_routing_layers(graph: dict[str, Any], pad_ids: Iterable[str],
                           selected_layers: list[str] | None, *, layer: str = "auto",
                           allow_vias: bool = True, special: bool = False) -> dict[str, Any]:
    """Resolve the copper layers one routing request may search.

    Returns ``{"selected_layers", "mode", "layer_roles", ...}``.  ``mode`` is
    ``legacy`` (no plane layers; the request is passed through untouched),
    ``signal_default`` (planes excluded), ``plane_auto`` (the batch is one plane
    role, so that plane joins the signal layers) or ``explicit``.  Raises
    :class:`PlaneLayerReservedError` when an explicit plane layer would carry a
    net that does not belong to it.
    """
    roles = board_layer_roles(graph)
    planes = {name: role for name, role in roles.items() if role in PLANE_ROLES}
    policy: dict[str, Any] = {"layer_roles": roles}
    if not planes:
        return {**policy, "mode": "legacy", "selected_layers": selected_layers}
    copper = list(roles)
    requested = selected_layers
    if requested is None and not allow_vias and layer != "auto":
        requested = [layer]
    net_roles = _net_plane_roles(graph, _pad_net_codes(graph, pad_ids))
    owners = _plane_zone_nets(graph)
    if requested is not None:
        offending = sorted(
            {name for name in requested if name in planes and not special
             and not all(_plane_accepts(name, planes[name], code, role, owners)
                         for code, role in net_roles.items())}
        )
        if offending:
            codes = {code for code, role in net_roles.items()
                     if not all(_plane_accepts(name, planes[name], code, role, owners)
                                for name in offending)}
            misplaced = sorted(str(net["name"]) for net in graph.get("objects", {}).get("nets", [])
                               if int(net.get("code") or 0) in codes)
            raise PlaneLayerReservedError(
                f"plane_layer_reserved: {', '.join(offending)} is reserved for "
                f"{', '.join(sorted({planes[name] for name in offending}))} nets or a special "
                f"route; nets {misplaced} do not belong there (signal layers: "
                f"{[n for n in copper if n not in planes]})"
            )
        return {**policy, "mode": "explicit", "selected_layers": selected_layers}
    signal_layers = [name for name in copper if name not in planes]
    if not allow_vias:
        return {**policy, "mode": "signal_default", "selected_layers": None}
    batch_roles = set(net_roles.values())
    if len(batch_roles) == 1 and None not in batch_roles:
        role = next(iter(batch_roles))
        owned = [name for name in planes
                 if all(_plane_accepts(name, planes[name], code, net_role, owners)
                        for code, net_role in net_roles.items())]
        targets = [name for name in owned if planes[name] == role] or \
            [name for name in owned if planes[name] == "plane"]
        if targets:
            return {**policy, "mode": "plane_auto", "plane_role": role,
                    "selected_layers": [name for name in copper
                                        if name in signal_layers or name in targets[:1]]}
    return {**policy, "mode": "signal_default", "selected_layers": signal_layers}
