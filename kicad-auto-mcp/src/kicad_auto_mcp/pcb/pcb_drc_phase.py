"""DRC comparison for workspace applies: stable violation identities, the delta between a
baseline and an after-report, and the phase-aware classification of which new findings block."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from ..core.drc_normalization import (ZONE_FRAGMENT, footprint_intrinsic_pad_gap,
                                      footprint_intrinsic_reference, is_blocking_violation,
                                      normalize_unconnected_items, zone_fragment_count)
from .pcb_postfill import locate_zone_fragments
from .pcb_contracts import zone_fill_arguments


_COPPER_MUTATIONS = {
    "add_track", "update_track_width", "add_arc_track", "add_via", "remove_track", "remove_arc",
    "remove_via", "move_footprint", "rotate_footprint", "place_footprint", "set_footprint_side",
}


def _operation_name(operation: dict[str, Any]) -> str:
    return str(operation.get("op") or "")


def _zone_uuids(graph: dict[str, Any]) -> set[str]:
    zones = ((graph.get("objects") or {}).get("zones") or [])
    return {str(zone["kicad_uuid"]) for zone in zones
            if isinstance(zone, dict) and zone.get("kicad_uuid")}


def _has_filled_zone(graph: dict[str, Any]) -> bool:
    zones = ((graph.get("objects") or {}).get("zones") or [])
    return any(isinstance(zone, dict) and zone.get("filled_polygons") for zone in zones)


def _cites_zone(item: dict[str, Any], zone_uuids: set[str]) -> bool:
    # Digests may bound citation display, but their identity retains every UUID.
    if zone_uuids.intersection(str(item.get("identity") or "").split("|")[1:]):
        return True
    for cited in item.get("items") or []:
        if not isinstance(cited, dict):
            continue
        if str(cited.get("uuid") or "") in zone_uuids:
            return True
    return False


def drc_severity_summary(drc: dict[str, Any]) -> dict[str, Any]:
    """Split a ``run_pcb_drc`` result by the project DRC gate policy.

    Blocking = any violation ``is_blocking_violation`` says blocks, or any unconnected item
    (zone-fragment records included, as kicad-cli counts them); warnings such as silk_* are
    informational.  A blocking violation that lies entirely inside one footprint
    (``footprint_intrinsic_reference``) is a defect of the input footprint, not of the board:
    it is counted in ``footprint_intrinsic_count`` and does not block.  This is the
    whole-board form of the rule the pcb-review gate and ``assess_drc_phase`` apply.  The
    footprint index is the result's ``footprint_owners`` (``run_pcb_drc`` attaches it); a result
    without one places no finding inside a footprint, so nothing is excused.
    """
    report = drc["report"]
    owners = drc.get("footprint_owners") or {}
    violations = [item for item in (report.get("violations") or []) if isinstance(item, dict)]
    unconnected = normalize_unconnected_items(report.get("unconnected_items"))
    errors, intrinsic = [], []
    by_type: dict[str, dict[str, int]] = {}
    for item in violations:
        if not is_blocking_violation(item):
            severity = str(item.get("severity")).lower()
        elif footprint_intrinsic_reference(item, owners):
            severity = "footprint_intrinsic"
            intrinsic.append(item)
        else:
            severity = "error"
            errors.append(item)
        counts = by_type.setdefault(str(item.get("type") or "unknown"), {})
        counts[severity] = counts.get(severity, 0) + 1
    return {
        "blocking": bool(errors or unconnected),
        "error_count": len(errors),
        "footprint_intrinsic_count": len(intrinsic),
        "warning_count": len(violations) - len(errors) - len(intrinsic),
        "unconnected_count": len(unconnected),
        "zone_fragment_unconnected_count": zone_fragment_count(unconnected),
        "by_type": dict(sorted(by_type.items())),
        "error_items": errors,
        "footprint_intrinsic_items": intrinsic,
        "unconnected_items": unconnected,
    }


def _selected_net_names(graph: dict[str, Any], operations: list[dict[str, Any]]) -> set[str]:
    """Names of the nets an operation list explicitly writes copper for."""
    codes: dict[str, str] = {}
    for net in ((graph.get("objects") or {}).get("nets") or []):
        if isinstance(net, dict) and net.get("code") is not None and net.get("name"):
            codes[str(net["code"])] = str(net["name"])
    names: set[str] = set()
    for operation in operations:
        arguments = operation.get("arguments") if isinstance(operation, dict) else None
        if not isinstance(arguments, dict):
            continue
        if arguments.get("net_name"):
            names.add(str(arguments["net_name"]))
        elif arguments.get("net") is not None and str(arguments["net"]) in codes:
            names.add(codes[str(arguments["net"])])
    return names


def assess_drc_phase(delta: dict[str, Any], after_drc: dict[str, Any],
                     graph: dict[str, Any], operations: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify which newly introduced DRC findings block an apply.

    Blocking = new error-severity violations (warnings such as silk_* or an
    isolated_copper warning are reported, never blocking; so is a violation inside one
    footprint, such as a malformed library courtyard whose count KiCad reports
    unsteadily), minus zone-citing
    clearances deferred in the intermediate phase, plus any increase in opens on
    the nets the operations explicitly write.

    Zone-fragment opens (one zone's fill split into islands of its net) are counted like
    any open.  Against a fresh fill each one is located on ``graph`` in ``zone_fragments``
    (layer, area, bounds, pads, via count); against a stale fill they are deferred with
    the other zone-citing opens.
    """
    names = {_operation_name(operation) for operation in operations}
    if "fill_zones" in names:
        phase = "final"
    elif names & _COPPER_MUTATIONS and _has_filled_zone(graph):
        phase = "intermediate"
    else:
        phase = "full"

    result = dict(delta)
    result["drc_phase"] = phase
    raw_count = int(result.get("newly_introduced_identity_count") or
                    result.get("newly_introduced_violation_count") or 0)
    named = [item for item in result.get("newly_introduced_violations") or []
             if isinstance(item, dict)]
    warnings = [item for item in named if not is_blocking_violation(item)]
    owners = after_drc.get("footprint_owners") or {}
    intrinsic = [item for item in named
                 if is_blocking_violation(item) and footprint_intrinsic_reference(item, owners)]
    blocking = max(0, raw_count - len(warnings) - len(intrinsic))
    result["newly_introduced_warning_count"] = len(warnings)
    result["newly_introduced_footprint_intrinsic_count"] = len(intrinsic)
    result["newly_introduced_error_count"] = blocking
    result["deferred_zone_violation_count"] = 0
    result["deferred_zone_unconnected_count"] = 0
    report = after_drc.get("report") if isinstance(after_drc.get("report"), dict) else {}
    unconnected = normalize_unconnected_items(report.get("unconnected_items"))
    result["zone_fragment_unconnected_count"] = zone_fragment_count(unconnected)
    increase = {str(net): int(count)
                for net, count in (result.get("unconnected_increase_by_net") or {}).items()}

    if phase == "intermediate":
        zone_uuids = _zone_uuids(graph)
        deferred = [item for item in named if is_blocking_violation(item)
                    and item.get("type") in {"clearance", "hole_clearance"}
                    and _cites_zone(item, zone_uuids)]
        result["deferred_zone_violations"] = deferred
        result["deferred_zone_violation_count"] = len(deferred)
        blocking = max(0, blocking - len(deferred))

        deferred_unconnected = [item for item in unconnected if _cites_zone(item, zone_uuids)]
        result["deferred_zone_unconnected_count"] = len(deferred_unconnected)
        result["blocking_after_unconnected_count"] = max(
            0, int(result.get("after_unconnected_count") or 0) - len(deferred_unconnected),
        )
        for item in deferred_unconnected:
            net = str(item.get("netname") or "")
            if net in increase:
                increase[net] -= 1
    elif result["zone_fragment_unconnected_count"]:
        zones = sorted({str(cited.get("uuid")) for item in unconnected
                        if item.get("kind") == ZONE_FRAGMENT
                        for cited in (item.get("items") or [])[:1] if isinstance(cited, dict)})
        result["zone_fragments"] = [locate_zone_fragments(graph, zone) for zone in zones]
    result["blocking_newly_introduced_identity_count"] = blocking

    if "unconnected_increase_by_net" in delta:
        selected = (set(increase) if "teardrops" in zone_fill_arguments(operations)
                    else _selected_net_names(graph, operations))
        blocking_nets = {net: count for net, count in increase.items()
                         if net in selected and count > 0}
        result["blocking_unconnected_increase_nets"] = sorted(blocking_nets)
        result["blocking_unconnected_increase_count"] = sum(blocking_nets.values())
    return result


