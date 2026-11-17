#!/usr/bin/env python3
"""Validate and emit executable special-route inputs for a routing-test template.

Usage: build_special_routes.py <template_dir> <facts.json>

Every diff_pairs entry must explicitly be either:
  * ready: routing_profile + profile_path + non-empty route_groups; or
  * blocked: routing_status="blocked" + non-empty gaps.

The ready form is checked against the placed PCB graph so a future routing run does not have to
guess which two pads belong to each polarity of a multi-drop or duplicate-pad net.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path


PROFILE_ALLOWED = {
    "schema_version", "profile_id", "kind", "evidence_refs", "coupling", "skew",
    "target_spacing_mm", "spacing_tolerance_mm", "impedance_ohms", "trace_width_mm",
    "minimum_track_width_mm", "maximum_length_mm", "maximum_vias", "escape_radius_mm",
}
PROFILE_REQUIRED = {"schema_version", "profile_id", "kind", "evidence_refs"}
DIFF_REQUIRED = {"coupling", "skew", "target_spacing_mm", "spacing_tolerance_mm",
                 "trace_width_mm"}
PAIR_COUPLINGS = {"continuous", "independent_fallback_allowed"}
SKEW_BASES = {"limit", "edge_rate", "bit_rate"}


def _positive_number(value, field, *, allow_zero=False):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{field} must be numeric")
    if value < 0 if allow_zero else value <= 0:
        raise ValueError(f"{field} must be {'non-negative' if allow_zero else 'positive'}")


def validate_profile(profile):
    if not isinstance(profile, dict):
        raise ValueError("routing_profile must be an object")
    missing = PROFILE_REQUIRED - profile.keys()
    extra = profile.keys() - PROFILE_ALLOWED
    if missing:
        raise ValueError(f"routing_profile missing fields: {sorted(missing)}")
    if extra:
        raise ValueError(f"routing_profile has unsupported fields: {sorted(extra)}")
    if profile["schema_version"] != "special_routing_profile.v1":
        raise ValueError("routing_profile.schema_version must be special_routing_profile.v1")
    if not isinstance(profile["profile_id"], str) or not profile["profile_id"]:
        raise ValueError("routing_profile.profile_id must be non-empty")
    evidence = profile["evidence_refs"]
    if not isinstance(evidence, list) or not evidence or not all(isinstance(x, dict) for x in evidence):
        raise ValueError("routing_profile.evidence_refs must be a non-empty object array")
    if profile["kind"] == "differential_pair":
        missing = DIFF_REQUIRED - profile.keys()
        if missing:
            raise ValueError(f"differential profile missing executable fields: {sorted(missing)}")
        if profile["coupling"] not in PAIR_COUPLINGS:
            raise ValueError(f"coupling must be one of {sorted(PAIR_COUPLINGS)}")
        timing = profile["skew"].get("timing") if isinstance(profile["skew"], dict) else None
        if not isinstance(timing, dict) or timing.get("basis") not in SKEW_BASES:
            raise ValueError(f"skew.timing.basis must be one of {sorted(SKEW_BASES)}")
    for field in ("target_spacing_mm", "trace_width_mm", "minimum_track_width_mm",
                  "maximum_length_mm", "escape_radius_mm", "impedance_ohms"):
        if field in profile:
            _positive_number(profile[field], field)
    if "spacing_tolerance_mm" in profile:
        _positive_number(profile["spacing_tolerance_mm"], "spacing_tolerance_mm", allow_zero=True)
    if "maximum_vias" in profile and (not isinstance(profile["maximum_vias"], int)
                                      or isinstance(profile["maximum_vias"], bool)
                                      or profile["maximum_vias"] < 0):
        raise ValueError("maximum_vias must be a non-negative integer")
    if "escape_radius_mm" in profile:
        minimum = profile.get("minimum_track_width_mm")
        width = profile.get("trace_width_mm")
        if minimum is None or width is None or minimum > width:
            raise ValueError(
                "escape_radius_mm requires minimum_track_width_mm <= trace_width_mm"
            )


def _pad_index(graph):
    return {pad["object_id"]: pad for pad in graph["objects"]["pads"]}


def _validate_route_groups(pair, pads):
    positive = pair.get("positive_net")
    negative = pair.get("negative_net")
    if not positive or not negative:
        raise ValueError(f"{pair.get('pair_id')}: positive_net and negative_net are required")
    groups = pair.get("route_groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError(f"{pair['pair_id']}: route_groups must be non-empty")
    seen_ids = set()
    endpoint_pitches = []
    for group in groups:
        group_id = group.get("group_id")
        if not isinstance(group_id, str) or not group_id or group_id in seen_ids:
            raise ValueError(f"{pair['pair_id']}: every route group needs a unique group_id")
        seen_ids.add(group_id)
        net_pad_groups = group.get("net_pad_groups")
        if (not isinstance(net_pad_groups, list) or len(net_pad_groups) != 2
                or any(not isinstance(x, list) or len(x) != 2 for x in net_pad_groups)):
            raise ValueError(
                f"{pair['pair_id']}/{group_id}: differential route requires two polarities "
                "with exactly two pad object ids each"
            )
        for expected_net, object_ids in zip((positive, negative), net_pad_groups):
            for object_id in object_ids:
                pad = pads.get(object_id)
                if pad is None:
                    raise ValueError(f"{pair['pair_id']}/{group_id}: unknown pad {object_id}")
                if pad.get("net_name") != expected_net:
                    raise ValueError(
                        f"{pair['pair_id']}/{group_id}: {object_id} is on {pad.get('net_name')!r}, "
                        f"expected {expected_net!r}"
                    )
        for endpoint in (0, 1):
            pos = pads[net_pad_groups[0][endpoint]].get("position", {})
            neg = pads[net_pad_groups[1][endpoint]].get("position", {})
            try:
                pitch = math.hypot(float(pos["x_mm"]) - float(neg["x_mm"]),
                                   float(pos["y_mm"]) - float(neg["y_mm"]))
            except (KeyError, TypeError, ValueError):
                raise ValueError(
                    f"{pair['pair_id']}/{group_id}: pad positions are required to audit escape pitch"
                )
            endpoint_pitches.append((group_id, endpoint, pitch))

    profile = pair["routing_profile"]
    target = float(profile["target_spacing_mm"])
    tolerance = float(profile["spacing_tolerance_mm"])
    outside = [(group_id, endpoint, pitch) for group_id, endpoint, pitch in endpoint_pitches
               if pitch < target - tolerance - 1e-9 or pitch > target + tolerance + 1e-9]
    if outside and "escape_radius_mm" not in profile:
        details = ", ".join(f"{group_id}[{endpoint}]={pitch:.3f}mm"
                            for group_id, endpoint, pitch in outside)
        raise ValueError(
            f"{pair['pair_id']}: endpoint pad pitch leaves the coupled spacing band ({details}); "
            "declare escape_radius_mm and minimum_track_width_mm"
        )


def build_special_routes(template_dir, facts):
    template = Path(template_dir)
    graph = json.loads((template / "inputs/placed-pcb-graph.json").read_text())
    pads = _pad_index(graph)
    ready = []
    blocked = []
    generated = []

    for pair in facts.get("diff_pairs", []):
        pair_id = pair.get("pair_id", "<unnamed>")
        if pair.get("routing_status") == "blocked":
            gaps = pair.get("gaps")
            if not isinstance(gaps, list) or not gaps:
                raise ValueError(f"{pair_id}: blocked routing status requires non-empty gaps")
            blocked.append({"pair_id": pair_id, "gaps": gaps})
            continue
        if "routing_profile" not in pair or "profile_path" not in pair:
            raise ValueError(
                f"{pair_id}: special-routing information is incomplete; provide routing_profile + "
                "profile_path + route_groups, or explicitly mark routing_status=blocked"
            )
        validate_profile(pair["routing_profile"])
        _validate_route_groups(pair, pads)
        relpath = Path(pair["profile_path"])
        if relpath.is_absolute() or relpath.parent != Path("inputs") or relpath.suffix != ".json":
            raise ValueError(f"{pair_id}: profile_path must be inputs/<name>.json")
        output = template / relpath
        output.write_text(json.dumps(pair["routing_profile"], ensure_ascii=False, indent=2) + "\n")
        generated.append(str(relpath))
        ready.append({
            "pair_id": pair_id,
            "positive_net": pair["positive_net"],
            "negative_net": pair["negative_net"],
            "authority": pair.get("authority", "declared"),
            "claim_boundary": pair.get("claim_boundary", "geometry_only"),
            "profile_path": str(relpath),
            "route_groups": pair["route_groups"],
        })

    plan = {
        "schema_version": "routing_template_special_routes.v1",
        "source_board_sha256": facts["entry_board_sha256"],
        "ready_pairs": ready,
        "blocked_pairs": blocked,
    }
    plan_path = template / "inputs/special-routing-plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
    generated.append("inputs/special-routing-plan.json")
    return generated


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        raise SystemExit("usage: build_special_routes.py <template_dir> <facts.json>")
    facts = json.loads(Path(argv[1]).read_text())
    for path in build_special_routes(argv[0], facts):
        print(path)


if __name__ == "__main__":
    main()
