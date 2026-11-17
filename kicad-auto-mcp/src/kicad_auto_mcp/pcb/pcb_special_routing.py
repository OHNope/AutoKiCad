from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .pcb_board import apply_board_operations, read_pcb_graph
from .pcb_pair_routing import (independent_escape_allowed, pair_skew_limit_mm, reject_removed_fields,
                               route_differential_pair_profile)
from .pcb_timing_budget import pair_skew_timing
from .pcb_routing import failure_reason_or_default, pair_net_codes, route_negotiated_signals
from .pcb_routing_review import check_pad_connectivity_many, evaluate_differential_pairs
from .pcb_reference_baseline import (build_reference_baseline_route,
                                     _reference_copper_connectivity)
from .pcb_special_route_cleanup import (
    duplicate_special_route_ripup_operations,
    filter_existing_special_route_additions,
    special_route_net_scope,
)
from ..core.errors import KicadAutoError
from ..core.hash_utils import canonical_json_sha256, file_sha256, require_digest
from ..core.outcome import CheckEvidence, PlanEnvelope
from .pcb_design_rules import design_rules_fingerprint, project_hole_rules, resolve_net_clearances
from .pcb_routing_policy import group_net_codes
from .pcb_routing_rules import routing_design_rules, with_net_track_widths
from .pcb_via_tiers import net_vias_mm
from .pcb_plan_apply import not_applicable, plan_staged
from .pcb_tool_contracts import SpecialRoutingProfile
from .pcb_workspace_tx import StagedApply


SPECIAL_KINDS = {
    "differential_pair", "length_matched", "impedance_controlled", "high_current",
    "rf", "clock", "sensitive_analog", "reference_board_bundle",
}


def _pair_net_names(board: Path, net_pad_groups: list[list[str]]) -> list[str]:
    graph = read_pcb_graph(board)
    pads = {str(pad.get("object_id")): pad
            for pad in graph.get("objects", {}).get("pads", []) or []}
    return [str(pads.get(group[0], {}).get("net_name") or "") for group in net_pad_groups if group]


def _special_diff_quality(board: Path, profile: SpecialRoutingProfile,
                          net_pad_groups: list[list[str]],
                          names: list[str] | None = None) -> dict[str, Any] | None:
    if profile.get("kind") != "differential_pair" or len(net_pad_groups) != 2:
        return None
    names = names if names is not None else _pair_net_names(board, net_pad_groups)
    if len(names) != 2 or any(not name for name in names):
        return {"success": False, "status": "unknown", "reason": "pair_net_names_unresolved"}
    result = evaluate_differential_pairs(
        board, [{"nets": names, "profile": profile}], None, None, None,
    )
    pair_id = f"diff_pair:{names[0]}/{names[1]}"
    pair = next((item for item in result.get("pairs") or []
                 if isinstance(item, dict) and item.get("pair_id") == pair_id), None)
    if pair is None:
        return {"success": False, "status": "unknown", "pair_id": pair_id,
                "reason": "requested_pair_quality_missing"}
    blocking_count = sum(
        (item.get("evidence") or {}).get("pair_id") == pair_id
        and item.get("blocking_level") == "blocks_release"
        for item in result.get("review_items") or [] if isinstance(item, dict)
    )
    geometry = pair.get("geometry") if isinstance(pair.get("geometry"), dict) else {}
    routed = geometry.get("routed") if isinstance(geometry.get("routed"), dict) else {}
    symmetry = geometry.get("symmetry") if isinstance(geometry.get("symmetry"), dict) else {}
    return {
        "success": bool(result.get("success", True)),
        "status": pair.get("status", "unknown"),
        "pair_count": 1,
        "blocking_finding_count": blocking_count,
        "pair_id": pair.get("pair_id"),
        "lengths": {"positive": routed.get("positive_length_mm"),
                    "negative": routed.get("negative_length_mm")},
        "length_skew": geometry.get("length_mismatch_mm"),
        "skew": pair.get("skew"),
        "via_counts": {"positive": symmetry.get("positive_via_count"),
                       "negative": symmetry.get("negative_via_count")},
        "coupled_length": geometry.get("coupled_length_mm"),
        "uncoupled_length": geometry.get("uncoupled_length_mm"),
        "top_findings": list(pair.get("findings") or [])[:3],
    }


def _special_plan_context(board: Path, profile: SpecialRoutingProfile,
                          board_hash: str) -> dict[str, Any]:
    context: dict[str, Any] = {
        "board_hash": board_hash,
        "profile_sha256": canonical_json_sha256(profile),
        "design_rules_sha256": design_rules_fingerprint(board),
    }
    manifest_path = board.parent / "workspace.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            candidate = manifest.get("candidate_board") or {}
            if (board.parent / str(candidate.get("path") or "")).resolve() == board.resolve():
                context["workspace_id"] = manifest.get("generation_id")
                context["candidate_board_path"] = candidate.get("path")
        except (OSError, json.JSONDecodeError):
            pass
    return context


class SpecialProfileError(KicadAutoError, ValueError):
    """A special routing profile that fails validation: every problem at once in ``errors``,
    each ``{code, json_pointer, message}``."""

    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("invalid_special_routing_profile",
                         "; ".join(item["message"] for item in errors), errors=errors)


