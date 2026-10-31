"""Symbol library authoring: derive a new part from an existing library symbol, or build a
project-local symbol from a vendor pin table.

A fixed-output variant of a part (ME6211C15 from ME6211C18, a resistor value, a voltage option)
shares the base symbol's graphics and pins and differs only in its fields.  KiCad models that as a
derived symbol, ``(symbol "NEW" (extends "BASE") (property ...) ...)``; this module writes one in
that exact form, copying each field's placement and effects from the base so the variant renders
identically, and verifies the result resolves through the same flattening used for schematic
embedding.  The edit is text-level so the rest of the library keeps KiCad's own formatting.

A module with no vendor KiCad symbol (a stamp module described only by a pin table in the vendor
schematic) gets a plain rectangular single-unit symbol written into ``<project>/libraries/``.  The
pin table must come from a persisted vendor source and the symbol must be required by a user lock;
the symbol pins are checked against the chosen footprint's pads before anything is written, the
project ``sym-lib-table``/``fp-lib-table`` gain ``${KIPRJMOD}`` entries, and the symbol's provenance
is recorded in ``libraries/manifest.json`` (``project_library_manifest.v1``).
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..core.sexpr_lite import children as _children, loads, text as _sexpr_text
from ..sch.component_preferences import record as record_preferences
from ..core.fileio import is_within, write_json_atomic, write_text_atomic
from ..sch.footprint_pad_roles import MANIFEST_RELATIVE_PATH, MANIFEST_SCHEMA
from ..sch.generation_artifact_schemas import load_public_schema, schema_errors
from ..core.hash_utils import canonical_json_bytes, file_sha256, sha256_ref
from ..sch.library import (SymbolLibraryDocument, block_end, footprint_info, resolved_symbol,
                           symbol_info, top_level_symbol_spans, validate_symbol_footprint_contract,
                           validate_symbol_footprint_data)
from ..runtime.mcp_runtime import mcp
from ..core.models import ComponentPreferenceOperation, ContractModel
from ..runtime.server_core import error_response

_PROPERTY_HEAD_RE = re.compile(r'\(property\s+"((?:[^"\\]|\\.)*)"\s+"((?:[^"\\]|\\.)*)"')
_FORBIDDEN_NAME_CHARS = set(':"\\/') | {"\n", "\r", "\t"}


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


def _child_blocks(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Spans of the direct child s-expressions of the block ``text[start:end]``."""
    spans: list[tuple[int, int]] = []
    index = start + 1
    while index < end - 1:
        char = text[index]
        if char == '"':
            index += 1
            while index < end and text[index] != '"':
                index += 2 if text[index] == "\\" else 1
            index += 1
        elif char == "(":
            child_end = block_end(text, index)
            spans.append((index, child_end))
            index = child_end
        else:
            index += 1
    return spans


def _block_indent(text: str, start: int) -> str:
    line_start = text.rfind("\n", 0, start) + 1
    return text[line_start:start]


def _validate_symbol_name(name: str) -> None:
    if not name or name != name.strip() or any(char in _FORBIDDEN_NAME_CHARS for char in name):
        raise ValueError(f"invalid symbol name: {name!r}")


def derive_symbol_text(text: str, base_symbol: str, symbol_name: str,
                       properties: dict[str, str]) -> tuple[str, str]:
    """Return ``(new_library_text, derived_block_text)`` with the derived symbol after its base."""
    _validate_symbol_name(symbol_name)
    spans = top_level_symbol_spans(text)
    if base_symbol not in spans:
        raise ValueError(f"base symbol not found in library: {base_symbol}")
    if symbol_name in spans:
        raise ValueError(f"symbol already exists in library: {symbol_name}")
    start, end = spans[base_symbol]
    indent = _block_indent(text, start)
    child_indent = indent + ("\t" if "\t" in indent or not indent else "  ")

    overrides = {"Value": symbol_name, **properties}
    lines = [f"{indent}(symbol {_quote(symbol_name)}", f"{child_indent}(extends {_quote(base_symbol)})"]
    seen: set[str] = set()
    template: str | None = None
    for child_start, child_end in _child_blocks(text, start, end):
        block = text[child_start:child_end]
        head = _PROPERTY_HEAD_RE.match(block)
        if head is None:
            continue
        name = _unquote(head.group(1))
        seen.add(name)
        if name in overrides:
            block = (block[:head.start(2) - 1] + _quote(overrides[name])
                     + block[head.end(2) + 1:])
        if template is None or name == "Datasheet":
            template = block
        lines.append(f"{child_indent}{block}")
    for name, value in overrides.items():
        if name in seen:
            continue
        if template is None:
            raise ValueError("base symbol has no property to use as a field template")
        # New fields take the hidden-field layout of the base's Datasheet field.
        head = _PROPERTY_HEAD_RE.match(template)
        block = ("(property " + _quote(name) + " " + _quote(value)
                 + template[head.end():])
        lines.append(f"{child_indent}{block}")
    lines.append(f"{child_indent}(embedded_fonts no)")
    lines.append(f"{indent})")
    derived = "\n".join(lines)
    return text[:end] + "\n" + derived + text[end:], derived


