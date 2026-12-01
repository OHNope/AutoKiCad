from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.sexpr_lite import (Symbol, child as _first, children as _children, dumps as _atom_dumps,
                               point as _point, tag as _tag, text as _text)
from ..core.models import ObjectRef
from ..core.schematic_files import parse_schematic, sheet_property
from .schematic_buses import AliasDefinitions, bind_bus_geometry, bus_aliases, bus_declaration
from .sheet_instances import SchematicHierarchy, child_path, read_hierarchy
from ..core.hash_utils import sha256_ref


def property_value(item: list[Any], name: str) -> str | None:
    for node in _children(item, "property"):
        if len(node) >= 3 and str(node[1]) == name:
            return str(node[2])
    return None


def _property_hidden(node: list[Any]) -> bool:
    """KiCad 8+ ``(hide yes)`` on the property, or the older ``hide`` atom/form in its effects.

    KiCad writes the first; kicad-auto and pre-8 files write ``(effects ... hide)``. Both mean
    the same field state, so a schematic re-saved by KiCad must read back identically.
    """
    for container in (node[3:], (_first(node, "effects") or [])[1:]):
        for value in container:
            if isinstance(value, list):
                if value and _tag(value[0]) == "hide":
                    return len(value) < 2 or _tag(value[1]) in {"yes", "true"}
            elif _tag(value) == "hide":
                return True
    return False


def _properties(item: list[Any]) -> list[dict[str, Any]]:
    """Expose every field, including visibility and position, for layout preflight."""
    fields: list[dict[str, Any]] = []
    for node in _children(item, "property"):
        if len(node) < 3:
            continue
        hidden = _property_hidden(node)
        fields.append({"name": str(node[1]), "value": str(node[2]), "position": _point(node),
                       "visible": not hidden})
    return fields


def point_key(point: list[float]) -> tuple[float, float]:
    """A schematic coordinate as a hashable key, rounded to 0.1 um so file round-trips compare."""
    return round(float(point[0]), 4), round(float(point[1]), 4)


def editor_lock_files(path: Path) -> list[str]:
    """KiCad editor lock files beside a schematic: their presence means eeschema may hold edits."""
    candidates = [path.parent / f"~{path.name}.lck", path.parent / f".{path.name}.lck",
                  path.with_suffix(path.suffix + ".lck")]
    return [str(item) for item in candidates if item.exists()]


def _uuid(item: list[Any]) -> str | None:
    return _text(item, "uuid", None)


def object_ref(path: Path, kind: str, locator: dict[str, Any], uuid: str | None = None,
               *, sheet_path: str = "/") -> dict[str, Any]:
    identity = {"kind": kind, "locator": locator}
    if sheet_path != "/":
        identity["sheet_path"] = sheet_path
    fingerprint = sha256_ref(json.dumps(
        identity, sort_keys=True, separators=(",", ":"),
    ))
    return ObjectRef(kind=kind, schematic_path=str(path.resolve()), sheet_path=sheet_path,
                     uuid=uuid, locator=locator, fingerprint=fingerprint).model_dump()


def load(path: Path) -> list[Any]:
    return parse_schematic(path.read_bytes())


_XY = Symbol("xy")
_KICAD_STRING_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r"})


def _atom_text(value: Any) -> str:
    if isinstance(value, str) and not isinstance(value, Symbol):
        # OUTPUTFORMATTER::Quotes escapes only these four; tabs and other characters stay raw.
        return '"' + value.translate(_KICAD_STRING_ESCAPES) + '"'
    if isinstance(value, float):
        # Schematic units are 100 nm: eeschema writes at most four decimals and drops a trailing
        # ".0", so arithmetic noise such as 74.92999999999999 never reaches the file.
        text = f"{value:.4f}".rstrip("0").rstrip(".")
        return "0" if text == "-0" else text
    return _atom_dumps(value)