def _pair_topology_errors(profile: SpecialRoutingProfile, groups: list[list[str]]) -> list[dict[str, str]]:
    """v2 ``pair_nodes``/``pair_legs`` problems; each shape failure has its own code."""
    errors: list[dict[str, str]] = []

    def fail(code: str, pointer: str, message: str) -> None:
        errors.append({"code": code, "json_pointer": pointer, "message": message})

    nodes, legs = profile.get("pair_nodes"), profile.get("pair_legs")
    if not isinstance(nodes, list):
        fail("pair_nodes_not_list", "/pair_nodes", "special_routing_profile.v2 pair_nodes must be a list")
    elif len(nodes) < 2:
        fail("pair_nodes_too_few", "/pair_nodes",
             f"special_routing_profile.v2 needs at least 2 pair_nodes, got {len(nodes)}")
    if not isinstance(legs, list):
        fail("pair_legs_not_list", "/pair_legs", "special_routing_profile.v2 pair_legs must be a list")
    elif isinstance(nodes, list) and len(legs) != len(nodes) - 1:
        fail("pair_legs_count_mismatch", "/pair_legs",
             f"{len(nodes)} pair_nodes need {len(nodes) - 1} pair_legs, got {len(legs)}")
    if not isinstance(nodes, list) or not isinstance(legs, list):
        return errors
    positive = {str(pad_id) for pad_id in groups[0]}
    negative = {str(pad_id) for pad_id in groups[1]}
    seen_pos: set[str] = set()
    seen_neg: set[str] = set()
    for index, node in enumerate(nodes):
        pointer = f"/pair_nodes/{index}"
        if not isinstance(node, dict):
            fail("pair_node_not_object", pointer, "each pair_nodes entry must be an object")
            continue
        pos, neg = node.get("positive_pad_id"), node.get("negative_pad_id")
        if not isinstance(pos, str) or not isinstance(neg, str):
            fail("pair_node_pads_missing", pointer, "pair_nodes require positive_pad_id and negative_pad_id")
            continue
        if pos not in positive or neg not in negative or pos in seen_pos or neg in seen_neg:
            fail("pair_node_polarity_mapping", pointer,
                 "pair_nodes must form a one-to-one polarity mapping within the selected nets")
        seen_pos.add(pos)
        seen_neg.add(neg)
    if not errors and (seen_pos != positive or seen_neg != negative):
        fail("pair_nodes_incomplete", "/pair_nodes",
             "pair_nodes must cover every selected polarity pad exactly once")
    adjacency: dict[int, set[int]] = {index: set() for index in range(len(nodes))}
    edges: set[tuple[int, int]] = set()
    for index, leg in enumerate(legs):
        pointer = f"/pair_legs/{index}"
        if not isinstance(leg, list) or len(leg) != 2 or any(not isinstance(value, int) for value in leg):
            fail("pair_leg_shape", pointer, "pair_legs entries must be [start_node, end_node]")
            continue
        left, right = leg
        if left == right or not (0 <= left < len(nodes) and 0 <= right < len(nodes)):
            fail("pair_leg_invalid_node", pointer, "pair_legs references invalid pair node")
            continue
        edge = (min(left, right), max(left, right))
        if edge in edges:
            fail("pair_leg_duplicate", pointer, "pair_legs contains a duplicate tree edge")
            continue
        edges.add(edge)
        adjacency[left].add(right)
        adjacency[right].add(left)
    if nodes and not errors:
        reached = {0}
        stack = [0]
        while stack:
            current = stack.pop()
            for neighbour in adjacency[current] - reached:
                reached.add(neighbour)
                stack.append(neighbour)
        if len(reached) != len(nodes):
            fail("pair_legs_disconnected", "/pair_legs",
                 "pair_legs must form one connected matched-pair tree")
    # Skew is measured between the pair's two ends (an xSignal); every other leg is a stub. A
    # plain path names its ends; a branching tree must declare them.
    ends = profile.get("pair_ends")
    if ends is not None and (not isinstance(ends, list) or len(ends) != 2
                             or any(not isinstance(value, int) or not 0 <= value < len(nodes)
                                    for value in ends) or ends[0] == ends[1]):
        fail("pair_ends_shape", "/pair_ends", "pair_ends must be two distinct pair_nodes indices")
    elif ends is None and not errors and sum(len(adjacency[node]) == 1 for node in adjacency) > 2:
        fail("pair_ends_required", "/pair_ends",
             "a branching pair_legs tree needs pair_ends: the two pair_nodes skew is measured "
             "between (the termination and other branches are stubs)")
    return errors