@mcp.tool()
def derive_library_symbol(library_path: str, base_symbol: str, symbol_name: str,
                          properties: dict[str, str] | None = None,
                          expected_sha256: str | None = None,
                          dry_run: bool = True) -> dict[str, Any]:
    """Add a KiCad derived symbol `(extends base_symbol)` to a .kicad_sym library.

    Use for part variants that share the base's graphics and pins (e.g. a fixed-voltage LDO
    option). Value defaults to `symbol_name`; `properties` overrides or adds fields, and new
    fields copy the base Datasheet field's hidden layout. The result is re-read and must resolve.
    `expected_sha256` guards against concurrent library edits.
    """
    try:
        path = Path(library_path).expanduser().resolve()
        if path.suffix != ".kicad_sym":
            raise ValueError("library_path must end in .kicad_sym")
        before_sha256 = file_sha256(path)
        if expected_sha256 and expected_sha256 != before_sha256:
            return {"success": False, "error": "stale_library",
                    "expected_sha256": expected_sha256, "actual_sha256": before_sha256}
        text = path.read_text(encoding="utf-8")
        updated, derived = derive_symbol_text(text, base_symbol, symbol_name, dict(properties or {}))
        loads(updated)
        result: dict[str, Any] = {
            "success": True, "dry_run": dry_run, "library_path": str(path),
            "symbol": symbol_name, "extends": base_symbol,
            "before_sha256": before_sha256, "derived_symbol": derived,
        }
        if dry_run:
            return result
        write_text_atomic(path, updated)
        symbol, chain = resolved_symbol(SymbolLibraryDocument(path, path.stat().st_mtime_ns),
                                         symbol_name)
        resolved = {str(item[1]): str(item[2]) for item in symbol[2:]
                    if isinstance(item, list) and item and str(item[0]) == "property"
                    and len(item) >= 3}
        return {**result, "after_sha256": file_sha256(path), "inheritance_chain": chain,
                "properties": resolved}
    except Exception as exc:
        return error_response(exc)


PIN_ELECTRICAL_TYPES = ("input", "output", "bidirectional", "tri_state", "passive", "free",
                        "unspecified", "power_in", "power_out", "open_collector", "open_emitter",
                        "no_connect")
_GRID = 2.54
_PIN_LENGTH = 2.54
_LIB_TABLE_VERSION = 7
_SYMBOL_LIB_HEADER = ('(kicad_symbol_lib\n\t(version 20251024)\n\t(generator "kicad_auto_mcp")\n'
                      '\t(generator_version "10.0")\n')


class PinTableRow(ContractModel):
    """One symbol pin, copied from the vendor pin table."""

    number: str = Field(min_length=1, description="Footprint pad number this pin lands on.")
    name: str = Field(min_length=1, description="Pin name from the vendor table; '~' for none.")
    electrical_type: Literal[PIN_ELECTRICAL_TYPES] = Field(  # type: ignore[valid-type]
        description="KiCad pin electrical type.")
    side: Literal["left", "right", "top", "bottom"] | None = Field(
        default=None, description="Body side; rows without one fill left then right in table order.")


class PinTableSource(ContractModel):
    """The persisted vendor source row the pin table was read from."""

    source_id: str = Field(pattern=r"^source\.", description="source_refs row id.")
    sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    local_path: str = Field(min_length=1, description="Project-relative path of the persisted file.")
    locator: str | None = Field(default=None, description="Page/table of the pin table.")


class ProjectLibrary(ContractModel):
    """A project footprint library the footprint lives in, registered in fp-lib-table."""

    nickname: str = Field(min_length=1)
    path: str = Field(min_length=1, description="Project-relative .pretty directory.")


def _fmt(value: float) -> str:
    rounded = round(value, 4)
    return str(int(rounded)) if rounded == int(rounded) else repr(rounded)


