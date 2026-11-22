"""Per-component role records: neutral facts in, AI-authored roles out, closure checked.

No program classifies a component.  This module only

* exposes neutral facts per placed schematic symbol (``component_facts``): symbol and lib_id,
  value and fields, footprint geometry from the library, and every pin with its net and the other
  parts that net reaches;
* checks ``component_roles.v1`` records the AI wrote one by one (``component_role_closure``):
  every reference has exactly one record, every record has a valid source, a connector record
  carries its mounting, mating face and access intent, and an onboard-antenna record carries the
  antenna side.  The role itself is never second-guessed.

A record's ``needs_user`` question keeps the closure open; consumers ask all of them at once.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .library import footprint_info
from .object_binding import object_ref_id_for_reference
from .schematic import read_graph
from .schematic_projection import schematic_projection, topology_spec_items


COMPONENT_ROLES_SCHEMA = "component_roles.v1"
COMPONENT_FACTS_SCHEMA = "component_facts.v1"
ROLES = ("connector", "module", "ic", "protection", "power_conversion", "passive",
         "crystal_oscillator", "switch", "indicator", "electromechanical", "antenna",
         "mechanical", "test_point", "other")
#: Roles whose records must say whether the part carries an onboard antenna.
ANTENNA_DECLARING_ROLES = {"module", "ic", "antenna", "other"}
SOURCE_KINDS = ("datasheet", "web_page", "footprint_geometry", "ai_judgement", "user_confirmed")
#: Source kinds that cite a persisted ``source_refs.json`` row.
CITED_SOURCE_KINDS = {"datasheet", "web_page", "user_confirmed"}
MOUNTINGS = ("vertical", "right_angle", "stacked", "edge_mount", "panel_mount")
SIDE_EDGES = ("top", "bottom", "left", "right")
ACCESS_EDGES = (*SIDE_EDGES, "nearest", "internal", "stacked", "vertical")
PERPENDICULAR_DIRECTIONS = ("up", "down")
OPENING_DIRECTIONS = ("outward", "inward", *PERPENDICULAR_DIRECTIONS)
VALID_OPENINGS = {
    **{edge: {"outward", "inward"} for edge in (*SIDE_EDGES, "nearest")},
    "internal": {"inward", *PERPENDICULAR_DIRECTIONS},
    "stacked": set(PERPENDICULAR_DIRECTIONS),
    "vertical": set(PERPENDICULAR_DIRECTIONS),
}
#: Library-frame (front side, KiCad +y down) directions; ``up`` is out of the mounting face.
MATING_FACES = ("+x", "-x", "+y", "-y", "up")
IN_PLANE_FACES = ("+x", "-x", "+y", "-y")
_MPN_PROPERTIES = ("MPN", "Manufacturer_Part_Number", "Manufacturer Part Number", "MFR_PN")


# --- facts ------------------------------------------------------------------------------------

def schematic_components(schematic_path: Path | str) -> list[dict[str, Any]]:
    """Every placed symbol of a schematic snapshot, in footprint-assignment row shape.

    Rows carry ``reference``, ``symbol_uuid``, ``symbol_lib_id``, ``footprint_lib_id``, ``value``
    and ``exact_mpn`` (empty when the symbol has no MPN).  Power and other virtual symbols are
    left out: they are not components.
    """
    rows: list[dict[str, Any]] = []
    for symbol in read_graph(Path(schematic_path).expanduser().resolve())["symbols"]:
        if symbol.get("virtual_symbol") or not symbol.get("reference"):
            continue
        properties = {item.get("name"): item.get("value") for item in symbol.get("properties") or []
                      if isinstance(item, dict)}
        mpn = next((str(properties[name]).strip() for name in _MPN_PROPERTIES
                    if str(properties.get(name) or "").strip()), "")
        rows.append({"reference": str(symbol["reference"]), "symbol_uuid": symbol.get("uuid"),
                     "symbol_lib_id": str(symbol.get("lib_id") or ""),
                     "footprint_lib_id": str(symbol.get("footprint") or ""),
                     "value": str(symbol.get("value") or ""), "exact_mpn": mpn})
    return sorted(rows, key=lambda row: row["reference"])


def _bbox(points: list[list[float]]) -> dict[str, float] | None:
    if not points:
        return None
    xs, ys = [point[0] for point in points], [point[1] for point in points]
    return {"min_x_mm": min(xs), "min_y_mm": min(ys), "max_x_mm": max(xs), "max_y_mm": max(ys)}


def footprint_facts(lib_id: str, project_path: Path | str | None) -> dict[str, Any]:
    """Library-frame footprint geometry, or the reason it could not be read."""
    if not lib_id:
        return {"status": "no_footprint"}
    try:
        info = footprint_info(lib_id, project_path)
    except ValueError as exc:
        return {"status": "unresolved", "reason": str(exc)}
    pads = info.get("pads") or []
    contacts = [pad["position"] for pad in pads if pad.get("number") and pad.get("position")]
    return {
        "status": "resolved", "lib_id": lib_id, "pad_count": info.get("pad_count"),
        "pads": [{key: pad.get(key) for key in ("number", "type", "shape", "position", "size",
                                                 "drill")} for pad in pads],
        "holes": [{"position": pad.get("position"), "drill": pad.get("drill")} for pad in pads
                  if pad.get("type") == "np_thru_hole"],
        "pitch_candidates_mm": info.get("pitch_candidates_mm"),
        "numbered_pad_bbox_mm": _bbox(contacts),
        "fab_bbox_mm": info.get("fab_bbox_mm"),
        "courtyard_bbox_mm": info.get("courtyard_bbox_mm"),
    }


def component_facts(schematic_path: Path | str,
                    project_path: Path | str | None = None) -> dict[str, Any]:
    """``component_facts.v1``: the neutral facts the AI classifies each component from.

    Per component: reference, symbol lib_id, value, every field, the footprint's library geometry,
    and every pin with its net, the other references on that net and ``net_ends_here`` (the net
    joins no other component).  Nothing here says what a part is.
    """
    schematic = Path(schematic_path).expanduser().resolve()
    projection = schematic_projection(schematic)
    items = topology_spec_items(projection)
    records = {row["ref"]: row for row in projection["parts"]["components"].values()}
    fields_by_reference = {
        str(record.get("ref") or ""): {key.removeprefix("field:"): value
                                       for key, value in record.items()
                                       if key.startswith("field:")}
        for record in projection["parts"]["components"].values()}
    pins: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if item["kind"] != "net":
            continue
        references = {node["reference"] for node in item["nodes"]}
        for node in item["nodes"]:
            pins.setdefault(node["reference"], []).append({
                "pin": node.get("pin"), "pin_function": node.get("pin_function"),
                "pin_type": node.get("pin_type"), "net": item["name"],
                "other_references": sorted(references - {node["reference"]}),
                "net_ends_here": references == {node["reference"]}})
    no_connect = {(item["reference"], item["pin"]) for item in items if item["kind"] == "no_connect"}
    components = []
    for item in items:
        if item["kind"] != "component" or str(item["reference"]).startswith("#"):
            continue
        reference = item["reference"]
        rows = sorted(pins.get(reference, []), key=lambda row: str(row["pin"]))
        for row in rows:
            row["no_connect"] = (reference, row["pin"]) in no_connect
        components.append({
            "reference": reference, "object_ref_id": item["object_ref_id"],
            "symbol_lib_id": item["lib_id"], "value": item["value"], "mpn": item["mpn"],
            "fields": fields_by_reference.get(reference, {}),
            "dnp": "property:dnp" in records[reference],
            "on_board": "property:exclude_from_board" not in records[reference],
            "footprint": footprint_facts(item["footprint"] or "", project_path or schematic.parent),
            "pins": rows,
        })
    return {"schema_version": COMPONENT_FACTS_SCHEMA, "schematic_path": str(schematic),
            "components": components}


# --- records ----------------------------------------------------------------------------------

def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _non_negative(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)) and value >= 0)


def connector_access_errors(access: dict[str, Any]) -> list[str]:
    """Errors of one connector record's ``connector`` object (mounting, face and access)."""
    if not isinstance(access, dict):
        return ["connector must be an object"]
    errors: list[str] = []
    if access.get("mounting") not in MOUNTINGS:
        errors.append("connector.mounting must be one of " + ", ".join(MOUNTINGS))
    face = access.get("mating_face")
    if face not in MATING_FACES:
        errors.append("connector.mating_face must be one of " + ", ".join(MATING_FACES))
    edge_access = access.get("edge_access")
    if edge_access not in {"required", "preferred", "not_required"}:
        errors.append("connector.edge_access must be required, preferred or not_required")
    if edge_access == "not_required":
        if not _nonempty(access.get("justification")):
            errors.append("connector.edge_access=not_required requires a justification")
        return errors
    edge, opening = access.get("access_edge"), access.get("opening_direction")
    if edge not in ACCESS_EDGES:
        errors.append("connector.access_edge must be one of " + ", ".join(ACCESS_EDGES))
    if opening not in OPENING_DIRECTIONS:
        errors.append("connector.opening_direction must be one of " + ", ".join(OPENING_DIRECTIONS))
    if edge in VALID_OPENINGS and opening in OPENING_DIRECTIONS and opening not in VALID_OPENINGS[edge]:
        errors.append(f"connector.access_edge={edge} does not allow opening_direction={opening}")
    # The record contradicts itself, not the AI's classification: an opening out of the board side
    # needs a face out of the mounting face, and an in-plane opening needs an in-plane face.
    if face == "up" and opening in {"outward", "inward"}:
        errors.append("connector.mating_face=up opens out of the board side; opening_direction "
                      "must be up or down")
    if face in IN_PLANE_FACES and opening in PERPENDICULAR_DIRECTIONS:
        errors.append(f"connector.mating_face={face} opens in the board plane; opening_direction "
                      "must be outward or inward")
    for key in ("cable_keepout_mm", "max_edge_gap_mm", "edge_margin_mm"):
        if key in access and not _non_negative(access[key]):
            errors.append(f"connector.{key} must be a non-negative number")
    if "along_mm" in access and not isinstance(access["along_mm"], (int, float)):
        errors.append("connector.along_mm must be a number")
    return errors