def _validate_profile(profile: SpecialRoutingProfile, groups: list[list[str]], width: float,
                      width_source: str = "track_width_mm argument") -> str:
    """Validate the whole profile and raise :class:`SpecialProfileError` with every problem.

    ``width``/``width_source`` are the resolved track width the plan routes with and where it
    came from (argument, special profile, project netclass or the default rule).
    """
    errors: list[dict[str, str]] = []

    def fail(code: str, pointer: str, message: str) -> None:
        errors.append({"code": code, "json_pointer": pointer, "message": message})

    version = profile.get("schema_version")
    if version not in {"special_routing_profile.v1", "special_routing_profile.v2"}:
        fail("unsupported_profile_version", "/schema_version",
             "profile must use special_routing_profile.v1 or special_routing_profile.v2")
    if not str(profile.get("profile_id", "")).strip():
        fail("profile_id_missing", "/profile_id", "special routing requires profile_id")
    kind = str(profile.get("kind"))
    if kind not in SPECIAL_KINDS:
        fail("unsupported_kind", "/kind", f"unsupported special routing kind: {kind}")
    if not profile.get("evidence_refs"):
        fail("evidence_refs_missing", "/evidence_refs", "special routing requires non-empty evidence_refs")
    if kind == "differential_pair" and len(groups) != 2:
        fail("pair_group_count", "/net_pad_groups",
             "differential_pair requires exactly two net pad groups")
    elif kind == "differential_pair" and version == "special_routing_profile.v2":
        errors.extend(_pair_topology_errors(profile, groups))
    if kind == "length_matched" and len(groups) < 2:
        fail("length_group_count", "/net_pad_groups", "length_matched requires at least two net pad groups")
    if kind == "reference_board_bundle" and not groups:
        fail("bundle_group_count", "/net_pad_groups",
             "reference_board_bundle requires at least one net pad group")
    if kind in {"differential_pair", "length_matched"}:
        try:
            pair_skew_timing(profile)
        except ValueError as exc:
            fail("skew_timing_invalid", "/skew/timing", str(exc))
    if kind == "differential_pair":
        if float(profile.get("target_spacing_mm", 0)) <= 0:
            fail("target_spacing_missing", "/target_spacing_mm",
                 "differential_pair requires target_spacing_mm > 0")
        if float(profile.get("spacing_tolerance_mm", -1)) < 0:
            fail("spacing_tolerance_missing", "/spacing_tolerance_mm",
                 "differential_pair requires spacing_tolerance_mm >= 0")
        if profile.get("escape_radius_mm") is not None:
            if float(profile["escape_radius_mm"]) <= 0:
                fail("escape_radius_invalid", "/escape_radius_mm",
                     "differential_pair escape_radius_mm must be > 0")
            neck = profile.get("minimum_track_width_mm")
            if neck is None or not (0 < float(neck) <= width):
                fail("escape_minimum_width", "/minimum_track_width_mm",
                     f"differential_pair escape requires minimum_track_width_mm in (0, {width:g}] mm: "
                     f"it is compared with the resolved track width {width:g} mm from {width_source}, "
                     f"got {neck!r}")
    if profile.get("reference_board") is not None:
        reference = profile["reference_board"]
        if not isinstance(reference, dict):
            fail("reference_board_not_object", "/reference_board", "reference_board must be an object")
        else:
            if not isinstance(reference.get("path"), str) or not str(reference["path"]).strip():
                fail("reference_board_path_missing", "/reference_board/path", "reference_board requires path")
            try:
                require_digest(reference.get("sha256"), field="reference_board.sha256")
            except ValueError as exc:
                fail("reference_board_sha256_invalid", "/reference_board/sha256", str(exc))
            if reference.get("mode", "solver_first") not in {"solver_first", "replay_only"}:
                fail("reference_board_mode_invalid", "/reference_board/mode",
                     "reference_board.mode must be solver_first or replay_only")
            if "include_gnd_plane" in reference and not isinstance(reference["include_gnd_plane"], bool):
                fail("reference_board_gnd_plane_invalid", "/reference_board/include_gnd_plane",
                     "reference_board.include_gnd_plane must be boolean")
    if kind == "reference_board_bundle" and profile.get("reference_board") is None:
        fail("reference_board_missing", "/reference_board", "reference_board_bundle requires reference_board")
    if kind == "impedance_controlled":
        if float(profile.get("impedance_ohms", 0)) <= 0 or float(profile.get("trace_width_mm", 0)) <= 0:
            fail("impedance_profile_incomplete", "/impedance_ohms",
                 "impedance_controlled requires impedance_ohms and trace_width_mm")
        elif abs(float(profile["trace_width_mm"]) - width) > 1e-9:
            fail("impedance_width_mismatch", "/trace_width_mm",
                 f"the resolved track width {width:g} mm from {width_source} must match the sourced "
                 f"impedance profile trace_width_mm {float(profile['trace_width_mm']):g} mm")
    if kind == "high_current" and width < float(profile.get("minimum_track_width_mm", 0)):
        fail("high_current_width_below_minimum", "/minimum_track_width_mm",
             f"the resolved track width {width:g} mm from {width_source} is below the sourced "
             f"high-current minimum {float(profile['minimum_track_width_mm']):g} mm")
    if kind in {"rf", "clock", "sensitive_analog"} and float(profile.get("maximum_length_mm", 0)) <= 0:
        fail("maximum_length_missing", "/maximum_length_mm", f"{kind} requires maximum_length_mm")
    if errors:
        raise SpecialProfileError(errors)
    return kind


def _endpoint_polarity(net_name: str) -> int:
    """Return a conservative polarity hint for common P/N and H/L net names."""
    name = str(net_name or "").strip().upper()
    if re.search(r"(?:^|[_./-])(?:P|TXP|RXP|H)$", name) or name.endswith("+"):
        return 1
    if re.search(r"(?:^|[_./-])(?:N|TXN|RXN|L)$", name) or name.endswith("-"):
        return -1
    return 0


def _special_failure_ledger(board: Path, signature: str) -> dict[str, Any]:
    """Record repeated preflight signatures without making the route planner stateful in memory."""
    path = board.expanduser().resolve().parent / ".kicad-auto" / "special-route-failures.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        document = {}
    records = document.get("records") if isinstance(document.get("records"), dict) else {}
    item = records.get(signature) if isinstance(records.get(signature), dict) else {}
    item["count"] = int(item.get("count") or 0) + 1
    item["signature"] = signature
    records[signature] = item
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": "special_route_failure_ledger.v1",
                                "records": records}, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return {"path": str(path), "signature": signature, "count": item["count"]}


