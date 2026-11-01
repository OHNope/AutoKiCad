"""Normalize PCB DRC evidence and attach local geometry review artifacts."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..core.drc_normalization import footprint_intrinsic_pad_gap
from .pcb_pad_aliases import pcb_object_alias_for_object_id
from .pcb_render import render_pcb_region as render_pcb_region_core



DRC_COMPACT_LIMIT = 8
DRC_SUMMARY_LIMIT = 40
SEVERITY_RANK = {"error": 0, "warning": 1, "ignore": 2}
_DRC_PAD_DESC = re.compile(r"^Pad\s+(.+?)\s+\[(.*?)\]\s+of\s+(.+?)\s+on\s+(.+)$")
_DRC_NET_BRACKET = re.compile(r"\[(.*?)\]")

DEFAULT_ACID_GEOMETRY_HALF_SIZE_MM = 3.0
DEFAULT_ACID_GEOMETRY_WIDTH_PX = 900
DEFAULT_ACID_GEOMETRY_FONT_MM = 0.35


def build_uuid_alias_map(graph: dict[str, Any],
                          registry: dict[str, Any]) -> dict[str, str]:
    """Map every board object's KiCad uuid to its compact human alias.

    Covers pads (``reference.number``), footprints (``reference``) and the compact
    track/via/zone/keepout/board-edge ids, so DRC evidence names its cited objects
    the same way every other AI-facing response does -- never by a raw UUID.
    """
    aliases: dict[str, str] = {}
    objects = graph.get("objects", {})
    for key in ("pads", "footprints", "tracks", "arcs", "vias", "zones",
                "keepouts", "board_edges", "nets"):
        for item in objects.get(key, []):
            if not isinstance(item, dict):
                continue
            uuid = item.get("kicad_uuid")
            if isinstance(uuid, str) and uuid:
                alias = pcb_object_alias_for_object_id(registry, item.get("object_id"))
                if alias:
                    aliases[uuid] = alias
    for footprint in objects.get("footprints", []):
        if not isinstance(footprint, dict):
            continue
        for keepout in footprint.get("footprint_keepouts", []):
            if not isinstance(keepout, dict):
                continue
            uuid = keepout.get("kicad_uuid")
            if isinstance(uuid, str) and uuid:
                alias = pcb_object_alias_for_object_id(registry, keepout.get("object_id"))
                if alias:
                    aliases[uuid] = alias
    return aliases


def drc_violation_digest(item: dict[str, Any], uuid_alias: dict[str, str] | None,
                         owners: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The identifying fields of one DRC violation, without its full KiCad record.

    KiCad's violations carry no top-level ``pos``/``uuid``; those live on the cited ``items``, so
    the digest surfaces the first cited pair directly and keeps a bounded copy of the rest.  The
    cited objects are named by their compact human alias (``reference.number`` / ``reference`` /
    ``track:...``) when one exists; the raw UUID is never sent to the AI.
    """

    def _alias(uuid: Any) -> str | None:
        if uuid_alias is None or uuid is None:
            return None
        return uuid_alias.get(str(uuid))

    cited = [entry for entry in (item.get("items") or []) if isinstance(entry, dict)]
    first_alias = _alias(cited[0].get("uuid")) if cited else None
    digest = {
        "type": str(item.get("type") or "unknown"),
        "severity": item.get("severity"),
        "description": str(item.get("description") or "")[:200],
        "pos": cited[0].get("pos") if cited else None,
        "items": [{"pos": entry.get("pos"),
                   "description": str(entry.get("description") or "")[:120]}
                  for entry in cited[:4]],
    }
    if first_alias:
        digest["alias"] = first_alias
    root_cause = footprint_intrinsic_pad_gap(item, owners)
    if root_cause is not None:
        digest["root_cause"] = root_cause
    return digest