def drc_delta_blocks(delta: dict[str, Any]) -> bool:
    """Whether an assessed delta blocks: a blocking introduced finding or a new open on a net the
    apply wrote."""
    return (int(delta["blocking_newly_introduced_identity_count"]) > 0
            or int(delta.get("blocking_unconnected_increase_count") or 0) > 0)


#: How many named violations a delta may carry.  The point is to identify the handful a patch
#: introduced, not to re-serialise a 138-item DRC report into the response.
_DRC_DELTA_NAMED_LIMIT = 20


def _violation_identity(item: dict[str, Any]) -> str:
    """A board-stable identity for one DRC violation.

    Keyed on the rule type plus the KiCad uuids of the items it cites, because those survive a
    routing patch while list position and the free-text description do not.  Position is a
    tiebreaker for the rules that cite no uuid at all.
    """
    parts: list[str] = [str(item.get("type") or "unknown")]
    for cited in (item.get("items") if isinstance(item.get("items"), list) else []):
        if not isinstance(cited, dict):
            continue
        uuid = cited.get("uuid")
        if uuid:
            parts.append(str(uuid))
        else:
            pos = cited.get("pos") if isinstance(cited.get("pos"), dict) else {}
            parts.append(f"@{pos.get('x')},{pos.get('y')}")
    # Two clearance errors between the same pair of objects are the same finding whichever
    # order KiCad happened to cite them in.
    return "|".join([parts[0], *sorted(parts[1:])])


