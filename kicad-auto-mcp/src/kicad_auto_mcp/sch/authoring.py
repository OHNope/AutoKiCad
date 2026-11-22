from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

from .. import __version__
from ..core.cli import schematic_format_version
from .field_autoplace import autoplace_symbol_fields, scope_references
from .library import footprint_assembly_attributes, symbol_definition, symbol_info
from .reroute import _write_schematic
from .schematic import object_ref, property_value
from ..core.sexpr_lite import Symbol, child as _first, children as _children, tag as _tag


def create_schematic_file(path: Path, title: str = "") -> dict[str, Any]:
    if path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    root_uuid = str(uuid.uuid4())
    root: list[Any] = [Symbol("kicad_sch"), [Symbol("version"), schematic_format_version()], [Symbol("generator"), "kicad-auto-mcp"],
        [Symbol("generator_version"), __version__], [Symbol("uuid"), root_uuid], [Symbol("paper"), "A4"],
        [Symbol("lib_symbols")], [Symbol("sheet_instances"), [Symbol("path"), "/", [Symbol("page"), "1"]]]]
    if title:
        root.insert(-2, [Symbol("title_block"), [Symbol("title"), title]])
    _write_schematic(path, root)
    return {"schematic_path": str(path), "root_uuid": root_uuid}


def _effects(hidden: bool = False) -> list[Any]:
    node: list[Any] = [Symbol("effects"), [Symbol("font"), [Symbol("size"), 1.27, 1.27]]]
    if hidden:
        node.append(Symbol("hide"))
    return node


def _property_node(name: str, value: str, x: float, y: float, hidden: bool = False) -> list[Any]:
    return [Symbol("property"), name, value, [Symbol("at"), x, y, 0], _effects(hidden)]


def _ensure_definition(root: list[Any], path: Path, lib_id: str) -> None:
    container = _first(root, "lib_symbols")
    if container is None:
        container = [Symbol("lib_symbols")]
        root.insert(1, container)
    if any(len(item) > 1 and str(item[1]) == lib_id for item in _children(container, "symbol")):
        return
    definition = symbol_definition(lib_id, path)
    # Installed aliases are flattened first, then renamed to the embedded library ID.
    container.append(definition)


def _root_uuid(root: list[Any]) -> str:
    node = _first(root, "uuid")
    if not node:
        raise ValueError("schematic root uuid is missing")
    return str(node[1])


def add_symbol(root: list[Any], path: Path, lib_id: str, reference: str, position: list[float], value: str | None = None,
               exact_mpn: str | None = None, footprint: str = "", properties: dict[str, str] | None = None,
               unit: int = 1, angle: float = 0, in_bom: bool | None = None,
               in_pos_files: bool | None = None) -> dict[str, Any]:
    if any(property_value(item, "Reference") == reference for item in _children(root, "symbol")):
        raise ValueError(f"duplicate reference: {reference}")
    info = symbol_info(lib_id, path)
    _ensure_definition(root, path, lib_id)
    defaults = info["properties"]
    symbol_uuid = str(uuid.uuid4())
    x, y = round(float(position[0]), 4), round(float(position[1]), 4)
    fields = {
        "Reference": reference,
        "Value": value if value is not None else defaults.get("Value", info["name"]),
        "Footprint": footprint or defaults.get("Footprint", ""),
        "Datasheet": defaults.get("Datasheet", ""),
        "Description": defaults.get("Description", ""),
    }
    fields.update(properties or {})
    if exact_mpn:
        fields.setdefault("MPN", exact_mpn)
    is_power_symbol = lib_id.startswith("power:") or reference.startswith("#")
    is_power_flag = lib_id == "power:PWR_FLAG"
    assembly = footprint_assembly_attributes(fields["Footprint"], path) if fields["Footprint"] else {}
    bom = assembly.get("in_bom", True) if in_bom is None else in_bom
    pos = assembly.get("in_pos_files", True) if in_pos_files is None else in_pos_files
    node: list[Any] = [Symbol("symbol"), [Symbol("lib_id"), lib_id],
        [Symbol("at"), x, y, float(angle) % 360], [Symbol("unit"), unit], [Symbol("exclude_from_sim"), Symbol("no")],
        [Symbol("in_bom"), Symbol("yes" if bom else "no")], [Symbol("on_board"), Symbol("yes")],
        [Symbol("in_pos_files"), Symbol("yes" if pos else "no")], [Symbol("dnp"), Symbol("no")], [Symbol("uuid"), symbol_uuid]]
    value_y = y + 2.54
    if is_power_symbol and fields["Value"] != "GND":
        value_y = y - 2.54
    node.extend([
        _property_node("Reference", fields.pop("Reference"), x, y - 2.54, is_power_symbol),
        # PWR_FLAG is an ERC source declaration, not a visible rail name. Its
        # native value remains intact for KiCad but is hidden so the standard
        # power symbol supplies the sole voltage annotation.
        _property_node("Value", fields.pop("Value"), x, value_y, is_power_flag),
        _property_node("Footprint", fields.pop("Footprint"), x, y, True),
        _property_node("Datasheet", fields.pop("Datasheet"), x, y, True),
        _property_node("Description", fields.pop("Description"), x, y, True),
    ])
    node.extend(_property_node(name, str(field_value), x, y, True) for name, field_value in fields.items())
    for pin in info["pins"]:
        if int(pin.get("unit", 1)) == unit:
            node.append([Symbol("pin"), str(pin["number"]), [Symbol("uuid"), str(uuid.uuid4())]])
    # KiCad keys an instance by its sheet path alone (the root sheet is "/<root uuid>"), under the
    # project named after the root schematic; eeschema's parity netlist drops pins of any other path.
    node.append([Symbol("instances"), [Symbol("project"), path.stem, [Symbol("path"), f"/{_root_uuid(root)}", [Symbol("reference"), reference], [Symbol("unit"), unit]]]])
    insert_at = next((i for i, item in enumerate(root) if isinstance(item, list) and item and _tag(item[0]) == "sheet_instances"), len(root))
    root.insert(insert_at, node)
    return object_ref(path, "symbol", {"reference": reference}, symbol_uuid)