def _drc_cited_object(entry: dict[str, Any], uuid_alias: dict[str, str] | None) -> dict[str, Any]:
    """One cited object of a real kicad-cli unconnected item, named by human facts.

    A pad entry carries ``reference``/``pin``/``net``; a copper object (track, via,
    zone) carries just the net.  When the cited ``uuid`` resolves to a board object
    the entry also carries the compact human ``alias`` (``reference.number`` for pads,
    ``track:...``/``via:...`` for copper), and the raw UUID is never surfaced.
    """
    description = str(entry.get("description") or "")
    uuid = entry.get("uuid")
    alias = (uuid_alias.get(str(uuid))
             if uuid_alias is not None and uuid is not None else None)
    match = _DRC_PAD_DESC.match(description)
    if match:
        pin, net, reference, _layer = match.groups()
        result: dict[str, Any] = {"reference": reference, "pin": pin, "net": net}
        if alias:
            result["alias"] = alias
        return result
    bracket = _DRC_NET_BRACKET.search(description)
    net = bracket.group(1) if bracket else None
    result = {"net": net} if net else {}
    if alias:
        result["alias"] = alias
    return result or {"description": description[:120]}


def drc_unconnected_digest(item: dict[str, Any],
                            uuid_alias: dict[str, str] | None = None) -> dict[str, Any]:
    """The identifying fields of one kicad-cli unconnected item: the two cited terminals, named by
    their human descriptions, with the net read from the bracketed name."""
    cited = [entry for entry in item.get("items") or [] if isinstance(entry, dict)]
    netname = next(
        (match.group(1) for entry in cited
         if (match := _DRC_NET_BRACKET.search(str(entry.get("description") or "")))),
        None,
    )
    digest = {"netname": netname,
              "description": str(item.get("description") or "")[:200],
              "pad1": _drc_cited_object(cited[0], uuid_alias) if cited else None,
              "pad2": _drc_cited_object(cited[1], uuid_alias) if len(cited) > 1 else None}
    if item.get("kind"):
        digest["kind"] = item["kind"]  # ``zone_fragment``: one zone's fill split into islands
    return digest


def attach_local_geometry_screenshots(
    board: Path,
    result: dict[str, Any],
    *,
    half_size_mm: float = DEFAULT_ACID_GEOMETRY_HALF_SIZE_MM,
    width_px: int = DEFAULT_ACID_GEOMETRY_WIDTH_PX,
    font_size_mm: float = DEFAULT_ACID_GEOMETRY_FONT_MM,
) -> None:
    """Render one cropped local-geometry screenshot per violating pad, in place.

    Each screenshot is centred on the violating pad and labelled with the
    component references, the pad alias and the net name -- deliberately no
    track text.  The copper is already drawn by the SVG export (track geometry
    is visible, no label needed), and tracks are the router's concern rather
    than a text the AI has to read.  A render failure (a missing inkscape /
    pcbnew python / kicad-cli) is recorded on the violation's
    ``local_geometry_screenshot.error`` and never fails the whole detection.
    """
    errors: list[str] = []
    rendered = 0
    for violation in result.get("violations") or []:
        try:
            cx, cy = violation["pad_centre_mm"]
            region = [cx - half_size_mm, cy - half_size_mm,
                      cx + half_size_mm, cy + half_size_mm]
            shot = render_pcb_region_core(
                board, region_mm=region, layers=[violation["layer"]],
                annotate={
                    "footprints": True,
                    "pads": [violation["alias"]],
                    "nets": [violation.get("net_name") or ""],
                    "font_size_mm": font_size_mm,
                },
                output_format="png", width_px=width_px,
            )
            violation["local_geometry_screenshot"] = {
                "region_mm": shot["region_mm"],
                "layers": shot["layers"],
                "output": shot["output"],
                "labeled": shot["labeled"],
            }
            rendered += 1
        except Exception as exc:
            errors.append(f"{violation['alias']}: {exc}")
            violation["local_geometry_screenshot"] = {"error": str(exc)}
    result["screenshot_status"] = {
        "rendered": rendered,
        "failed": len(errors),
        "errors": errors,
    }
