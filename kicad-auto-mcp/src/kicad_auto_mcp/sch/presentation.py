from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from .pins import list_sheet_pin_locations
from .schematic import load, read_sheet_graph
from .schematic_drawing import SchematicDrawing
from .symbol_geometry import Box, intersection_size, placed_symbol_geometry, sheet_text_boxes


DEFAULT_BLOCK_GAP_MM = 5.08


def _symbol_boxes(path: Path) -> list[dict[str, Any]]:
    """Approximate symbol extents for explicit rigid-object transforms only, not lint."""
    graph, pins = read_sheet_graph(path), list_sheet_pin_locations(path)
    result = []
    for symbol in graph["symbols"]:
        if symbol["is_power_symbol"] or not symbol["position"]:
            continue
        center = symbol["position"]
        local_pins = [pin for pin in pins if pin["reference"] == symbol["reference"]]
        half_x = max([2.54] + [max(0.0, abs(pin["position"][0] - center[0]) - 2.54) for pin in local_pins])
        half_y = max([2.54] + [max(0.0, abs(pin["position"][1] - center[1]) - 2.54) for pin in local_pins])
        result.append({"reference": symbol["reference"], "mcp_ref": symbol["mcp_ref"],
                       "box": (center[0] - half_x, center[1] - half_y,
                               center[0] + half_x, center[1] + half_y)})
    return result


_MAX_FINDINGS_PER_CODE = 40
_TEXT_OVERLAP_MM = 0.25
_BODY_OVERLAP_MM = 0.1
_ADVISORY_PENALTY_CAP = 15


def _overlaps(first: Box, second: Box, minimum: float) -> bool:
    width, height = intersection_size(first, second)
    return width > minimum and height > minimum


def _contains(outer: Box, inner: Box) -> bool:
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and inner[2] <= outer[2] and inner[3] <= outer[3])


def _pairs(items: list[dict[str, Any]], minimum: float):
    """Sweep by x so dense sheets stay near-linear instead of comparing every pair."""
    ordered = sorted(items, key=lambda item: item["box"][0])
    for index, first in enumerate(ordered):
        for second in ordered[index + 1:]:
            if second["box"][0] >= first["box"][2] - minimum:
                break
            if _overlaps(first["box"], second["box"], minimum):
                yield first, second


def _describe(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item[key] for key in ("kind", "reference", "field", "pin", "text", "box")
            if item.get(key) is not None}


def _spatial_findings(root: list, graph: dict[str, Any],
                      minimum_block_gap: float) -> list[dict[str, Any]]:
    """Advisory frame, body and text overlap from library graphics and estimated text extents."""
    symbols = placed_symbol_geometry(root)
    texts: list[dict[str, Any]] = []
    for symbol in symbols:
        for field in symbol["fields"]:
            texts.append({"kind": "field", "reference": symbol["reference"], "field": field["name"],
                          "text": field["text"], "box": field["box"], "owner": symbol["reference"]})
        for name in symbol["pin_names"]:
            texts.append({"kind": "pin_name", "reference": symbol["reference"], "pin": name["pin"],
                          "text": name["text"], "box": name["box"], "owner": symbol["reference"]})
    for item in sheet_text_boxes(root):
        texts.append({"kind": item["kind"], "text": item["text"], "box": item["box"],
                      "uuid": item["uuid"], "owner": None})
    frames = [(rectangle, (min(rectangle["start"][0], rectangle["end"][0]),
                           min(rectangle["start"][1], rectangle["end"][1]),
                           max(rectangle["start"][0], rectangle["end"][0]),
                           max(rectangle["start"][1], rectangle["end"][1])))
              for rectangle in graph.get("rectangles", [])
              if rectangle.get("start") and rectangle.get("end")]
    findings: list[dict[str, Any]] = []

    def add(code: str, **details: Any) -> None:
        findings.append({"code": code, "severity": "warning", "blocking": False,
                         "confidence": "medium", **details})

    for rectangle, frame in frames:
        for symbol in symbols:
            extent = symbol["extent"]
            if _overlaps(frame, extent, 0.0) and not _contains(frame, extent):
                add("frame_crosses_symbol", reference=symbol["reference"],
                    object_refs=[rectangle["mcp_ref"]], frame=list(frame), symbol_box=list(extent))
        for text in texts:
            if text["kind"] == "pin_name":
                continue                      # covered by the symbol extent above
            if _overlaps(frame, text["box"], 0.0) and not _contains(frame, text["box"]):
                add("frame_crosses_text", reference=text.get("reference"),
                    object_refs=[rectangle["mcp_ref"]], frame=list(frame), text=_describe(text))
    for (first_rect, first), (second_rect, second) in (
            (frames[i], frames[j]) for i in range(len(frames)) for j in range(i + 1, len(frames))):
        if _contains(first, second) or _contains(second, first):
            continue
        gap = max(second[0] - first[2], first[0] - second[2], second[1] - first[3], first[1] - second[3])
        if gap < minimum_block_gap:
            add("frame_spacing", object_refs=[first_rect["mcp_ref"], second_rect["mcp_ref"]],
                gap_mm=round(gap, 4), minimum_gap_mm=minimum_block_gap)
    bodies = [{"reference": symbol["reference"], "box": symbol["body"]}
              for symbol in symbols if symbol["body"] is not None]
    for first, second in _pairs(bodies, _BODY_OVERLAP_MM):
        add("symbol_body_overlap", references=sorted([first["reference"], second["reference"]]),
            boxes=[list(first["box"]), list(second["box"])])
    for wire in graph.get("wires", []):
        (x0, y0), (x1, y1) = wire["start"], wire["end"]
        if x0 != x1 and y0 != y1:
            continue
        segment = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        for body in bodies:
            box = body["box"]
            inside_x = segment[0] < box[2] - _BODY_OVERLAP_MM and segment[2] > box[0] + _BODY_OVERLAP_MM
            inside_y = segment[1] < box[3] - _BODY_OVERLAP_MM and segment[3] > box[1] + _BODY_OVERLAP_MM
            if inside_x and inside_y:
                add("wire_through_symbol_body", reference=body["reference"],
                    object_refs=[wire["mcp_ref"]], symbol_box=list(box))
    for first, second in _pairs(texts, _TEXT_OVERLAP_MM):
        if first["kind"] == second["kind"] == "pin_name" and first["owner"] == second["owner"]:
            continue                          # library-authored pin text
        add("text_overlap", references=sorted({item["reference"] for item in (first, second)
                                               if item.get("reference")}),
            texts=[_describe(first), _describe(second)])
    for text in texts:
        if text["kind"] == "pin_name":
            continue
        for body in bodies:
            if body["reference"] == text["owner"]:
                continue                      # a library may draw its own value inside the body
            if _overlaps(text["box"], body["box"], _TEXT_OVERLAP_MM):
                add("text_over_symbol_body", reference=body["reference"], text=_describe(text),
                    symbol_box=list(body["box"]))
    return findings