def _violation_semantic_identity(item: dict[str, Any]) -> str:
    """A provider-identity-independent fingerprint for baseline reconciliation.

    KiCad can regenerate UUIDs (and slightly move the reported marker) for an
    unchanged provider finding such as ``invalid_outline`` after a save/reopen.
    Exact UUID identity remains useful for locating a genuinely new violation,
    but it is too strict for deciding whether the *underlying* baseline finding
    is new.  Prefer stable cited descriptions when UUIDs churn; normalize numeric
    coordinates in free text so a moved marker does not become router damage.
    """
    kind = str(item.get("type") or "unknown")
    if kind not in {"invalid_outline"}:
        # Clearance, shorts and other object-bound checks must never be
        # reconciled by a broad textual bucket: a newly introduced item can
        # replace a resolved baseline item without changing the type/count.
        return _violation_identity(item)
    cited = [entry for entry in (item.get("items") or []) if isinstance(entry, dict)]
    descriptions = [str(entry.get("description") or "").strip().lower()
                    for entry in cited if str(entry.get("description") or "").strip()]
    if not descriptions:
        description = str(item.get("description") or "").strip().lower()
        if description:
            descriptions = [description]
    normalized = [re.sub(r"[-+]?\d+(?:\.\d+)?", "#", value) for value in descriptions]
    if normalized:
        return "|".join([kind, *sorted(normalized)])
    # With no descriptive evidence, the type/count bucket is the only stable
    # provider-independent identity available.  The multiset reconciliation in
    # ``_drc_delta`` still detects an increased count as newly introduced.
    return kind


