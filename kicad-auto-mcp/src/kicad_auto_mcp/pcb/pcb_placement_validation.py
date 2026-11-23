"""Evaluate the placement gate the displacement skill defines, as a read-only query.

The gate wording is "no exact envelope or keepout collision, everything contained, no hard
constraint violated".  Every one of those predicates already exists here as an exact polygon
check used by initial placement and by the shortening pass -- but until now they were only
reachable *inside* a planner, so an agent placing footprints by hand had no way to ask whether
its own placement passes.  KiCad's DRC does not close that hole either.  Its ``courtyards_overlap``
check is an error by default, but it compares the library courtyards and nothing else: an
imported courtyard drawn on the pad box, or one that leaves out the mounting pads, lets two bodies
touch with zero DRC violations.

Nothing here mutates a board, and nothing here decides where a part should go.  It answers one
question -- "is this placement legal, and if not, exactly which pairs are wrong" -- and returns
the offending pairs rather than a bare boolean, because a gate that only says "no" cannot be
acted on.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.geometry import polygon_points
from .pcb_board import read_pcb_graph
from .pcb_layer_roles import board_stackup
from .pcb_signal_path_feasibility import signal_path_feasibility
from .pcb_signal_paths import handoff_source_ids
from .pcb_footprint_envelope import apply_silk_extent_policy, member_layer
from .pcb_placement_constraints import _constraint_results
from .pcb_placement_corridors import (build_routing_corridors, corridor_polygons, corridor_rows,
                                      corridor_summary, intruder_polygons, project_access_rules,
                                      project_track_widths, routing_intent)
from .pcb_placement_geometry import (_conflict_polygon_pairs, _envelope_members,
                                     _envelopes_collide, _fixed, _footprint_keepout_polygon,
                                     _footprint_sides, _keepout_applies,
                                     _placement_inside_board, _role_polygons,
                                     polygon_sets_separation)
from .pcb_routing_rules import resolve_routing_rules
from .pcb_placement_fanout import (fanout_feasibility, pin_clearances,
                                   neighbor_envelope_blocking_findings,
                                   normalize_net_track_widths)
from .pcb_repair import _placement_context
from .pcb_lane_order import lane_order_findings
from .pcb_pair_routability import pair_routability
from .pcb_pin_field_confirmations import apply_pin_field_confirmations, pin_field_confirmations
from .pcb_routing_gates import record_via_tier_gate
from .pcb_semantic_inputs import (board_semantic_documents, record_declared_pairs,
                                  workspace_placement_constraints)
from .pcb_fine_via_confirmations import confirmations_digest, fine_via_confirmations, fine_via_verdict
from ..core.geometry import polygons_bbox


VALIDATION_SCHEMA = "pcb_placement_validation.v1"
#: Bound on the fan-out findings carried in the compact ``fanout_sealed`` summary.
FANOUT_SUMMARY_LIMIT = 8


def _fanout_summary(fanout: dict[str, Any]) -> dict[str, Any]:
    """A bounded, alias-only view of the fan-out verdict for compact receipts."""
    findings = fanout.get("findings") or []
    ordered = sorted(findings, key=lambda item: (not item.get("blocking"),
                                                 item.get("escape_band_mm", 0.0)))
    return {
        "sealed_pad_count": len(findings),
        "blocking_count": sum(1 for item in findings if item.get("blocking")),
        "informative_count": sum(1 for item in findings if not item.get("blocking")),
        "track_width_mm": fanout.get("track_width_mm"),
        "track_width_source": fanout.get("track_width_source"),
        "scalar_track_width_source": fanout.get("scalar_track_width_source"),
        "net_track_width_source": fanout.get("net_track_width_source"),
        "findings": [
            {key: item.get(key) for key in (
                "kind", "pad_alias", "net_name", "classification_letter", "blocking", "cause",
                "direction", "escape_band_mm", "track_width_mm", "blocker_references")}
            for item in ordered[:FANOUT_SUMMARY_LIMIT]
        ],
        "truncated": len(findings) > FANOUT_SUMMARY_LIMIT,
        "field_findings": [
            {key: item.get(key) for key in (
                "kind", "reference", "blocking", "demand_pad_count", "escape_capacity",
                "channel_gap_mm", "interior_pad_count", "message", "via_tier",
                "user_decision_required", "user_accepted", "confirmation_invalidated")
             if item.get(key) is not None}
            for item in fanout.get("field_findings") or []
        ],
    }


def _separation(first: list[list[tuple[float, float]]],
                second: list[list[tuple[float, float]]]) -> float:
    """Return a signed-ish bbox separation, negative when the boxes already interpenetrate."""
    left, right = polygons_bbox(first), polygons_bbox(second)
    dx = max(left[0] - right[2], right[0] - left[2])
    dy = max(left[1] - right[3], right[1] - left[3])
    if dx >= 0 and dy >= 0:
        return round(math.hypot(dx, dy), 6)
    return round(max(dx, dy), 6)


def _envelope_basis(first: list[tuple[str, list[tuple[float, float]]]],
                    second: list[tuple[str, list[tuple[float, float]]]], gap: float) -> str:
    """The narrowest envelope layer at which a pair already fails.

    ``base_envelope`` is the library outline alone (courtyard, else fab, else land pattern);
    ``pad_extension`` means the pair only fails once protruding pads join the envelope,
    ``fab_extension`` only once the protruding fab body does, and ``silk_extension`` only once
    protruding silk does.  The last three are the cases KiCad's own courtyard check cannot see.
    """
    for basis, layers in (("base_envelope", {"base"}), ("pad_extension", {"base", "pads"}),
                          ("fab_extension", {"base", "pads", "fab"})):
        left = [polygon for role, polygon in first if member_layer(role) in layers]
        right = [polygon for role, polygon in second if member_layer(role) in layers]
        if left and right and _envelopes_collide(left, right, gap):
            return basis
    return "silk_extension"


def _diagnostic_row(item: dict[str, Any], include_silk_extent: bool) -> dict[str, Any]:
    """One envelope diagnostic as the gate reports it.

    An extension diagnostic says whether its protruding members block (``enforced``); the advisory
    ``courtyard_hugs_pads`` adds no member, so it is never enforced and carries its margin instead.
    """
    if not item.get("layer"):
        return {"code": item.get("code"), "max_margin_mm": item.get("max_margin_mm"),
                "enforced": False}
    return {"code": item.get("code"), "max_protrusion_mm": item.get("max_protrusion_mm"),
            "enforced": item.get("layer") != "silk" or include_silk_extent,
            **({"pad_numbers": item["pad_numbers"]} if item.get("pad_numbers") else {})}


def _envelope_diagnostics(footprints: dict[str, dict[str, Any]], scoped: list[str],
                          include_silk_extent: bool) -> list[dict[str, Any]]:
    """Library envelope defects among the validated footprints, one row per library footprint."""
    groups: dict[str, dict[str, Any]] = {}
    for object_id in scoped:
        footprint = footprints[object_id]
        envelope = footprint.get("placement_envelope") or {}
        diagnostics = envelope.get("diagnostics") or []
        if not diagnostics:
            continue
        key = str(footprint.get("library_id") or footprint.get("reference", ""))
        group = groups.setdefault(key, {
            "library_id": key, "envelope_source": envelope.get("envelope_source"),
            "diagnostics": [_diagnostic_row(item, include_silk_extent) for item in diagnostics],
            "references": [],
        })
        group["references"].append(str(footprint.get("reference", "")))
    for group in groups.values():
        group["references"].sort()
    return [groups[key] for key in sorted(groups)]


def _finding_geometry(first: list[list[tuple[float, float]]],
                      second: list[list[tuple[float, float]]],
                      required_gap: float, first_roles: list[str] | None = None,
                      second_roles: list[str] | None = None) -> dict[str, Any]:
    """Describe a collision in numbers an agent can move on.

    ``bbox_separation_mm`` stays because it is what earlier responses carried, but it is only a
    broad-phase number and for a non-convex envelope it is actively misleading: a part sitting in a
    module's antenna notch reads as deep interpenetration while the real gap is a fraction of a
    millimetre.  ``exact_separation_mm`` is the polygon-to-polygon truth, ``shortfall_mm`` is how
    much of the required gap is still owed, and ``witness`` is the closest point pair plus the
    member polygons that own it -- which for a T-shaped courtyard is the only part that says
    whether the offender is against the body or against the antenna bar.  ``*_polygon_role``
    names that member (``courtyard``, ``pad:25``, ``silk``) when the envelope carries roles.
    """
    exact, on_first, on_second, first_index, second_index = polygon_sets_separation(first, second)
    witness: dict[str, Any] = {
        "first_point_mm": [round(on_first[0], 6), round(on_first[1], 6)],
        "second_point_mm": [round(on_second[0], 6), round(on_second[1], 6)],
        "first_polygon_index": first_index,
        "second_polygon_index": second_index,
        "first_polygon_count": len(first),
        "second_polygon_count": len(second),
    }
    if first_roles and len(first_roles) == len(first):
        witness["first_polygon_role"] = first_roles[first_index]
    if second_roles and len(second_roles) == len(second):
        witness["second_polygon_role"] = second_roles[second_index]
    return {
        "required_gap_mm": round(required_gap, 6),
        "exact_separation_mm": exact,
        "shortfall_mm": round(max(0.0, required_gap - exact), 6),
        "bbox_separation_mm": _separation(first, second),
        "witness": witness,
    }


def gate_track_widths(board: Path, graph: dict[str, Any], clearance: float,
                      track_width_mm: float | None,
                      net_track_widths_mm: dict[str, float] | None,
                      ) -> tuple[float, str, dict[str, float] | None, str, float | None]:
    """The widths the gate's fan-out check runs at, each with its source.

    Returns ``(track_width, scalar_source, net_track_widths, net_source, project_default_width)``:
    explicit values win, then the project's netclasses (``board``'s sibling ``.kicad_pro``), then
    the clearance as the scalar width.
    """
    project_default_width, project_net_widths, project_net_source = project_track_widths(
        board, None if track_width_mm is None else float(track_width_mm))
    if track_width_mm is not None:
        track_width, scalar_source = float(track_width_mm), "explicit"
    elif project_default_width is not None:
        track_width, scalar_source = project_default_width, "project_netclass"
    else:
        track_width, scalar_source = clearance, "defaulted_to_clearance"
    if net_track_widths_mm:
        net_widths: dict[str, float] | None = normalize_net_track_widths(graph,
                                                                         net_track_widths_mm)
        net_source = "explicit"
    elif net_track_widths_mm is None and project_net_widths:
        net_widths, net_source = dict(project_net_widths), project_net_source
    else:
        net_widths, net_source = net_track_widths_mm, "none"
    return track_width, scalar_source, net_widths, net_source, project_default_width


def validate_placement(
    board: Path, *, clearance_mm: float,
    placement_constraints: list[dict[str, Any]] | None = None,
    footprint_ids: list[str] | None = None,
    scope: str = "auto",
    track_width_mm: float | None = None,
    net_track_widths_mm: dict[str, float] | None = None,
    layout_feedback: dict[str, Any] | None = None,
    project_board: Path | None = None,
    include_silk_extent: bool = True,
    declared_pairs: list[dict[str, Any]] | None = None,
    confirmation_board: Path | None = None,
) -> dict[str, Any]:
    """Return the exact envelope/keepout/containment/constraint verdict for a placement.

    The envelope is the footprint's courtyard (else fab body, else land pattern) extended by every
    pad, the fab body and every footprint silk graphic that protrudes from it -- see
    :mod:`pcb_footprint_envelope`.  Each envelope finding says which layer of that union it needs
    (``envelope_basis``) and whether the bare courtyards overlap the way KiCad's own check would
    see (``kicad_courtyard_overlap``).
    ``include_silk_extent=False`` drops the silk layer from every blocking check and reports the
    pairs only the silk would have caught as informative ``silk_clearance_findings``; the fab body
    stays, so dropping silk never lets two bodies touch.

    ``scope`` selects how containment is treated.  ``preboard`` never checks containment, because
    a pre-board workspace legitimately has no Edge.Cuts and calling that a failure would make the
    gate unusable exactly where placement happens.  ``board`` requires an outline.  ``auto``
    checks containment when, and only when, the board has one.

    The gate also runs the fan-out feasibility precheck (:func:`fanout_feasibility`) so that a
    fine-pitch pin that cannot escape its own footprint is reported *here*, while the part can
    still be moved, instead of at the router.  An undeclared ``track_width_mm`` resolves from the
    project's Default netclass, and only without a readable ``.kicad_pro`` falls back to
    ``clearance_mm``; ``fanout_feasibility.scalar_track_width_source`` records which
    (``explicit`` / ``project_netclass`` / ``defaulted_to_clearance``).

    ``net_track_widths_mm`` is a ``{str(net_code) | net_name: width_mm}`` map.  Pads on nets with
    entries (e.g. a Power netclass at 0.5 mm) get checked at that width during fanout
    feasibility.  When omitted, per-net widths resolve from the project netclasses
    (``net_track_width_source``); nets without an entry use the scalar.

    Only findings a footprint move can fix block the gate.  A fan-out seal of classification B
    (``geometry_source_envelope``: the pad's own pin field) is informative -- it is reported with
    ``blocking: false`` and counted in ``informative_finding_count``, not in
    ``blocking_finding_count``.  A foreign seal (A) blocks as ``pad_access_closed`` only when the
    pad has no escape at the project's minimum track width and no fan-out via site at the project
    via (``fanout_feasibility.access_rules``); with either it is informative and says which
    (``access``).  A fine-pitch two-row field whose pads must escape between the rows blocks when
    the channel provably cannot hold enough vias and end tracks (``field_findings``).  Both are
    retried with the profile's fine via tier: what it clears passes and its nets are listed in
    ``via_tier_assignment`` (``status: pending`` until ``assign_fine_vias`` wrote them into the
    candidate rules); what it does not clear blocks with ``user_decision_required`` and
    ``options`` (smaller via at extra cost, different connector, placement change).  A
    whole-board run on a workspace candidate records that assignment; every via-planning tool
    refuses while it is pending or stale.  A pad array of three or more rows is not evaluated and
    says so: a blocking ``pin_field_escape_unchecked`` field finding
    (``escape_capacity_unchecked_count``), non-blocking with ``user_accepted`` once the user
    accepted exactly that footprint (``pcb_pin_field_confirmations``).

    Predicted routing corridors (:mod:`pcb_placement_corridors`) are keep-outs for the bodies of
    footprints that do not own them: fine-pitch escape regions, differential pairs named by the
    workspace semantic handoff or ``declared_pairs`` (``[{nets: [p, n], profile}]``) and power
    trunks wider than the default track.  A pair corridor follows the coarse corridor planner's
    path at the current placement (``geometry``; ``straight_band`` with ``fallback_reason`` when
    no path was planned).  ``declared_pairs`` is the complete declared set and is recorded with
    the workspace (``[]`` clears it; ``None`` uses the recorded set).  ``routing_corridors``
    lists the corridors with their polygons, ``corridor_intrusions`` names each corridor a
    footprint enters; only differential-pair intrusions by a movable footprint block.

    Envelopes, keepouts and access corridors are side-aware: footprints on opposite sides only
    collide where a drilled pad reaches through (``envelope_basis: through_hole``).

    ``layout_feedback`` is the ``pcb_layout_feedback.v1`` a ``plan_pcb_global_routes`` call
    already returned.  When supplied, the gate folds its ``pad_escape_deficits`` in through the
    escape-corridor hard constraint: a **neighbor-envelope** deficit (a normal-pitch pad whose
    escape is sealed by a *different* footprint) with capacity 0 in every direction becomes a
    blocking ``pad_escape_closed`` finding naming that footprint.  A **source-envelope** deficit
    (the pad's own fine-pitch pin field) stays informative here -- ``fanout_feasibility`` already
    reports that seal -- so passing the feedback never double-counts a proven own-footprint seal.
    """
    if scope not in {"auto", "board", "preboard"}:
        raise ValueError("scope must be auto, board or preboard")
    if not isinstance(clearance_mm, (int, float)) or isinstance(clearance_mm, bool) or \
            clearance_mm < 0 or not math.isfinite(float(clearance_mm)):
        raise ValueError("clearance_mm must be a non-negative finite number")
    clearance = float(clearance_mm)
    if track_width_mm is not None and (
            not isinstance(track_width_mm, (int, float)) or isinstance(track_width_mm, bool) or
            track_width_mm <= 0 or not math.isfinite(float(track_width_mm))):
        raise ValueError("track_width_mm must be a positive finite number when supplied")
    graph = read_pcb_graph(board)
    silk_envelopes = apply_silk_extent_policy(graph, include_silk_extent)
    # ``project_board`` names the board whose sibling ``.kicad_pro`` owns the netclasses when
    # ``board`` is a throwaway projection (``.<name>.pcb-projection-*.kicad_pcb``) that has no
    # project file of its own; without it a preview resolves ``defaulted_to_clearance`` while
    # the same board validated from disk resolves ``project_netclass``.
    track_width, scalar_source, net_track_widths_mm, net_width_source, project_default_width = \
        gate_track_widths(Path(project_board or board), graph, clearance, track_width_mm,
                          net_track_widths_mm)
    if placement_constraints is None:
        # On a workspace candidate the gate judges the constraints the workspace compiles.
        placement_constraints = workspace_placement_constraints(Path(project_board or board), graph)
    documents = board_semantic_documents(Path(project_board or board))
    stackup = board_stackup(Path(project_board or board))
    feasibility = signal_path_feasibility(
        graph, documents.get("pcb_guidance") if documents else None, handoff_source_ids(documents),
        stackup,
        {str(item.get("reference") or ""): [polygon_points(polygon) for polygon in
         (((item.get("envelopes") or {}).get("courtyard") or {}).get("placed_geometry") or {})
         .get("polygons") or []] for item in graph["objects"].get("footprints", [])})
    # A persisted pose off its edge anchor (an sch2pcb part not placed yet) is a finding here.
    anchor_mismatches: list[dict[str, Any]] = []
    footprints, poses, relationships, outline, _ = _placement_context(
        graph, placement_constraints, clearance, anchor_mismatches=anchor_mismatches,
    )
    unknown = sorted(set(footprint_ids or []) - set(footprints))
    if unknown:
        raise ValueError(f"placement validation footprint targets are missing: {unknown}")
    scoped = sorted(footprint_ids or footprints)
    scoped_set = set(scoped)

    board_bbox = graph["board"].get("outline_bbox")
    if scope == "board" and (outline is None or board_bbox is None):
        raise ValueError("scope='board' requires a closed Edge.Cuts outline; use preboard or auto")
    containment_checked = scope != "preboard" and outline is not None and board_bbox is not None

    members = {object_id: _envelope_members(poses[object_id], footprints[object_id])
               for object_id in footprints}
    polygons = {object_id: [polygon for _, polygon in items] for object_id, items in members.items()}
    roles = {object_id: [role for role, _ in items] for object_id, items in members.items()}

    def label(object_id: str) -> dict[str, str]:
        return {"footprint_id": object_id,
                "reference": str(footprints[object_id].get("reference", ""))}

    def same_side(first_id: str, second_id: str) -> bool:
        return bool(_footprint_sides(footprints[first_id]) &
                    _footprint_sides(footprints[second_id]))

    def courtyard_overlap(first_id: str, second_id: str) -> bool | None:
        # KiCad's own courtyards_overlap semantics: the bare outlines, zero clearance, and F.CrtYd
        # only against F.CrtYd, B.CrtYd only against B.CrtYd.
        if not same_side(first_id, second_id):
            return False
        first = _role_polygons(poses[first_id], footprints[first_id], "courtyard")
        second = _role_polygons(poses[second_id], footprints[second_id], "courtyard")
        return _envelopes_collide(first, second, 0.0) if first and second else None

    # Envelope pairs.  The clearance is doubled to match every other placement check in this
    # codebase: each footprint owns half the gap, so two adjacent parts must be 2*clearance apart.
    # Parts on opposite sides only meet where a drilled pad reaches through the board
    # (``envelope_basis: through_hole``).
    envelope_collisions: list[dict[str, Any]] = []
    candidate_pairs: list[tuple[str, str]] = []
    ordered = sorted(footprints)
    for index, first_id in enumerate(ordered):
        for second_id in ordered[index + 1:]:
            if first_id not in scoped_set and second_id not in scoped_set:
                continue
            hit = next(((left, right) for left, right in _conflict_polygon_pairs(
                footprints[first_id], poses[first_id], polygons[first_id],
                footprints[second_id], poses[second_id], polygons[second_id])
                        if _envelopes_collide(left, right, 2 * clearance)), None)
            if hit is None:
                candidate_pairs.append((first_id, second_id))
                continue
            left, right = hit
            shared = same_side(first_id, second_id)
            # Two parts the user locked cannot be fixed by placement: reported, never blocking.
            both_locked = footprints[first_id]["locked"] and footprints[second_id]["locked"]
            envelope_collisions.append({
                "kind": "envelope_overlap" if _envelopes_collide(left, right, 0.0)
                else "envelope_clearance",
                "blocking": not both_locked,
                **({"informative_reason": "both_user_locked"} if both_locked else {}),
                "first": label(first_id), "second": label(second_id),
                "envelope_basis": (_envelope_basis(members[first_id], members[second_id],
                                                   2 * clearance) if shared else "through_hole"),
                "kicad_courtyard_overlap": courtyard_overlap(first_id, second_id),
                **_finding_geometry(left, right, 2 * clearance,
                                    roles[first_id] if left is polygons[first_id] else None,
                                    roles[second_id] if right is polygons[second_id] else None),
            })

    # With silk excluded, the pairs only the silk outlines would have caught stay visible as
    # informative findings: they are the silk_overlap / silk_over_copper DRC warnings to come.
    silk_clearance_findings: list[dict[str, Any]] = []
    if silk_envelopes:
        def with_silk(object_id: str) -> list[tuple[str, list[tuple[float, float]]]]:
            if object_id not in silk_envelopes:
                return members[object_id]
            return _envelope_members(poses[object_id], {
                **footprints[object_id], "placement_envelope": silk_envelopes[object_id]})

        for first_id, second_id in candidate_pairs:
            if first_id not in silk_envelopes and second_id not in silk_envelopes or \
                    not same_side(first_id, second_id):
                continue
            first, second = with_silk(first_id), with_silk(second_id)
            first_polygons = [polygon for _, polygon in first]
            second_polygons = [polygon for _, polygon in second]
            if _envelopes_collide(first_polygons, second_polygons, 2 * clearance):
                silk_clearance_findings.append({
                    "kind": "silk_clearance", "blocking": False,
                    "first": label(first_id), "second": label(second_id),
                    **_finding_geometry(first_polygons, second_polygons, 2 * clearance,
                                        [role for role, _ in first], [role for role, _ in second]),
                })

    keepout_collisions: list[dict[str, Any]] = []
    for object_id in scoped:
        footprint = footprints[object_id]
        for keepout in graph["objects"]["keepouts"]:
            outline_points = [(point["x_mm"], point["y_mm"])
                              for point in keepout.get("outline", [])]
            if len(outline_points) < 3 or not _keepout_applies(keepout, footprint):
                continue
            if _envelopes_collide(polygons[object_id], [outline_points], clearance):
                keepout_collisions.append({
                    "kind": "board_keepout", "footprint": label(object_id),
                    "keepout_id": keepout.get("object_id"),
                    "keepout_layers": keepout.get("layers") or [keepout.get("layer")],
                    **_finding_geometry(polygons[object_id], [outline_points], clearance,
                                        roles[object_id]),
                })

    for owner_id in ordered:
        for keepout in footprints[owner_id].get("footprint_keepouts", []):
            polygon = _footprint_keepout_polygon(keepout, poses[owner_id])
            if not polygon:
                continue
            for other_id in ordered:
                if other_id == owner_id:
                    continue
                if owner_id not in scoped_set and other_id not in scoped_set:
                    continue
                if not _keepout_applies(keepout, footprints[other_id]):
                    continue
                if _envelopes_collide([polygon], polygons[other_id], clearance):
                    keepout_collisions.append({
                        "kind": "footprint_keepout", "owner": label(owner_id),
                        "intruder": label(other_id),
                        "keepout_id": keepout.get("object_id"),
                        **_finding_geometry([polygon], polygons[other_id], clearance,
                                            None, roles[other_id]),
                    })

    containment: list[dict[str, Any]] = []
    if containment_checked:
        for object_id in scoped:
            if not _placement_inside_board(footprints[object_id], poses[object_id],
                                           board_bbox, outline, clearance):
                # A user-locked part past the outline is the user's mechanical decision (a
                # connector or mounting hole over the edge); placement cannot move it.
                locked = bool(footprints[object_id]["locked"])
                containment.append({"kind": "outside_board_outline", "blocking": not locked,
                                    **({"informative_reason": "user_locked"} if locked else {}),
                                    **label(object_id)})

    results = _constraint_results(graph, relationships, poses, footprints, outline)
    hard_violations = anchor_mismatches + [item for item in results
                                           if item["strength"] == "hard" and not item["satisfied"]]
    soft = [item for item in results if item["strength"] == "soft"]

    access_rules = project_access_rules(Path(project_board or board))
    rules_board = Path(project_board or board)
    # The escape clearances come from the rules model, pin by pin, on the candidate poses.
    # With ``project_board`` the graph is a projection (preview or staged apply) whose poses the
    # workspace binding cannot match.
    pin_clearance = pin_clearances(rules_board, graph,
                                   resolve_routing_rules(rules_board, graph, clearance_mm=clearance,
                                                         verify_binding=project_board is None))
    fanout = fanout_feasibility(
        graph, track_width_mm=track_width, clearance=pin_clearance,
        footprint_ids=list(scoped_set) if footprint_ids else None,
        net_track_widths_mm=net_track_widths_mm,
        access_rules=access_rules,
    )
    tiers = fanout.get("via_tiers") or {}
    store_board = confirmation_board or rules_board
    confirmations = fine_via_confirmations(rules_board, graph, store_board=store_board)
    via_tier_assignment = fine_via_verdict(rules_board, graph, tiers, confirmations)
    via_tier_assignment["fine_via_confirmations_sha256"] = confirmations_digest(confirmations)
    apply_op = {"op": "assign_fine_vias", "arguments": {
        "clearance_mm": clearance,
        **({"track_width_mm": float(track_width_mm)} if track_width_mm is not None else {})}}
    if via_tier_assignment["status"] == "pending":
        via_tier_assignment["apply_op"] = apply_op
    if not footprint_ids and project_board is None and confirmation_board is None:
        # A whole-board verdict on a workspace candidate is what the via-planning tools check
        # before they plan (pcb_routing_gates.require_fine_vias_settled).
        record_via_tier_gate(board, graph, via_tier_assignment,
                             tiers.get("fine"), apply_op)
    # A 3+-row array the user accepted (confirm_pcb_pin_field_escape) stays visible, unblocked.
    apply_pin_field_confirmations(fanout["field_findings"],
                                  pin_field_confirmations(store_board, graph))
    fanout["field_blocking_count"] = sum(1 for item in fanout["field_findings"]
                                         if item["blocking"])
    fanout["scalar_track_width_source"] = scalar_source
    fanout["net_track_width_source"] = net_width_source
    # ``track_width_source`` keeps its historical meaning: ``per_net`` when any per-net width
    # applied, else the scalar's source.
    fanout["track_width_source"] = "per_net" if net_track_widths_mm else scalar_source
    fanout_findings = fanout["findings"]

    # Escape-corridor hard constraint (B): a neighbor-envelope deficit with zero
    # capacity in every direction is a placement defect, not a routing carry-over.
    # Source-envelope deficits are the informative skip case and are deliberately
    # not folded in -- fanout_feasibility already reports the own-footprint seal, so
    # adding it here would double-count a proven closure.  Dedupe by pad so a pad
    # already sealed by the fanout precheck appears once in the findings.
    escape_capacity_findings: list[dict[str, Any]] = []
    if layout_feedback is not None and isinstance(layout_feedback, dict):
        deficits = layout_feedback.get("pad_escape_deficits")
        if isinstance(deficits, list) and deficits:
            escape_capacity_findings = [
                finding for finding in neighbor_envelope_blocking_findings(
                    graph, deficits, track_width, pin_clearance, net_track_widths_mm,
                )
                if not scoped_set or finding.get("footprint_id") in scoped_set
            ]
            if escape_capacity_findings:
                # A pad already sealed by the fanout precheck appears once in the
                # blocking total; the folded finding still carries the deficit's
                # blocker attribution and capacity detail.
                seen_pads = {item.get("pad_id") for item in fanout_findings}
                merged = [finding for finding in escape_capacity_findings
                          if finding.get("pad_id") not in seen_pads]
                fanout_findings = [*fanout_findings, *merged]

    # Routing corridors: predicted copper is a keep-out for every body that does not own it.
    # Declared pairs become the workspace's, so the automatic planners reserve them too.
    intent = routing_intent(Path(project_board or board), declared_pairs)
    if declared_pairs is not None:
        intent["declared_pairs"] = record_declared_pairs(Path(project_board or board),
                                                         declared_pairs)
    corridors, skipped_intent = build_routing_corridors(
        graph, clearance_mm=clearance, pin_clearance=pin_clearance, track_width_mm=track_width,
        default_track_width_mm=(project_default_width if project_default_width is not None
                                else track_width),
        net_track_widths_mm=normalize_net_track_widths(graph, net_track_widths_mm),
        access_rules=access_rules, intent=intent)
    corridor_intrusions: list[dict[str, Any]] = []
    for corridor in corridors:
        placed = corridor_polygons(corridor, poses, footprints)
        owned_in_scope = bool(scoped_set & set(corridor["owner_footprint_ids"]))
        for object_id in ordered:
            if object_id not in scoped_set and not owned_in_scope:
                continue
            test = intruder_polygons(corridor, footprints[object_id], poses[object_id],
                                     polygons[object_id])
            if not test or not _envelopes_collide(placed, test, clearance):
                continue
            # A locked or anchored intruder cannot be moved, so it never blocks.
            blocking = corridor["blocking"] and not _fixed(footprints[object_id])
            row = {
                "kind": "routing_corridor_intrusion", "blocking": blocking,
                "corridor_id": corridor["corridor_id"], "corridor_kind": corridor["kind"],
                "corridor_label": corridor["label"], "corridor_nets": corridor["nets"],
                "intruder": label(object_id)["reference"], "footprint": label(object_id),
                **({} if blocking else {"informative_reason": "intruder_fixed"
                                        if corridor["blocking"] else "corridor_kind_warns"}),
                **_finding_geometry(placed, test, clearance, None,
                                    roles[object_id] if test is polygons[object_id] else None),
            }
            row["message"] = (f"{row['intruder']} enters the {corridor['kind']} corridor "
                              f"{corridor['label']} (shortfall {row['shortfall_mm']:.3f} mm)")
            corridor_intrusions.append(row)
    blocking_corridor = sum(1 for item in corridor_intrusions if item["blocking"])
    # Each declared pair's P/N order, net turn and inherent skew at these poses, with the
    # rotations that fix them.  Informative: the pair router fails the same pair later.
    pairs = pair_routability(graph, intent["pairs"], default_track_width_mm=track_width)

    paths = (documents.get("pcb_guidance") or {}).get("signal_paths") or []
    pairs["findings"].extend(lane_order_findings(graph, pairs["lane_ends"], paths, stackup))

    blocking_fanout = [item for item in fanout_findings if item.get("blocking", True)]
    informative_fanout = [item for item in fanout_findings if not item.get("blocking", True)]
    blocking_envelope = sum(1 for item in envelope_collisions if item["blocking"])
    blocking_containment = sum(1 for item in containment if item["blocking"])
    blocking = blocking_envelope + len(keepout_collisions) + blocking_containment + \
        len(hard_violations) + len(blocking_fanout) + fanout["field_blocking_count"] + \
        blocking_corridor
    basis_counts = {basis: sum(1 for item in envelope_collisions
                               if item["envelope_basis"] == basis)
                    for basis in ("base_envelope", "pad_extension", "fab_extension",
                                  "silk_extension", "through_hole")}
    envelope_diagnostics = _envelope_diagnostics(footprints, scoped, include_silk_extent)
    # References per library defect, so a compact gate still says that, for example, every
    # Camera_Sub courtyard hugs its pads (and therefore excludes its body).
    diagnostic_counts: dict[str, int] = {}
    for group in envelope_diagnostics:
        for code in {item["code"] for item in group["diagnostics"]}:
            diagnostic_counts[code] = diagnostic_counts.get(code, 0) + len(group["references"])
    return {
        "success": True,
        "schema_version": VALIDATION_SCHEMA,
        "board_hash": graph["source"]["sha256"],
        "gate": {
            "passed": blocking == 0,
            "blocking_finding_count": blocking,
            "informative_finding_count": len(informative_fanout) + len(silk_clearance_findings) +
            len(fanout["field_findings"]) - fanout["field_blocking_count"] +
            len(corridor_intrusions) - blocking_corridor + len(pairs["findings"]) +
            len(envelope_collisions) - blocking_envelope + len(containment) - blocking_containment,
            "envelope_collision_count": blocking_envelope,
            "locked_envelope_collision_count": len(envelope_collisions) - blocking_envelope,
            "envelope_collision_basis_counts": basis_counts,
            "envelope_diagnostic_counts": dict(sorted(diagnostic_counts.items())),
            "kicad_courtyard_overlap_count": sum(
                1 for item in envelope_collisions if item["kicad_courtyard_overlap"]),
            "silk_clearance_informative_count": len(silk_clearance_findings),
            "keepout_collision_count": len(keepout_collisions),
            "containment_failure_count": blocking_containment,
            "locked_outside_outline_count": len(containment) - blocking_containment,
            "hard_constraint_violation_count": len(hard_violations),
            "fanout_sealed_count": len(fanout["findings"]),
            "fanout_blocking_count": sum(1 for item in fanout["findings"] if item["blocking"]),
            "pad_access_closed_count": fanout["pad_access_closed_count"],
            "pin_field_escape_blocked_count": sum(
                1 for item in fanout["field_findings"]
                if item["blocking"] and item["kind"] == "pin_field_escape_capacity"),
            "escape_capacity_unchecked_count": fanout["field_unchecked_count"],
            "escape_capacity_unchecked_accepted_count": sum(
                1 for item in fanout["field_findings"] if item.get("user_accepted")),
            "escape_capacity_blocked_count": len(escape_capacity_findings),
            "user_elected_fine_via_net_count": len(via_tier_assignment["user_elected"]),
            "fine_via_net_count": len(via_tier_assignment["fine_via_nets"]),
            "fine_via_assignment_status": via_tier_assignment["status"],
            "routing_corridor_count": len(corridors),
            "corridor_intrusion_count": len(corridor_intrusions),
            "corridor_blocking_count": blocking_corridor,
            **{f"{kind}_count": sum(1 for item in pairs["findings"] if item["kind"] == kind)
               for kind in ("pair_polarity_inverted", "pair_inherent_skew",
                            "pair_intermediate_turns", "lane_order_crossing")},
            "soft_constraint_error_sum": round(sum(item["error"] for item in soft), 6),
            "signal_path_finding_count": len(feasibility["findings"]),
            "signal_path_tuning_debt_mm": feasibility["tuning_debt_mm"],
        },
        "scope": {
            "requested": scope, "clearance_mm": clearance,
            "pair_clearance_mm": round(2 * clearance, 6),
            "containment_checked": containment_checked,
            "containment_skip_reason": None if containment_checked else (
                "preboard_scope_requested" if scope == "preboard" else "no_board_outline"),
            "footprint_count": len(footprints),
            "validated_footprint_count": len(scoped),
            "constraint_count": len(relationships),
            "include_silk_extent": include_silk_extent,
        },
        "checks": ["exact_envelope_collision", "pad_extended_envelope", "fab_extended_envelope",
                   *(["silk_extended_envelope"] if include_silk_extent else []),
                   "board_keepout", "footprint_keepout",
                   "board_containment", "hard_relative_constraints", "pad_fanout_feasibility",
                   "pad_access", "pin_field_escape_capacity", "routing_corridors",
                   "differential_pair_routability",
                   *(["escape_capacity_neighbor_envelope"] if escape_capacity_findings else [])],
        "not_checked": ["copper_clearance", "drill_and_annular_ring",
                        "silkscreen_text" if include_silk_extent else "silkscreen",
                        "thermal", "manufacturing_rules",
                        *(["escape_capacity_of_3plus_row_pin_fields"]
                          if fanout["field_unchecked_count"] else [])],
        "envelope_diagnostics": envelope_diagnostics,
        "envelope_collisions": envelope_collisions,
        "silk_clearance_findings": silk_clearance_findings,
        "keepout_collisions": keepout_collisions,
        "containment_failures": containment,
        "hard_constraint_violations": hard_violations,
        "soft_constraint_results": sorted(
            (item for item in soft if item["error"] > 1e-6),
            key=lambda item: (-item["error"], item["constraint_id"]),
        ),
        "fanout_feasibility": fanout,
        "fanout_sealed": _fanout_summary(fanout),
        "escape_capacity_findings": escape_capacity_findings,
        "via_tier_assignment": via_tier_assignment,
        "routing_corridors": (rows := corridor_rows(corridors, poses, footprints)),
        "corridor_intrusions": corridor_intrusions,
        "corridors_reserved": corridor_summary(rows, corridor_intrusions, skipped_intent,
                                               intent["declared_pairs"]),
        "pair_routability": pairs["pairs"],
        "pair_routability_findings": pairs["findings"],
        "signal_path_feasibility": feasibility,
    }


__all__ = ["VALIDATION_SCHEMA", "FANOUT_SUMMARY_LIMIT", "gate_track_widths",
           "validate_placement"]