def preflight_special_route(board: Path, profile: SpecialRoutingProfile,
                            net_pad_groups: list[list[str]]) -> dict[str, Any]:
    """Validate ownership, endpoint geometry and pair polarity before any rip-up or routing."""
    graph = read_pcb_graph(board)
    pads = {str(pad.get("object_id")): pad
            for pad in graph.get("objects", {}).get("pads", []) or []}
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    group_nets: list[str] = []
    endpoint_rows: list[dict[str, Any]] = []
    for group_index, group in enumerate(net_pad_groups or []):
        if not isinstance(group, list) or not group:
            errors.append({"code": "empty_endpoint_group", "group_index": group_index})
            continue
        names: set[str] = set()
        for pad_id in group:
            key = str(pad_id)
            if key in seen:
                errors.append({"code": "duplicate_endpoint", "pad_id": key})
            seen.add(key)
            pad = pads.get(key)
            if pad is None:
                errors.append({"code": "endpoint_not_found", "group_index": group_index,
                               "pad_id": key})
                continue
            net_name = str(pad.get("net_name") or "")
            names.add(net_name)
            if int(pad.get("net") or 0) <= 0 or not net_name:
                errors.append({"code": "endpoint_net_unowned", "group_index": group_index,
                               "pad_id": key, "net_name": net_name})
            position = pad.get("position") or {}
            if not (isinstance(position, dict) and
                    isinstance(position.get("x_mm"), (int, float)) and
                    isinstance(position.get("y_mm"), (int, float))):
                errors.append({"code": "endpoint_geometry_missing", "group_index": group_index,
                               "pad_id": key})
            endpoint_rows.append({"group_index": group_index, "pad_id": key,
                                  "net_name": net_name, "net": pad.get("net")})
        if len(names) > 1:
            errors.append({"code": "endpoint_net_ownership_mismatch", "group_index": group_index,
                           "net_names": sorted(names)})
        group_nets.append(next(iter(names), ""))

    kind = str(profile.get("kind") or "")
    if kind == "differential_pair" and len(group_nets) == 2:
        if not group_nets[0] or not group_nets[1] or group_nets[0] == group_nets[1]:
            errors.append({"code": "pair_net_polarity_ambiguous", "net_names": group_nets})
        else:
            polarities = [_endpoint_polarity(name) for name in group_nets]
            if polarities[0] and polarities[1] and polarities[0] == polarities[1]:
                errors.append({"code": "pair_endpoint_polarity_invalid",
                               "net_names": group_nets, "polarities": polarities})
        if profile.get("schema_version") == "special_routing_profile.v2":
            nodes = profile.get("pair_nodes") or []
            selected = {str(pad_id) for group in net_pad_groups for pad_id in group}
            node_pads = {str(value) for node in nodes if isinstance(node, dict)
                         for value in (node.get("positive_pad_id"), node.get("negative_pad_id"))
                         if isinstance(value, str)}
            if node_pads != selected:
                errors.append({"code": "pair_topology_endpoint_mismatch",
                               "missing": sorted(selected - node_pads),
                               "unexpected": sorted(node_pads - selected)})

    canonical_errors = json.dumps(errors, sort_keys=True, separators=(",", ":"))
    signature = "sha256:" + hashlib.sha256(canonical_errors.encode("utf-8")).hexdigest()
    ledger = _special_failure_ledger(board, signature) if errors else None
    repeated = bool(ledger and int(ledger.get("count") or 0) >= 2)
    status = "pass" if not errors else ("retry_stopped" if repeated else "endpoint_contract_failed")
    return {
        "schema_version": "special_route_endpoint_preflight.v1",
        "success": not errors,
        "status": status,
        "errors": errors,
        "failure_signature": signature if errors else None,
        "failure_ledger": ledger,
        "stop_required": repeated,
        "endpoint_rows": endpoint_rows,
        "fallback_suggestions": (["topology-explicit-v2", "ordinary-fallback"]
                                  if errors else []),
    }


def _special_route_ripup_operations(board: Path, net_pad_groups: list[list[str]],
                                    include_zones: bool = False) -> list[dict[str, Any]]:
    """Build deterministic whole-net copper removal operations for a special route.

    Special routing owns the complete pad closure named by ``net_pad_groups``.
    When the selected groups cover every pad of a net, a re-plan against a
    candidate that already contains an earlier attempt must not append a second
    copy: remove that net's tracks/vias (and, for an explicit reference GND-plane
    replay, zones) before solving.

    A special profile may also be applied as a sequence of matched pair legs.  In
    that case ``net_pad_groups`` names only a *partial* closure of a multi-pad
    net.  Removing the whole net before every leg destroys the accepted earlier
    leg, which was the reason the CAN connector legs kept disappearing in the
    cansat run.  Partial-net legs therefore preserve existing same-net copper and
    let the sidecar extend it.  This is safe because same-net copper is not a
    foreign obstacle and the post-apply connectivity gate still owns acceptance.
    """
    graph = read_pcb_graph(board)
    selected_pad_ids = {
        str(pad_id) for group in net_pad_groups for pad_id in group
    }
    selected_codes = {
        int(pad.get("net") or 0)
        for pad in graph.get("objects", {}).get("pads", []) or []
        if str(pad.get("object_id") or "") in selected_pad_ids
    }
    selected_codes.discard(0)
    if not selected_codes:
        return []
    pads_by_net: dict[int, set[str]] = {}
    for pad in graph.get("objects", {}).get("pads", []) or []:
        net = int(pad.get("net") or 0)
        if net > 0:
            pads_by_net.setdefault(net, set()).add(str(pad.get("object_id") or ""))
    # Only a complete net closure has authority to replace the net's existing
    # copper.  A partial matched leg must build on accepted same-net copper.
    replaceable_codes = {
        net for net in selected_codes
        if pads_by_net.get(net, set()) <= selected_pad_ids
    }
    removals: list[dict[str, Any]] = []
    collections = [("tracks", "remove_track"), ("vias", "remove_via")]
    if include_zones:
        collections.append(("zones", "remove_zone"))
    for collection, op in collections:
        for item in graph.get("objects", {}).get(collection, []) or []:
            if int(item.get("net") or 0) not in replaceable_codes:
                continue
            object_id = item.get("object_id")
            uuid = item.get("kicad_uuid")
            if not isinstance(object_id, str) or not isinstance(uuid, str):
                continue
            removals.append({"op": op, "target": {
                "object_id": object_id, "kicad_uuid": uuid,
            }})
    removals.sort(key=lambda item: (
        str(item.get("op") or ""),
        str((item.get("target") or {}).get("object_id") or ""),
    ))
    removals.extend(duplicate_special_route_ripup_operations(
        graph, selected_codes, replaceable_codes,
    ))
    removals.sort(key=lambda item: (
        str(item.get("op") or ""),
        str((item.get("target") or {}).get("object_id") or ""),
    ))
    return removals


