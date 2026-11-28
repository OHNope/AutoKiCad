"""Placement regression on real sheets: scratch copies only, metrics as JSON.

Each case copies a real schematic with its ``.kicad_pro``, ``sym-lib-table``, ``fp-lib-table``
and ``libraries/`` into a scratch directory (the source project is never written), turns every
label to its stub direction with ``set_label_orientation`` (which also writes KiCad's justify),
runs ``place_block_attached_parts`` with the case's declared requests and records:

- parts requested / planned / already wired / advisories (with reasons)
- net membership unchanged, geometry read-back and text gate outcome
- wire crossings (perpendicular wire interiors meeting without a junction) before and after
- text overlaps (presentation lint: text on text, text on a foreign body) before and after, and
  the new ones

    PYTHONPATH=src .venv/bin/python scripts/sch_placement_regression.py [--case main-board]
        [--source-root DIR] [--keep DIR] [--render]

``--source-root`` (default ``$KICAD_AUTO_SCH_PLACEMENT_SOURCE``) is the checkout of the multi-board
project whose sheets the cases name.

Exit status is 1 when a case loses a part, changes a net or adds a text overlap.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from kicad_auto_mcp.core.cli import executable
from kicad_auto_mcp.sch.connectivity import net_partition
from kicad_auto_mcp.sch.edits import apply_operations
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.sch.pins import list_pin_locations
from kicad_auto_mcp.sch.presentation import new_text_overlaps, text_overlaps
from kicad_auto_mcp.sch.schematic import point_key, read_graph
from kicad_auto_mcp.tools.schematic_block_planner import place_block_attached_parts


def _request(part: str, reference: str, pin: str, role: str) -> dict[str, Any]:
    return {"part": part, "owner_pin": {"reference": reference, "pin": pin}, "role": role}


CASES: dict[str, dict[str, Any]] = {
    "main-board": {
        "schematic": "main-board/stamp-p4-cam-main.kicad_sch",
        "requests": [
            *(_request(part, "J2", pin, "pullup") for part, pin in
              (("R2", "3"), ("R3", "7"), ("R4", "8"), ("R5", "1"), ("R6", "2"), ("R7", "9"))),
            _request("R1", "J2", "5", "series"), _request("R10", "U1", "31", "series"),
            _request("R9", "J3", "1", "series"),
            _request("SW1", "U1", "34", "shunt"), _request("SW2", "U1", "36", "shunt"),
            _request("R8", "U2", "4", "pulldown"),
            _request("C4", "J2", "4", "decoupling"), _request("C5", "J2", "4", "decoupling"),
            _request("C1", "U1", "14", "decoupling"), _request("C2", "U2", "5", "decoupling"),
            _request("C3", "U2", "1", "decoupling"), _request("C6", "U3", "3", "decoupling"),
            _request("C7", "U3", "5", "decoupling"),
            _request("D2", "R10", "2", "shunt"),
        ],
    },
    "cam-adapter": {
        "schematic": "cam-adapter/stamp-p4-cam-adapter.kicad_sch",
        "requests": [
            _request("R1", "J2", "11", "pullup"), _request("R2", "J2", "14", "pullup"),
            _request("R3", "J2", "13", "pullup"), _request("R4", "J2", "12", "series"),
            _request("R5", "J2", "12", "pulldown"),
            _request("C1", "J2", "15", "decoupling"), _request("C2", "J2", "15", "decoupling"),
        ],
    },
}


def scratch_copy(source: Path, directory: Path) -> Path:
    """Copy a schematic with the project files its symbols resolve through."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in (source.name, source.with_suffix(".kicad_pro").name, "sym-lib-table", "fp-lib-table"):
        if (source.parent / name).is_file():
            shutil.copy2(source.parent / name, directory / name)
    if (source.parent / "libraries").is_dir():
        shutil.copytree(source.parent / "libraries", directory / "libraries", dirs_exist_ok=True)
    return directory / source.name


def orient_labels(path: Path) -> int:
    """Turn every label to point away from the wire it ends (or the pin it sits on)."""
    graph = read_graph(path)
    pins = {point_key(pin["position"]): pin for pin in list_pin_locations(path)}
    operations = []
    for label in graph["labels"]:
        anchor = point_key(label["position"])
        ends = [wire for wire in graph["wires"] if anchor in (point_key(wire["start"]), point_key(wire["end"]))]
        if len(ends) == 1:
            start, end = point_key(ends[0]["start"]), point_key(ends[0]["end"])
            other = end if start == anchor else start
            dx, dy = anchor[0] - other[0], anchor[1] - other[1]
            angle = 0 if dx > 0 else 180 if dx < 0 else 90 if dy < 0 else 270
        elif anchor in pins:
            angle = int(pins[anchor]["outward_angle"]) % 360
        else:
            continue
        operations.append({"op": "set_label_orientation", "target": {"locator": {
            "text": label["text"], "position": label["position"]}}, "arguments": {"angle": angle}})
    if operations:
        apply_operations(path, operations, dry_run=False)
    return len(operations)


