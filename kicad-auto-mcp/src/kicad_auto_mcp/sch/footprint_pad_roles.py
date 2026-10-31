"""Mechanical pads that share a pin number with a normal contact.

A footprint may reuse a contact's number on a hold-down, shield or mounting land so the netlist
gives that land a net.  That is safe only when the reused number is a ground (or unconnected)
pin: on any other net the large land becomes a legal connection point for that net, and the
router happily lands a supply stub and via on a connector's mechanical tab.

This module judges pad geometry only (number, footprint-local centre, size); callers attach the
nets from a board or a schematic netlist.  It also checks a project library manifest's
``grounded_hold_down_lands`` declarations against the footprint and the schematic nets.

Standard library only: pcb-review scripts import this under a bare interpreter.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Iterable

from ..core.net_names import is_ground_net_name

#: A shared-number pad at least this many times the area of the group's smallest pad is not a
#: second copy of the contact but a land of a different kind.
AREA_RATIO = 3.0
#: A differently sized shared-number pad whose centre lies this many contact pitches outside the
#: normal-contact envelope sits off the contact row.
OUTSIDE_ROW_PITCHES = 2.0
MANIFEST_SCHEMA = "project_library_manifest.v1"
#: Static-check finding codes this module emits; blocking ones fail a footprint-contract gate.
FOOTPRINT_PAD_ROLE_CODES = frozenset({
    "mechanical_pad_on_signal_net", "grounded_hold_down_pin_not_ground",
    "grounded_hold_down_footprint_mismatch", "grounded_hold_down_unmapped",
})
MANIFEST_RELATIVE_PATH = Path("libraries") / "manifest.json"


def manifest_footprint_library_id(entry: dict[str, Any]) -> str:
    """The footprint a ``project_library_manifest.v1`` ``footprints[]`` entry describes.

    The key is ``lib_id`` (``Lib:Footprint``), KiCad's own spelling and the one the published
    schema requires.  An entry that carries metadata but names no footprint is an error rather
    than an entry silently ignored.
    """
    library_id = entry.get("lib_id")
    if not isinstance(library_id, str) or not library_id:
        raise ValueError("libraries/manifest.json footprints[] entry needs lib_id "
                         "(Lib:Footprint), got keys " + ", ".join(sorted(entry)))
    return library_id

#: KiCad names a footprint whose tab is deliberately a copy of pin N ``..._TabPin<N>``.
_TAB_PIN = re.compile(r"TabPin(\w+?)(?:_|$)")
_POSITION_TOLERANCE_MM = 0.05


def _pad_record(pad: dict[str, Any], index: int) -> dict[str, Any] | None:
    number = str(pad.get("number") or "")
    position, size = pad.get("position"), pad.get("size")
    if not number or not position or not size:
        return None
    width, height = abs(float(size[0])), abs(float(size[1]))
    return {"index": index, "number": number,
            "position": (float(position[0]), float(position[1])),
            "size": (width, height), "area": width * height}


def _contains(pad: dict[str, Any], point: tuple[float, float]) -> bool:
    # Pad rows carry no rotation, so accept either 0 or 90 degree orientation of the rectangle.
    # That still recognises vias and sub-pads on a pad without swallowing a corner contact.
    dx = abs(point[0] - pad["position"][0]) - 1e-6
    dy = abs(point[1] - pad["position"][1]) - 1e-6
    half_w, half_h = pad["size"][0] / 2, pad["size"][1] / 2
    return (dx <= half_w and dy <= half_h) or (dx <= half_h and dy <= half_w)


def _distance_outside(point: tuple[float, float], box: tuple[float, float, float, float]) -> float:
    dx = max(box[0] - point[0], 0.0, point[0] - box[2])
    dy = max(box[1] - point[1], 0.0, point[1] - box[3])
    return math.hypot(dx, dy)


def _contact_pitch(points: list[tuple[float, float]]) -> float:
    nearest = sorted(
        min(math.dist(point, other) for j, other in enumerate(points) if j != i)
        for i, point in enumerate(points)
    )
    nearest = [value for value in nearest if value > 1e-6]
    return nearest[len(nearest) // 2] if nearest else 0.0


def tab_pin_numbers(footprint_name: str) -> set[str]:
    """Pin numbers a KiCad ``TabPin<N>`` footprint name declares as an electrical tab."""
    return {match.group(1) for match in _TAB_PIN.finditer(str(footprint_name or ""))}


def shared_number_mechanical_pads(
    pads: Iterable[dict[str, Any]], *, footprint_name: str = "",
    area_ratio: float = AREA_RATIO, outside_row_pitches: float = OUTSIDE_ROW_PITCHES,
) -> list[dict[str, Any]]:
    """Return pads that look mechanical but reuse a normal contact's number.

    ``pads`` rows carry ``number``, footprint-local ``position`` [x, y] and ``size`` [w, h] in mm.
    Within each number shared by two or more pads the smallest pad is the normal contact.  A
    sibling is flagged when its area is at least ``area_ratio`` times the contact's, or when it
    differs in size from the contact and lies more than ``outside_row_pitches`` contact pitches
    outside the envelope of the footprint's normal contacts.  ``within_contact_envelope`` tells
    an exposed-pad style land (inside the contact row's bounding box) from a hold-down style one.

    Not flagged: identical duplicates (tactile switch corners, stacked pads), vias and sub-pads
    inside a larger same-number pad, letter-only designators (``SH``, ``MP``, ``EP``) that name no
    normal contact, footprints where most contacts repeat (two solder tails per contact), and
    the pin a KiCad ``TabPin<N>`` footprint name declares as its electrical tab.
    """
    records = [record for index, pad in enumerate(pads)
               if (record := _pad_record(pad, index)) is not None]
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        groups.setdefault(record["number"], []).append(record)
    # Thermal vias and sub-pads inside a larger same-number pad are part of that pad, not a
    # contact of their own (a ThermalVias EP, a mounting hole's via ring).
    for number, group in groups.items():
        if len(group) > 1:
            groups[number] = [record for record in group if not any(
                other["area"] > record["area"] and _contains(other, record["position"])
                for other in group)]
    records = [record for group in groups.values() for record in group]
    if len(groups) < 2:
        # One terminal (a standoff, a shield can): there is no normal contact to share with.
        return []
    contacts = {number: min(group, key=lambda item: (item["area"], item["index"]))
                for number, group in groups.items()}
    minima = sorted(contact["area"] for contact in contacts.values())
    typical_area = minima[len(minima) // 2]
    shared = [number for number, group in groups.items() if len(group) > 1
              # A letter-only designator (SH, MP, CAGE) or a group whose smallest pad is itself a
              # large land names no normal contact.
              and any(char.isdigit() for char in number)
              and contacts[number]["area"] < area_ratio * typical_area]
    # When most contacts repeat, the footprint gives each contact two tails; that is the
    # contact pattern itself, not a mechanical land borrowing a pin number.
    if not shared or len(shared) * 2 > len(groups):
        return []
    siblings = [item for number in shared for item in groups[number]
                if item is not contacts[number]]
    sibling_ids = {item["index"] for item in siblings}
    normal = [record for record in records if record["index"] not in sibling_ids]
    points = [record["position"] for record in normal]
    box = (min(p[0] for p in points), min(p[1] for p in points),
           max(p[0] for p in points), max(p[1] for p in points))
    pitch = _contact_pitch(points) if len(points) > 1 else 0.0
    exempt = tab_pin_numbers(footprint_name)
    flagged = []
    for pad in siblings:
        if pad["number"] in exempt:
            continue
        contact = contacts[pad["number"]]
        ratio = pad["area"] / contact["area"] if contact["area"] > 0 else math.inf
        outside_mm = _distance_outside(pad["position"], box)
        same_size = sorted(pad["size"]) == sorted(contact["size"])
        reasons = []
        if ratio >= area_ratio:
            reasons.append("area_ratio")
        if pitch > 0 and not same_size and outside_mm > outside_row_pitches * pitch:
            reasons.append("outside_contact_row")
        if reasons:
            flagged.append({
                "pad_index": pad["index"], "number": pad["number"],
                "position_mm": list(pad["position"]), "size_mm": list(pad["size"]),
                "area_mm2": round(pad["area"], 4), "contact_area_mm2": round(contact["area"], 4),
                "area_ratio": round(ratio, 3) if math.isfinite(ratio) else None,
                "outside_row_mm": round(outside_mm, 4),
                "contact_pitch_mm": round(pitch, 4), "reasons": reasons,
                "within_contact_envelope": outside_mm <= _POSITION_TOLERANCE_MM,
            })
    return flagged


def is_ground_or_no_net(net_name: str | None) -> bool:
    """Whether a mechanical land on this net is harmless: ground, empty or KiCad-unconnected."""
    name = str(net_name or "").strip()
    return not name or name.startswith("unconnected-") or is_ground_net_name(name)


def mechanical_pad_net_finding(candidate: dict[str, Any], *, reference: str, footprint: str,
                               net_name: str) -> dict[str, Any]:
    """A finding for a flagged land whose net is neither ground nor unconnected.

    A land off the contact row (a hold-down, a mounting tab) is a blocking ``must``: nothing
    about the part makes it a legitimate terminal of that net.  A land inside the contact
    envelope is an exposed/drain pad that datasheets do tie to supply or switch nodes, so it is a
    non-blocking ``should`` asking for that confirmation.
    """
    off_row = not candidate.get("within_contact_envelope")
    kind = "hold-down/mounting land" if off_row else "exposed pad"
    return {
        "code": "mechanical_pad_on_signal_net",
        "rule_id": "footprint.mechanical_pad.shared_number_net",
        "severity": "error" if off_row else "warning", "blocking": off_row,
        "level": "must" if off_row else "should",
        "authority": "deterministic_geometry",
        "reference": reference, "footprint": footprint, "pin": candidate["number"],
        "net": net_name, "pad": candidate,
        "reason": (f"{reference} pad {candidate['number']} is a large {kind} that shares its "
                   f"number with a normal contact on net {net_name}; the router can use the land "
                   "as a connection point for that net"),
        "suggested_action": (
            "Renumber the land to a pin that is GND in the schematic, or leave it unnumbered if "
            "it must stay electrically unconnected" if off_row else
            "Confirm from the datasheet that the exposed pad belongs on this net; otherwise "
            "renumber it"),
    }


def pad_net_findings(pads: list[dict[str, Any]], *, reference: str, footprint: str,
                     net_for_pin: dict[str, str]) -> list[dict[str, Any]]:
    """Findings for one footprint instance; ``net_for_pin`` maps pad number to net name."""
    return [mechanical_pad_net_finding(candidate, reference=reference, footprint=footprint,
                                       net_name=net_for_pin.get(candidate["number"], ""))
            for candidate in shared_number_mechanical_pads(pads, footprint_name=footprint)
            if not is_ground_or_no_net(net_for_pin.get(candidate["number"]))]


def load_library_manifest(project_dir: Path) -> tuple[dict[str, Any] | None, Path]:
    path = project_dir / MANIFEST_RELATIVE_PATH
    if not path.is_file():
        return None, path
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != MANIFEST_SCHEMA:
        return None, path
    return manifest, path


def _pad_matches(pad: dict[str, Any], position: list[float] | None, size: list[float] | None) -> bool:
    record = _pad_record(pad, 0)
    if record is None:
        return False
    if position and math.dist(record["position"], (float(position[0]), float(position[1]))) \
            > _POSITION_TOLERANCE_MM:
        return False
    return not size or all(abs(a - b) <= _POSITION_TOLERANCE_MM for a, b in
                           zip(sorted(record["size"]), sorted(abs(float(v)) for v in size)))


def grounded_hold_down_findings(
    manifest: dict[str, Any], *, manifest_ref: str,
    footprint_pads: dict[str, list[dict[str, Any]]],
    references_by_footprint: dict[str, list[str]],
    nets_by_pin: dict[tuple[str, str], str],
) -> list[dict[str, Any]]:
    """Verify every ``grounded_hold_down_lands`` row against the footprint and schematic nets.

    Each row's ``mapped_schematic_gnd_pin`` must number a pad of the footprint at the declared
    ``local_position_mm``/``size_mm``, and for every schematic symbol using the footprint that pin
    must resolve to a ground net.  ``footprint_pads`` maps library IDs to parsed pad rows;
    ``nets_by_pin`` maps (reference, pin) to net name.
    """
    findings: list[dict[str, Any]] = []
    for entry in manifest.get("footprints", []) or []:
        if not isinstance(entry, dict):
            continue
        if not entry.get("grounded_hold_down_lands"):
            continue
        library_id = manifest_footprint_library_id(entry)
        for land in entry.get("grounded_hold_down_lands", []) or []:
            if not isinstance(land, dict):
                continue
            pin = str(land.get("mapped_schematic_gnd_pin") or "")
            base = {"footprint": library_id, "pin": pin, "manifest": manifest_ref, "land": land}
            if not pin:
                findings.append({**base, "code": "grounded_hold_down_unmapped",
                                 "severity": "error", "blocking": True,
                                 "reason": "grounded hold-down land has no mapped_schematic_gnd_pin"})
                continue
            pads = footprint_pads.get(library_id)
            if pads is not None and not any(
                    str(pad.get("number") or "") == pin
                    and _pad_matches(pad, land.get("local_position_mm"), land.get("size_mm"))
                    for pad in pads):
                findings.append({**base, "code": "grounded_hold_down_footprint_mismatch",
                                 "severity": "error", "blocking": True,
                                 "reason": (f"{library_id} has no pad numbered {pin} at the "
                                            "manifest's hold-down position and size; the manifest "
                                            "and the footprint disagree")})
            for reference in references_by_footprint.get(library_id, []):
                net = nets_by_pin.get((reference, pin), "")
                if not is_ground_net_name(net):
                    findings.append({**base, "code": "grounded_hold_down_pin_not_ground",
                                     "severity": "error", "blocking": True, "level": "must",
                                     "reference": reference, "net": net,
                                     "reason": (f"{reference} pin {pin} carries the grounded "
                                                f"hold-down land but its schematic net is "
                                                f"{net or 'unconnected'}, not ground")})
    return findings