def _complete_net_ripup_operations(board: Path, net_pad_groups: list[list[str]]) -> list[dict[str, Any]]:
    """Remove all copper on the target nets before a reference-net replay.

    A reference baseline owns the complete selected net closure, unlike a
    solver leg which may intentionally preserve an already accepted partial
    branch.  Replaying the full reference net over that branch would duplicate
    USB-C bridge geometry and can create a same-layer crossing.
    """
    graph = read_pcb_graph(board)
    pads = {str(pad.get("object_id")): pad
            for pad in graph.get("objects", {}).get("pads", []) or []}
    net_codes = {
        int((pads.get(str(pad_id)) or {}).get("net") or 0)
        for group in net_pad_groups for pad_id in group
    }
    removals: list[dict[str, Any]] = []
    for collection, operation in (("tracks", "remove_track"), ("vias", "remove_via"),
                                  ("arcs", "remove_arc")):
        for item in graph.get("objects", {}).get(collection, []) or []:
            if int(item.get("net") or 0) not in net_codes:
                continue
            object_id, uuid = item.get("object_id"), item.get("kicad_uuid")
            if isinstance(object_id, str) and isinstance(uuid, str):
                removals.append({"op": operation, "target": {
                    "object_id": object_id, "kicad_uuid": uuid,
                }})
    removals.sort(key=lambda item: (str(item.get("op") or ""),
                                   str((item.get("target") or {}).get("object_id") or "")))
    return removals


def pair_rules(board: Path, graph: dict[str, Any], net_pad_groups: list[list[str]],
                clearance_mm: float) -> dict[str, Any]:
    """The project rules every pair router runs under, as router keyword arguments.

    ``net_clearances_mm`` folds the project netclasses for one pair: every other net
    keeps the larger of its own class clearance and the pair's (KiCad DRC takes the
    larger of the two), while the pair nets carry no entry, so P against N stays at
    ``clearance_mm`` and the declared pair gap governs it.  ``min_hole_to_hole_mm`` is
    the Board Setup rule; the routers read the Board Setup hole clearance themselves.
    """
    classes = resolve_net_clearances(board, clearance_mm, None)["net_clearances_mm"] or {}
    pair_codes = {str(code) for code in pair_net_codes(graph, net_pad_groups)}
    pair_clearance = max([clearance_mm, *(classes.get(code, clearance_mm) for code in pair_codes)])
    codes = {"0", *classes, *(str(net.get("code")) for net in
                              graph.get("objects", {}).get("nets", []) or [])} - pair_codes
    folded = {code: max(classes.get(code, clearance_mm), pair_clearance) for code in sorted(codes)}
    return {"net_clearances_mm": {code: value for code, value in folded.items()
                                  if value > clearance_mm + 1e-9} or None,
            "min_hole_to_hole_mm": project_hole_rules(board)["min_hole_to_hole_mm"] or None}


def special_route_design_rules(board: Path, profile: SpecialRoutingProfile, groups: list[list[str]], *,
                               track_width_mm: float | None, clearance_mm: float | None,
                               via_size_mm: float | None, via_drill_mm: float | None) -> dict[str, Any]:
    """The design rules a special route of ``groups`` runs under (``values`` and ``sources``):
    explicit arguments, else a fine-via net's own via, else the profile's trace width or the
    netclass every selected net shares, else the project rules; clearance: explicit, else the
    largest netclass clearance of the selected nets when above Default's."""
    rules = routing_design_rules(board, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
                                 via_size_mm=via_size_mm, via_drill_mm=via_drill_mm)
    values = rules["values"]
    graph = read_pcb_graph(board)
    fine = net_vias_mm(board, graph) or {}
    codes = group_net_codes(graph, groups)
    if codes and all(str(code) in fine for code in codes):
        # Every selected net is a fine-via net: the special router drops that via.
        via = fine[str(codes[0])]
        values["via_size_mm"], values["via_drill_mm"] = via["size_mm"], via["drill_mm"]
        rules["sources"]["via_size_mm"] = rules["sources"]["via_drill_mm"] = "fine_via_rule"
    if track_width_mm is None:
        # A special net's width is its own rule, not the Default class: the profile's
        # declared trace width wins, else the netclass every selected net shares (a MIPI
        # pair's 100 ohm class).  Routing a declared 0.2258 mm pair at Default 0.2 mm
        # silently breaks the impedance the profile exists to hold.
        declared = profile.get("trace_width_mm") if isinstance(profile, dict) else None
        per_net = with_net_track_widths(rules, board, None) or {}
        shared = {per_net.get(str(code)) for code in codes}
        if isinstance(declared, (int, float)) and not isinstance(declared, bool) and declared > 0:
            values["track_width_mm"] = float(declared)
            rules["sources"]["track_width_mm"] = "special_profile"
        elif len(shared) == 1 and None not in shared:
            values["track_width_mm"] = float(shared.pop())
            rules["sources"]["track_width_mm"] = "project_netclass_of_selected_nets"
    if clearance_mm is None:
        # KiCad DRC holds the selected nets to their own netclass clearance against each
        # other (P against N at the connector pads), not to Default's.
        classes = resolve_net_clearances(board, values["clearance_mm"], None)
        own = [classes["net_clearances_mm"][str(code)] for code in codes
               if str(code) in (classes["net_clearances_mm"] or {})]
        if own:
            values["clearance_mm"] = max(own)
            rules["sources"]["clearance_mm"] = "project_netclass_of_selected_nets"
    return rules


def _reject_pair_search_options(selected_layers: list[str] | None, via_type: str,
                                allow_diagonal: bool, topology_strategy: str | None) -> None:
    """Refuse the options a differential pair has no meaning for, instead of ignoring them.

    The pair router is octilinear by construction: the coupled body turns in 45° steps (so the
    inner lane never folds and the corner skew is predicted exactly) and skew bumps are 45°
    trapezoids; a 90° corner on a coupled pair is not offered.  Its topology is the profile's
    (two pads per polarity, or v2 ``pair_nodes`` / ``pair_legs``), so a net-tree strategy has
    nothing to choose.
    """
    if selected_layers is not None or via_type != "through":
        raise ValueError("differential_pair special routes take their copper layers from `layer`, "
                         "not selected_layers/via_type")
    if not allow_diagonal:
        raise ValueError("differential_pair special routes are always octilinear (45° coupled "
                         "corners and skew bumps); drop search.allow_diagonal=false")
    if topology_strategy is not None:
        raise ValueError("differential_pair special routes take their topology from the profile "
                         "(two pads per polarity, or v2 pair_nodes/pair_legs); drop "
                         "search.topology_strategy")