def wire_crossings(graph: dict[str, Any]) -> int:
    """Horizontal and vertical wire interiors that cross where no junction joins them."""
    junctions = {point_key(item["position"]) for item in graph.get("junctions", []) if item.get("position")}
    horizontal, vertical = [], []
    for wire in graph["wires"]:
        (x0, y0), (x1, y1) = wire["start"], wire["end"]
        if y0 == y1 and x0 != x1:
            horizontal.append((min(x0, x1), max(x0, x1), y0))
        elif x0 == x1 and y0 != y1:
            vertical.append((min(y0, y1), max(y0, y1), x0))
    return sum(1 for a, b, y in horizontal for c, d, x in vertical
               if a < x < b and c < y < d and point_key([x, y]) not in junctions)


def _render(path: Path) -> Path:
    subprocess.run([executable(), "sch", "export", "svg", "--exclude-drawing-sheet", "-o", str(path.parent),
                    str(path)], check=True, capture_output=True, timeout=180)
    return path.with_suffix(".svg")


def run_case(name: str, source_root: Path, scratch: Path, render: bool = False) -> dict[str, Any]:
    case = CASES[name]
    path = scratch_copy(source_root / case["schematic"], scratch / name)
    oriented = orient_labels(path)
    graph_before = read_graph(path)
    partition_before = net_partition(graph_before, list_pin_locations(path))
    overlaps_before = text_overlaps(path, graph_before)
    crossings_before = wire_crossings(graph_before)
    started = time.monotonic()
    result = place_block_attached_parts(str(path), case["requests"], expected_snapshot_ref=file_sha256(path),
                                        dry_run=False, response_profile="full")
    elapsed = round(time.monotonic() - started, 1)
    report = result["outcome"]["detail"]["checks"].get("block_attached_parts", {})
    decisions = report.get("decisions", [])
    graph_after = read_graph(path)
    overlaps_after = text_overlaps(path, graph_after)
    statuses = {decision["part"]: decision["status"] for decision in decisions}
    metrics = {
        "case": name, "schematic": str(path), "labels_oriented": oriented, "success": result["success"],
        "error": result.get("error_code"), "message": result.get("message"), "seconds": elapsed,
        "requested": len(case["requests"]),
        "planned": sorted(part for part, status in statuses.items() if status == "planned"),
        "already_wired": sorted(part for part, status in statuses.items() if status == "already_direct"),
        "advisories": {decision["part"]: decision.get("reason") for decision in decisions
                       if decision["status"] == "label_boundary"},
        "net_membership_unchanged": net_partition(graph_after, list_pin_locations(path))["signature"]
        == partition_before["signature"],
        "geometry_readback_mismatches": len(report.get("verification", {}).get("geometry_readback_mismatches", [])),
        "wire_crossings": {"before": crossings_before, "after": wire_crossings(graph_after)},
        "text_overlaps": {"before": sum(overlaps_before.values()), "after": sum(overlaps_after.values()),
                          "new": new_text_overlaps(overlaps_before, overlaps_after)},
    }
    if render:
        metrics["svg"] = str(_render(path))
    metrics["regressed"] = bool(not result["success"] or metrics["advisories"]
                                or not metrics["net_membership_unchanged"] or metrics["text_overlaps"]["new"])
    return metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--case", choices=sorted(CASES), action="append")
    source_default = os.environ.get("KICAD_AUTO_SCH_PLACEMENT_SOURCE")
    parser.add_argument("--source-root", type=Path, default=Path(source_default) if source_default else None,
                        required=source_default is None)
    parser.add_argument("--keep", type=Path, help="scratch directory to keep (default: a temp dir, removed)")
    parser.add_argument("--render", action="store_true", help="also export each result as SVG")
    args = parser.parse_args(argv)
    scratch = args.keep or Path(tempfile.mkdtemp(prefix="sch-placement-regression-"))
    try:
        results = [run_case(name, args.source_root.expanduser(), scratch, args.render)
                   for name in args.case or sorted(CASES)]
    finally:
        if args.keep is None:
            shutil.rmtree(scratch, ignore_errors=True)
    print(json.dumps(results, indent=2, default=str))
    return 1 if any(item["regressed"] for item in results) else 0


if __name__ == "__main__":
    sys.exit(main())
