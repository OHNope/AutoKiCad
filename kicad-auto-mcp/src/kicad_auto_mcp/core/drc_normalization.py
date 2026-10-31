"""Shared normalization for provider DRC records before they become routing evidence."""

from __future__ import annotations

import re
from typing import Any


def _description(entry: Any) -> str:
    return str(entry.get("description") or "") if isinstance(entry, dict) else ""


#: KiCad severities that never block a gate.  Anything else -- a missing severity, an exclusion
#: (not an approved waiver here), ``ignore`` or an unknown value -- blocks: fail closed.  The MCP
#: gates, ``run_pcb_drc``'s ``clean`` and the pcb-review release gate all use this one rule.
NON_BLOCKING_SEVERITIES = frozenset({"warning", "info"})


def is_blocking_violation(item: Any) -> bool:
    severity = str(item.get("severity") or "error").lower() if isinstance(item, dict) else "error"
    return severity not in NON_BLOCKING_SEVERITIES


#: ``kind`` of an unconnected record between two fill islands of one zone.
ZONE_FRAGMENT = "zone_fragment"


def is_zone_fragment_unconnected(item: Any) -> bool:
    """Recognize KiCad's unconnected record between two fill islands of one zone.

    Both cited entries are the same zone UUID (``Zone [GND] on TOP`` twice, at the zone's
    anchor rather than at either island).  KiCad emits it when the zone's filled polygons fall
    into separate copper clusters of its net -- a pour fragment held only by a pad, with no via
    or track back to the rest of the net.  It is a real open and kicad-cli counts it.  Require
    both a repeated UUID and zone descriptions so a pad/track pair that repeats text is never
    classified here.
    """
    if not isinstance(item, dict):
        return False
    cited = item.get("items")
    if not isinstance(cited, list) or len(cited) < 2:
        return False
    entries = [entry for entry in cited if isinstance(entry, dict)]
    if len(entries) < 2:
        return False
    uuids = [entry.get("uuid") for entry in entries[:2]]
    if not uuids[0] or uuids[0] != uuids[1]:
        return False
    descriptions = [_description(entry).lower() for entry in entries[:2]]
    return all("zone" in description for description in descriptions)


def zone_fragment_count(items: list[dict[str, Any]]) -> int:
    """How many normalized opens are zone-fragment records (already inside the open count)."""
    return sum(1 for item in items if item.get("kind") == ZONE_FRAGMENT)


#: A footprint's own item names its owner ("NPTH pad of J6", "Pad 1 [GND] of U2 on F.Cu");
#: the footprint itself is cited as "Footprint U8".  Tracks, vias, zones and board graphics
#: name no owner.
_OWNED_ITEM = re.compile(r"\bof\s+(\S+?)(?:\s+on\s|\s*$)")
_FOOTPRINT_ITEM = re.compile(r"^Footprint\s+(\S+)$")


def footprint_intrinsic_reference(item: Any) -> str | None:
    """The one footprint a DRC violation lies entirely inside, or ``None``.

    Every cited item must be that footprint or one of its own pads, holes or graphics (U8's
    malformed courtyard, J6's pad against J6's own NPTH, U2's undersized thermal-via drills).
    Generation moves and rotates footprints only as a whole, so such a violation comes with the
    footprint definition, normally its library, and the gates report it apart from the
    defects the board's placement and copper introduced.  Unconnected items are never
    intrinsic: two unjoined pads of one footprint are an open on the board.
    """
    cited = [entry for entry in (item.get("items") or []) if isinstance(entry, dict)] \
        if isinstance(item, dict) else []
    owners = set()
    for entry in cited:
        match = _FOOTPRINT_ITEM.match(_description(entry)) or _OWNED_ITEM.search(
            _description(entry))
        if not match:
            return None
        owners.add(match.group(1))
    return owners.pop() if len(owners) == 1 else None


_PAD_DESC = re.compile(r"^Pad\s+(.+?)\s+\[(.*?)\]\s+of\s+(.+?)\s+on\s+(.+)$")
_CLEARANCE_VALUES = re.compile(r"clearance\s+([\d.]+)\s*mm;\s*actual\s+([\d.]+)\s*mm")


def footprint_intrinsic_pad_gap(item: Any) -> dict[str, Any] | None:
    """Classify a clearance violation between two pads of one footprint.

    Such a violation is fixed by the land pattern, not by placement or routing: the
    footprint's own pad pitch is below the netclass clearance (a 0.5 mm-pitch VSSOP has
    0.15 mm between pads against KiCad's 0.2 mm Default).  Moving copper cannot clear it;
    the resolution is a design-rule decision, normally a footprint-local clearance equal
    to the measured gap once that gap is confirmed above the fabrication floor.
    """
    if not isinstance(item, dict) or item.get("type") != "clearance":
        return None
    cited = [entry for entry in (item.get("items") or []) if isinstance(entry, dict)]
    if len(cited) != 2:
        return None
    matches = [_PAD_DESC.match(_description(entry)) for entry in cited]
    if not all(matches):
        return None
    references = {match.group(3) for match in matches}
    if len(references) != 1:
        return None
    reference = references.pop()
    values = _CLEARANCE_VALUES.search(_description(item))
    required, actual = (float(values.group(1)), float(values.group(2))) if values else (None, None)
    return {
        "kind": "footprint_intrinsic_pad_gap",
        "reference": reference,
        "pads": [match.group(1) for match in matches],
        "required_mm": required,
        "actual_mm": actual,
        "remedy": ("rule decision, not a layout repair: set footprint-local clearance "
                   f"{actual:g} mm on {reference} if the fabrication floor allows it"
                   if actual is not None else
                   "rule decision, not a layout repair: set a footprint-local clearance"),
    }


def normalize_unconnected_items(items: Any) -> list[dict[str, Any]]:
    """Normalize raw and digested DRC opens without losing their net identities.

    Every record is kept, so the count agrees with kicad-cli; a zone-fragment record is tagged
    ``kind: "zone_fragment"`` (see :func:`is_zone_fragment_unconnected`).
    """
    if not isinstance(items, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if is_zone_fragment_unconnected(item):
            entry["kind"] = ZONE_FRAGMENT
        if not entry.get("netname"):
            names = set()
            for cited in entry.get("items") or []:
                match = re.search(r"\[(.*?)\]", _description(cited))
                if match and match.group(1):
                    names.add(match.group(1))
            for key in ("pad1", "pad2"):
                pad = entry.get(key)
                if isinstance(pad, dict):
                    name = pad.get("net")
                    if isinstance(name, str) and name:
                        names.add(name)
            if len(names) == 1:
                entry["netname"] = names.pop()
        normalized.append(entry)
    return normalized