def plan_special_routes(board: Path, profile: SpecialRoutingProfile, net_pad_groups: list[list[str]],
                        track_width_mm: float, clearance_mm: float,
                        grid_mm: float = 0.1, layer: str = "auto", allow_vias: bool = True,
                        via_size_mm: float = 0.6, via_drill_mm: float = 0.3,
                        allow_diagonal: bool = True,
                        topology_strategy: str | None = None,
                        selected_layers: list[str] | None = None,
                        via_type: str = "through",
                        track_width_source: str = "track_width_mm argument") -> dict[str, Any]:
    reject_removed_fields(profile)
    kind = _validate_profile(profile, net_pad_groups, track_width_mm, track_width_source)
    if kind == "differential_pair":
        _reject_pair_search_options(selected_layers, via_type, allow_diagonal, topology_strategy)
    preflight = preflight_special_route(board, profile, net_pad_groups)
    if not preflight["success"]:
        return {
            "success": False, "schema_version": "pcb_special_route_plan.v1",
            "status": preflight["status"], "kind": kind,
            "board_hash": read_pcb_graph(board).get("source", {}).get("sha256", ""),
            "operations": [], "ripup_operations": [], "routing": {},
            "net_pad_groups": net_pad_groups, "preflight": preflight,
            "fallback_suggestions": preflight["fallback_suggestions"],
        }
    reference_config = profile.get("reference_board")
    ripup_operations = _special_route_ripup_operations(
        board, net_pad_groups,
        include_zones=isinstance(reference_config, dict) and
        bool(reference_config.get("include_gnd_plane")),
    )
    reference_replay_only = (isinstance(profile.get("reference_board"), dict) and
                             profile["reference_board"].get("mode") == "replay_only")
    if reference_replay_only:
        routed = {
            "success": False, "status": "reference_replay_only", "kind": kind,
            "operations": [], "routes": [],
            "context": {"board_hash": read_pcb_graph(board).get("source", {}).get("sha256", "")},
        }
    elif kind == "differential_pair":
        graph = read_pcb_graph(board)
        routed = route_differential_pair_profile(
            board, profile, net_pad_groups, track_width_mm=track_width_mm,
            clearance_mm=clearance_mm, grid_mm=grid_mm, layer=layer, allow_vias=allow_vias,
            via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
            rules=pair_rules(board, graph, net_pad_groups, clearance_mm))
    else:
        routed = route_negotiated_signals(
            board, net_pad_groups, track_width_mm, clearance_mm, grid_mm, layer=layer,
            allow_vias=allow_vias, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm,
            topology_strategy=topology_strategy or "routed_cost_mst",
            allow_diagonal=allow_diagonal,
            selected_layers=selected_layers, via_type=via_type, special=True,
            copper_mode="replace")
    if isinstance(routed, dict) and isinstance(routed.get("operations"), list):
        current_graph = read_pcb_graph(board)
        selected_codes, replaceable_codes = special_route_net_scope(
            current_graph, net_pad_groups,
        )
        routed = dict(routed)
        routed["operations"] = filter_existing_special_route_additions(
            current_graph, routed["operations"], selected_codes, replaceable_codes,
        )
    routed_context = routed.get("context") if isinstance(routed.get("context"), dict) else {}
    if not routed.get("success") and profile.get("reference_board") is None:
        routing_failure_kind = routed.get("failure_kind")
        routing_failure_evidence = routed.get("failure_evidence")
        if not isinstance(routing_failure_evidence, dict):
            routing_failure_evidence = None
        return {"success": False, "status": routed.get("status"), "kind": kind,
                "failure_reason": failure_reason_or_default(routed, f"{kind} routing failed"),
                "failure_kind": routing_failure_kind or "geometry",
                "failure_evidence": routing_failure_evidence,
                "operations": [], "ripup_operations": ripup_operations, "routing": routed,
                "context": {"board_hash": routed_context.get("board_hash")},
                "net_pad_groups": net_pad_groups, "preflight": preflight}
    reference_baseline = None
    reference_failure = None
    if profile.get("reference_board") is not None:
        try:
            reference_baseline = build_reference_baseline_route(
                board, profile["reference_board"], net_pad_groups,
                source_graph=read_pcb_graph(board), route_kind=kind,
            )
        except (OSError, ValueError) as exc:
            reference_failure = str(exc)
        if reference_baseline is None:
            # A configured reference board is an acceptance floor, not a hint.
            # Do not publish a solver candidate when the floor itself is stale or
            # cannot be proven legal.
            return {"success": False, "status": "reference_baseline_invalid", "kind": kind,
                    "failure_reason": reference_failure or "reference baseline could not be proven legal",
                    "operations": [], "ripup_operations": ripup_operations, "routing": routed,
                    "reference_baseline_error": reference_failure,
                    "context": {"board_hash": routed_context.get("board_hash")},
                    "net_pad_groups": net_pad_groups, "preflight": preflight}

    solver_routing = routed
    solver_summary = {
        key: solver_routing.get(key)
        for key in ("success", "status", "kind", "failure_kind", "failure_reason", "metrics")
        if key in solver_routing
    }
    candidates = []
    if routed.get("success"):
        candidates.append(routed)
    if reference_baseline is not None:
        candidates.append(reference_baseline)

    def candidate_ripups(candidate: dict[str, Any]) -> list[dict[str, Any]]:
        return (_complete_net_ripup_operations(board, net_pad_groups)
                if candidate is reference_baseline else ripup_operations)

    skews: dict[int, float | None] = {}
    limit_mm = pair_skew_limit_mm(board, profile) if kind == "length_matched" else None

    def candidate_checks(candidate: dict[str, Any]) -> tuple[list[dict[str, Any]], list[float], list[int]]:
        candidate_routes = candidate["routes"]
        candidate_lengths = [float(route["metrics"]["length_mm"]) for route in candidate_routes]
        candidate_skew: float | None = (max(candidate_lengths) - min(candidate_lengths)
                                        if candidate_lengths else 0.0)
        candidate_via_counts = [int(route["metrics"]["via_count"]) for route in candidate_routes]
        candidate_checks_list = [{"check": "evidence_bound_profile", "pass": True}]
        if kind == "differential_pair":
            # The review's measure and verdict (routing-review on the staged copper, in time
            # against skew.timing), the one the apply receipt and pcb-review report.
            quality = staged_pair_quality(board, profile, net_pad_groups,
                                          candidate_ripups(candidate) + candidate["operations"])
            candidate_skew = (quality or {}).get("length_skew")
            timing = (quality or {}).get("skew")
            if candidate_skew is None or not isinstance(timing, dict):
                candidate_checks_list.append({"check": "length_skew", "pass": False, "status": "unknown",
                                              "reason": "routing-review could not measure the pair"})
            else:
                # An undecided range blocks only where the budget can: a must-level limit.
                verdict = timing["verdict"]
                candidate_checks_list.append({
                    "check": "length_skew",
                    "pass": verdict == "pass" or (verdict == "undetermined" and timing["level"] != "must"),
                    "actual_mm": round(candidate_skew, 6),
                    **{key: timing[key] for key in ("basis", "level", "delta_ps", "uncertainty_ps",
                                                    "budget_ps", "verdict")}})
        elif kind == "length_matched":
            candidate_checks_list.append({"check": "length_skew",
                                          "pass": candidate_skew <= float(limit_mm) + 1e-6,
                                          "actual_mm": round(candidate_skew, 6),
                                          "planning_limit_mm": round(float(limit_mm), 6)})
        skews[id(candidate)] = candidate_skew
        if kind == "differential_pair" and candidate.get("kind") == "same_footprint_bridge":
            candidate_checks_list.append({"check": "same_footprint_bridge_obligations", "pass": True,
                                          "obligation_count": len(candidate.get("bridge_obligations", []))})
        elif kind == "differential_pair":
            minimum = candidate["spacing"].get("minimum_mm")
            maximum = candidate["spacing"].get("maximum_mm")
            target = float(profile["target_spacing_mm"])
            tolerance = float(profile["spacing_tolerance_mm"])
            independent_escape = candidate.get("kind") == "differential_pair_independent_escape"
            maximum_enforced = bool((candidate.get("spacing") or {}).get("maximum_enforced", True))
            # A tree of uncoupled bridge legs measures no spacing and claims none.
            spacing_pass = (minimum is None and maximum is None and not maximum_enforced) or (
                minimum is not None and minimum >= target - tolerance and
                (not maximum_enforced
                 or (maximum is not None and maximum <= target + tolerance)))
            if independent_escape and not independent_escape_allowed(profile):
                spacing_pass = False
            candidate_checks_list.append({"check": "pair_spacing", "pass": spacing_pass,
                                          "minimum_mm": round(minimum, 6) if minimum is not None else None,
                                          "maximum_mm": round(maximum, 6) if maximum is not None else None,
                                          "target_mm": target, "tolerance_mm": tolerance,
                                          "maximum_enforced": maximum_enforced and not independent_escape,
                                          # A crossing leg runs uncoupled where one net hops.
                                          "continuous_coupling_claimed": not independent_escape and not any(
                                              leg.get("kind") == "differential_pair_polarity_crossing"
                                              for leg in [candidate, *(candidate.get("legs") or [])])})
        if kind in {"rf", "clock", "sensitive_analog"}:
            limit = float(profile["maximum_length_mm"])
            candidate_checks_list.append({"check": "maximum_length",
                                          "pass": max(candidate_lengths, default=0) <= limit,
                                          "actual_mm": max(candidate_lengths, default=0), "maximum_mm": limit})
        if "maximum_vias" in profile:
            candidate_checks_list.append({"check": "maximum_vias",
                                          "pass": max(candidate_via_counts, default=0) <= int(profile["maximum_vias"]),
                                          "actual": max(candidate_via_counts, default=0),
                                          "maximum": int(profile["maximum_vias"])})
        return candidate_checks_list, candidate_lengths, candidate_via_counts

    selected = None
    checks = []
    lengths = []
    via_counts = []
    for candidate in candidates:
        candidate_checks_list, candidate_lengths, candidate_via_counts = candidate_checks(candidate)
        # Retain the last evaluated checks so a rejected candidate reports the
        # actual failed constraint instead of an empty list (and therefore a
        # useless generic/null reason).
        checks = candidate_checks_list
        lengths = candidate_lengths
        via_counts = candidate_via_counts
        if all(check["pass"] for check in candidate_checks_list):
            selected, checks, lengths, via_counts = candidate, candidate_checks_list, candidate_lengths, candidate_via_counts
            break
    if selected is None:
        failed_check = next((check for check in checks if not check.get("pass")), None)
        failure_reason = failure_reason_or_default(
            routed,
            (f"{failed_check.get('check')} constraint failed"
             if isinstance(failed_check, dict) else f"{kind} constraints not met"),
        )
        return {"success": False, "schema_version": "pcb_special_route_plan.v1",
                "status": "constraint_not_met", "kind": kind,
                "failure_reason": failure_reason,
                "failure_kind": (routed.get("failure_kind") or "constraint"),
                "failure_evidence": {
                    "failed_check": failed_check,
                    "solver": solver_summary,
                },
                "board_hash": routed_context.get("board_hash"), "profile": profile,
                "metrics": {"lengths_mm": lengths,
                            "skew_mm": _rounded(skews.get(id(candidates[-1])) if candidates else None),
                            "via_counts": via_counts},
                "constraint_checks": checks, "operations": [],
                "ripup_operations": ripup_operations, "routing": routed,
                "reference_baseline": reference_baseline,
                "candidate_selection": {"selected": None, "solver": solver_summary},
                "context": {"board_hash": routed_context.get("board_hash")},
                "net_pad_groups": net_pad_groups,
                "preflight": preflight,
                "claim_boundary": "dedicated constrained candidate with post-route validation"}
    routed = selected
    selected_ripup_operations = candidate_ripups(selected)
    skew = skews[id(selected)]
    plan_context = _special_plan_context(board, profile, routed["context"]["board_hash"])
    return {
        "success": True, "schema_version": "pcb_special_route_plan.v1",
        "status": "planned", "kind": kind,
        "board_hash": routed["context"]["board_hash"], "profile": profile,
        "metrics": {"lengths_mm": lengths, "skew_mm": _rounded(skew),
                    "via_counts": via_counts},
        "constraint_checks": checks,
        "operations": selected_ripup_operations + routed["operations"],
        "ripup_operations": selected_ripup_operations, "routing": routed,
        "reference_baseline": reference_baseline,
        "candidate_selection": {
            "selected": "reference_board" if reference_baseline is not None and routed is reference_baseline else "solver",
            "solver": solver_summary,
        },
        "context": plan_context,
        "net_pad_groups": net_pad_groups,
        "preflight": preflight,
        "claim_boundary": "dedicated constrained candidate with post-route validation",
    }


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def staged_pair_quality(board: Path, profile: SpecialRoutingProfile, net_pad_groups: list[list[str]],
                        operations: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The pair's differential quality on ``board`` with ``operations`` applied, measured by
    routing-review exactly as the apply receipt and pcb-review measure it."""
    _, text = apply_board_operations(board, operations)
    with tempfile.TemporaryDirectory(prefix="kicad-auto-pair-") as scratch:
        staged = Path(scratch) / board.name
        staged.write_text(text, encoding="utf-8")
        project = board.with_suffix(".kicad_pro")
        if project.is_file():
            shutil.copy2(project, staged.with_suffix(".kicad_pro"))
        return _special_diff_quality(staged, profile, net_pad_groups,
                                     _pair_net_names(board, net_pad_groups))


def prepare_special(root: Path, manifest: dict[str, Any], candidate: Path,
                    envelope: PlanEnvelope) -> StagedApply:
    """A stored ``plan_pcb_special_routes`` plan, staged after its binding checks.

    The plan owns its profile, pad groups and operations.  The staged copper must pass DRC and
    join every requested pad; the differential quality of the staged pair is reported.
    """
    plan = envelope.body
    if plan.get("success") is not True:
        # A failed plan is kept as evidence, not as something to apply.
        status = plan.get("status") or "constraint_not_met"
        return not_applicable(envelope, reason="plan_failed", message=(
            f"the stored plan has status {status!r} and routed no applicable copper; nothing "
            "was written. Fix the failed constraint and re-plan."))
    profile = plan.get("profile")
    if not isinstance(profile, dict):
        raise ValueError("stored special-route plan has no profile")
    context = plan.get("context") if isinstance(plan.get("context"), dict) else {}
    expected_profile_hash = context.get("profile_sha256")
    if expected_profile_hash is not None \
            and expected_profile_hash != canonical_json_sha256(profile):
        raise ValueError("stored special-route plan profile hash mismatch")
    if context.get("workspace_id") is not None \
            and context.get("workspace_id") != manifest.get("generation_id"):
        raise ValueError("stored special-route plan belongs to a different workspace")
    if context.get("candidate_board_path") is not None \
            and context.get("candidate_board_path") != manifest["candidate_board"]["path"]:
        raise ValueError("stored special-route plan targets a different workspace candidate")
    if context.get("design_rules_sha256") != design_rules_fingerprint(candidate):
        raise KicadAutoError("plan_stale", "stored special-route plan was solved under "
                             "different project design rules; plan again against the "
                             "current rules", binding="design_rules", planner=
                             "plan_pcb_special_routes")
    net_pad_groups = plan.get("net_pad_groups")
    if not isinstance(net_pad_groups, list) or not net_pad_groups:
        raise ValueError("stored special-route plan has no pad groups")
    preflight = preflight_special_route(candidate, profile, net_pad_groups)
    if not preflight.get("success", False):
        raise KicadAutoError("special_route_endpoint_contract_failed",
                             "the plan's endpoints no longer satisfy the profile's contract",
                             status=preflight.get("status"))
    selected_by_reference = ((plan.get("candidate_selection") or {}).get("selected") ==
                             "reference_board")
    pairs = [(group[0], pad) for group in net_pad_groups for pad in group[1:]]

    def judge(staged: Path, graph: dict[str, Any]) -> CheckEvidence:
        if selected_by_reference:
            connectivity, _ = _reference_copper_connectivity(graph, net_pad_groups, [])
            checks = connectivity.get("pad_checks", [])
            connected = bool(connectivity.get("connected"))
        else:
            checks = check_pad_connectivity_many(staged, pairs)
            connected = all(check["connected"] for check in checks)
        return CheckEvidence(
            check="connectivity", status="verified" if connected else "rejected",
            subject={"board": file_sha256(staged)}, provider="routing-review",
            counts={"pairs": len(checks),
                    "open": sum(1 for check in checks if not check["connected"])},
            detail={"check_id": "pcb.connectivity.special_route", "connected": connected,
                    "pad_checks": checks})

    def detail(staged: Path, graph: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {"route_metrics": dict(plan.get("metrics") or {})}
        if graph:
            try:
                result["differential_quality"] = _special_diff_quality(staged, profile,
                                                                       net_pad_groups)
            except KicadAutoError as exc:
                result["differential_quality"] = {
                    "status": "unavailable", "reason_code": "provider_failed",
                    "error_code": exc.code}
        return result

    return plan_staged(envelope, judges={"connectivity": judge}, detail=detail)

