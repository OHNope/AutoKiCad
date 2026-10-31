"""Shape PCB obstacles and classify corridor/seal geometry for tool responses."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_object_refs import (
    _is_canonical_object_id,
    _resolve_object_id,
    resolve_pad_id,
)
from .pcb_pad_aliases import (
    PadAliasError,
    build_pcb_object_alias_registry,
    pcb_object_alias_for_object_id,
)
from .pcb_routing import explain_connection, explain_obstacle



NECK_WIDTH_MIN_MM = 0.05


def _shape_intersecting_object(registry: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Turn one raw spatial-context/obstacle entry into its alias-carrying form.

    The raw engine entry names objects by ``object_id`` (``pad:<uuid>``,
    ``footprint:<uuid>``, ``segment:<uuid>``, ...).  The model-facing view replaces
    that with the compact human alias (``reference.number`` for pads, ``reference``
    for footprints, ``track:<net>:<layer>:...`` for tracks, ...) and keeps the
    human facts.  The raw ``object_id`` is never sent to the AI.
    """
    if not isinstance(entry, dict):
        return entry
    shaped = {key: value for key, value in entry.items() if key not in {"object_id", "kicad_uuid"}}
    alias = pcb_object_alias_for_object_id(registry, entry.get("object_id"))
    if alias:
        shaped["alias"] = alias
    return shaped


def shape_postfill_aliases(board: Path, result: dict[str, Any]) -> None:
    """Rename raw object ids in a post-fill analysis to compact human aliases.

    ``zone_id`` -> ``zone_alias``, ``served_pad_ids`` -> ``served_pad_aliases`` and
    ``track_id`` -> ``track_alias``, so the AI reads and echoes ``zone:GND:B.Cu:1`` /
    ``U1.41`` / ``track:SIG:F.Cu:...`` instead of raw ``zone:<uuid>``/``pad:<uuid>``.
    The counts are untouched.  Mutates ``result`` in place.
    """
    registry = build_pcb_object_alias_registry(read_pcb_graph(board))
    for item in result.get("polygons") or []:
        if not isinstance(item, dict):
            continue
        alias = pcb_object_alias_for_object_id(registry, item.get("zone_id"))
        if alias:
            item["zone_alias"] = alias
            item.pop("zone_id", None)
        served = item.get("served_pad_ids")
        if isinstance(served, list):
            item["served_pad_aliases"] = [
                alias for alias in (pcb_object_alias_for_object_id(registry, pad_id)
                                    for pad_id in served) if alias
            ]
            item.pop("served_pad_ids", None)
    for item in result.get("return_paths") or []:
        if not isinstance(item, dict):
            continue
        alias = pcb_object_alias_for_object_id(registry, item.get("track_id"))
        if alias:
            item["track_alias"] = alias
            item.pop("track_id", None)


def _shape_obstacle_result(board: Path, result: dict[str, Any],
                           canonical_object_id: str) -> dict[str, Any]:
    """Rename the raw engine obstacle response to the model-facing alias view.

    The top-level ``object_id`` and every row's become ``alias`` and every row's raw owner
    footprint id becomes the owner's ``reference``, so the model reads and echoes
    human names only.
    """
    registry = build_pcb_object_alias_registry(read_pcb_graph(board))
    shaped = {key: value for key, value in result.items() if key != "object_id"}
    alias = pcb_object_alias_for_object_id(registry, canonical_object_id)
    if alias:
        shaped["alias"] = alias
    shapes = shaped.get("shapes")
    if isinstance(shapes, list):
        owner_references = []
        for shape in shapes:
            if not isinstance(shape, dict):
                owner_references.append(shape)
                continue
            entry = _shape_intersecting_object(registry, {
                key: value for key, value in shape.items() if key != "owner_footprint_id"})
            owner_alias = pcb_object_alias_for_object_id(registry, shape.get("owner_footprint_id"))
            if owner_alias:
                entry["owner_footprint_reference"] = owner_alias
            owner_references.append(entry)
        shaped["shapes"] = owner_references
    return shaped