def delete_symbol(root: list[Any], reference: str) -> dict[str, Any]:
    matches = [item for item in _children(root, "symbol") if property_value(item, "Reference") == reference]
    if len(matches) != 1:
        raise ValueError(f"symbol target must resolve exactly once: {reference}")
    uuid_node = next((item for item in matches[0][1:]
                      if isinstance(item, list) and item and _tag(item[0]) == "uuid"), None)
    root.remove(matches[0])
    if uuid_node is not None and len(uuid_node) > 1:
        _drop_group_member(root, str(uuid_node[1]))
    return {"reference": reference}


def _drop_group_member(root: list[Any], member_uuid: str) -> None:
    """Keep native groups consistent: a deleted object must not linger as a dangling member."""
    for group in [item for item in root[1:]
                  if isinstance(item, list) and item and _tag(item[0]) == "group"]:
        members = next((item for item in group[1:]
                        if isinstance(item, list) and item and _tag(item[0]) == "members"), None)
        if members is None:
            continue
        members[1:] = [value for value in members[1:] if str(value) != member_uuid]
        if len(members) == 1:
            root.remove(group)


def annotate(root: list[Any]) -> list[dict[str, str]]:
    used = {property_value(item, "Reference") for item in _children(root, "symbol") if property_value(item, "Reference") and "?" not in property_value(item, "Reference")}
    changes = []
    counters: dict[str, int] = {}
    for item in _children(root, "symbol"):
        old = property_value(item, "Reference") or "U?"
        if "?" not in old:
            continue
        prefix_match = re.match(r"[A-Za-z]+", old)
        prefix = prefix_match.group(0) if prefix_match else "U"
        number = counters.get(prefix, 0) + 1
        while f"{prefix}{number}" in used:
            number += 1
        counters[prefix] = number
        new = f"{prefix}{number}"
        prop = next(field for field in _children(item, "property") if str(field[1]) == "Reference")
        prop[2] = new
        used.add(new)
        changes.append({"from": old, "to": new})
        instances = _first(item, "instances")
        if instances:
            for project in _children(instances, "project"):
                for instance_path in _children(project, "path"):
                    ref_node = _first(instance_path, "reference")
                    if ref_node:
                        ref_node[1] = new
    return changes


def autoplace_fields(root: list[Any], references: list[str] | None = None,
                     block_id: str | None = None) -> list[dict[str, Any]]:
    """Place visible fields beside their symbols; ``references``/``block_id`` limit the scope."""
    return autoplace_symbol_fields(root, scope_references(root, references, block_id))