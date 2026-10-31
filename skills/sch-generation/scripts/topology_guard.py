#!/usr/bin/env python3
"""Compare normalized KiCad netlists before and after presentation edits."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from resume import topology_hash


def _by_ref(topology: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["ref"]: item for item in topology["components"]}


def _by_net(topology: dict[str, Any]) -> dict[str, set[str]]:
    return {item["name"]: set(item["pins"]) for item in topology["nets"]}


def _nc_pins(nets: dict[str, set[str]]) -> set[str]:
    return {pin for name, pins in nets.items() if name.startswith("unconnected-(") for pin in pins}


def compare_topologies(before: dict[str, Any], after: dict[str, Any],
                       critical_nets: list[str] | None = None) -> dict[str, Any]:
    before_components, after_components = _by_ref(before), _by_ref(after)
    before_nets, after_nets = _by_net(before), _by_net(after)
    component_added = sorted(after_components.keys() - before_components.keys())
    component_removed = sorted(before_components.keys() - after_components.keys())
    component_changed = [
        {"reference": ref, "before": before_components[ref], "after": after_components[ref]}
        for ref in sorted(before_components.keys() & after_components.keys())
        if before_components[ref] != after_components[ref]
    ]

    net_added = sorted(after_nets.keys() - before_nets.keys())
    net_removed = sorted(before_nets.keys() - after_nets.keys())
    net_pin_changes = []
    for name in sorted(before_nets.keys() & after_nets.keys()):
        added = sorted(after_nets[name] - before_nets[name])
        removed = sorted(before_nets[name] - after_nets[name])
        if added or removed:
            net_pin_changes.append({"net": name, "added_pins": added, "removed_pins": removed,
                                    "possible_short_or_merge": bool(added),
                                    "possible_open_or_split": bool(removed)})

    renamed = []
    for old_name in net_removed:
        matches = [new_name for new_name in net_added if before_nets[old_name] == after_nets[new_name]]
        if len(matches) == 1:
            renamed.append({"before": old_name, "after": matches[0],
                            "pins": sorted(before_nets[old_name])})

    before_nc, after_nc = _nc_pins(before_nets), _nc_pins(after_nets)
    critical = []
    for name in critical_nets or []:
        before_pins, after_pins = before_nets.get(name), after_nets.get(name)
        # A critical net absent from both netlists is a misspelled or mis-decoded name, not a match.
        if before_pins is None or after_pins is None or before_pins != after_pins:
            critical.append({"net": name,
                             "before_pins": sorted(before_pins or set()),
                             "after_pins": sorted(after_pins or set()),
                             "missing_before": before_pins is None,
                             "missing_after": after_pins is None})

    match = not any((component_added, component_removed, component_changed, net_added,
                     net_removed, net_pin_changes, before_nc - after_nc, after_nc - before_nc))
    return {
        "schema_version": "schematic_topology_guard.v1",
        "topology_match": match,
        "component_set_match": not (component_added or component_removed or component_changed),
        "net_pin_sets_match": not (net_added or net_removed or net_pin_changes),
        "nc_set_match": before_nc == after_nc,
        "critical_nets_match": not critical,
        "diff": {
            "components_added": component_added,
            "components_removed": component_removed,
            "components_changed": component_changed,
            "nets_added": net_added,
            "nets_removed": net_removed,
            "net_pin_changes": net_pin_changes,
            "net_renames": renamed,
            "nc_pins_added": sorted(after_nc - before_nc),
            "nc_pins_removed": sorted(before_nc - after_nc),
            "critical_net_changes": critical,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--before-netlist", required=True)
    parser.add_argument("--after-netlist", required=True)
    parser.add_argument("--critical-net", action="append", default=[])
    args = parser.parse_args()
    before_hash, before = topology_hash(Path(args.before_netlist).expanduser().resolve())
    after_hash, after = topology_hash(Path(args.after_netlist).expanduser().resolve())
    result = compare_topologies(before, after, args.critical_net)
    result["before_topology_sha256"] = before_hash
    result["after_topology_sha256"] = after_hash
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result["topology_match"] and result["critical_nets_match"] else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
