from __future__ import annotations

import copy
import math
import re
import uuid
from pathlib import Path
from typing import Any

from .pins import pin_locations_from_root
from .reroute import _write_schematic, _same_point, _same_segment, _wire_segment
from .schematic import load, object_ref, property_value
from ..core.sexpr_lite import Symbol, child as _first, children as _children, tag as _tag
from .library import footprint_assembly_attributes
from .authoring import add_symbol, annotate, autoplace_fields, delete_symbol
from .presentation_contracts import KICAD_UUID_PATTERN, SCHEMATIC_PATCH_OPS


_KICAD_UUID_RE = re.compile(KICAD_UUID_PATTERN)
SCHEMATIC_GRID_MM = 1.27


def _snap_schematic_grid(value: float) -> float:
    """Return a KiCad schematic-grid coordinate without float residue."""
    return round(round(float(value) / SCHEMATIC_GRID_MM) * SCHEMATIC_GRID_MM, 4)


def normalize_schematic_move_operations(
    operations: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Snap every public movement payload before its patch plan is bound.

    KiCad's interactive Move command snaps its final location to the current
    schematic grid.  The file writer used to merely round MCP coordinates to
    four decimal places, which allowed a successful transaction to persist an
    off-grid symbol, field, or rigid block.  Keep this normalization limited to
    movement operations: creation coordinates continue to be validated by
    their owning high-level authoring tools.
    """
    normalized: list[dict[str, Any]] = []
    adjustments: list[dict[str, Any]] = []
    coordinate_fields = {
        "transform_symbol": ("position",),
        "set_field_position": ("position",),
        "translate_schematic_objects": ("delta",),
    }
    for index, operation in enumerate(operations):
        item = dict(operation)
        arguments = item.get("arguments")
        fields = coordinate_fields.get(str(item.get("op") or ""), ())
        if not isinstance(arguments, dict) or not fields:
            normalized.append(item)
            continue
        copied_arguments = dict(arguments)
        for field in fields:
            requested = copied_arguments.get(field)
            if not isinstance(requested, list) or len(requested) != 2:
                continue
            try:
                snapped = [_snap_schematic_grid(value) for value in requested]
            except (TypeError, ValueError):
                continue
            if snapped != requested:
                adjustments.append({
                    "operation_index": index,
                    "op": item.get("op"),
                    "argument": field,
                    "requested": list(requested),
                    "applied": snapped,
                })
            copied_arguments[field] = snapped
        item["arguments"] = copied_arguments
        normalized.append(item)
    return normalized, adjustments


def _at(position: list[float], angle: float = 0) -> list[Any]:
    return [Symbol("at"), round(float(position[0]), 4), round(float(position[1]), 4), angle]


def _point_at(position: list[float]) -> list[Any]:
    return [Symbol("at"), round(float(position[0]), 4), round(float(position[1]), 4)]


def _wire(start: list[float], end: list[float], object_uuid: str | None = None) -> list[Any]:
    return [Symbol("wire"), [Symbol("pts"), [Symbol("xy"), *start], [Symbol("xy"), *end]], [Symbol("stroke"), [Symbol("width"), 0], [Symbol("type"), Symbol("default")]], [Symbol("uuid"), object_uuid or str(uuid.uuid4())]]


def _label_justify(angle: float, label_type: str) -> list[Any]:
    """The justification KiCad writes, so the text runs outward from the anchor along ``angle``.

    Without it KiCad centres a local label's text on its anchor (over the stub and the pin) and
    draws a global/hierarchical flag at 180 degrees on the wrong side.  Local label text sits
    beside the wire (``bottom``); flags are centred on it.
    """
    side = Symbol("right") if round(float(angle)) % 360 in {180, 270} else Symbol("left")
    return [Symbol("justify"), side, Symbol("bottom")] if label_type == "label" else [Symbol("justify"), side]


def transform_symbol_node(symbol: list[Any], position: list[float] | None = None,
                          angle: float | None = None) -> None:
    """Move/turn a placed symbol node in place, as ``transform_symbol`` writes it.

    Fields translate with the symbol but do not turn with it: their angles are set so the text
    reads horizontally on the sheet.  Property angles are relative to the owning symbol and KiCad
    only swaps horizontal/vertical for a 90/270 parent, so a 180 field angle would draw upside
    down: the angle is folded into 0..90.  Pin-attached wiring is not touched here.
    """
    at = _first(symbol, "at")
    old_position = [float(at[1]), float(at[2])]
    new_position = position if position is not None else old_position
    new_angle = float(angle if angle is not None else (at[3] if len(at) > 3 else 0)) % 360
    at[1], at[2] = round(float(new_position[0]), 4), round(float(new_position[1]), 4)
    if len(at) > 3:
        at[3] = new_angle
    else:
        at.append(new_angle)
    dx, dy = at[1] - old_position[0], at[2] - old_position[1]
    readable_field_angle = (-new_angle) % 180
    for field in _children(symbol, "property"):
        field_at = _first(field, "at")
        if not field_at:
            continue
        if dx or dy:
            field_at[1] = round(float(field_at[1]) + dx, 4)
            field_at[2] = round(float(field_at[2]) + dy, 4)
        if len(field_at) > 3:
            field_at[3] = readable_field_angle
        else:
            field_at.append(readable_field_angle)


def _label(text: str, position: list[float], angle: float = 0, label_type: str = "label") -> list[Any]:
    if label_type not in {"label", "global_label", "hierarchical_label"}:
        raise ValueError("unsupported label_type")
    node: list[Any] = [Symbol(label_type), text]
    if label_type != "label":
        node.append([Symbol("shape"), Symbol("bidirectional")])
    node.extend([_at(position, angle),
                 [Symbol("effects"), [Symbol("font"), [Symbol("size"), 1.27, 1.27]],
                  _label_justify(angle, label_type)],
                 [Symbol("uuid"), str(uuid.uuid4())]])
    return node


def _no_connect(position: list[float]) -> list[Any]:
    return [Symbol("no_connect"), _point_at(position), [Symbol("uuid"), str(uuid.uuid4())]]


def _junction(position: list[float], object_uuid: str | None = None) -> list[Any]:
    return [Symbol("junction"), _point_at(position), [Symbol("diameter"), 0],
            [Symbol("color"), 0, 0, 0, 0], [Symbol("uuid"), object_uuid or str(uuid.uuid4())]]


def _text(value: str, position: list[float], size: float = 1.27,
          object_uuid: str | None = None) -> list[Any]:
    return [Symbol("text"), value, [Symbol("exclude_from_sim"), Symbol("no")], _at(position),
            [Symbol("effects"), [Symbol("font"), [Symbol("size"), size, size]],
             [Symbol("justify"), Symbol("left"), Symbol("bottom")]],
            [Symbol("uuid"), object_uuid or str(uuid.uuid4())]]


def _rectangle(start: list[float], end: list[float], width: float = 0, fill: str = "none",
               object_uuid: str | None = None) -> list[Any]:
    return [Symbol("rectangle"), [Symbol("start"), *start], [Symbol("end"), *end],
            [Symbol("stroke"), [Symbol("width"), width], [Symbol("type"), Symbol("default")]],
            [Symbol("fill"), [Symbol("type"), Symbol(fill)]],
            [Symbol("uuid"), object_uuid or str(uuid.uuid4())]]


def _group(name: str, members: list[str], group_uuid: str | None = None) -> list[Any]:
    if not name or not members or len(members) != len(set(members)):
        raise ValueError("group needs a name and unique members")
    return [Symbol("group"), name, [Symbol("uuid"), group_uuid or str(uuid.uuid4())],
            [Symbol("members"), *[Symbol(member) for member in members]]]


def _group_member_uuids(root: list[Any]) -> set[str]:
    return {
        str(uuid_node[1])
        for item in root[1:]
        if isinstance(item, list) and item and _tag(item[0]) != "group"
        if (uuid_node := _first(item, "uuid")) is not None and len(uuid_node) > 1
    }


def _normalize_group_members(root: list[Any], path: Path, values: list[Any],
                             transaction_aliases: dict[str, str] | None = None,
                             require_existing: bool = True) -> list[str]:
    members: list[str] = []
    local = transaction_aliases or {}
    for index, value in enumerate(values):
        if isinstance(value, str):
            member_uuid = local.get(value, value)
        elif isinstance(value, dict):
            member_path = Path(str(value.get("schematic_path", ""))).expanduser().resolve()
            if member_path != path.resolve():
                raise ValueError(f"group member {index} mcp_ref belongs to another schematic")
            member_uuid = str(value.get("uuid", ""))
        else:
            raise ValueError(f"group member {index} must be an exact UUID or UUID-bearing mcp_ref")
        if not _KICAD_UUID_RE.fullmatch(member_uuid):
            raise ValueError(
                f"group member {index} must be an exact KiCad UUID or UUID-bearing mcp_ref; "
                "reference-only members are not allowed"
            )
        members.append(member_uuid)
    if not members or len(members) != len(set(members)):
        raise ValueError("group needs unique members")
    missing = sorted(set(members) - _group_member_uuids(root))
    # A CAS precondition describes the group's current list, which may still name objects that
    # were deleted by an older writer; requiring them to exist would make the group unrepairable.
    if missing and require_existing:
        raise ValueError(f"group members do not exist in the current schematic: {missing}")
    return members


def _optional_uuid(args: dict[str, Any]) -> str | None:
    """A caller-chosen UUID lets the same batch cite a new wire/junction as a group member."""
    value = args.get("uuid")
    if value is None:
        return None
    if not _KICAD_UUID_RE.fullmatch(str(value)):
        raise ValueError("object uuid must be an exact KiCad UUID")
    return str(value)


def _bind_transaction_graphic(args: dict[str, Any], transaction_aliases: dict[str, str]) -> str:
    graphic_uuid = str(args.get("uuid") or uuid.uuid4())
    handle = args.get("alias")
    if handle:
        if handle in transaction_aliases:
            raise ValueError(f"transaction graphic alias is not unique: {handle}")
        transaction_aliases[str(handle)] = graphic_uuid
    return graphic_uuid


def _find_group_by_uuid(root: list[Any], group_uuid: str) -> list[Any]:
    if not _KICAD_UUID_RE.fullmatch(group_uuid):
        raise ValueError("group target must be an exact KiCad UUID")
    matches = [
        item for item in root[1:]
        if isinstance(item, list) and item and _tag(item[0]) == "group"
        and str((_first(item, "uuid") or [None, None])[1]) == group_uuid
    ]
    if len(matches) != 1:
        raise ValueError("group UUID CAS target is missing or ambiguous")
    return matches[0]


def _current_group_members(group: list[Any]) -> list[str]:
    members = _first(group, "members")
    return [str(value) for value in (members or [])[1:]]


def _require_group_members_cas(group: list[Any], expected: list[str]) -> None:
    current = _current_group_members(group)
    if sorted(current) != sorted(expected):
        raise ValueError("group UUID CAS failed because current members changed")


def _find_symbol(root: list[Any], reference: str) -> list[Any] | None:
    return next((item for item in root[1:] if isinstance(item, list) and item and _tag(item[0]) == "symbol" and property_value(item, "Reference") == reference), None)


# Landscape ISO sheets KiCad offers for a schematic page: (width, height) in mm.
PAPER_SIZES_MM = {"A4": (297.0, 210.0), "A3": (420.0, 297.0), "A2": (594.0, 420.0),
                  "A1": (841.0, 594.0), "A0": (1189.0, 841.0)}


def _insert_top_level(root: list[Any], item: list[Any]) -> None:
    index = next((i for i, node in enumerate(root) if isinstance(node, list) and node and _tag(node[0]) == "sheet_instances"), len(root))
    root.insert(index, item)


def _set_property(symbol: list[Any], name: str, value: str) -> None:
    node = next((item for item in _children(symbol, "property") if len(item) >= 3 and str(item[1]) == name), None)
    if node is None:
        symbol.append([Symbol("property"), name, value, _at([0, 0]), [Symbol("effects"), [Symbol("font"), [Symbol("size"), 1.27, 1.27]], Symbol("hide")]])
    else:
        node[2] = value


#: Fields every placed KiCad symbol carries; they can be edited but never deleted.
MANDATORY_SYMBOL_FIELDS = ("Reference", "Value", "Footprint", "Datasheet", "Description")


def _delete_property(symbol: list[Any], name: str) -> None:
    if name in MANDATORY_SYMBOL_FIELDS:
        raise ValueError(f"mandatory field {name} cannot be deleted; edit its value instead")
    before = len(symbol)
    symbol[:] = [item for item in symbol if not (
        isinstance(item, list) and item and _tag(item[0]) == "property"
        and len(item) >= 3 and str(item[1]) == name)]
    if len(symbol) == before:
        raise ValueError(f"field not found: {name}")


def _set_field_visibility(symbol: list[Any], name: str, visible: bool) -> None:
    node = next((item for item in _children(symbol, "property")
                 if len(item) >= 3 and str(item[1]) == name), None)
    if node is None:
        raise ValueError(f"field not found: {name}")
    effects = _first(node, "effects")
    if effects is None:
        effects = [Symbol("effects"), [Symbol("font"), [Symbol("size"), 1.27, 1.27]]]
        node.append(effects)
    effects[:] = [item for item in effects
                  if not (not isinstance(item, list) and _tag(item) == "hide")]
    node[:] = [item for item in node
               if not (not isinstance(item, list) and _tag(item) == "hide")]
    if not visible:
        effects.append(Symbol("hide"))


#: Placed-symbol assembly attributes, in KiCad's writer order.  ``on_board`` is left out on
#: purpose: it adds or drops the footprint at the next PCB update, which is a topology decision.
SYMBOL_ATTRIBUTES = ("exclude_from_sim", "in_bom", "in_pos_files", "dnp")
_SYMBOL_ATTRIBUTE_ORDER = ("exclude_from_sim", "in_bom", "on_board", "in_pos_files", "dnp")


def _set_symbol_attribute(symbol: list[Any], name: str, value: bool) -> None:
    if name not in SYMBOL_ATTRIBUTES:
        raise ValueError(f"unsupported symbol attribute: {name}")
    flag = [Symbol(name), Symbol("yes" if value else "no")]
    node = _first(symbol, name)
    if node is not None:
        symbol[symbol.index(node)] = flag
        return
    # Keep KiCad's order: after the attributes that precede it, else before the uuid/properties.
    rank = _SYMBOL_ATTRIBUTE_ORDER.index(name)
    before = [index for index, item in enumerate(symbol) if isinstance(item, list) and item
              and _tag(item[0]) in _SYMBOL_ATTRIBUTE_ORDER[:rank]]
    if before:
        symbol.insert(before[-1] + 1, flag)
        return
    anchor = next((index for index, item in enumerate(symbol) if isinstance(item, list) and item
                   and _tag(item[0]) in {"uuid", "property", "pin"}), len(symbol))
    symbol.insert(anchor, flag)


def _replace_points(root: list[Any], mappings: list[tuple[list[float], list[float]]]) -> None:
    def mapped(point: tuple[float, float]) -> list[float] | None:
        return next((new for old, new in mappings if _same_point(point, tuple(old))), None)

    for item in root[1:]:
        if not isinstance(item, list) or not item:
            continue
        tag = _tag(item[0])
        if tag == "wire":
            pts = _first(item, "pts")
            for xy in _children(pts, "xy") if pts else []:
                new = mapped((float(xy[1]), float(xy[2])))
                if new:
                    xy[1], xy[2] = new
        elif tag in {"label", "global_label", "hierarchical_label", "junction", "no_connect"}:
            at = _first(item, "at")
            new = mapped((float(at[1]), float(at[2]))) if at else None
            if at and new:
                at[1], at[2] = new


def _translate_node(node: list[Any], dx: float, dy: float) -> None:
    """Translate one explicitly selected top-level schematic object."""
    tag = _tag(node[0])
    if tag == "symbol":
        at = _first(node, "at")
        if not at:
            raise ValueError("selected symbol has no position")
        at[1], at[2] = round(float(at[1]) + dx, 4), round(float(at[2]) + dy, 4)
        for field in _children(node, "property"):
            field_at = _first(field, "at")
            if field_at:
                field_at[1] = round(float(field_at[1]) + dx, 4)
                field_at[2] = round(float(field_at[2]) + dy, 4)
    elif tag == "wire":
        pts = _first(node, "pts")
        for xy in _children(pts, "xy") if pts else []:
            xy[1], xy[2] = round(float(xy[1]) + dx, 4), round(float(xy[2]) + dy, 4)
    elif tag in {"label", "global_label", "hierarchical_label", "junction", "no_connect", "text"}:
        at = _first(node, "at")
        if not at:
            raise ValueError(f"selected {tag} has no position")
        at[1], at[2] = round(float(at[1]) + dx, 4), round(float(at[2]) + dy, 4)
    elif tag == "rectangle":
        for point_tag in ("start", "end"):
            point = _first(node, point_tag)
            if not point:
                raise ValueError(f"selected rectangle has no {point_tag}")
            point[1], point[2] = round(float(point[1]) + dx, 4), round(float(point[2]) + dy, 4)
    else:
        raise ValueError(f"unsupported translated object: {tag}")


def _copy_power_symbol(root: list[Any], path: Path, args: dict[str, Any]) -> dict[str, Any]:
    """Place a copy of power symbol ``source`` turned to ``angle`` with its pin on ``pin_position``.

    The placed node is copied rather than re-added from a library, so an imported sheet's power
    symbol, whose library may not be in the project tables, keeps its ``lib_id`` and Value: the
    copy names the same global net.  The copy gets fresh UUIDs, ``reference`` and no mirror.
    """
    reference = str(args["reference"])
    symbols = list(_children(root, "symbol"))
    if any(property_value(item, "Reference") == reference for item in symbols):
        raise ValueError(f"duplicate reference: {reference}")
    sources = [item for item in symbols if property_value(item, "Reference") == args["source"]]
    if len(sources) != 1:
        raise ValueError(f"power symbol source must resolve exactly once: {args['source']}")
    node = copy.deepcopy(sources[0])
    symbol_uuid = _optional_uuid(args) or str(uuid.uuid4())
    node[:] = [item for item in node if not (isinstance(item, list) and item and _tag(item[0]) == "mirror")]
    _first(node, "uuid")[1] = symbol_uuid
    for pin in _children(node, "pin"):
        pin_uuid = _first(pin, "uuid")
        if pin_uuid:
            pin_uuid[1] = str(uuid.uuid4())
    _set_property(node, "Reference", reference)
    instances = _first(node, "instances")
    for project in _children(instances, "project") if instances else []:
        for instance_path in _children(project, "path"):
            ref_node = _first(instance_path, "reference")
            if ref_node:
                ref_node[1] = reference
    root.insert(root.index(sources[0]) + 1, node)
    transform_symbol_node(node, angle=float(args["angle"]))
    pins = pin_locations_from_root(root, path, reference)
    if len(pins) != 1:
        raise ValueError(f"power symbol {args['source']} must expose exactly one pin")
    at = _first(node, "at")
    target = args["pin_position"]
    transform_symbol_node(node, position=[float(at[1]) + float(target[0]) - pins[0]["position"][0],
                                          float(at[2]) + float(target[1]) - pins[0]["position"][1]])
    return object_ref(path, "symbol", {"reference": reference}, symbol_uuid)


def _translate_selected_objects(root: list[Any], selectors: dict[str, Any], delta: list[float]) -> None:
    """Apply a frozen, UUID-bound rigid block translation without connectivity inference."""
    if not isinstance(delta, list) or len(delta) != 2:
        raise ValueError("translate_schematic_objects delta must be [dx, dy]")
    dx, dy = round(float(delta[0]), 4), round(float(delta[1]), 4)
    references = set(selectors.get("symbols", []))
    uuids = {kind: set(selectors.get(kind, [])) for kind in
             ("wires", "labels", "junctions", "no_connects", "texts", "rectangles")}
    tag_to_kind = {"wire": "wires", "label": "labels", "global_label": "labels",
                   "hierarchical_label": "labels", "junction": "junctions",
                   "no_connect": "no_connects", "text": "texts", "rectangle": "rectangles"}
    found_refs: set[str] = set()
    found_uuids = {kind: set() for kind in uuids}
    selected: list[list[Any]] = []
    for item in root[1:]:
        if not isinstance(item, list) or not item:
            continue
        tag = _tag(item[0])
        if tag == "symbol":
            reference = property_value(item, "Reference")
            if reference in references:
                found_refs.add(reference)
                selected.append(item)
            continue
        kind = tag_to_kind.get(tag)
        if not kind:
            continue
        uuid_node = _first(item, "uuid")
        object_uuid = str(uuid_node[1]) if uuid_node and len(uuid_node) > 1 else None
        if object_uuid in uuids[kind]:
            found_uuids[kind].add(object_uuid)
            selected.append(item)
    missing_refs = sorted(references - found_refs)
    missing_objects = {kind: sorted(values - found_uuids[kind]) for kind, values in uuids.items()
                       if values - found_uuids[kind]}
    if missing_refs or missing_objects:
        raise ValueError(f"stale rigid-block scope: symbols={missing_refs}, objects={missing_objects}")
    for item in selected:
        _translate_node(item, dx, dy)


def apply_operations(path: Path, operations: list[dict[str, Any]], dry_run: bool = True) -> dict[str, Any]:
    # ``apply_operations`` is also used by internal presentation compilers and
    # focused tests, so retain the grid invariant even when callers bypass the
    # MCP transaction wrapper.
    operations, _ = normalize_schematic_move_operations(operations)
    root = load(path)
    changed_refs: list[dict[str, Any]] = []
    planned: list[dict[str, Any]] = []
    # Handles of text/rectangle graphics created earlier in this batch (see add_group members).
    transaction_aliases: dict[str, str] = {}
    for operation in operations:
        op = operation.get("op")
        args = operation.get("arguments", {})
        target = operation.get("target") or {}
        if isinstance(target, dict) and target.get("sheet_path", "/") != "/":
            raise ValueError("this patch edits one physical file; read the target sheet directly to edit it")
        locator = target.get("locator", {}) if isinstance(target, dict) else {}
        planned.append({"op": op, "target": target or None, "arguments": args})
        if op == "add_wire":
            start, end = args["start"], args["end"]
            if start == end:
                raise ValueError("wire endpoints must differ")
            _insert_top_level(root, _wire(start, end, _optional_uuid(args)))
            changed_refs.append(object_ref(path, "wire", {"start": start, "end": end}))
        elif op == "add_label":
            _insert_top_level(root, _label(args["text"], args["position"], args.get("angle", 0), args.get("label_type", "label")))
            changed_refs.append(object_ref(path, "label", {"text": args["text"], "position": args["position"], "label_type": args.get("label_type", "label")}))
        elif op == "add_no_connect":
            _insert_top_level(root, _no_connect(args["position"]))
            changed_refs.append(object_ref(path, "no_connect", {"position": args["position"]}))
        elif op == "add_junction":
            _insert_top_level(root, _junction(args["position"], _optional_uuid(args)))
            changed_refs.append(object_ref(path, "junction", {"position": args["position"]}))
        elif op == "add_text":
            graphic_uuid = _bind_transaction_graphic(args, transaction_aliases)
            _insert_top_level(root, _text(args["text"], args["position"], float(args.get("size", 1.27)),
                                          graphic_uuid))
            changed_refs.append(object_ref(path, "text", {"text": args["text"], "position": args["position"]}))
        elif op == "add_rectangle":
            graphic_uuid = _bind_transaction_graphic(args, transaction_aliases)
            _insert_top_level(root, _rectangle(args["start"], args["end"], float(args.get("width", 0)),
                                               args.get("fill", "none"), graphic_uuid))
            changed_refs.append(object_ref(path, "rectangle", {"start": args["start"], "end": args["end"]}))
        elif op == "set_graphic_geometry":
            graphic_uuid = str(target.get("uuid", ""))
            matches = [item for item in root[1:]
                       if isinstance(item, list) and item and _tag(item[0]) in {"rectangle", "text"}
                       and str((_first(item, "uuid") or [None, None])[1]) == graphic_uuid]
            if not _KICAD_UUID_RE.fullmatch(graphic_uuid) or len(matches) != 1:
                raise ValueError("graphic target must be one existing sheet rectangle or text UUID")
            graphic = matches[0]
            # ``snap_to_grid`` alone snaps the graphic where it is; with coordinates it snaps those.
            snap = bool(args.get("snap_to_grid"))

            def placed(point: list[Any]) -> list[float]:
                return [_snap_schematic_grid(value) if snap else round(float(value), 4)
                        for value in point[:2]]

            if _tag(graphic[0]) == "rectangle":
                given = [args.get("start") is not None, args.get("end") is not None]
                if args.get("position") is not None or (any(given) and not all(given)) or (
                        not any(given) and not snap):
                    raise ValueError("a rectangle takes start and end, or snap_to_grid")
                corners = {}
                for key in ("start", "end"):
                    node = _first(graphic, key)
                    node[1:3] = corners[key] = placed(args[key] if all(given) else node[1:3])
                changed_refs.append(object_ref(path, "rectangle", corners, graphic_uuid))
            else:
                if args.get("start") is not None or args.get("end") is not None or (
                        args.get("position") is None and not snap):
                    raise ValueError("a text takes position, or snap_to_grid")
                at = _first(graphic, "at")
                at[1:3] = position = placed(args["position"] if args.get("position") is not None
                                            else at[1:3])
                changed_refs.append(object_ref(path, "text", {"text": str(graphic[1]),
                                                              "position": position}, graphic_uuid))
        elif op == "set_paper":
            size = str(args.get("size") or "")
            if size not in PAPER_SIZES_MM:
                raise ValueError(f"paper size must be one of {sorted(PAPER_SIZES_MM)}")
            paper = _first(root, "paper")
            if paper is None:
                root.insert(1, [Symbol("paper"), size])
            else:
                paper[1:] = [size]
        elif op == "add_group":
            members = _normalize_group_members(root, path, list(args["members"]), transaction_aliases)
            _insert_top_level(root, _group(args["name"], members, args.get("uuid")))
        elif op == "replace_group_members":
            group = _find_group_by_uuid(root, str(target.get("uuid", "")))
            expected = _normalize_group_members(root, path, list(args["expected_members"]),
                                                require_existing=False)
            replacement_members = _normalize_group_members(
                root, path, list(args["members"]), transaction_aliases,
            )
            _require_group_members_cas(group, expected)
            old_members = _first(group, "members")
            replacement = [Symbol("members"), *[Symbol(value) for value in replacement_members]]
            if old_members:
                group[group.index(old_members)] = replacement
            else:
                group.append(replacement)
        elif op == "remove_group":
            group = _find_group_by_uuid(root, str(target.get("uuid", "")))
            expected = _normalize_group_members(root, path, list(args["expected_members"]),
                                                require_existing=False)
            _require_group_members_cas(group, expected)
            root.remove(group)
        elif op == "delete_wire":
            segment = (tuple(locator["start"]), tuple(locator["end"]))
            before = len(root)
            root[:] = [item for item in root if not (isinstance(item, list) and (old := _wire_segment(item)) and _same_segment(old, segment))]
            if len(root) == before:
                raise ValueError("target wire not found")
        elif op == "delete_label":
            before = len(root)
            root[:] = [item for item in root if not (isinstance(item, list) and item and _tag(item[0]) in {"label", "global_label", "hierarchical_label"} and str(item[1]) == str(locator["text"]) and _same_point(tuple((_first(item, "at") or [None, math.inf, math.inf])[1:3]), tuple(locator["position"])))]
            if len(root) == before:
                raise ValueError("target label not found")
        elif op == "set_label_orientation":
            matches = [
                item for item in root[1:]
                if isinstance(item, list) and item
                and _tag(item[0]) in {"label", "global_label", "hierarchical_label"}
                and str(item[1]) == str(locator["text"])
                and _same_point(
                    tuple((_first(item, "at") or [None, math.inf, math.inf])[1:3]),
                    tuple(locator["position"]),
                )
                and (not locator.get("label_type") or _tag(item[0]) == locator["label_type"])
            ]
            if len(matches) != 1:
                raise ValueError("target label is missing or ambiguous")
            at = _first(matches[0], "at")
            if at is None:
                raise ValueError("target label has no position")
            angle = float(args.get("angle", 0)) % 360
            if len(at) > 3:
                at[3] = angle
            else:
                at.append(angle)
            effects = _first(matches[0], "effects")
            if effects is None:
                effects = [Symbol("effects"), [Symbol("font"), [Symbol("size"), 1.27, 1.27]]]
                matches[0].insert(matches[0].index(at) + 1, effects)
            effects[:] = [item for item in effects
                          if not (isinstance(item, list) and item and _tag(item[0]) == "justify")]
            effects.append(_label_justify(angle, _tag(matches[0][0])))
            changed_refs.append(object_ref(path, "label", {
                "text": str(matches[0][1]), "position": [float(at[1]), float(at[2])],
                "label_type": _tag(matches[0][0]),
            }))
        elif op == "set_text_orientation":
            matches = [
                item for item in root[1:]
                if isinstance(item, list) and item and _tag(item[0]) == "text"
                and str(item[1]) == str(locator["text"])
                and _same_point(
                    tuple((_first(item, "at") or [None, math.inf, math.inf])[1:3]),
                    tuple(locator["position"]),
                )
            ]
            if len(matches) != 1:
                raise ValueError("target text is missing or ambiguous")
            at = _first(matches[0], "at")
            if at is None:
                raise ValueError("target text has no position")
            angle = float(args.get("angle", 0)) % 360
            if len(at) > 3:
                at[3] = angle
            else:
                at.append(angle)
            changed_refs.append(object_ref(path, "text", {
                "text": str(matches[0][1]), "position": [float(at[1]), float(at[2])],
            }))
        elif op == "delete_no_connect":
            before = len(root)
            root[:] = [item for item in root if not (isinstance(item, list) and item and _tag(item[0]) == "no_connect" and _same_point(tuple((_first(item, "at") or [None, math.inf, math.inf])[1:3]), tuple(locator["position"])))]
            if len(root) == before:
                raise ValueError("target no-connect not found")
        elif op == "delete_junction":
            before = len(root)
            root[:] = [item for item in root if not (
                isinstance(item, list) and item and _tag(item[0]) == "junction" and
                _same_point(tuple((_first(item, "at") or [None, math.inf, math.inf])[1:3]),
                            tuple(locator["position"]))) ]
            if len(root) == before:
                raise ValueError("target junction not found")
        elif op == "delete_text":
            before = len(root)
            root[:] = [item for item in root if not (isinstance(item, list) and item and _tag(item[0]) == "text" and str(item[1]) == str(locator["text"]) and _same_point(tuple((_first(item, "at") or [None, math.inf, math.inf])[1:3]), tuple(locator["position"])))]
            if len(root) == before:
                raise ValueError("target text not found")
        elif op == "delete_rectangle":
            before = len(root)
            def same_rectangle(item: list[Any]) -> bool:
                if not item or _tag(item[0]) != "rectangle":
                    return False
                start, end = _first(item, "start"), _first(item, "end")
                return bool(start and end and _same_point(tuple(start[1:3]), tuple(locator["start"])) and _same_point(tuple(end[1:3]), tuple(locator["end"])))
            root[:] = [item for item in root if not (isinstance(item, list) and same_rectangle(item))]
            if len(root) == before:
                raise ValueError("target rectangle not found")
        elif op == "edit_symbol_properties":
            reference = locator.get("reference") or args.get("reference")
            symbol = _find_symbol(root, reference)
            if not symbol:
                raise ValueError(f"symbol not found: {reference}")
            properties = args.get("properties") or {}
            footprint = properties.get("Footprint")
            assembly = {}
            if footprint and footprint != property_value(symbol, "Footprint"):
                assembly = footprint_assembly_attributes(footprint, path)
            for name in ("in_bom", "in_pos_files"):
                value = args.get(name)
                if value is None:
                    value = assembly.get(name)
                if value is not None:
                    _set_symbol_attribute(symbol, name, value)
            for name, value in properties.items():
                _set_property(symbol, name, str(value))
            for name in args.get("delete_properties") or []:
                _delete_property(symbol, str(name))
            changed_refs.append(object_ref(path, "symbol", {"reference": reference}))
        elif op == "set_field_position":
            reference = locator.get("reference") or args.get("reference")
            symbol = _find_symbol(root, reference)
            if not symbol:
                raise ValueError(f"symbol not found: {reference}")
            field = next((item for item in _children(symbol, "property") if len(item) >= 3 and str(item[1]) == args["field"]), None)
            if not field:
                raise ValueError(f"field not found: {args['field']}")
            at = _first(field, "at")
            replacement = _at(args["position"], args.get("angle", 0))
            if at:
                field[field.index(at)] = replacement
            else:
                field.append(replacement)
            changed_refs.append(object_ref(path, "field", {"reference": reference, "field": args["field"]}))
        elif op == "set_field_visibility":
            reference = locator.get("reference") or args.get("reference")
            symbol = _find_symbol(root, reference)
            if not symbol:
                raise ValueError(f"symbol not found: {reference}")
            _set_field_visibility(symbol, str(args["field"]), bool(args["visible"]))
            changed_refs.append(object_ref(path, "field", {"reference": reference, "field": args["field"]}))
        elif op == "set_symbol_attributes":
            reference = locator.get("reference") or args.get("reference")
            symbol = _find_symbol(root, reference)
            if not symbol:
                raise ValueError(f"symbol not found: {reference}")
            attributes = args.get("attributes") or {}
            if not attributes:
                raise ValueError("set_symbol_attributes needs at least one attribute")
            for name, value in attributes.items():
                _set_symbol_attribute(symbol, str(name), bool(value))
            changed_refs.append(object_ref(path, "symbol", {"reference": reference}))
        elif op == "transform_symbol":
            reference = locator.get("reference") or args.get("reference")
            symbol = _find_symbol(root, reference)
            if not symbol:
                raise ValueError(f"symbol not found: {reference}")
            at = _first(symbol, "at")
            if not at:
                raise ValueError(f"symbol has no position: {reference}")
            before_pins = pin_locations_from_root(root, path, reference)
            transform_symbol_node(symbol, args.get("position"), args.get("angle"))
            after_pins = pin_locations_from_root(root, path, reference)
            after_by_key = {(pin["number"], pin["unit"]): pin for pin in after_pins}
            moved_pins = []
            point_mappings = []
            for old_pin in before_pins:
                new_pin = after_by_key.get((old_pin["number"], old_pin["unit"]))
                if new_pin and old_pin["position"] != new_pin["position"]:
                    point_mappings.append((old_pin["position"], new_pin["position"]))
                    moved_pins.append({"number": old_pin["number"], "from": old_pin["position"], "to": new_pin["position"]})
            _replace_points(root, point_mappings)
            changed_refs.append(object_ref(path, "symbol", {"reference": reference, "moved_pins": moved_pins}))
        elif op == "translate_schematic_objects":
            _translate_selected_objects(root, args["selectors"], args["delta"])
            for reference in args["selectors"].get("symbols", []):
                changed_refs.append(object_ref(path, "symbol", {"reference": reference,
                                                                 "rigid_block_delta": args["delta"]}))
        elif op == "add_symbol":
            changed_refs.append(add_symbol(root, path, **args))
        elif op == "copy_power_symbol":
            changed_refs.append(_copy_power_symbol(root, path, args))
        elif op == "delete_symbol":
            reference = locator.get("reference") or args.get("reference")
            delete_symbol(root, reference)
            changed_refs.append(object_ref(path, "symbol", {"reference": reference}))
        elif op == "annotate_symbols":
            for change in annotate(root):
                changed_refs.append(object_ref(path, "symbol", {"reference": change["to"], "previous_reference": change["from"]}))
        elif op == "autoplace_fields":
            for change in autoplace_fields(root, args.get("references"), args.get("block_id")):
                changed_refs.append(object_ref(path, "field", change))
        else:
            raise ValueError(f"unsupported patch operation: {op}; supported operations: "
                             + ", ".join(sorted(SCHEMATIC_PATCH_OPS)))
    if not dry_run:
        _write_schematic(path, root)
    return {"operations": planned, "changed_refs": changed_refs, "root": root}