def _shape_spatial_context_result(board: Path, result: dict[str, Any]) -> dict[str, Any]:
    """Rename the raw spatial-context engine response to the model-facing alias view.

    Pads in ``context.start_pad``/``end_pad`` and every ``intersecting_objects`` /
    ``analysis.primary_blockers`` entry get their compact human alias and lose the
    raw ``object_id``/UUID, so the model reads and echoes ``J1.1`` / ``C3`` /
    ``track:SIG:F.Cu:...`` instead of ``pad:<uuid>`` / ``footprint:<uuid>``.
    """
    registry = build_pcb_object_alias_registry(read_pcb_graph(board))
    shaped = dict(result)
    context = shaped.get("context")
    if isinstance(context, dict):
        context = dict(context)
        for key in ("start_pad", "end_pad"):
            if isinstance(context.get(key), dict):
                context[key] = _shape_intersecting_object(registry, context[key])
        shaped["context"] = context
    intersecting = shaped.get("intersecting_objects")
    if isinstance(intersecting, list):
        shaped["intersecting_objects"] = [
            _shape_intersecting_object(registry, item) for item in intersecting
        ]
    analysis = shaped.get("analysis")
    if isinstance(analysis, dict):
        analysis = dict(analysis)
        blockers = analysis.get("primary_blockers")
        if isinstance(blockers, list):
            analysis["primary_blockers"] = [
                _shape_intersecting_object(registry, item) for item in blockers
            ]
        shaped["analysis"] = analysis
    return shaped