def _violation_digest(item: dict[str, Any]) -> dict[str, Any]:
    """The identifying fields of one violation, without its full KiCad record."""
    cited = [entry for entry in (item.get("items") or []) if isinstance(entry, dict)]
    return {
        "type": str(item.get("type") or "unknown"),
        "severity": item.get("severity"),
        "description": str(item.get("description") or "")[:200],
        "items": [{"uuid": entry.get("uuid"), "pos": entry.get("pos"),
                   "description": str(entry.get("description") or "")[:120]}
                  for entry in cited[:4]],
        "identity": _violation_identity(item),
    }


def _drc_summary(drc: dict[str, Any]) -> dict[str, Any]:
    """Compact, per-type DRC summary from a ``run_pcb_drc`` result, which always carries its
    KiCad ``report``."""
    report = drc["report"]
    owners = drc.get("footprint_owners") or {}
    violations = report.get("violations", [])
    unconnected = normalize_unconnected_items(report.get("unconnected_items"))
    by_type: dict[str, int] = {}
    intrinsic_gaps: set[str] = set()
    for item in violations:
        if isinstance(item, dict):
            name = str(item.get("type") or "unknown")
            by_type[name] = by_type.get(name, 0) + 1
            root_cause = footprint_intrinsic_pad_gap(item, owners)
            if root_cause is not None:
                intrinsic_gaps.add(root_cause["reference"])
    unconnected_by_net: dict[str, int] = {}
    for item in unconnected:
        net = str(item.get("netname") or "")
        if net:
            unconnected_by_net[net] = unconnected_by_net.get(net, 0) + 1
    extra: dict[str, Any] = {}
    if intrinsic_gaps:
        # Clearance errors no placement or routing move can clear: the footprint's own pad
        # pitch is below its netclass clearance.  Named so they are resolved as rules.
        extra["footprint_intrinsic_pad_gaps"] = sorted(intrinsic_gaps)
    return {
        **extra,
        "clean": bool(drc.get("clean")),
        "violation_count": len(violations),
        "unconnected_count": len(unconnected),
        "zone_fragment_unconnected_count": zone_fragment_count(unconnected),
        "total_count": len(violations) + len(unconnected),
        "by_type": dict(sorted(by_type.items())),
        # Per-net opens let an apply gate ask "did this patch disconnect the nets it
        # touched" instead of judging the whole board's open count.
        "unconnected_by_net": dict(sorted(unconnected_by_net.items())),
        # Identities, not records: the delta needs to name which violations are new, and a
        # baseline that carried whole KiCad records would bloat the manifest it is stored in.
        "violation_identities": sorted({_violation_identity(item) for item in violations
                                        if isinstance(item, dict)}),
        "violation_semantic_identities": sorted(
            _violation_semantic_identity(item) for item in violations if isinstance(item, dict)
        ),
    }


