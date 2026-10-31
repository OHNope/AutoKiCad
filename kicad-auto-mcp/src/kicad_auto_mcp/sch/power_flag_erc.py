"""Bounded extraction of missing PWR_FLAG candidates from KiCad ERC evidence."""

from __future__ import annotations

import json
import re
from typing import Any


def missing_power_flag_candidates(
    erc: dict[str, Any], topology: dict[str, Any], pins: list[dict[str, Any]],
    graph: dict[str, Any], actual_flags: dict[str, str],
) -> list[dict[str, Any]]:
    """Map only KiCad's undriven-power-pin ERC class to candidate external rail sources."""
    memberships: dict[tuple[str, str], list[str]] = {}
    nodes_by_rail: dict[str, list[tuple[str, str]]] = {}
    for net in topology.get("nets", []):
        rail = str(net.get("name") or "").lstrip("/")
        if not rail:
            continue
        for node in net.get("nodes", []):
            key = (str(node.get("reference") or ""), str(node.get("pin") or ""))
            memberships.setdefault(key, []).append(rail)
            nodes_by_rail.setdefault(rail, []).append(key)
    pin_by_key = {
        (str(pin.get("reference") or ""), str(pin.get("number") or "")): pin
        for pin in pins
    }
    reference_by_uuid = {
        str(item.get("uuid")): str(item.get("reference") or "")
        for item in graph.get("symbols", []) if item.get("uuid")
    }
    key_by_uuid = {
        str(pin.get("uuid")): (
            str(pin.get("reference") or ""), str(pin.get("number") or ""),
        )
        for pin in pins if pin.get("uuid")
    }
    known_rails = set(nodes_by_rail)
    missing: dict[str, dict[str, Any]] = {}
    driven_rails = {rail for rail in actual_flags.values() if rail}
    # Nets a real power_out pin (or an existing flag) already drives: a part bridging one of
    # them onto an undriven rail is a conversion stage, not an off-board supply.
    powered_nets = driven_rails | {
        rail for rail, keys in nodes_by_rail.items()
        if any(str((pin_by_key.get(key) or {}).get("type") or "") == "power_out"
               for key in keys)
    }
    for sheet in erc.get("report", {}).get("sheets", []):
        for violation in sheet.get("violations", []):
            kind = str(violation.get("type") or "").casefold()
            description = str(violation.get("description") or "")
            normalized = description.casefold()
            is_power_driver = (
                "power_pin_not_driven" in kind
                or "power pin not driven" in kind.replace("_", " ")
                or (
                    "input power pin" in normalized
                    and "not driven" in normalized
                    and "output power" in normalized
                )
            )
            if not is_power_driver:
                continue
            rails: set[str] = set()
            references: set[str] = set()
            for item in violation.get("items", []):
                if not isinstance(item, dict):
                    continue
                item_uuid = str(item.get("uuid") or "")
                # KiCad names the undriven pin itself; only that pin's net is the rail.  Every
                # other net of the same symbol is unrelated, so a resolved pin never widens to
                # the whole reference.
                if item_uuid in key_by_uuid:
                    rails.update(memberships.get(key_by_uuid[item_uuid], []))
                    continue
                if item_uuid in reference_by_uuid:
                    references.add(reference_by_uuid[item_uuid])
                if item.get("reference"):
                    references.add(str(item["reference"]))
            if not rails:
                references.update(re.findall(r"#[A-Za-z]+\d+", description))
                for (reference, _), member_rails in memberships.items():
                    if reference in references:
                        rails.update(member_rails)
            if not rails:
                rails.update({
                    rail for rail in known_rails
                    if re.search(
                        rf"(?<![A-Za-z0-9_]){re.escape(rail)}(?![A-Za-z0-9_])",
                        description,
                    )
                })
            for rail in sorted(rails - driven_rails):
                candidate_sources = []
                bridge_sources = []
                for key in nodes_by_rail.get(rail, []):
                    reference, _ = key
                    pin = pin_by_key.get(key)
                    if (pin is None or reference.startswith(("#PWR", "#FLG"))
                            or str(pin.get("type") or "") == "power_out"):
                        continue
                    mcp_ref = pin.get("mcp_ref")
                    if not isinstance(mcp_ref, dict):
                        continue
                    candidate_sources.append({"mcp_ref": mcp_ref})
                    if any(other[0] == reference and other != key and net != rail
                           and net in powered_nets
                           for other, nets in memberships.items() for net in nets):
                        bridge_sources.append({"mcp_ref": mcp_ref})
                if bridge_sources:
                    candidate_sources = bridge_sources
                entry = missing.setdefault(rail, {
                    "rail": rail,
                    "source_kind": ("passive_conversion_output" if bridge_sources
                                    else "external_supply"),
                    "candidate_source_objects": [],
                    "erc_violations": [],
                })
                known = {
                    json.dumps(item, sort_keys=True)
                    for item in entry["candidate_source_objects"]
                }
                for candidate in candidate_sources:
                    encoded = json.dumps(candidate, sort_keys=True)
                    if encoded not in known:
                        entry["candidate_source_objects"].append(candidate)
                        known.add(encoded)
                entry["erc_violations"].append({
                    "type": violation.get("type"),
                    "severity": violation.get("severity"),
                    "description": description,
                    "sheet_path": sheet.get("path", "/"),
                })
    return list(missing.values())