def role_record_errors(record: Any, source_ids: set[str] | None = None) -> list[str]:
    """Shape and source errors of one record; ``source_ids`` resolves cited sources."""
    if not isinstance(record, dict):
        return ["record must be an object"]
    errors: list[str] = []
    reference = record.get("reference")
    if not _nonempty(reference):
        return ["reference is required"]
    if record.get("object_ref_id") != object_ref_id_for_reference(reference):
        errors.append(f"object_ref_id must be {object_ref_id_for_reference(reference)}")
    role = record.get("role")
    if role not in ROLES:
        errors.append("role must be one of " + ", ".join(ROLES))
    if not _nonempty(record.get("description")):
        errors.append("description is required")
    sources = record.get("sources")
    if not isinstance(sources, list) or not sources:
        errors.append("sources must be a non-empty array")
        sources = []
    for index, source in enumerate(sources):
        label = f"sources[{index}]"
        if not isinstance(source, dict):
            errors.append(f"{label} must be an object")
            continue
        kind = source.get("kind")
        if kind not in SOURCE_KINDS:
            errors.append(f"{label}.kind must be one of " + ", ".join(SOURCE_KINDS))
        if not _nonempty(source.get("reasoning")):
            errors.append(f"{label}.reasoning is required")
        source_ref = source.get("source_ref")
        if kind in CITED_SOURCE_KINDS:
            if not _nonempty(source_ref):
                errors.append(f"{label}: a {kind} source cites a persisted source_ref")
            elif source_ids is not None and str(source_ref).partition("#")[0] not in source_ids:
                errors.append(f"{label}: unresolved source_ref {source_ref} (not a source_id in "
                              "the source_refs given)")
        elif source_ref is not None:
            errors.append(f"{label}: a {kind} source has no source_ref")
    access = record.get("connector")
    if role == "connector":
        errors.extend(connector_access_errors(access))
    elif access is not None:
        errors.append("only a connector record carries connector")
    antenna = record.get("onboard_antenna")
    if role in ANTENNA_DECLARING_ROLES and not isinstance(antenna, bool):
        errors.append(f"a {role} record must state onboard_antenna (true or false)")
    elif antenna is not None and not isinstance(antenna, bool):
        errors.append("onboard_antenna must be a boolean")
    if antenna is True:
        if record.get("antenna_side") not in IN_PLANE_FACES:
            errors.append("an onboard antenna needs antenna_side (library frame: "
                          + ", ".join(IN_PLANE_FACES) + ")")
    elif "antenna_side" in record:
        errors.append("antenna_side is only for onboard_antenna=true")
    if "needs_user" in record and not _nonempty(record["needs_user"]):
        errors.append("needs_user must be a non-empty question")
    return errors