def dumps(root: list[Any]) -> str:
    """Serialize a parsed KiCad tree in eeschema's native layout.

    Port of KiCad's ``KICAD_FORMAT::Prettify`` (common/io/kicad/kicad_io_utils.cpp) applied to
    the tree directly: every list opens on a new tab-indented line, a list closes on its own line
    once it has held a sub-list, consecutive ``(xy ...)`` lists share a line up to column 99, and
    atoms past column 72 wrap.  Columns count UTF-8 bytes, as KiCad's do.  A file eeschema wrote
    therefore round-trips byte-for-byte, so an edit diffs only the nodes it touched.
    """
    out: list[str] = []
    indents = ["\n"]
    column = 0
    last = ""
    multi_line = False
    in_xy = False

    def indent(depth: int) -> str:
        while len(indents) <= depth:
            indents.append(indents[-1] + "\t")
        return indents[depth]

    def emit(node: list[Any] | tuple[Any, ...], depth: int) -> None:
        nonlocal column, last, multi_line, in_xy
        is_xy = len(node) > 1 and node[0] == _XY
        if not out:
            out.append("(")
            column += 1
        elif in_xy and is_xy and column < 99:
            out.append(" (")
            column += 2
        else:
            out.append(indent(depth) + "(")
            column = depth + 1
        in_xy = is_xy
        last = "("
        inner = depth + 1
        for index, item in enumerate(node):
            if isinstance(item, (list, tuple)):
                emit(item, inner)
                continue
            text = _atom_text(item)
            if index and last != "(":
                if in_xy or column < 72:
                    out.append(" ")
                    column += 1
                else:
                    out.append(indent(inner))
                    column = inner
                    multi_line = True
            out.append(text)
            column += len(text) if text.isascii() else len(text.encode("utf-8"))
            last = text[-1]
        if last == ")" or multi_line:
            out.append(indent(depth) + ")")
            column = depth + 1
            multi_line = False
        else:
            out.append(")")
            column += 1
        last = ")"

    emit(root, 0)
    out.append("\n")
    return "".join(out)


GRAPH_COLLECTIONS = ("symbols", "wires", "labels", "junctions", "no_connects", "texts", "rectangles",
                     "groups", "sheets", "sheet_pins", "buses", "bus_entries", "bus_aliases")
REF_COLLECTIONS = tuple(key for key in GRAPH_COLLECTIONS if key != "groups")


def graph_from_sheet(path: Path, root: list, scope: str, digest: str,
                     aliases: AliasDefinitions) -> dict[str, Any]:
    rows: dict[str, list] = {key: [] for key in GRAPH_COLLECTIONS}

    def add(key: str, kind: str, item: list, locator: dict, **values: Any) -> None:
        uuid = _uuid(item)
        rows[key].append({"kind": kind, "uuid": uuid, "sheet_path": scope, **locator, **values,
                          "mcp_ref": object_ref(path, kind, locator, uuid, sheet_path=scope)})

    for item in root[1:]:
        if not isinstance(item, list) or not item:
            continue
        tag = _tag(item[0])
        if tag == "symbol":
            reference = property_value(item, "Reference")
            if reference:
                lib_id = _text(item, "lib_id", None)
                at = _first(item, "at")
                virtual = reference.startswith("#") or (lib_id or "").startswith("power:")
                add("symbols", tag, item, {"reference": reference}, value=property_value(item, "Value"),
                    footprint=property_value(item, "Footprint"), lib_id=lib_id,
                    datasheet=property_value(item, "Datasheet"), unit=int(_text(item, "unit", 1)),
                    is_power_symbol=virtual, virtual_symbol=virtual, footprint_exempt=virtual,
                    position=_point(item), angle=float(at[3]) if at and len(at) > 3 else 0.0,
                    properties=_properties(item))
        elif tag in {"wire", "bus"}:
            xy = list(_children(_first(item, "pts") or [], "xy"))
            if len(xy) == 2:
                start, end = ([float(p[1]), float(p[2])] for p in xy)
                add("wires" if tag == "wire" else "buses", tag, item, {"start": start, "end": end})
        elif tag in {"label", "global_label", "hierarchical_label"}:
            label = str(item[1])
            add("labels", "label", item, {"text": label, "label_type": tag, "position": _point(item)},
                **bus_declaration(label, aliases))
        elif tag in {"junction", "no_connect"}:
            add(tag + "s", tag, item, {"position": _point(item)})
        elif tag == "text":
            add("texts", tag, item, {"text": str(item[1]), "position": _point(item)})
        elif tag == "rectangle":
            add("rectangles", tag, item, {"start": _point(item, "start"), "end": _point(item, "end")})
        elif tag == "group":
            members = _first(item, "members") or []
            rows["groups"].append({"kind": "functional_block", "name": str(item[1]),
                                   "members": [str(v) for v in members[1:]],
                                   "sheet_path": scope, "uuid": _uuid(item)})
        elif tag == "sheet":
            name = sheet_property(item, "sheetname")
            target = child_path(scope, _text(item, "uuid"))
            add("sheets", tag, item, {"name": name, "position": _point(item)},
                file=sheet_property(item, "sheetfile"), size=_point(item, "size"), child_sheet_path=target)
            for pin in _children(item, "pin"):
                pin_name = str(pin[1])
                add("sheet_pins", "sheet_pin", pin, {"sheet_uuid": _uuid(item), "name": pin_name},
                    position=_point(pin), direction=str(pin[2]), child_sheet_path=target,
                    **bus_declaration(pin_name, aliases))
        elif tag == "bus_entry":
            start, size = _point(item), _point(item, "size")
            end = [round(value + delta, 4) for value, delta in zip(start, size)]
            add("bus_entries", tag, item, {"start": start, "end": end})
        elif tag == "bus_alias":
            add("bus_aliases", tag, item, {"name": str(item[1])},
                members=[str(v) for v in (_first(item, "members") or [])[1:]])

    bind_bus_geometry(rows)
    return {"success": True, "schematic_path": str(path.resolve()), "sheet_path": scope,
            "file_sha256": digest, "snapshot_ref": digest, "unsupported_features": [],
            **rows, "counts": {key: len(items) for key, items in rows.items()}}