def _field_block(name: str, value: str, at: tuple[float, float], *, hidden: bool,
                 justify: str | None = None) -> str:
    lines = [f"\t\t(property {_quote(name)} {_quote(value)}",
             f"\t\t\t(at {_fmt(at[0])} {_fmt(at[1])} 0)"]
    if hidden:
        lines.append("\t\t\t(hide yes)")
    lines += ["\t\t\t(effects", "\t\t\t\t(font", "\t\t\t\t\t(size 1.27 1.27)", "\t\t\t\t)"]
    if justify:
        lines.append(f"\t\t\t\t(justify {justify})")
    lines += ["\t\t\t)", "\t\t)"]
    return "\n".join(lines)


def _pin_block(row: dict[str, Any], at: tuple[float, float], angle: int) -> str:
    font = "\t\t\t\t\t(font\n\t\t\t\t\t\t(size 1.27 1.27)\n\t\t\t\t\t)"
    return "\n".join([
        f"\t\t\t(pin {row['electrical_type']} line",
        f"\t\t\t\t(at {_fmt(at[0])} {_fmt(at[1])} {angle})",
        f"\t\t\t\t(length {_fmt(_PIN_LENGTH)})",
        f"\t\t\t\t(name {_quote(row['name'])}\n\t\t\t\t\t(effects\n{font}\n\t\t\t\t\t)\n\t\t\t\t)",
        f"\t\t\t\t(number {_quote(row['number'])}\n\t\t\t\t\t(effects\n{font}\n\t\t\t\t\t)\n\t\t\t\t)",
        "\t\t\t)",
    ])


def _snap_up(value: float, step: float) -> float:
    return math.ceil(round(value / step, 6)) * step