def role_records(document: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Records keyed by reference (the first one when a reference repeats)."""
    result: dict[str, dict[str, Any]] = {}
    for item in (document or {}).get("items") or []:
        if isinstance(item, dict) and _nonempty(item.get("reference")):
            result.setdefault(str(item["reference"]), item)
    return result


def component_role_closure(document: dict[str, Any] | None, references: list[str] | set[str],
                           source_ids: set[str] | None = None) -> dict[str, Any]:
    """Closure of ``component_roles.v1`` over ``references`` (every placed component).

    ``errors`` are invalid or duplicate records and records for unknown references; ``missing``
    are references without a record; ``questions`` are the records still waiting for the user.
    ``closed`` holds only when all three are empty.
    """
    errors: list[str] = []
    if document is None:
        document = {"items": []}
    elif document.get("schema_version") != COMPONENT_ROLES_SCHEMA:
        errors.append(f"component roles must use {COMPONENT_ROLES_SCHEMA}")
    expected = set(references)
    seen: set[str] = set()
    for index, record in enumerate(document.get("items") or []):
        label = f"component_roles.items[{index}]"
        errors.extend(f"{label}: {error}" for error in role_record_errors(record, source_ids))
        reference = record.get("reference") if isinstance(record, dict) else None
        if not _nonempty(reference):
            continue
        if reference in seen:
            errors.append(f"{label}: duplicate record for {reference}")
        seen.add(reference)
        if reference not in expected:
            errors.append(f"{label}: {reference} is not a placed component")
    records = role_records(document)
    questions = [{"reference": reference, "question": records[reference]["needs_user"]}
                 for reference in sorted(records) if _nonempty(records[reference].get("needs_user"))]
    missing = sorted(expected - seen)
    return {"errors": errors, "missing": missing, "questions": questions,
            "closed": not errors and not missing and not questions,
            "connectors": sorted(reference for reference, record in records.items()
                                 if record.get("role") == "connector"),
            "antennas": sorted(reference for reference, record in records.items()
                               if record.get("onboard_antenna") is True)}
