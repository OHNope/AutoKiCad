"""The project's assembly-order decision file, ``pcb-assembly-order.json``.

The file records what a person decided for this board's assembly order and is committed with
the project, next to ``pcb-fabrication-profile.json``: which vendor part each reference gets,
substitutions (with their evidence and the user's confirmation), references left for hand
soldering, quantities and order options, fabrication-profile overrides, manual placement
corrections and placements checked in the vendor's viewer.  Vendor part numbers live here
rather than in the schematic, so recording a decision never invalidates a schematic review.

Every write is guarded by the hash of the file it replaces.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

from ..core.fileio import json_text, write_bytes_atomic
from ..core.hash_utils import sha256_ref


ORDER_FILE = "pcb-assembly-order.json"
SCHEMA = "pcb_assembly_order.v1"
VENDORS = {"jlcpcb"}
EXCLUSION_REASONS = {"hand_solder", "no_stock", "not_assembled", "customer_supplied", "other"}
ORDER_FIELDS = {
    "pcb_quantity": int, "assembly_quantity": int, "assembly_type": str, "assembly_side": str,
    "product_description": str, "cpl_origin": str, "basename": str, "notes": str,
    "min_body_gap_mm": float,
}
ORDER_CHOICES = {
    "assembly_type": {"economic", "standard"},
    "assembly_side": {"top", "bottom", "both"},
    "cpl_origin": {"absolute", "board_lower_left"},
}
OPS = {"set_order", "assign_part", "substitute_part", "clear_assignment", "exclude", "include",
       "override_fabrication", "override_placement", "clear_placement_override", "confirm_placement"}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def empty_order(vendor: str) -> dict[str, Any]:
    return {"schema_version": SCHEMA, "vendor": vendor,
            "order": {"pcb_quantity": None, "assembly_quantity": None, "assembly_type": "economic",
                      "assembly_side": "top", "product_description": None, "cpl_origin": "absolute"},
            "assignments": [], "exclusions": [], "fabrication_overrides": [],
            "placement_overrides": [], "placement_confirmations": [], "history": []}


def order_path(project_dir: Path) -> Path:
    return project_dir / ORDER_FILE


def load_order(project_dir: Path, vendor: str = "jlcpcb") -> tuple[dict[str, Any], str | None]:
    """Return the decision file (or an empty one) and its sha256, None when absent."""
    path = order_path(project_dir)
    if not path.is_file():
        return empty_order(vendor), None
    data = path.read_bytes()
    try:
        order = json.loads(data)
    except ValueError as exc:
        raise ValueError(f"{path.name} is not valid JSON: {exc}") from exc
    if order.get("schema_version") != SCHEMA:
        raise ValueError(f"{path.name} schema_version must be {SCHEMA}")
    if order.get("vendor") != vendor:
        raise ValueError(f"{path.name} is for vendor {order.get('vendor')!r}, not {vendor!r}")
    base = empty_order(vendor)
    for key, value in base.items():
        order.setdefault(key, value)
    for key, value in base["order"].items():
        order["order"].setdefault(key, value)
    return order, sha256_ref(data)


def _refs(op: dict[str, Any], index: int) -> list[str]:
    refs = op.get("refs")
    if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r.strip() for r in refs):
        raise ValueError(f"decisions[{index}].refs must be a non-empty list of references")
    return sorted({ref.strip() for ref in refs})


def _text(op: dict[str, Any], name: str, index: int, *, required: bool = True) -> str | None:
    value = op.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"decisions[{index}].{name} must be a non-empty string")
    return value.strip()


def _vendor_part(op: dict[str, Any], index: int) -> str:
    code = _text(op, "vendor_part", index).upper()
    if not code.startswith("C") or not code[1:].isdigit():
        raise ValueError(f"decisions[{index}].vendor_part must be an LCSC code like C307331")
    return code


def _drop_refs(rows: list[dict[str, Any]], refs: list[str]) -> list[dict[str, Any]]:
    kept = []
    for row in rows:
        remaining = [ref for ref in row["refs"] if ref not in refs]
        if remaining:
            kept.append({**row, "refs": remaining})
    return kept


def apply_decisions(order: dict[str, Any], decisions: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a new decision file with ``decisions`` applied in order; fail closed on any error."""
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("decisions must be a non-empty list")
    result = json.loads(json.dumps(order))
    for index, op in enumerate(decisions):
        if not isinstance(op, dict) or op.get("op") not in OPS:
            raise ValueError(f"decisions[{index}].op must be one of {sorted(OPS)}")
        kind = op["op"]
        event: dict[str, Any] = {"at": _now(), "op": kind}
        if kind == "set_order":
            fields = op.get("fields")
            if not isinstance(fields, dict) or not fields:
                raise ValueError(f"decisions[{index}].fields must be a non-empty object")
            for name, value in fields.items():
                if name not in ORDER_FIELDS:
                    raise ValueError(f"decisions[{index}].fields.{name} is not an order field")
                if ORDER_FIELDS[name] is float:
                    # The minimum gap between assembled component bodies; None restores the
                    # vendor default (0.2 mm at JLCPCB).
                    if value is not None and (isinstance(value, bool) or
                                              not isinstance(value, (int, float)) or
                                              not math.isfinite(value) or value < 0):
                        raise ValueError(f"decisions[{index}].fields.{name} must be a "
                                         "non-negative number of mm")
                    result["order"][name] = None if value is None else float(value)
                    continue
                if value is not None and not isinstance(value, ORDER_FIELDS[name]):
                    raise ValueError(f"decisions[{index}].fields.{name} must be {ORDER_FIELDS[name].__name__}")
                if name in ORDER_CHOICES and value not in ORDER_CHOICES[name]:
                    raise ValueError(f"decisions[{index}].fields.{name} must be one of "
                                     f"{sorted(ORDER_CHOICES[name])}")
                if ORDER_FIELDS[name] is int and value is not None and value <= 0:
                    raise ValueError(f"decisions[{index}].fields.{name} must be positive")
                result["order"][name] = value
            event["fields"] = sorted(fields)
        elif kind in {"assign_part", "substitute_part"}:
            refs = _refs(op, index)
            row: dict[str, Any] = {"refs": refs, "vendor_part": _vendor_part(op, index),
                                   "kind": "assignment" if kind == "assign_part" else "substitution",
                                   "recorded_at": _now()}
            if comment := _text(op, "comment", index, required=False):
                row["comment"] = comment
            if reason := _text(op, "reason", index, required=False):
                row["reason"] = reason
            if kind == "substitute_part":
                evidence = op.get("evidence")
                if (not isinstance(evidence, list) or not evidence or
                        not all(isinstance(item, dict) and str(item.get("finding") or "").strip()
                                for item in evidence)):
                    raise ValueError(f"decisions[{index}].evidence must list at least one "
                                     "{source, finding} item comparing the original and replacement")
                if op.get("user_confirmed") is not True:
                    raise ValueError(f"decisions[{index}] substitution needs user_confirmed=true: "
                                     "a substitution is never recorded before the user agrees")
                row["substitution"] = {
                    "original_mpn": _text(op, "original_mpn", index),
                    "replacement_mpn": _text(op, "replacement_mpn", index),
                    "evidence": evidence, "user_confirmed": True,
                }
            result["assignments"] = [*_drop_refs(result["assignments"], refs), row]
            result["exclusions"] = _drop_refs(result["exclusions"], refs)
            event.update(refs=refs, vendor_part=row["vendor_part"])
        elif kind == "clear_assignment":
            refs = _refs(op, index)
            result["assignments"] = _drop_refs(result["assignments"], refs)
            event["refs"] = refs
        elif kind == "exclude":
            refs = _refs(op, index)
            reason = _text(op, "reason", index)
            if reason not in EXCLUSION_REASONS:
                raise ValueError(f"decisions[{index}].reason must be one of {sorted(EXCLUSION_REASONS)}")
            row = {"refs": refs, "reason": reason, "recorded_at": _now()}
            if note := _text(op, "note", index, required=False):
                row["note"] = note
            result["exclusions"] = [*_drop_refs(result["exclusions"], refs), row]
            result["assignments"] = _drop_refs(result["assignments"], refs)
            event.update(refs=refs, reason=reason)
        elif kind == "include":
            refs = _refs(op, index)
            result["exclusions"] = _drop_refs(result["exclusions"], refs)
            event["refs"] = refs
        elif kind == "override_fabrication":
            field = _text(op, "field", index)
            if "value" not in op:
                raise ValueError(f"decisions[{index}].value is required")
            row = {"field": field, "value": op["value"], "reason": _text(op, "reason", index),
                   "recorded_at": _now()}
            result["fabrication_overrides"] = [
                *[item for item in result["fabrication_overrides"] if item["field"] != field], row]
            event["field"] = field
        elif kind == "override_placement":
            refs = _refs(op, index)
            rotation = op.get("rotation_offset_deg")
            offset = op.get("offset_mm") or {"x": 0.0, "y": 0.0}
            if not isinstance(rotation, (int, float)) or isinstance(rotation, bool):
                raise ValueError(f"decisions[{index}].rotation_offset_deg must be a number")
            if (not isinstance(offset, dict) or
                    not all(isinstance(offset.get(axis), (int, float)) for axis in ("x", "y"))):
                raise ValueError(f"decisions[{index}].offset_mm must be {{x, y}} in the footprint frame")
            row = {"refs": refs, "rotation_offset_deg": float(rotation) % 360,
                   "offset_mm": {"x": float(offset["x"]), "y": float(offset["y"])},
                   "reason": _text(op, "reason", index), "recorded_at": _now()}
            result["placement_overrides"] = [*_drop_refs(result["placement_overrides"], refs), row]
            event["refs"] = refs
        elif kind == "clear_placement_override":
            refs = _refs(op, index)
            result["placement_overrides"] = _drop_refs(result["placement_overrides"], refs)
            event["refs"] = refs
        elif kind == "confirm_placement":
            refs = _refs(op, index)
            row = {"refs": refs, "method": _text(op, "method", index), "recorded_at": _now()}
            if note := _text(op, "note", index, required=False):
                row["note"] = note
            result["placement_confirmations"] = [*_drop_refs(result["placement_confirmations"], refs), row]
            event["refs"] = refs
        result["history"].append(event)
    return result


def write_order(project_dir: Path, order: dict[str, Any]) -> str:
    data = json_text(order).encode("utf-8")
    write_bytes_atomic(order_path(project_dir), data)
    return sha256_ref(data)


def index_by_ref(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {ref: row for row in rows for ref in row["refs"]}