def connection_spatial_context_shaped(
    board: Path,
    start_pad_id: str,
    end_pad_id: str,
    track_width_mm: float | None = None,
    clearance_mm: float | None = None,
    margin_mm: float = 0.5,
    max_objects: int = 40,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve, run and alias-shape one two-pad corridor/window analysis.

    Shared by :func:`explain_pcb_connection_spatial_context` and
    :func:`report_pcb_congestion_region`: resolves the two pads, asks the routing
    engine for the corridor rectangle / available-window verdict, and rewrites
    every raw object id to its compact human alias.  Returns ``(shaped, raw)`` so
    a caller that needs the raw blocker object ids for a follow-up
    :func:`_obstacle_shaped` enrichment does not pay for a second engine round
    trip.  The pad references may be ``reference.number`` aliases or canonical
    ``pad:<uuid>`` object ids.
    """
    start_pad_id = resolve_pad_id(board, start_pad_id)
    end_pad_id = resolve_pad_id(board, end_pad_id)
    raw = explain_connection(board, start_pad_id, end_pad_id, track_width_mm=track_width_mm,
                             clearance_mm=clearance_mm, margin_mm=margin_mm,
                             max_objects=max_objects)
    return _shape_spatial_context_result(board, raw), raw


def _copper_blocker_net(alias: str) -> str | None:
    """The net name a compact copper alias embeds, or None for a non-copper alias.

    ``track:/usb_m:F.Cu:117.2,105.6->...``, ``via:PWR:...`` and
    ``zone:GND:B.Cu:1`` all carry the net immediately after the kind prefix; a
    pad alias (``J1.1``) or a footprint reference (``U1``) carries none.
    """
    kind, _, rest = alias.partition(":")
    if kind in ("track", "via", "zone") and rest:
        return rest.partition(":")[0]
    return None


def _is_copper_blocker_alias(alias: str) -> bool:
    """True when ``alias`` names copper the router models (track/via/zone)."""
    kind, _, rest = alias.partition(":")
    return kind in ("track", "via", "zone") and bool(rest)


def _shared_connection_layer(start_pad: dict[str, Any], end_pad: dict[str, Any]) -> str | None:
    """A copper layer both connection pads touch, else the first pad copper layer."""
    start = {str(item) for item in (start_pad.get("layers") or [])}
    end = {str(item) for item in (end_pad.get("layers") or [])}
    shared = [item for item in (start & end) if item == "*.Cu" or item.endswith(".Cu")]
    if shared:
        return shared[0]
    ordered = [item for item in (start | end) if item == "*.Cu" or item.endswith(".Cu")]
    return ordered[0] if ordered else None


def _legal_neck_mm(window_mm: float, track_width_mm: float, clearance_mm: float) -> float | None:
    """The widest neck that fits ``window_mm``, or None when none is legal.

    A neck is legal when it is at least :data:`NECK_WIDTH_MIN_MM`, strictly
    narrower than the net's full width, and leaves ``clearance_mm`` on both
    sides inside the measured window: ``neck + 2*clearance <= window``.
    """
    if window_mm < 2.0 * clearance_mm + NECK_WIDTH_MIN_MM:
        return None
    neck = min(window_mm - 2.0 * clearance_mm, track_width_mm - NECK_WIDTH_MIN_MM)
    neck = max(neck, NECK_WIDTH_MIN_MM)
    if not (NECK_WIDTH_MIN_MM <= neck < track_width_mm
            and neck + 2.0 * clearance_mm <= window_mm + 1e-9):
        return None
    return round(neck, 6)


def _net_copper_layers(graph: dict[str, Any]) -> dict[str, set[str]]:
    """Map net name -> set of copper layers carrying its tracks/arcs/zones.

    Vias are transitions rather than layer-carrying copper, so they do not count
    as "carries copper on another layer" on their own -- a handoff needs an
    actual trace (or pour) to land on.  Empty for a net whose only copper is a
    bare pad.
    """
    result: dict[str, set[str]] = {}
    objects = graph.get("objects", {}) if isinstance(graph, dict) else {}
    for key in ("tracks", "arcs"):
        for item in objects.get(key, []) or []:
            net = str(item.get("net_name") or "")
            layer = str(item.get("layer") or "")
            if net and layer:
                result.setdefault(net, set()).add(layer)
    for item in objects.get("zones", []) or []:
        net = str(item.get("net_name") or "")
        layer = str(item.get("layer") or "")
        if net and layer:
            result.setdefault(net, set()).add(layer)
    return result


def _foreign_blocking_footprint(intersecting: list[dict[str, Any]],
                                start_pad: dict[str, Any],
                                end_pad: dict[str, Any]) -> str | None:
    """The foreign footprint (by reference) whose object sits nearest the corridor.

    ``intersecting_objects`` arrive sorted by distance from the centreline, so
    the first foreign owner is the one whose footprint position seals the
    channel.  ``None`` when every foreign object is ownerless copper.
    """
    start_ref = str(start_pad.get("reference") or "")
    end_ref = str(end_pad.get("reference") or "")
    for obj in intersecting:
        owner = str(obj.get("owner_footprint_reference") or "")
        if owner and owner not in (start_ref, end_ref) and not obj.get("is_connection_pad"):
            return owner
    return None


def _layer_handoff(net_layers: dict[str, set[str]], ripup_objects: list[dict[str, Any]],
                   blocking_nets: list[str]) -> list[dict[str, Any]] | None:
    """Layer handoff evidence for the blocking nets, or None when none is legal.

    A handoff exists when a blocking net's copper is present on a layer other
    than the layer(s) it blocks this corridor on: rip the trunk off this channel
    and re-route it there rather than stranding it.
    """
    block_layers: dict[str, set[str]] = {}
    for obj in ripup_objects:
        net = _copper_blocker_net(str(obj.get("alias") or "")) or str(obj.get("net_name") or "")
        layer = str(obj.get("layer") or "")
        if net and layer:
            block_layers.setdefault(net, set()).add(layer)
    handoffs: list[dict[str, Any]] = []
    for net in blocking_nets:
        blocked = block_layers.get(net, set())
        alternate = net_layers.get(net, set()) - blocked
        if blocked and alternate:
            handoffs.append({
                "blocking_net": net,
                "from_layer": sorted(blocked)[0],
                "to_layer": sorted(alternate)[0],
            })
    return handoffs or None


def _seal_no_lever_reason(window_mm: float, clearance_mm: float,
                          blockers: list[dict[str, Any]],
                          start_pad: dict[str, Any], end_pad: dict[str, Any]) -> str:
    """Why a genuine seal has no legal lever, as a human-readable reason."""
    start_ref = str(start_pad.get("reference") or "")
    end_ref = str(end_pad.get("reference") or "")
    own_footprint = any(
        str(blocker.get("reference") or "") in (start_ref, end_ref)
        for blocker in blockers if blocker.get("kind") == "pad"
    )
    if window_mm < 2.0 * clearance_mm + NECK_WIDTH_MIN_MM:
        return (f"window {window_mm:.3f} mm is narrower than 2*clearance + NECK_WIDTH_MIN "
                f"({2.0 * clearance_mm + NECK_WIDTH_MIN_MM:.3f} mm), so no legal neck fits")
    if own_footprint:
        return "blocker is the connection's own footprint and no neck fits"
    return "sealed with no legal neckdown, rip-up or displacement lever"


def _classify_seal_lever(shaped: dict[str, Any], board: Path,
                         track_width_mm: float, clearance_mm: float) -> dict[str, Any]:
    """Classify the repair lever that closes one sealed connection.

    Deterministic priority over the data the engine's corridor/window analysis
    already measured:

    1. ``neckdown`` -- the measured window is narrower than the full-width band
       but a legal narrower track fits (``neck + 2*clearance <= window``).  Least
       destructive: no copper removed, no footprint moved.
    2. ``rip_up`` -- a foreign-net copper trunk (track/via/zone) holds the
       channel, or a foreign pad whose net carries a real copper trunk.  Name the
       blocking nets and, when a net's copper also lives on another layer, the
       layer to move it to.
    3. ``displacement`` -- a foreign footprint's position seals the channel
       (``placement_variable_hint``).  Name the footprint to move.
    4. ``none`` -- a genuine seal with no legal lever (e.g. a same-footprint
       fine-pitch bridge where even a 0.05 mm neck cannot fit the window).
    """
    analysis = shaped.get("analysis") or {}
    intersecting = shaped.get("intersecting_objects") or []
    context = shaped.get("context") or {}
    start_pad = context.get("start_pad") or {}
    end_pad = context.get("end_pad") or {}
    start_alias = str(start_pad.get("alias") or start_pad.get("reference") or "")
    end_alias = str(end_pad.get("alias") or end_pad.get("reference") or "")
    window = float(analysis.get("available_window_mm") or 0.0)
    required = float(analysis.get("required_width_mm")
                     or (track_width_mm + 2.0 * clearance_mm))
    blockers = analysis.get("primary_blockers") or []

    # Lever 1 -- neckdown: pure geometry win, nothing destroyed.
    neck = _legal_neck_mm(window, track_width_mm, clearance_mm)
    if neck is not None:
        return {
            "recommended_lever": "neckdown",
            "evidence": {
                "window_mm": round(window, 6),
                "required_full_width_mm": round(required, 6),
                "recommended_neck_mm": neck,
                "layer": _shared_connection_layer(start_pad, end_pad),
                "connection": [start_alias, end_alias],
            },
        }

    foreign = [
        obj for obj in intersecting
        if isinstance(obj, dict)
        and not obj.get("same_net_as_connection")
        and not obj.get("is_connection_pad")
    ]

    # Lever 2 -- rip_up: foreign copper in the corridor, or a foreign pad on a
    # net that carries a real copper trunk (the CC1/CC2 Power-trunk style).
    copper_objects = [
        obj for obj in foreign if _is_copper_blocker_alias(str(obj.get("alias") or ""))
    ]
    start_ref = str(start_pad.get("reference") or "")
    end_ref = str(end_pad.get("reference") or "")
    net_layers = _net_copper_layers(read_pcb_graph(board))
    trunk_pads = [
        obj for obj in foreign
        if obj.get("kind") == "pad"
        and (str(obj.get("owner_footprint_reference") or "") not in (start_ref, end_ref))
        and bool(net_layers.get(str(obj.get("net_name") or "")))
    ]
    ripup_objects = copper_objects or trunk_pads
    if ripup_objects:
        nets: list[str] = []
        for obj in ripup_objects:
            net = _copper_blocker_net(str(obj.get("alias") or "")) or str(obj.get("net_name") or "")
            if net and net not in nets:
                nets.append(net)
        nets.sort()
        evidence: dict[str, Any] = {
            "blocking_nets": nets,
            "blocker_ids": [str(obj.get("alias") or "") for obj in copper_objects],
            "layer_handoff": _layer_handoff(net_layers, ripup_objects, nets),
        }
        return {"recommended_lever": "rip_up", "evidence": evidence}

    # Lever 3 -- displacement: a foreign footprint's position seals the channel.
    if analysis.get("placement_variable_hint"):
        return {
            "recommended_lever": "displacement",
            "evidence": {
                "blocking_footprint": _foreign_blocking_footprint(foreign, start_pad, end_pad),
            },
        }

    # Lever 4 -- none: a genuine seal with no legal lever.
    return {
        "recommended_lever": "none",
        "evidence": {
            "reason": _seal_no_lever_reason(window, clearance_mm, blockers, start_pad, end_pad),
        },
    }


def with_seal_lever_analysis(shaped: dict[str, Any], board: Path,
                              track_width_mm: float, clearance_mm: float) -> dict[str, Any]:
    """Attach ``analysis.lever_analysis`` to a shaped spatial-context result.

    Only a ``sealed`` verdict carries a lever; ``pass``/``tight`` get an explicit
    ``None`` so the schema is stable and the AI can distinguish "no lever
    considered" from "no lever exists".
    """
    analysis = shaped.get("analysis")
    if not isinstance(analysis, dict):
        return shaped
    if analysis.get("verdict") != "sealed":
        analysis["lever_analysis"] = None
        return shaped
    analysis["lever_analysis"] = _classify_seal_lever(shaped, board, track_width_mm, clearance_mm)
    return shaped


def obstacle_shaped(
    board: Path,
    object_id: str,
    *,
    track_width_mm: float | None = None,
    clearance_mm: float | None = None,
    net: int = -1,
    layers: list[str] | None = None,
    edge_clearance_mm: float | None = None,
    zones_block: bool = False,
) -> dict[str, Any]:
    """Resolve, run and alias-shape the routing engine's keep-out for one object.

    Shared by :func:`explain_pcb_obstacle` and :func:`report_pcb_congestion_region`
    so the per-object shape/clearance evidence a blockage diagnosis reads comes
    from the same engine in both tools.  ``object_id`` may be a
    ``reference.number`` pad alias, a bare ``reference`` footprint, a compact
    ``track:/via:`` id, a canonical ``kind:<uuid>`` object id, or a bare KiCad
    uuid; the response names the object and its owner by human aliases only.
    """
    try:
        canonical = _resolve_object_id(board, object_id)
    except PadAliasError:
        if _is_canonical_object_id(object_id):
            # A canonical ``kind:<uuid>`` id that is not on this board is a valid
            # diagnostic ("the router models nothing here"), so let the engine answer.
            canonical = object_id
        else:
            raise
    result = explain_obstacle(
        board, canonical, net=net, layers=layers, track_width_mm=track_width_mm,
        clearance_mm=clearance_mm, edge_clearance_mm=edge_clearance_mm, zones_block=zones_block)
    return _shape_obstacle_result(board, result, canonical)
