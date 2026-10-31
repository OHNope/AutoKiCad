from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.sexpr_lite import (Symbol, child as _first, children as _children, dumps as _atom_dumps,
                               loads, point as _point, tag as _tag, text as _text)
from ..core.models import ObjectRef
from ..core.profiling import stage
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


def object_ref(path: Path, kind: str, locator: dict[str, Any], uuid: str | None = None) -> dict[str, Any]:
    fingerprint = sha256_ref(json.dumps(
        {"kind": kind, "locator": locator}, sort_keys=True, separators=(",", ":"),
    ))
    return ObjectRef(kind=kind, schematic_path=str(path.resolve()), uuid=uuid, locator=locator, fingerprint=fingerprint).model_dump()


def load(path: Path) -> list[Any]:
    if not path.exists():
        raise FileNotFoundError(path)
    with stage("parse"):
        root = loads(path.read_text(encoding="utf-8"))
    if not isinstance(root, list) or not root or _tag(root[0]) != "kicad_sch":
        raise ValueError("not a KiCad schematic")
    return root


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


def read_graph(path: Path) -> dict[str, Any]:
    root = load(path)
    symbols: list[dict[str, Any]] = []
    wires: list[dict[str, Any]] = []
    labels: list[dict[str, Any]] = []
    junctions: list[dict[str, Any]] = []
    no_connects: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    rectangles: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    unsupported: set[str] = set()

    for item in root[1:]:
        if not isinstance(item, list) or not item:
            continue
        tag = _tag(item[0])
        if tag == "symbol":
            reference = property_value(item, "Reference")
            if reference:
                lib_id_node = _first(item, "lib_id")
                at = _first(item, "at")
                virtual_symbol = reference.startswith("#") or str(
                    lib_id_node[1] if lib_id_node and len(lib_id_node) > 1 else ""
                ).startswith("power:")
                symbols.append({
                    "kind": "symbol",
                    "reference": reference,
                    "value": property_value(item, "Value"),
                    "footprint": property_value(item, "Footprint"),
                    "lib_id": str(lib_id_node[1]) if lib_id_node and len(lib_id_node) > 1 else None,
                    "datasheet": property_value(item, "Datasheet"),
                    "is_power_symbol": virtual_symbol,
                    "virtual_symbol": virtual_symbol,
                    "footprint_exempt": virtual_symbol,
                    "position": _point(item),
                    "angle": float(at[3]) if at and len(at) > 3 else 0.0,
                    "properties": _properties(item),
                    "uuid": _uuid(item),
                    "mcp_ref": object_ref(path, "symbol", {"reference": reference}, _uuid(item)),
                })
        elif tag == "wire":
            pts = _first(item, "pts")
            xy = list(_children(pts, "xy")) if pts else []
            if len(xy) >= 2:
                wires.append({
                    "kind": "wire",
                    "start": [float(xy[0][1]), float(xy[0][2])],
                    "end": [float(xy[1][1]), float(xy[1][2])],
                    "uuid": _uuid(item),
                    "mcp_ref": object_ref(path, "wire", {"start": [float(xy[0][1]), float(xy[0][2])], "end": [float(xy[1][1]), float(xy[1][2])]}, _uuid(item)),
                })
        elif tag in {"label", "global_label", "hierarchical_label"}:
            position = _point(item)
            labels.append({"kind": "label", "label_type": tag, "text": str(item[1]), "position": position, "uuid": _uuid(item), "mcp_ref": object_ref(path, "label", {"text": str(item[1]), "label_type": tag, "position": position}, _uuid(item))})
        elif tag == "junction":
            position = _point(item)
            junctions.append({"kind": "junction", "position": position, "uuid": _uuid(item),
                              "mcp_ref": object_ref(path, "junction", {"position": position}, _uuid(item))})
        elif tag == "no_connect":
            position = _point(item)
            no_connects.append({"kind": "no_connect", "position": position, "uuid": _uuid(item), "mcp_ref": object_ref(path, "no_connect", {"position": position}, _uuid(item))})
        elif tag == "text":
            position = _point(item)
            text = str(item[1])
            texts.append({"kind": "text", "text": text, "position": position, "uuid": _uuid(item), "mcp_ref": object_ref(path, "text", {"text": text, "position": position}, _uuid(item))})
        elif tag == "rectangle":
            start, end = _point(item, "start"), _point(item, "end")
            rectangles.append({"kind": "rectangle", "start": start, "end": end, "uuid": _uuid(item), "mcp_ref": object_ref(path, "rectangle", {"start": start, "end": end}, _uuid(item))})
        elif tag == "group":
            members = _first(item, "members")
            groups.append({"kind": "functional_block", "name": str(item[1]) if len(item) > 1 else "",
                           "members": [str(value) for value in (members or [])[1:]], "uuid": _uuid(item)})
        elif tag in {"sheet", "bus", "bus_entry"}:
            unsupported.add(tag)

    raw = path.read_bytes()
    return {
        "success": True,
        "schematic_path": str(path.resolve()),
        "file_sha256": sha256_ref(raw),
        "single_sheet_supported": not unsupported,
        "unsupported_features": sorted(unsupported),
        "symbols": symbols,
        "wires": wires,
        "labels": labels,
        "junctions": junctions,
        "no_connects": no_connects,
        "texts": texts,
        "rectangles": rectangles,
        "groups": groups,
        "counts": {"symbols": len(symbols), "wires": len(wires), "labels": len(labels),
                   "junctions": len(junctions), "no_connects": len(no_connects),
                   "texts": len(texts), "rectangles": len(rectangles), "groups": len(groups)},
    }