_TEXT_OVERLAP_CODES = ("text_overlap", "text_over_symbol_body")


def _overlap_key(finding: dict[str, Any]) -> tuple[Any, ...]:
    """A position-free identity of one text overlap, so a moved part's overlap still matches."""
    def text(item: dict[str, Any]) -> tuple[str, str, str]:
        return (str(item.get("kind")), str(item.get("reference") or ""),
                str(item.get("field") or item.get("pin") or item.get("text")))
    if finding["code"] == "text_overlap":
        return ("text_overlap", *sorted(text(item) for item in finding["texts"]))
    return ("text_over_symbol_body", str(finding["reference"]), *text(finding["text"]))


def text_overlaps(path: Path, graph: dict[str, Any] | None = None) -> Counter[tuple[Any, ...]]:
    """Every text-on-text and text-on-foreign-body overlap the lint measures, by identity."""
    graph = graph if graph is not None else read_sheet_graph(path)
    return Counter(_overlap_key(item) for item in _spatial_findings(load(path), graph, DEFAULT_BLOCK_GAP_MM)
                   if item["code"] in _TEXT_OVERLAP_CODES)


def new_text_overlaps(before: Counter[tuple[Any, ...]], after: Counter[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Overlaps ``after`` has that ``before`` did not: the placement quality gate."""
    return [{"code": key[0], "between": [list(item) if isinstance(item, tuple) else item for item in key[1:]],
             "count": count} for key, count in sorted((after - before).items())]


def lint_schematic_presentation(
    path: Path, minimum_block_gap: float = DEFAULT_BLOCK_GAP_MM,
    *, graph: dict[str, Any] | None = None, drawing: SchematicDrawing | None = None,
) -> dict[str, Any]:
    """Return presentation findings; none of the spatial ones blocks.

    Diagonal wires are exact.  Frame/symbol and frame/text crossings, frame spacing, symbol-body
    overlap, wires through bodies and text-on-text/body overlap are medium-confidence advisories:
    bodies come from the embedded library graphics, text from a stroke-font width estimate.  Each
    code lists at most ``_MAX_FINDINGS_PER_CODE`` findings; ``counts`` keeps the full totals.
    """
    if graph is None:
        drawing = drawing or SchematicDrawing.read(path)
        graph = drawing.graph
        pages = [(sheet.instance.root, sheet.graph) for sheet in drawing.sheets]
    else:
        pages = [(load(path), graph)]
    findings: list[dict[str, Any]] = []
    for root, page in pages:
        local = [{"code": "diagonal_wire", "severity": "warning", "blocking": False,
                  "confidence": "high", "object_refs": [wire["mcp_ref"]],
                  "start": wire["start"], "end": wire["end"]}
                 for wire in page["wires"]
                 if wire["start"][0] != wire["end"][0] and wire["start"][1] != wire["end"][1]]
        local.extend(_spatial_findings(root, page, float(minimum_block_gap)))
        findings.extend({**item, "sheet_path": page["sheet_path"]} for item in local)

    counts = dict(Counter(item["code"] for item in findings))
    penalty = 2 * counts.get("diagonal_wire", 0) + sum(
        min(count, _ADVISORY_PENALTY_CAP) for code, count in counts.items() if code != "diagonal_wire")
    score = max(0, 100 - penalty)
    listed: list[dict[str, Any]] = []
    per_code: Counter[str] = Counter()
    for item in findings:
        per_code[item["code"]] += 1
        if per_code[item["code"]] <= _MAX_FINDINGS_PER_CODE:
            listed.append(item)
    truncated = sorted(code for code, count in counts.items() if count > _MAX_FINDINGS_PER_CODE)
    return {"success": True, "schema_version": "schematic_presentation_lint.v2",
            "schematic_path": graph["schematic_path"], "snapshot_ref": graph["snapshot_ref"],
            "score": score, "grade": "good" if score >= 90 else "needs_cleanup" if score >= 70 else "poor",
            "presentation_hard_constraints_ok": True,
            "findings": listed, "counts": counts,
            "metrics": {"finding_count": len(findings), "blocking_count": 0,
                        "listed_finding_count": len(listed), "truncated_codes": truncated,
                        "max_findings_per_code": _MAX_FINDINGS_PER_CODE,
                        "minimum_block_gap_mm": minimum_block_gap},
            "limitations": ["spatial findings are advisory: symbol bodies use embedded library "
                            "graphics, text uses an estimated stroke-font extent",
                            "render_review_still_required_for_final_aesthetics"]}
