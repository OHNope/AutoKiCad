"""Shared normalization for provider DRC records before they become routing evidence."""

from __future__ import annotations

import re
from typing import Any

from .sexpr_lite import atom, children, parse_sexpr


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


def footprint_item_owners(board_text: str) -> dict[str, dict[str, Any]]:
    """Every uuid a footprint owns -- the footprint, its pads, graphics, courtyard, zones and
    texts -- mapped to ``{"reference", "pad"}`` (``pad`` is the pad number, or None).

    DRC cites objects by uuid; this index is how a finding is placed inside one footprint, with no
    reading of KiCad's English descriptions.
    """
    owners: dict[str, dict[str, Any]] = {}
    for footprint in children(parse_sexpr(board_text)[0], "footprint"):
        reference = next((str(item[2]) for item in children(footprint, "property")
                          if len(item) > 2 and str(item[1]) == "Reference"), None)
        if reference is None:
            continue

        def walk(node: list, pad: str | None) -> None:
            identifier = atom(node, "uuid") or atom(node, "tstamp")
            if identifier:
                owners[str(identifier)] = {"reference": reference, "pad": pad}
            for item in node[1:]:
                if isinstance(item, list) and item and str(item[0]) not in {"uuid", "tstamp"}:
                    walk(item, str(item[1]) if str(item[0]) == "pad" and len(item) > 1 else pad)

        walk(footprint, None)
    return owners


def footprint_intrinsic_reference(item: Any, owners: dict[str, dict[str, Any]]) -> str | None:
    """The one footprint a DRC violation lies entirely inside, or ``None``.

    Every cited object must be owned by that footprint (U8's malformed courtyard, J6's pad against
    J6's own NPTH, U2's undersized thermal-via drills).  Generation moves and rotates footprints
    only as a whole, so such a violation comes with the footprint definition, normally its library,
    and the gates report it apart from the defects the board's placement and copper introduced.
    A cited uuid the index cannot place keeps the finding on the blocking side.  Unconnected items
    are never intrinsic: two unjoined pads of one footprint are an open on the board.
    """
    cited = [entry for entry in (item.get("items") or []) if isinstance(entry, dict)] \
        if isinstance(item, dict) else []
    found = {(owners.get(str(entry.get("uuid"))) or {}).get("reference") for entry in cited}
    return found.pop() if cited and len(found) == 1 and None not in found else None


def footprint_intrinsic_pad_gap(item: Any, owners: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Classify a clearance violation between two pads of one footprint.

    Such a violation is fixed by the land pattern, not by placement or routing: the footprint's own
    pad pitch is below the netclass clearance (a 0.5 mm-pitch VSSOP has 0.15 mm between pads
    against KiCad's 0.2 mm Default).  Moving copper cannot clear it; the resolution is a
    design-rule decision, normally a footprint-local clearance equal to the measured gap once that
    gap is confirmed above the fabrication floor.
    """
    if not isinstance(item, dict) or item.get("type") != "clearance":
        return None
    cited = [owners.get(str(entry.get("uuid"))) for entry in (item.get("items") or [])
             if isinstance(entry, dict)]
    if len(cited) != 2 or not all(entry and entry.get("pad") for entry in cited):
        return None
    references = {entry["reference"] for entry in cited}
    if len(references) != 1:
        return None
    reference = references.pop()
    return {
        "kind": "footprint_intrinsic_pad_gap",
        "reference": reference,
        "pads": [entry["pad"] for entry in cited],
        "remedy": ("rule decision, not a layout repair: set a footprint-local clearance on "
                   f"{reference} equal to its measured pad gap if the fabrication floor allows it"),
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


DRC_REPORT_KEYS = ("violations", "drc_violations", "unconnected_items", "schematic_parity")


def drc_entries(raw: dict) -> list[tuple[int, str, dict]]:
    """Every raw DRC entry as (1-based index, report key, entry); `#violation-N` uses the index."""
    entries: list[tuple[int, str, dict]] = []
    for key in DRC_REPORT_KEYS:
        value = raw.get(key, [])
        for item in value if isinstance(value, list) else []:
            if isinstance(item, dict):
                entries.append((len(entries) + 1, key, item))
    return entries


DrcEntries = list[tuple[int, dict]]


def split_drc_violations(raw: dict, owners: dict) -> tuple[DrcEntries, DrcEntries, DrcEntries]:
    """Split raw DRC entries into (errors, footprint_intrinsic, warnings) with 1-based raw indexes.

    The index follows `extract_drc_violations` order so `#violation-N` raw refs stay stable.
    Severity follows the MCP gate rule (`is_blocking_violation`).  Unconnected items are always
    errors, whatever severity KiCad reports for them -- including a zone cited against itself,
    which is one pour split into disconnected islands, exactly as the MCP gates count it.
    Schematic parity entries belong to `pcb.schematic.parity`, which grades them by type rather
    than by KiCad's default `warning`, so they are left out here.  An error-severity violation
    inside one footprint (`footprint_intrinsic_reference`) came with the input footprint, not
    from the board, and is reported apart from the errors as a library footprint defect.
    """
    errors: DrcEntries = []
    intrinsic: DrcEntries = []
    warnings: DrcEntries = []
    for index, key, item in drc_entries(raw):
        if key == "schematic_parity":
            continue
        if key == "unconnected_items":
            errors.append((index, item))
        elif not is_blocking_violation(item):
            warnings.append((index, item))
        else:
            (intrinsic if footprint_intrinsic_reference(item, owners) else errors).append((index, item))
    return errors, intrinsic, warnings


#: KiCad names a footprint item "Segment of U6 on F.Silkscreen"; the reference follows "of".
_FOOTPRINT_OF = re.compile(r"\bof\s+(\S+?)(?:\s+on\s|\s*$)")


def violation_rule(item: dict) -> str:
    return str(item.get("type") or item.get("rule_id") or "violation")


def silk_overlap_pair(violation: dict) -> frozenset[str] | None:
    """The two footprint references a silk_overlap warning names, when they differ."""
    if violation_rule(violation) != "silk_overlap":
        return None
    refs = []
    for item in violation.get("items", []):
        match = _FOOTPRINT_OF.search(str(item.get("description") or "")) \
            if isinstance(item, dict) else None
        refs.append(match.group(1) if match else "")
    pair = frozenset(refs)
    return pair if len(refs) == 2 and len(pair) == 2 and "" not in pair else None


def group_drc_warnings(warnings: DrcEntries, body_pairs: dict):
    """Group cosmetic warnings by rule and touching-body silk warnings by placement pair."""
    groups: dict[str, list[tuple[int, dict]]] = {}
    promoted: dict[frozenset[str], list[tuple[int, dict]]] = {}
    for index, violation in warnings:
        pair = silk_overlap_pair(violation)
        if pair in body_pairs:
            promoted.setdefault(pair, []).append((index, violation))
            continue
        groups.setdefault(violation_rule(violation), []).append((index, violation))
    return groups, promoted
