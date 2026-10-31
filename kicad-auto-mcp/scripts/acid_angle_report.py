#!/usr/bin/env python3
"""Standalone acid-angle (酸角) report for any ``.kicad_pcb`` board.

Prints the pads where two incident tracks form a fabrication acid angle -- an
acute V between two tracks leaving the same pad -- with the routing/displacement
lever classification and per-violation severity.  The separate 75-105 degree
right-angle house rule can be requested with
``--include-right-angle-house-rule``.

Usage::

    uv run python scripts/acid_angle_report.py BOARD.kicad_pcb [--track-width 0.25] [--clearance 0.2]

The detector is read-only.  ``--track-width`` / ``--clearance`` only size the
45-degree corridor probe; detection itself uses the board's own track geometry.
Without them the sibling ``.kicad_pro`` Default netclass is used (falling back
to 0.25/0.2 mm).

Reuses the same detection core as the ``evaluate_pcb_acid_angles`` MCP tool.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Make the MCP package importable when run from the repo root or scripts/.
_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from kicad_auto_mcp.pcb.pcb_acid_angle import resolve_dimensions, detect_acid_angles


def _format_lists(item: dict, *keys: str) -> str:
    parts = []
    for key in keys:
        value = item.get(key)
        if value:
            parts.append(f"{key}={value}")
    return " ".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Report pads where two incident tracks meet at a bad angle.")
    parser.add_argument("board", type=Path, help="path to a .kicad_pcb file")
    parser.add_argument("--track-width", type=float, default=None,
                        help="corridor track width in mm (default: project netclass / 0.25)")
    parser.add_argument("--clearance", type=float, default=None,
                        help="corridor clearance in mm (default: project netclass / 0.2)")
    parser.add_argument("--probe-length", type=float, default=2.0,
                        help="45-degree corridor probe length in mm (default 2.0)")
    parser.add_argument("--include-right-angle-house-rule", action="store_true",
                        help="also report the optional 75-105 degree house-rule window")
    parser.add_argument("--json", action="store_true",
                        help="emit the full structured report as JSON")
    args = parser.parse_args()

    if not args.board.is_file():
        print(f"error: no such board: {args.board}", file=sys.stderr)
        return 2

    width, clearance = resolve_dimensions(args.board, args.track_width, args.clearance)
    report_kwargs = {
        "track_width_mm": width,
        "clearance_mm": clearance,
        "probe_length_mm": args.probe_length,
    }
    if args.include_right_angle_house_rule:
        report_kwargs["angle_window_deg"] = ((5.0, 43.0), (75.0, 105.0))
    report = detect_acid_angles(args.board, **report_kwargs)

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Acid-angle report: {args.board.name}")
    print(f"  track_width={width} clearance={clearance} "
          f"probe={args.probe_length} window={report['config']['angle_window_deg']}")
    print(f"  violations={report['total_violations']} pads="
          f"{report['violating_pad_count']} nets={report['violating_net_count']} "
          f"footprints={report['violating_footprint_count']}")
    print(f"  levers: routing={report['lever_counts']['routing']} "
          f"displacement={report['lever_counts']['displacement']}")
    print()
    if not report["violations"]:
        print("  (no violations)")
        return 0
    print(f"  {'pad':<9} {'net':<20} {'junction':>9}  lever        pairs")
    for item in report["violations"]:
        pairs = ", ".join(
            f"({pair['track_a_deg']:.0f},{pair['track_b_deg']:.0f})"
            for pair in item["violating_pairs"])
        print(f"  {item['alias']:<9} {item['net_name']:<20} "
              f"{item['junction_angle_deg']:>7.1f}   "
              f"{item['lever']:<12} {pairs}")
        detail = _format_lists(item, "exit_directions_deg", "stitch_directions_deg")
        if detail:
            print(f"             {detail}")
    print()
    print("Per net:")
    for entry in report["per_net"]:
        print(f"  {entry['count']:>3}  {entry['net_name']}")
    print("Per footprint:")
    for entry in report["per_footprint"]:
        print(f"  {entry['count']:>3}  {entry['footprint']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