def normalized_pin_table(pins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate the table and give every row a side; rows keep table order within a side."""
    rows = [{"number": str(pin["number"]).strip(), "name": str(pin["name"]).strip(),
             "electrical_type": str(pin["electrical_type"]), "side": pin.get("side")}
            for pin in pins]
    if not rows:
        raise ValueError("pins is empty")
    numbers = [row["number"] for row in rows]
    duplicates = sorted({number for number in numbers if numbers.count(number) > 1})
    if duplicates:
        raise ValueError("pin numbers must be unique; duplicated: " + ", ".join(duplicates))
    for row in rows:
        if not row["number"] or not row["name"]:
            raise ValueError("every pin needs a number and a name ('~' for none)")
        if row["electrical_type"] not in PIN_ELECTRICAL_TYPES:
            raise ValueError(f"pin {row['number']}: unknown electrical_type {row['electrical_type']}")
    unsided = [row for row in rows if not row["side"]]
    half = math.ceil(len(unsided) / 2)
    for index, row in enumerate(unsided):
        row["side"] = "left" if index < half else "right"
    return rows


def pin_table_symbol_text(symbol_name: str, rows: list[dict[str, Any]],
                          properties: dict[str, str]) -> str:
    """One single-unit rectangular KiCad 10 symbol block whose pin ends sit on the 2.54 mm grid."""
    _validate_symbol_name(symbol_name)
    sides = {side: [row for row in rows if row["side"] == side]
             for side in ("left", "right", "top", "bottom")}
    char = 1.27 * 0.75  # approximate glyph advance of a 1.27 mm font
    longest = {side: max((len(row["name"]) for row in items), default=0)
               for side, items in sides.items()}
    width = max(10.16, _snap_up((longest["left"] + longest["right"]) * char + 5.08, 2 * _GRID),
                _snap_up((max(len(sides["top"]), len(sides["bottom"])) + 1) * _GRID, 2 * _GRID))
    rows_tall = max(len(sides["left"]), len(sides["right"]), 1)
    vertical_names = max(longest["top"], longest["bottom"])
    top_y = _snap_up((rows_tall - 1) / 2 * _GRID, _GRID)
    body_top = top_y + _GRID + (_snap_up(vertical_names * char, _GRID) if sides["top"] else 0)
    body_bottom = top_y - (rows_tall - 1) * _GRID - _GRID - (
        _snap_up(vertical_names * char, _GRID) if sides["bottom"] else 0)
    half_width = width / 2
    pins: list[str] = []
    for index, row in enumerate(sides["left"]):
        pins.append(_pin_block(row, (-half_width - _PIN_LENGTH, top_y - index * _GRID), 0))
    for index, row in enumerate(sides["right"]):
        pins.append(_pin_block(row, (half_width + _PIN_LENGTH, top_y - index * _GRID), 180))
    for side, y, angle in (("top", body_top + _PIN_LENGTH, 270),
                           ("bottom", body_bottom - _PIN_LENGTH, 90)):
        items = sides[side]
        start = -_snap_up((len(items) - 1) / 2 * _GRID, _GRID)
        pins.extend(_pin_block(row, (start + index * _GRID, y), angle)
                    for index, row in enumerate(items))
    fields = {"Reference": "U", "Value": symbol_name, "Footprint": "", "Datasheet": "~",
              "Description": "", **properties}
    blocks = [f"\t(symbol {_quote(symbol_name)}",
              "\t\t(exclude_from_sim no)\n\t\t(in_bom yes)\n\t\t(on_board yes)"]
    label_y = body_top + _GRID if not sides["top"] else body_top + _PIN_LENGTH + _GRID * 2
    for name, value in fields.items():
        if name == "Reference":
            blocks.append(_field_block(name, value, (-half_width, label_y + _GRID), hidden=False,
                                       justify="left"))
        elif name == "Value":
            blocks.append(_field_block(name, value, (-half_width, label_y), hidden=False,
                                       justify="left"))
        else:
            blocks.append(_field_block(name, value, (0, 0), hidden=True))
    blocks.append("\n".join([
        f"\t\t(symbol {_quote(symbol_name + '_0_1')}",
        "\t\t\t(rectangle",
        f"\t\t\t\t(start {_fmt(-half_width)} {_fmt(body_top)})",
        f"\t\t\t\t(end {_fmt(half_width)} {_fmt(body_bottom)})",
        "\t\t\t\t(stroke\n\t\t\t\t\t(width 0.254)\n\t\t\t\t\t(type default)\n\t\t\t\t)",
        "\t\t\t\t(fill\n\t\t\t\t\t(type background)\n\t\t\t\t)",
        "\t\t\t)",
        "\t\t)",
    ]))
    blocks.append("\n".join([f"\t\t(symbol {_quote(symbol_name + '_1_1')}", *pins, "\t\t)"]))
    blocks.append("\t\t(embedded_fonts no)\n\t)")
    return "\n".join(blocks)


def _library_with_symbol(existing: str | None, symbol_name: str, block: str) -> str:
    if existing is None:
        return _SYMBOL_LIB_HEADER + block + "\n)\n"
    if symbol_name in top_level_symbol_spans(existing):
        raise ValueError(f"symbol already exists in library: {symbol_name}")
    end = existing.rstrip().rfind(")")
    return existing[:end].rstrip() + "\n" + block + "\n)\n"


def _table_with_library(existing: str | None, kind: str, nickname: str, uri: str) -> str | None:
    """The table text with ``nickname`` registered, or None when it already points at ``uri``."""
    head = "sym_lib_table" if kind == "symbol" else "fp_lib_table"
    entry = (f'\t(lib (name {_quote(nickname)})(type "KiCad")(uri {_quote(uri)})'
             '(options "")(descr ""))')
    if existing is None:
        return f"({head}\n\t(version {_LIB_TABLE_VERSION})\n{entry}\n)\n"
    for node in _children(loads(existing), "lib"):
        if _sexpr_text(node, "name") == nickname:
            if _sexpr_text(node, "uri") == uri:
                return None
            raise ValueError(f"project {head} already maps {nickname} to "
                             f"{_sexpr_text(node, 'uri')}, not {uri}")
    end = existing.rstrip().rfind(")")
    return existing[:end].rstrip() + "\n" + entry + "\n)\n"


def _verified_source(project: Path, source: dict[str, Any]) -> dict[str, Any]:
    # Materialized sources are symlinks into the global library's blob store, so containment is
    # checked on the normalized project path, not on the resolved link target.
    root = project.resolve()
    local = Path(os.path.normpath(root / source["local_path"]))
    if not local.is_relative_to(root) or not local.is_file():
        raise ValueError(f"vendor_source_not_persisted: {source['local_path']} is not a file in "
                         "the project; persist it with source_store.py add or ingest-private")
    actual = file_sha256(local)
    if actual != source["sha256"]:
        raise ValueError(f"vendor_source_hash_mismatch: {source['local_path']} hashes to {actual}")
    return {key: value for key, value in source.items() if value is not None}


def _manifest_with(manifest: dict[str, Any] | None, symbol_entry: dict[str, Any],
                   footprint_entry: dict[str, Any] | None) -> dict[str, Any]:
    document = dict(manifest or {"schema_version": MANIFEST_SCHEMA})
    symbols = [item for item in document.get("symbols", [])
               if item.get("lib_id") != symbol_entry["lib_id"]]
    document["symbols"] = sorted([*symbols, symbol_entry], key=lambda item: item["lib_id"])
    if footprint_entry:
        footprints = list(document.get("footprints", []))
        current = next((item for item in footprints if item.get("lib_id") == footprint_entry["lib_id"]),
                       None)
        if current is None:
            footprints.append(footprint_entry)
        else:
            footprints[footprints.index(current)] = {**current, **footprint_entry}
        document["footprints"] = sorted(footprints, key=lambda item: str(item.get("lib_id")))
    errors = schema_errors(document, load_public_schema(MANIFEST_SCHEMA))
    if errors:
        raise ValueError("libraries/manifest.json would not match project_library_manifest.v1: "
                         + "; ".join(errors[:10]))
    return document


@mcp.tool()
def create_project_symbol_from_pin_table(
    project_dir: str, library_nickname: str, symbol_name: str, pins: list[PinTableRow],
    footprint_lib_id: str, vendor_source: PinTableSource, user_lock_id: str,
    properties: dict[str, str] | None = None, footprint_library: ProjectLibrary | None = None,
    allowed_unconnected_pad_numbers: list[str] | None = None,
    footprint_metadata: dict[str, Any] | None = None, dry_run: bool = True,
) -> dict[str, Any]:
    """Build a project-local symbol from a vendor pin table for a part with no KiCad symbol.

    Only when a user lock requires it (`user_lock_id`, a project_spec lock) and the table comes
    from a persisted source (`vendor_source`, a source_refs row; its file must hash to sha256).
    Writes `<project>/libraries/<library_nickname>.kicad_sym`, registers it (and
    `footprint_library`, an existing project .pretty) in the project sym/fp-lib-table with
    ${KIPRJMOD} URIs, and records provenance in `libraries/manifest.json`
    (project_library_manifest.v1; `footprint_metadata` is merged into the
    footprint's entry). Pins must match the footprint's pads exactly (pin-pad contract; list
    mechanical pads in allowed_unconnected_pad_numbers) or nothing is written. Fields default to
    Reference=U, Value=symbol_name, Footprint=footprint_lib_id; `properties` adds/overrides (MPN).
    """
    try:
        project = Path(project_dir).expanduser().resolve()
        if not any(project.glob("*.kicad_pro")):
            raise ValueError(f"project_dir has no .kicad_pro: {project}")
        _validate_symbol_name(library_nickname)
        if not user_lock_id.strip():
            raise ValueError("user_lock_id is required: a project symbol needs a user lock")
        rows = normalized_pin_table([pin.model_dump() if hasattr(pin, "model_dump") else dict(pin)
                                     for pin in pins])
        source_row = vendor_source.model_dump() if hasattr(vendor_source, "model_dump") \
            else dict(vendor_source)
        source = _verified_source(project, source_row)
        library = (footprint_library.model_dump() if hasattr(footprint_library, "model_dump")
                   else footprint_library)
        nickname = footprint_lib_id.split(":", 1)[0]
        if library and library["nickname"] != nickname:
            raise ValueError(f"footprint_library.nickname {library['nickname']} does not match "
                             f"footprint_lib_id {footprint_lib_id}")
        if library:
            pretty = (project / library["path"]).resolve()
            if not is_within(pretty, project) or not pretty.is_dir():
                raise ValueError(f"footprint_library.path is not a directory in the project: "
                                 f"{library['path']}")
            footprint_file = pretty / f"{footprint_lib_id.split(':', 1)[1]}.kicad_mod"
            footprint = footprint_info(footprint_lib_id, project, _index={"items": [{
                "lib_id": footprint_lib_id, "library": nickname,
                "name": footprint_lib_id.split(":", 1)[1], "path": str(footprint_file)}]})
        else:
            footprint = footprint_info(footprint_lib_id, project)
        symbol_lib_id = f"{library_nickname}:{symbol_name}"
        symbol_pins = [{"number": row["number"], "unit": 1, "type": row["electrical_type"],
                        "hidden": False} for row in rows]
        contract = validate_symbol_footprint_data(
            symbol_lib_id, footprint_lib_id, {"pins": symbol_pins}, footprint,
            allowed_unconnected_pad_numbers)
        fields = {"Footprint": footprint_lib_id, **dict(properties or {})}
        block = pin_table_symbol_text(symbol_name, rows, fields)
        library_path = project / "libraries" / f"{library_nickname}.kicad_sym"
        existing = library_path.read_text(encoding="utf-8") if library_path.is_file() else None
        library_text = _library_with_symbol(existing, symbol_name, block)
        loads(library_text)
        tables: dict[Path, str | None] = {
            project / "sym-lib-table": _table_with_library(
                (project / "sym-lib-table").read_text(encoding="utf-8")
                if (project / "sym-lib-table").is_file() else None,
                "symbol", library_nickname, f"${{KIPRJMOD}}/libraries/{library_nickname}.kicad_sym"),
        }
        if library:
            fp_table = project / "fp-lib-table"
            tables[fp_table] = _table_with_library(
                fp_table.read_text(encoding="utf-8") if fp_table.is_file() else None,
                "footprint", library["nickname"],
                "${KIPRJMOD}/" + Path(library["path"]).as_posix().strip("/"))
        manifest_path = project / MANIFEST_RELATIVE_PATH
        manifest = (json.loads(manifest_path.read_text(encoding="utf-8"))
                    if manifest_path.is_file() else None)
        symbol_entry = {
            "lib_id": symbol_lib_id, "footprint_lib_id": footprint_lib_id, "source": source,
            "user_lock_id": user_lock_id.strip(), "pin_count": len(rows),
            "pin_table_sha256": sha256_ref(canonical_json_bytes(rows)),
        }
        if fields.get("MPN"):
            symbol_entry["mpn"] = fields["MPN"]
        footprint_entry = None
        if library or footprint_metadata:
            footprint_entry = {**(footprint_metadata or {}), "lib_id": footprint_lib_id}
            if library:
                footprint_entry.setdefault("source", source)
        manifest_document = _manifest_with(manifest, symbol_entry, footprint_entry)
        result: dict[str, Any] = {
            "success": contract["valid"], "dry_run": dry_run, "symbol_lib_id": symbol_lib_id,
            "library_path": str(library_path), "pin_count": len(rows),
            "pin_sides": {side: sum(1 for row in rows if row["side"] == side)
                          for side in ("left", "right", "top", "bottom")},
            "contract": {key: contract[key] for key in ("valid", "issues",
                                                        "allowed_unconnected_pad_numbers")},
            "tables_to_write": sorted(path.name for path, text in tables.items() if text),
            "manifest_path": str(manifest_path),
        }
        if not contract["valid"]:
            return {**result, "error": "pin_pad_contract_failed",
                    "message": "symbol pins and footprint pads differ; nothing was written"}
        if dry_run:
            return result
        library_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(library_path, library_text)
        for path, text in tables.items():
            if text:
                write_text_atomic(path, text)
        write_json_atomic(manifest_path, manifest_document)
        resolved = symbol_info(symbol_lib_id, project)
        table_contract = validate_symbol_footprint_contract(
            symbol_lib_id, footprint_lib_id, allowed_unconnected_pad_numbers, project)
        return {**result, "success": table_contract["valid"],
                "table_resolved": {"symbol": resolved["path"],
                                   "contract_valid": table_contract["valid"]},
                "library_sha256": file_sha256(library_path),
                "manifest_sha256": file_sha256(manifest_path)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def record_component_preferences(
    project_dir: str | None, scope: Literal["project", "global"],
    operations: list[ComponentPreferenceOperation], expected_snapshot_sha256: str | None,
    user_confirmed: bool = False,
) -> dict[str, Any]:
    """Add, replace, remove or promote component preferences; the only writer of both tables.

    scope=project writes <project_dir>/component-preferences.json; scope=global writes the global
    library table and needs user_confirmed=true. expected_snapshot_sha256 is the table's
    snapshot_ref from resolve_component_preferences or the last write, null while the table does
    not exist; a mismatch returns stale_snapshot.
    ops: add{entry}; replace{id, entry}; remove{id}; promote{id of a project entry} (scope=global
    with project_dir). A second must/prefer for the same category, match and tags is refused;
    replace it instead. source user_request quotes the user's statement; user_confirmed needs
    user_confirmed=true; an AI's own selection is never recorded. Returns the new snapshot_ref.
    """
    try:
        rows = [item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
                for item in operations or []]
        return record_preferences(project_dir, scope, rows, expected_snapshot_sha256, user_confirmed)
    except Exception as exc:
        return error_response(exc)