def _drc_delta(baseline: dict[str, Any], after: dict[str, Any],
               after_drc: dict[str, Any] | None = None, *,
               include_all_named: bool = False) -> dict[str, Any]:
    """Report newly-introduced vs pre-existing DRC items between two summaries.

    A strategy search needs to know whether a profile *introduced* DRC problems or
    inherited them from the placed board, so the delta separates the two instead of
    reporting one bare count.

    ``after_drc`` is the raw result the ``after`` summary came from.  When it is supplied the
    delta also *names* the new violations: "2 new clearance errors" otherwise sends the caller
    into the patch receipt to diff a hundred-odd items by hand.
    """
    baseline_types = set(baseline.get("by_type") or {})
    after_types = set(after.get("by_type") or {})
    introduced = sorted(after_types - baseline_types)
    resolved = sorted(baseline_types - after_types)
    worsened = sorted({name for name in (after_types & baseline_types)
                       if (after["by_type"] or {}).get(name, 0) >
                       (baseline["by_type"] or {}).get(name, 0)})
    delta = {
        "before_count": baseline.get("total_count"),
        "after_count": after.get("total_count"),
        # The absolute per-type breakdown of the board as it now stands.  Without it a caller
        # that wants "12 drill_out_of_range, 17 silk" has to run a whole second DRC through
        # read_pcb_drc_report -- ~6 s of kicad-cli to recompute what this apply already knows.
        # Counts violations only; unconnected items are reported beside them.
        "after_counts_by_type": dict(after.get("by_type") or {}),
        "after_unconnected_count": after.get("unconnected_count"),
        "newly_introduced_count": sum((after["by_type"] or {}).get(name, 0)
                                      for name in introduced),
        "newly_introduced_types": introduced,
        "worsened_types": worsened,
        "resolved_types": resolved,
    }
    if isinstance(baseline.get("unconnected_by_net"), dict) and isinstance(
            after.get("unconnected_by_net"), dict):
        before_nets = baseline["unconnected_by_net"]
        delta["unconnected_increase_by_net"] = {
            net: int(count) - int(before_nets.get(net, 0))
            for net, count in sorted(after["unconnected_by_net"].items())
            if int(count) > int(before_nets.get(net, 0))
        }
    # Identity-level diff.  A type the baseline already had can still gain individual
    # violations, so this count is the honest one and can exceed the by-type count above.
    known = set(baseline.get("violation_identities") or ())
    if "violation_identities" in baseline and "violation_identities" in after:
        report = (after_drc or {}).get("report") if isinstance(after_drc, dict) else None
        records = (report or {}).get("violations") if isinstance(report, dict) else None
        candidates = [item for item in (records or [])
                      if isinstance(item, dict) and _violation_identity(item) not in known]

        # Reconcile exact-identity churn against semantic multiset capacity.  An
        # unchanged baseline item with a regenerated UUID is drift; an increased
        # count in the same semantic bucket is a genuine new violation.
        baseline_semantic = Counter(baseline.get("violation_semantic_identities") or ())
        after_exact_records = [item for item in (records or []) if isinstance(item, dict)]
        exact_semantic = Counter(
            _violation_semantic_identity(item) for item in after_exact_records
            if _violation_identity(item) in known
        )
        remaining_baseline = baseline_semantic - exact_semantic
        drift: list[dict[str, Any]] = []
        named: list[dict[str, Any]] = []
        for item in sorted(candidates, key=_violation_identity):
            semantic = _violation_semantic_identity(item)
            if remaining_baseline.get(semantic, 0) > 0:
                remaining_baseline[semantic] -= 1
                drift.append(_violation_digest(item))
            else:
                named.append(_violation_digest(item))
        delta["raw_after_only_identity_count"] = len(candidates)
        delta["baseline_identity_drift_count"] = len(drift)
        delta["baseline_identity_drift"] = drift[:_DRC_DELTA_NAMED_LIMIT]
        delta["baseline_identity_drift_truncated"] = len(drift) > _DRC_DELTA_NAMED_LIMIT
        delta["newly_introduced_identity_count"] = len(named)
        delta["newly_introduced_violation_count"] = len(named)
        delta["newly_introduced_violations"] = named
        delta["newly_introduced_violations_truncated"] = False
    return delta if include_all_named else _compact_drc_delta(delta)


def _compact_drc_delta(delta: dict[str, Any]) -> dict[str, Any]:
    """Bound diagnostic samples only after all gate counts have been computed."""
    result = dict(delta)
    for key in ("newly_introduced_violations", "deferred_zone_violations"):
        if isinstance(result.get(key), list):
            records = result[key]
            result[key] = records[:_DRC_DELTA_NAMED_LIMIT]
            result[f"{key}_truncated"] = bool(
                result.get(f"{key}_truncated") or len(records) > _DRC_DELTA_NAMED_LIMIT
            )
    return result
