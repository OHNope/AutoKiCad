#!/usr/bin/env python3
"""Extract power/signal track widths from a real KiCad project and apply them to a
routing-test template's .kicad_pro.

This is the deterministic width-carry step of the build-routing-test skill. It turns
"the real project routed power at X mm and signals at Y mm" into the template's
netclass config, so every routing run auto-resolves the right per-net width without
anyone re-stating it.

Width resolution order (highest tier wins):

1. **project_netclass** — the source `.kicad_pro` declares a non-Default class with a
   wider track (e.g. `Power` 0.5 mm) or per-net `netclass_patterns`. Carried verbatim.
2. **observed_tracks** — the source `.kicad_pcb` has no wider class, but the routed
   board itself uses wider tracks on some nets. Those nets ARE the power nets; their
   width IS the power width. Purely data-driven, no name guessing. GND is naturally
   excluded when it is zone-poured (no tracks).
3. **user_spec** — `--power-width` / `--signal-width` overrides, recorded with
   authority `user_spec`. Wins over both tiers above.

Usage:
    apply_netclasses.py <src_pro> <src_pcb> <dst_pro> \
        [--power-width MM] [--signal-width MM] [--power-patterns "A,B,C"]

Reads net_settings.classes + netclass_patterns from <src_pro> (JSON, version 3), samples
per-net track widths from <src_pcb> (s-expression), writes the resolved classes and
patterns into <dst_pro>, and prints a one-line JSON summary. Every input is read; only
<dst_pro> is written. Never mutates the source project.

The summary JSON (parsed by the skill's agent and recorded in the template manifest):

    {
      "netclass_count": 2,
      "classes": [{"name": "Default", "track_width_mm": 0.2, ...},
                  {"name": "Power", "track_width_mm": 0.5, ...}],
      "patterns": [{"netclass": "Power", "pattern": "+3.3V"}, ...],
      "matched_nets_on_this_board": ["+3.3V", "+5V"],
      "width_sources": {
        "signal": {"width_mm": 0.2, "tier": "project_netclass"},
        "power":  {"width_mm": 0.5, "tier": "observed_tracks"}
      },
      "note": "..."
    }
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    write_json_atomic, is_ground_net_name, is_rail_net_name, _default_netclass, _netclasses,
    load_project_document, project_net_settings, atom, child, children, parse_sexpr,
)



def load_pcb_nets_and_widths(path):
    """Return (net name -> net name, net name -> set(track widths)) from the .kicad_pcb.

    KiCad 9 boards reference nets by code through a top-level net table; KiCad 10 boards
    reference them by name.  Both resolve to names here.
    """
    root = parse_sexpr(Path(path).read_text(encoding="utf-8"))[0]
    table = {net[1]: net[2] for net in children(root, "net") if len(net) >= 3}

    def name_of(net):  # (net 3) / (net 3 "GND") / (net "GND")
        return net[2] if len(net) >= 3 else table.get(net[1], net[1])

    names = set(table.values())
    stack = [item for item in root[1:] if isinstance(item, list) and item and item[0] != "net"]
    while stack:
        node = stack.pop()
        if node[0] == "net" and len(node) >= 2:
            names.add(name_of(node))
        stack.extend(item for item in node[1:] if isinstance(item, list) and item)
    names.discard("")
    widths = {}
    for segment in children(root, "segment"):
        net, width = child(segment, "net"), atom(segment, "width", default=None)
        if net is not None and len(net) >= 2 and width is not None:
            widths.setdefault(name_of(net), set()).add(float(width))
    return {name: name for name in names}, widths


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(2)
    src_pro, src_pcb, dst_pro = sys.argv[1:4]
    args = sys.argv[4:]
    power_override = signal_override = None
    power_patterns_override = None
    while args:
        if args[0] == "--power-width":
            power_override = float(args[1]); args = args[2:]
        elif args[0] == "--signal-width":
            signal_override = float(args[1]); args = args[2:]
        elif args[0] == "--power-patterns":
            power_patterns_override = [p.strip() for p in args[1].split(",") if p.strip()]; args = args[2:]
        else:
            print(f"unknown arg: {args[0]}", file=sys.stderr); sys.exit(2)

    src = load_project_document(Path(src_pro))
    src_classes = project_net_settings(src).get("classes", [])
    src_patterns = project_net_settings(src).get("netclass_patterns", [])
    default_cls = _default_netclass(_netclasses(Path(src_pro))) or {}
    signal_width = signal_override if signal_override is not None else float(default_cls.get("track_width", 0.2))
    signal_tier = "user_spec" if signal_override is not None else "project_netclass"

    netnames, netwidths = load_pcb_nets_and_widths(src_pcb)
    declared = [n for n in netnames.values()]

    # Tier 1: a declared non-Default class with a wider track.
    power_cls = None
    for c in src_classes:
        if c.get("name") == "Default":
            continue
        w = float(c.get("track_width", 0))
        if w > signal_width:
            power_cls = c
            break
    power_tier = None
    if power_cls is not None:
        power_width = float(power_cls.get("track_width"))
        power_patterns = [p.get("pattern") for p in src_patterns if p.get("netclass") == power_cls.get("name")]
        if not power_patterns:
            power_patterns = [n for n in declared if is_rail_net_name(n)]
        power_tier = "project_netclass"
    else:
        # Tier 2: observe the routed board — which nets carried wider tracks?
        wide_nets = {}
        for code, ws in netwidths.items():
            maxw = max(ws)
            if maxw > signal_width:
                wide_nets.setdefault(maxw, set()).add(netnames.get(code, f"net{code}"))
        if wide_nets:
            # The most common wide width is the power width; its nets are the power nets.
            power_width = max(wide_nets, key=lambda w: len(wide_nets[w]))
            power_patterns = sorted(wide_nets[power_width])
            power_tier = "observed_tracks"
        else:
            power_width = None
            power_patterns = []

    # Tier 3: explicit user override wins.
    if power_override is not None:
        power_width = power_override
        power_tier = "user_spec"
    if power_patterns_override is not None:
        power_patterns = power_patterns_override

    # GND is expected to be a poured zone; never force it into the Power class.
    power_patterns = [p for p in power_patterns if not (p and is_ground_net_name(p))]

    # Build the template's net_settings.
    ns = project_net_settings(src)
    classes = []
    default = dict(default_cls) if default_cls else {
        "bus_width": 12, "clearance": 0.2, "diff_pair_gap": 0.25, "diff_pair_via_gap": 0.25,
        "diff_pair_width": 0.2, "line_style": 0, "microvia_diameter": 0.3, "microvia_drill": 0.1,
        "name": "Default", "pcb_color": "rgba(0, 0, 0, 0.000)", "priority": 2147483647,
        "schematic_color": "rgba(0, 0, 0, 0.000)", "track_width": signal_width, "tuning_profile": "",
        "via_diameter": 0.6, "via_drill": 0.3, "wire_width": 6,
    }
    default["track_width"] = signal_width
    default["name"] = "Default"
    classes.append(default)

    if power_width is not None and power_patterns:
        power = {k: v for k, v in default.items()}
        power["name"] = "Power"
        power["priority"] = 0
        power["track_width"] = power_width
        classes.append(power)
        patterns = [{"netclass": "Power", "pattern": p} for p in power_patterns]
    else:
        patterns = []

    ns["classes"] = classes
    ns["netclass_assignments"] = ns.get("netclass_assignments")
    ns["netclass_patterns"] = patterns

    dst = load_project_document(Path(dst_pro)) if Path(dst_pro).exists() else src
    dst["net_settings"] = ns
    write_json_atomic(Path(dst_pro), dst)

    matched = [n for n in power_patterns if n in declared]
    note = []
    if power_tier == "project_netclass":
        note.append(f"power width {power_width} from a declared non-Default netclass")
    elif power_tier == "observed_tracks":
        note.append(f"power width {power_width} measured from the source board's routed tracks")
    elif power_tier == "user_spec":
        note.append(f"power width {power_width} user-specified")
    if signal_tier == "user_spec":
        note.append(f"signal width {signal_width} user-specified")
    summary = {
        "netclass_count": len(classes),
        "classes": [{"name": c["name"], "track_width_mm": c["track_width"],
                     "clearance_mm": c.get("clearance"), "via_diameter_mm": c.get("via_diameter"),
                     "via_drill_mm": c.get("via_drill")} for c in classes],
        "patterns": patterns,
        "matched_nets_on_this_board": matched,
        "width_sources": {
            "signal": {"width_mm": signal_width, "tier": signal_tier},
            "power": {"width_mm": power_width, "tier": power_tier} if power_width else None,
        },
        "note": "; ".join(note) or "default netclass only",
    }
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