def read_sheet_graph(path: Path) -> dict[str, Any]:
    """Physical drawing used by single-document edit planners."""
    data = path.read_bytes()
    root = parse_schematic(data)
    return graph_from_sheet(path, root, "/", sha256_ref(data), bus_aliases([root]))


def merge_sheet_graphs(hierarchy: SchematicHierarchy, drawings: list[dict]) -> dict[str, Any]:
    sheets = hierarchy.sheets
    result = {key: [] for key in GRAPH_COLLECTIONS}
    for drawing in drawings:
        for key in GRAPH_COLLECTIONS:
            result[key].extend(drawing[key])
    ports = {}
    for label in result["labels"]:
        if label["label_type"] == "hierarchical_label":
            ports.setdefault((label["sheet_path"], label["text"]), []).append(label["uuid"])
    for pin in result["sheet_pins"]:
        pin["hierarchical_label_uuids"] = ports.get((pin["child_sheet_path"], pin["name"]), [])
    return {"success": True, "schematic_path": str(sheets[0].file),
            "file_sha256": hierarchy.hashes[sheets[0].file], "snapshot_ref": hierarchy.snapshot,
            "sheet_instances": [sheet.metadata(hierarchy.hashes[sheet.file]) for sheet in sheets],
            "unsupported_features": [], **result,
            "counts": {key: len(items) for key, items in result.items()}}


def sheet_graphs(hierarchy: SchematicHierarchy) -> list[dict]:
    aliases = bus_aliases(sheet.root for sheet in hierarchy.sheets)
    return [graph_from_sheet(sheet.file, sheet.root, sheet.path, hierarchy.hashes[sheet.file], aliases)
            for sheet in hierarchy.sheets]


def read_graph(path: Path) -> dict[str, Any]:
    hierarchy = read_hierarchy(path)
    return merge_sheet_graphs(hierarchy, sheet_graphs(hierarchy))


def partition_drawing(graph: dict, pins: list[dict]):
    """Group flattened read results back into their independent coordinate systems."""
    by_scope = {}
    for key in GRAPH_COLLECTIONS:
        for row in graph.get(key, []):
            local = by_scope.setdefault(row.get("sheet_path", "/"), {})
            local.setdefault(key, []).append(row)
    for pin in pins:
        by_scope.setdefault(pin.get("sheet_path", "/"), {}).setdefault("pins", []).append(pin)
    for scope, rows in by_scope.items():
        yield scope, {key: rows.get(key, []) for key in GRAPH_COLLECTIONS}, rows.get("pins", [])
