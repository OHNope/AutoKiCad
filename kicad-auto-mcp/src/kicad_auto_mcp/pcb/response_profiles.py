from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from ..core.hash_utils import (SHA256_PATTERN, canonical_json_bytes, canonical_json_sha256,
                               digest_hex, file_sha256, sha256_ref)
from ..core.fileio import write_bytes_atomic
from .pcb_route_plans import plan_unrouted_connections


LargeResponseProfile = Literal["compact", "summary", "full"]


def validate_large_response_options(response_profile: str, artifact_backed: bool) -> None:
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    if not isinstance(artifact_backed, bool):
        raise ValueError("artifact_backed must be a boolean")


def _candidate_project_receipt(manifest: dict[str, Any]) -> dict[str, str] | None:
    """Locate the copied project sidecar users must open for project-scoped GUI settings."""
    candidate_board = manifest.get("candidate_board")
    design_rules = manifest.get("design_rules")
    if not isinstance(candidate_board, dict) or not isinstance(design_rules, dict):
        return None
    files = design_rules.get("files")
    if not isinstance(files, list) or not any(
            isinstance(item, dict) and item.get("suffix") == ".kicad_pro" for item in files):
        return None
    board_path = Path(str(candidate_board.get("path", "candidate.kicad_pcb")))
    return {"path": board_path.with_suffix(".kicad_pro").as_posix(),
            "open_with": "KiCad Project Manager"}


def persist_json_artifact(root: Path, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist a complete response outside the model-visible envelope."""
    encoded = canonical_json_bytes(payload)
    canonical_digest = sha256_ref(encoded)
    artifact_root = root.expanduser().resolve() / ".kicad-auto" / "response-artifacts"
    target = artifact_root / f"{kind}-{digest_hex(canonical_digest)[:20]}.json"
    if not target.exists():
        write_bytes_atomic(target, encoded + b"\n")
    relative = target.relative_to(root.expanduser().resolve()).as_posix()
    file_digest = file_sha256(target)
    result: dict[str, Any] = {"artifact_id": f"artifact:{relative}",
                              "artifact_id_semantics": "workspace-relative identity; not a content digest",
                              "schema_version": payload.get("schema_version"),
                              "path": str(target),
                              # Historical ``sha256`` is the canonical body digest because
                              # plan replay binds the semantic JSON, not the trailing newline.
                              "sha256": canonical_digest,
                              "canonical_sha256": canonical_digest,
                              "file_sha256": file_digest}
    if (root.expanduser().resolve() / "workspace.json").is_file():
        result["workspace_relative_path"] = relative
    return result


def _is_sha_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_PATTERN.fullmatch(value))


def _artifact(path: Path, workspace: Path | None = None) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    root = workspace.expanduser().resolve() if workspace is not None else path.parent.resolve()
    try:
        relative = path.resolve().relative_to(root).as_posix()
    except ValueError:
        relative = path.name
    schema_version = None
    canonical_digest = None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        schema_version = document.get("schema_version") if isinstance(document, dict) else None
        canonical_digest = canonical_json_sha256(document)
    except (OSError, json.JSONDecodeError):
        pass
    result: dict[str, Any] = {"artifact_id": f"artifact:{relative}",
                              "schema_version": schema_version,
                              "path": str(path), "sha256": file_sha256(path),
                              "artifact_id_semantics": "workspace-relative identity; not a content digest",
                              "canonical_sha256": canonical_digest,
                              "file_sha256": file_sha256(path)}
    if (root / "workspace.json").is_file():
        result["workspace_relative_path"] = relative
    return result


def slim_artifact_ref(ref: Any) -> Any:
    """The model-facing artifact reference: identity and location, never the hash or path.

    Artifact refs are hash-bound on disk and the ``sha256``/absolute ``path`` exist so
    the backend can re-verify a ``plan_id``/``artifact_id`` binding and locate the file.
    The model only ever needs the ``artifact_id`` (to read the artifact or bind an apply)
    plus the relative path for orientation, so the compact/summary envelope drops the
    hash and the absolute path.  ``full`` responses and persisted artifacts keep the raw
    ref.  A ref already carrying no location is returned unchanged.

    Returns ``None`` rather than ``{}`` when nothing survives the projection: a dict that
    carries none of these keys is not an artifact ref, and an empty dict would claim the
    caller was handed a reference while telling it nothing about where to look.
    """
    if not isinstance(ref, dict):
        return ref
    slim = {key: ref[key] for key in ("artifact_id", "schema_version",
                                      "workspace_relative_path") if key in ref}
    return slim or None


def plan_artifact_ref(ref: Any) -> Any:
    """Keep only the two values required by hash-bound plan replay."""
    if not isinstance(ref, dict):
        return ref
    result = {key: ref[key] for key in ("artifact_id", "schema_version") if key in ref}
    if _is_sha_ref(ref.get("sha256")):
        result["sha256"] = ref["sha256"]
    return result or None


def _closure_artifact_ref(closure: Any) -> dict[str, Any] | None:
    """Model-facing reference to the workspace's ``input_closure.json``.

    The manifest records the closure as a bare bookkeeping entry -- a relative ``path`` plus
    the schematic/board/handoff absolute paths and hashes -- not as an artifact ref, so it has
    no ``artifact_id`` to alias and none of the hashes belong in a model response.  Build the
    reference from the one field that is model-facing: where the file sits in the workspace.
    """
    if not isinstance(closure, dict) or not isinstance(closure.get("path"), str):
        return None
    name = closure["path"]
    return {"artifact_id": f"artifact:{Path(name).name}", "workspace_relative_path": name}


def _numeric_mapping(value: Any) -> dict[str, float | int]:
    if not isinstance(value, dict):
        return {}
    return {str(key): child for key, child in value.items()
            if isinstance(child, (int, float)) and not isinstance(child, bool)}


def _placement_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    """A layout plan's conversational evidence: what it moves, how it was legalized, what it
    defers.  Read from the plan and its acceptance report as the planner wrote them."""
    plan = payload.get("plan") or {}
    candidate = plan.get("candidate") or {}
    acceptance = payload.get("placement_acceptance_report") or {}
    legalization = candidate.get("legalization") or {}
    parameters = (candidate.get("algorithm") or {}).get("parameters") or {}
    counts = {key: value for key, value in {
        "operations": len(plan.get("operations") or []),
        "footprint_moves": payload.get("footprint_move_count"),
        "footprint_rotations": payload.get("footprint_rotation_count"),
        "constraints": parameters.get("placement_constraint_count"),
    }.items() if isinstance(value, int) and not isinstance(value, bool)}
    gate = {key: value for key, value in {
        "status": plan.get("status"), "placement": legalization.get("status"),
        "drc": acceptance.get("drc_gate"), "accepted": acceptance.get("accepted"),
    }.items() if value is not None}
    warnings = [str(payload["reason"])] if payload.get("reason") else []
    if payload.get("preboard") or acceptance.get("containment_mode") == "deferred_until_board_outline":
        warnings.append("board_containment_deferred")
    if acceptance.get("drc_gate") == "deferred":
        warnings.append("drc_deferred")
    deferred = acceptance.get("deferred_checks")
    if isinstance(deferred, list) and deferred:
        warnings.append(f"deferred_checks:{len(deferred)}")
    timing = _numeric_mapping(plan.get("profiling"))
    if isinstance(payload.get("operation_elapsed_ms"), (int, float)):
        timing["operation_elapsed_ms"] = payload["operation_elapsed_ms"]
    return {"schema_version": "placement_receipt.v2", "counts": counts, "timing_ms": timing,
            "gate": gate, "warnings": list(dict.fromkeys(warnings))}


def _constraint_kind_counts(constraints: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in constraints if isinstance(constraints, list) else []:
        if isinstance(item, dict):
            name = str(item.get("kind") or item.get("relation") or "unknown")
            counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


def pcb_workspace_creation_response(payload: dict[str, Any],
                                    response_profile: LargeResponseProfile) -> dict[str, Any]:
    """Return workspace-entry receipts instead of inlining artifacts the workspace already holds.

    Creating a workspace writes ``placement-constraints.json`` and ``input_closure.json`` to disk
    and records their hashes in the manifest.  Echoing both back in full costs several thousand
    tokens to restate what a hash-bound artifact reference already locates exactly, so the compact
    profile returns the references, the counts and the blocking scope names.
    """
    validate_large_response_options(response_profile, True)
    if response_profile == "full" or not payload.get("success"):
        # A blocked entry is the one case where the detail *is* the answer: the caller has to see
        # which constraint or coverage item stopped it before it can do anything else.
        return {**payload, "response_profile": response_profile}
    constraints = payload.get("placement_constraints")
    constraints = constraints if isinstance(constraints, dict) else {}
    closure = payload.get("input_closure") if isinstance(payload.get("input_closure"), dict) else {}
    manifest = payload.get("manifest") if isinstance(payload.get("manifest"), dict) else {}
    result: dict[str, Any] = {
        "success": True, "state": payload.get("state"), "workspace": payload.get("workspace"),
        "response_profile": response_profile,
        "entry_kind": closure.get("entry_kind"),
        "semantic_status": closure.get("semantic_status"),
        "boards": {key: manifest[key] for key in ("candidate_board", "active_board")
                   if key in manifest},
        "candidate_project": _candidate_project_receipt(manifest),
        "placement_constraints": {
            "constraint_count": len(constraints.get("constraints") or []),
            "constraint_kind_counts": _constraint_kind_counts(constraints.get("constraints")),
            "constraints_source": constraints.get("constraints_source"),
            "semantic_item_count": constraints.get("semantic_item_count"),
            "diagnostic_count": len(constraints.get("diagnostics") or []),
            "critical_diagnostic_count": len(constraints.get("critical_diagnostics") or []),
            "artifact": slim_artifact_ref(constraints.get("constraints_artifact_ref")),
        },
        "input_closure": {
            "artifact": _closure_artifact_ref(manifest.get("input_closure")),
            "allowed_scopes": closure.get("allowed_scopes"),
            "degraded_scopes": closure.get("degraded_scopes"),
            "blocked_scopes": closure.get("blocked_scopes"),
            "unresolved_semantic_item_count": len(closure.get("unresolved_semantic_items") or []),
        },
    }
    if response_profile == "summary":
        result["placement_constraints"]["diagnostics"] = constraints.get("diagnostics")
        result["input_closure"]["unresolved_semantic_items"] = \
            closure.get("unresolved_semantic_items")
    return result


#: Bounds the diagnostic lists the compact profile still carries inline.
_ROUTE_PLAN_MAX_ITEMS = 32


def _blocker_compact(blocker: Any) -> Any:
    """The named-blocker contract: the object's identity and kind.

    The full blocker carries ``net``/``layer`` that re-state the connection context; the compact
    view keeps what a repair decision actually reads.
    """
    if not isinstance(blocker, dict):
        return blocker
    return {key: blocker[key] for key in ("object_id", "kind", "reference") if key in blocker}


def _finding_blocker_compact(finding: Any) -> Any:
    """An open connection's blocker (``{kind: violation, against: object}``) in the named form."""
    if not isinstance(finding, dict) or not isinstance(finding.get("against"), dict):
        return finding
    return {**_blocker_compact(finding["against"]), "violation": finding.get("kind")}


_PIN_FIELD_KEYS = ("pad_id", "reference", "pitch_mm", "pad_width_mm", "clearance_mm",
                   "nominal_width_mm", "fitting_width_mm", "clearance_for_nominal_mm")
_ENCLOSURE_KEYS = ("enclosed_pad", "enclosed_pad_net", "enclosing_net")


def failure_detail_compact(connection: Any) -> dict[str, Any]:
    """The decision fields of an ``enclosure`` / ``pin_field_width`` failure, bounded.

    Enclosure: the sealed pad, its net and the net that sealed it.  Pin field: the widest
    fitting escape and the clearance at which the nominal width would fit (the tightest
    over the field), plus the first few ``pin_field`` rows.  Raw pad ids and net codes are
    left for the response pass to alias/name.
    """
    if not isinstance(connection, dict):
        return {}
    kind = connection.get("failure_kind")
    detail: dict[str, Any] = {}
    if kind == "enclosure":
        detail = {key: connection[key] for key in _ENCLOSURE_KEYS
                  if connection.get(key) is not None}
    elif kind == "pin_field_width" and isinstance(connection.get("pin_field"), list):
        rows = [item for item in connection["pin_field"] if isinstance(item, dict)]
        for key in ("fitting_width_mm", "clearance_for_nominal_mm"):
            values = [float(item[key]) for item in rows if isinstance(item.get(key), (int, float))]
            if values:
                detail[key] = min(values)
        detail["pin_field"] = [{key: item[key] for key in _PIN_FIELD_KEYS if key in item}
                               for item in rows[:4]]
        detail["pin_field_count"] = len(rows)
    return detail


def _connection_compact(connection: Any) -> Any:
    """Project one unrouted connection to the rule-1 contract, bounded.

    Keeps human scalars (net, status, ``failure_kind``) and omits opaque native pad IDs.  The
    blockers on the straight line between the pads are bounded to the named-blocker form so a
    pad-soup failure does not re-inline every blocker at full width; the full blockers and the raw
    ``failure_evidence`` stay in the plan artifact.
    """
    if not isinstance(connection, dict):
        return connection
    compact: dict[str, Any] = {}
    for key, value in connection.items():
        if not (isinstance(value, (str, int, float, bool)) or value is None):
            continue
        # A bound plan is replayed from its artifact; raw pad UUIDs here are neither
        # actionable nor human-readable. Keep a semantic alias when the router supplied
        # one (for example J1.B5), otherwise omit the field from the model envelope.
        if (key in {"start_pad_id", "end_pad_id", "root_pad_id"}
                and isinstance(value, str) and value.startswith("pad:")):
            continue
        compact[key] = value
    evidence = connection.get("failure_evidence")
    blockers = evidence.get("blockers") if isinstance(evidence, dict) else None
    if isinstance(blockers, list) and blockers:
        compact["blockers"] = [_finding_blocker_compact(item) for item in blockers[:8]]
        compact["blocker_count"] = len(blockers)
    compact.update(failure_detail_compact(connection))
    return compact


def _escape_deficit_analysis_compact(value: Any) -> list[dict[str, Any]] | None:
    """Project the classified ``pad_escape_deficit_analysis`` to its decision fields.

    Each entry keeps the scalars plus the classification and the named neighbor
    blockers; the per-direction ``directions`` array stays in the plan artifact.
    """
    if not isinstance(value, list):
        return None
    compact = [
        {key: item.get(key) for key in
         ("pad_id", "reference", "pad_number", "demand", "capacity", "deficit",
          "classification", "pin_pitch_mm", "blocker_references")}
        for item in value if isinstance(item, dict)
    ]
    return compact or None


def _route_layout_feedback(value: Any) -> dict[str, Any] | None:
    """The coarse plan's layout feedback: its verdict scalars, its lists behind counts."""
    if not isinstance(value, dict):
        return None
    summary: dict[str, Any] = {
        key: value[key] for key in (
            "schema_version", "required", "reason", "failure_kind", "placement_variable",
            "feedback_resource_count",
        ) if key in value
    }
    for key in ("pad_escape_deficits", "channel_overflow", "blocking_clusters",
                "unreached_connections"):
        items = value.get(key)
        if isinstance(items, list):
            summary[f"{key}_count"] = len(items)
    return summary


def _failure_evidence_compact(value: Any) -> dict[str, Any] | None:
    """Keep bounded, actionable failure evidence in a plan envelope.

    Failure evidence is often the only explanation for a geometry-shaped
    rejection.  Preserve scalar context and named blocker lists, while leaving
    the complete provider transcript in the hash-bound artifact.
    """
    if not isinstance(value, dict):
        return None
    compact: dict[str, Any] = {}
    for key, child in value.items():
        if isinstance(child, (str, int, float, bool)):
            compact[key] = child
        elif key == "blocking_objects" and isinstance(child, list):  # a pair body's failure
            compact[key] = [_blocker_compact(item) for item in child[:8]]
            compact[f"{key}_count"] = len(child)
    return compact or None


_UNROUTED_SOURCE_KEYS = ("unrouted_connections", "routes")


def canonical_plan_unrouted_connections(
        payload: dict[str, Any], pad_nets: dict[str, Any] | None = None,
) -> list[dict[str, Any]] | None:
    """The one open-connection list of a plan: the top-level list merged with the per-net
    ``routes[].unrouted_connections``, as the apply merges them (``plan_unrouted_connections``),
    so ``unrouted_connections`` is canonical on both sides.  ``None`` for a payload with none of
    those keys (a coarse plan), so it gains no empty list.
    """
    if not any(isinstance(payload.get(key), list) for key in _UNROUTED_SOURCE_KEYS):
        return None
    return plan_unrouted_connections(payload, pad_nets)


def _plan_applicable(payload: dict[str, Any]) -> bool:
    """Whether applying this plan by ``plan_id`` could write copper.

    A successful plan can; so can a ``partial_ok`` partial that routed at least one
    connection.  Any other failed plan is evidence only and is refused on apply.
    """
    if payload.get("success") is True:
        return True
    gate = payload.get("completion_gate") if isinstance(payload.get("completion_gate"), dict) else {}
    additions = any(isinstance(op, dict) and op.get("op") in {"add_track", "add_via", "add_arc"}
                    for op in payload.get("operations") or [])
    return bool(gate.get("partial_ok")) and additions and \
        int(gate.get("routed_connection_count") or 0) > 0


def _route_plan_compact(payload: dict[str, Any], *,
                        include_operations: bool = True) -> dict[str, Any]:
    """Project a routing *plan* to its verdict, its repair evidence and, optionally, its operations."""
    result: dict[str, Any] = {
        key: payload[key] for key in (
            "success", "status", "failure_kind", "failure_reason", "failure_signature",
            "remedy", "classification", "planner", "partial",
            "guidance_usable", "iterations", "net", "layer",
            "topology_kind",
        ) if key in payload and isinstance(payload[key], (str, int, float, bool, type(None)))
    }
    for source_key, output_key in (("start_pad_id", "start_ref"), ("end_pad_id", "end_ref")):
        value = payload.get(source_key)
        if isinstance(value, str) and value and not value.startswith("pad:"):
            result[output_key] = value
    # A plan's operations are its bulkiest field and, in the plan->apply flow, its most useless
    # one: the apply is bound to the stored plan by ``plan_id`` and replays the operations off
    # disk, and reconstructing them from a compact receipt is forbidden anyway.  So the compact
    # profile reports how many there are and leaves the geometry in ``plan_artifact``; a caller
    # that really has to read them asks for ``summary`` or turns ``artifact_backed`` off, which is
    # the one case where the response is the only copy.
    operations = payload.get("operations")
    if isinstance(operations, list):
        if include_operations:
            result["operations"] = operations
        elif operations:
            result["operations_omitted"] = True
    for key in ("ripup_operations", "layers", "limitations"):
        if isinstance(payload.get(key), list):
            result[key] = payload[key]
    if isinstance(payload.get("pad_ids"), list):
        result["pad_count"] = len(payload["pad_ids"])
    if isinstance(payload.get("metrics"), dict):
        result["metrics"] = payload["metrics"]

    counts = {
        "operations": len(operations) if isinstance(operations, list) else None,
        "ripup_operations": len(payload["ripup_operations"])
        if isinstance(payload.get("ripup_operations"), list) else None,
        "routes": len(payload["routes"]) if isinstance(payload.get("routes"), list) else None,
    }
    counts = {key: value for key, value in counts.items() if value is not None}
    if counts:
        result["counts"] = counts

    # The coarse plan's consumable outputs: the order the detailed router should follow, and the
    # size of the corridor set and overflow map it can fetch from the artifact.
    order = payload.get("detailed_route_order")
    if isinstance(order, list):
        result["detailed_route_order"] = order[:_ROUTE_PLAN_MAX_ITEMS]
        result["detailed_route_order_count"] = len(order)
    for key in ("nets", "congestion_hotspots"):
        if isinstance(payload.get(key), list):
            result[f"{key}_count"] = len(payload[key])
    if isinstance(payload.get("overflow_resource_feedback"), dict):
        result["overflow_resource_feedback_count"] = len(payload["overflow_resource_feedback"])

    if isinstance(payload.get("routed_connections"), list):
        # A routed pair is already represented by the count and the persisted plan
        # artifact.  Repeating its native pad IDs here only adds opaque tokens.
        result["routed_connections_count"] = len(payload["routed_connections"])
    unrouted = canonical_plan_unrouted_connections(payload)
    if unrouted is not None:
        result["unrouted_connections"] = [_connection_compact(item)
                                          for item in unrouted[:_ROUTE_PLAN_MAX_ITEMS]]
        result["unrouted_connection_count"] = len(unrouted)
        result["unrouted_connections_truncated"] = len(unrouted) > _ROUTE_PLAN_MAX_ITEMS
    failure_evidence = _failure_evidence_compact(payload.get("failure_evidence"))
    if failure_evidence:
        result["failure_evidence"] = failure_evidence

    layout_feedback = _route_layout_feedback(payload.get("layout_feedback"))
    if layout_feedback:
        result["layout_feedback"] = layout_feedback
    analysis = _escape_deficit_analysis_compact(payload.get("pad_escape_deficit_analysis"))
    if analysis:
        result["pad_escape_deficit_analysis"] = analysis
        result["pad_escape_deficit_count"] = len(payload["pad_escape_deficit_analysis"])
    routing_scope = payload.get("routing_scope")
    if isinstance(routing_scope, dict):
        # Scope is the small, actionable complement to the hash-bound plan artifact: it tells
        # the caller whether a successful ordinary solve still has plane/special stages pending.
        result["routing_scope"] = {
            key: routing_scope[key] for key in (
                "schema_version", "board_net_count", "selected_net_count", "deferred_net_count",
                "selected_class_counts", "deferred_class_counts", "completion_note",
            ) if key in routing_scope
        }
        for key in ("selected_non_ordinary_nets", "deferred_nets"):
            items = routing_scope.get(key)
            if isinstance(items, list):
                result["routing_scope"][key] = items[:_ROUTE_PLAN_MAX_ITEMS]
                result["routing_scope"][f"{key}_truncated"] = len(items) > _ROUTE_PLAN_MAX_ITEMS
    context = payload.get("context")
    if isinstance(context, dict):
        # ``board_hash`` and any sibling integrity ref are backend binding tokens, not
        # decision facts; they stay out of the envelope (the shaping pass drops them too).
        result["context"] = {key: value for key, value in context.items()
                             if isinstance(value, (str, int, float, bool))
                             and not _is_sha_ref(value)}
    return result


#: What ``routed_connections`` actually means, stated in the response instead of only in a skill
#: document.  The planner lists a connection there when its own search produced geometry for it;
#: that is not the same claim as "these two pads are electrically joined on the saved board".
#: Measured on the project test board, an EN bridge appeared in ``routed_connections`` while the
#: apply receipt reported ``connected: false`` for it, so a caller counting open connections off
#: the plan undercounted by one.  The name cannot change without breaking every existing reader,
#: so the correction ships as a sibling field rather than a rename: it costs consumers nothing,
#: and it is visible in the same object they are already reading.
_PLAN_CONNECTIVITY_NOTE = {
    "connectivity_verified": False,
    "connectivity_evidence": (
        "routed_connections is planner geometry, not connectivity. Read the apply receipt's "
        "per_net/per_net_connections or the connectivity artifact's pad_checks "
        "(check_pcb_target_pad_connectivity) for the electrical verdict."
    ),
}


def _with_plan_connectivity_note(result: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Mark a plan that lists routed connections as unverified for connectivity."""
    if isinstance(payload.get("routed_connections"), list):
        result.update(_PLAN_CONNECTIVITY_NOTE)
    return result


def pcb_route_plan_response(
    payload: dict[str, Any], location: str | Path, response_profile: LargeResponseProfile,
    artifact_backed: bool, *, kind: str = "pcb-route-plan",
) -> dict[str, Any]:
    """Return a bounded routing-plan envelope while the complete plan stays on disk.

    A negotiated plan carries its whole negotiation trace, every candidate route's point list and
    the coarse planner's per-net corridors.  That is the evidence a failure analysis needs and it
    is also two orders of magnitude larger than the verdict, so the compact profile returns the
    verdict and the repair-path evidence, and leaves the rest addressable through ``plan_artifact``.

    That includes the plan's own ``operations``: an artifact-backed plan is applied by ``plan_id``,
    which replays the stored operations, so inlining a hundred track segments in the response only
    to have the apply ignore them is pure weight.  ``counts.operations`` and ``operations_omitted``
    say they exist; ``summary`` returns them inline for a caller that has to apply them by hand,
    and an unbacked plan (``artifact_backed=False``) always keeps them because the response is then
    the only copy.
    """
    validate_large_response_options(response_profile, artifact_backed)
    if not isinstance(payload, dict) or payload.get("success") is None:
        # An error envelope from _error() has no plan to project.
        return payload
    resolved = Path(location).expanduser().resolve()
    root = resolved.parent if resolved.is_file() or resolved.suffix == ".kicad_pcb" else resolved
    artifact = persist_json_artifact(root, kind, payload) if artifact_backed else None
    if response_profile == "full":
        result = {**payload, "response_profile": "full", "artifact_backed": artifact_backed}
        if artifact:
            result["plan_artifact"] = artifact
        return _with_plan_connectivity_note(result, payload)
    result = _route_plan_compact(
        payload, include_operations=response_profile == "summary" or not artifact_backed,
    )
    if response_profile == "summary":
        for key in ("detailed_route_order", "congestion_hotspots"):
            items = payload.get(key)
            if isinstance(items, list):
                result[key] = items[:_ROUTE_PLAN_MAX_ITEMS]
        feedback = payload.get("layout_feedback")
        for key in ("channel_overflow", "blocking_clusters"):
            if isinstance(feedback, dict) and isinstance(feedback.get(key), list):
                result.setdefault("layout_feedback", {})[key] = \
                    feedback[key][:_ROUTE_PLAN_MAX_ITEMS]
    result["response_profile"] = response_profile
    result["artifact_backed"] = artifact_backed
    if artifact:
        # Keeps sha256: it is the next call's expected_plan_sha256 input, not a receipt.
        result["plan_artifact"] = plan_artifact_ref(artifact)
        if not _plan_applicable(payload) and isinstance(result["plan_artifact"], dict):
            # Evidence only: no replay hash, so no apply is advertised for a failed plan.
            result["plan_artifact"].pop("sha256", None)
            result["plan_artifact"]["applicable"] = False
    return _with_plan_connectivity_note(result, payload)


def layout_plan_response(payload: dict[str, Any], location: str | Path,
                         response_profile: LargeResponseProfile,
                         artifact_backed: bool) -> dict[str, Any]:
    """A placement plan as the model reads it: the plan identity, its legalization verdict and
    the acceptance report's check lists; the complete plan stays in the artifact."""
    validate_large_response_options(response_profile, artifact_backed)
    resolved = Path(location).expanduser().resolve()
    workspace = resolved.parent if resolved.is_file() or resolved.suffix == ".kicad_pcb" else resolved
    response_artifact = (persist_json_artifact(workspace, "pcb-layout-plan", payload)
                         if artifact_backed else None)
    if response_profile == "full":
        result = {**payload, "response_profile": "full", "artifact_backed": artifact_backed}
        if response_artifact:
            result["response_artifact"] = response_artifact
        return result
    result = {"success": bool(payload.get("success")), "response_profile": response_profile,
              "artifact_backed": artifact_backed,
              "placement_receipt": _placement_receipt(payload)}
    for key in ("status", "reason", "message", "plan_id", "candidate_id", "constraints_source",
                "clearance_mm", "clearance_source", "operation_id", "operation_status",
                "abort_reason"):
        if payload.get(key) is not None:
            result[key] = payload[key]
    validation = payload.get("placement_acceptance_report")
    if isinstance(validation, dict):
        result["validation"] = {key: validation[key] for key in (
            "validation_scope", "required_checks", "deferred_checks", "not_applicable_checks",
            "drc_gate") if key in validation}
    if response_artifact:
        result["response_artifact"] = slim_artifact_ref(response_artifact)
    return result


# --- post-fill analysis ------------------------------------------------------

_POSTFILL_GAP_ROW_LIMIT = 32


def _postfill_return_path_rollup(rows: list[Any]) -> list[dict[str, Any]]:
    """One return-path row per signal net instead of one per sampled track segment."""
    by_net: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("net_name") or "")
        entry = by_net.setdefault(name, {
            "net_name": name, "track_count": 0, "sample_count": 0,
            "uncovered_sample_count": 0, "maximum_reference_distance_mm": None,
            "return_path_continuous": True,
        })
        entry["track_count"] += 1
        entry["sample_count"] += int(row.get("sample_count") or 0)
        entry["uncovered_sample_count"] += int(row.get("uncovered_sample_count") or 0)
        distance = row.get("maximum_reference_distance_mm")
        if distance is None and int(row.get("sample_count") or 0):
            # No reference copper on any other layer at all: never "continuous".
            entry["reference_missing"] = True
        elif distance is not None:
            current = entry["maximum_reference_distance_mm"]
            entry["maximum_reference_distance_mm"] = (
                distance if current is None else max(current, distance))
        if not row.get("return_path_continuous", True):
            entry["return_path_continuous"] = False
    return [by_net[name] for name in sorted(by_net)]


def postfill_response(payload: dict[str, Any], response_profile: str = "compact"
                      ) -> dict[str, Any]:
    """Project an ``analyze_pcb_postfill`` result to the requested response profile.

    ``full`` is the raw analysis (every polygon with its downsampled outline, every
    sampled track row).  ``compact`` keeps the verdict: findings, one outline-free row
    per filled polygon and a per-net return-path rollup.  ``summary`` adds each
    polygon's centroid/bounds/contact counts and the discontinuous track rows, which is
    what aiming a stitching via or fixing one return gap needs.
    """
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    if response_profile == "full" or not payload.get("success"):
        return {**payload, "response_profile": response_profile} if payload.get("success") \
            else payload
    summary = response_profile == "summary"
    polygons = []
    for item in payload.get("polygons") or []:
        if not isinstance(item, dict):
            continue
        row = {
            "layer": item.get("layer"),
            "zone_alias": item.get("zone_alias") or item.get("zone_id"),
            "area_mm2": item.get("area_mm2"),
            "island": item.get("island"),
            "served_pad_count": item.get("served_pad_count"),
            "min_neck_mm": item.get("estimated_minimum_neck_mm"),
        }
        if item.get("neck_below_requirement"):
            row["neck_below_requirement"] = True
            row["min_neck_at_mm"] = item.get("minimum_neck_at_mm")
        if summary:
            for key in ("centroid_mm", "bounds_mm", "contact_counts"):
                if key in item:
                    row[key] = item[key]
        polygons.append(row)
    connectivity = payload.get("connectivity") if isinstance(payload.get("connectivity"), dict) else {}
    result: dict[str, Any] = {
        key: payload[key] for key in (
            "success", "validation", "schema_version", "reference_net", "filled_polygon_count",
            "findings", "island_rule", "artifact") if key in payload
    }
    result["connectivity"] = {key: connectivity[key] for key in (
        "reference_pad_count", "served_pad_count", "is_connectivity_measure",
        "connectivity_evidence_tool") if key in connectivity}
    result["polygons"] = polygons
    rows = payload.get("return_paths") or []
    result["return_paths_by_net"] = _postfill_return_path_rollup(rows)
    if summary:
        gaps = [row for row in rows if isinstance(row, dict)
                and not row.get("return_path_continuous", True)]
        gaps.sort(key=lambda row: -int(row.get("uncovered_sample_count") or 0))
        result["return_path_gaps"] = gaps[:_POSTFILL_GAP_ROW_LIMIT]
        result["return_path_gaps_truncated"] = len(gaps) > _POSTFILL_GAP_ROW_LIMIT
    result["response_profile"] = response_profile
    return result


# --- placement preview -------------------------------------------------------

_PREVIEW_CONNECTION_LIMIT = 10
_PREVIEW_COLLISION_KEYS = ("envelope_collisions", "keepout_collisions", "corridor_intrusions")


def _preview_party(value: Any) -> Any:
    if isinstance(value, dict):
        return value.get("reference") or value.get("footprint_id")
    return value


def _preview_collision(item: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {"kind": item.get("kind")}
    for key in ("first", "second", "footprint", "owner", "intruder"):
        if key in item:
            row[key] = _preview_party(item[key])
    for key in ("corridor_id", "blocking", "envelope_basis", "kicad_courtyard_overlap",
                "required_gap_mm", "exact_separation_mm", "shortfall_mm"):
        if key in item:
            row[key] = item[key]
    return row


def compact_pad_distance_row(item: dict[str, Any], *, positions: bool) -> dict[str, Any]:
    """One pad-distance report row in its compact form; ``positions`` adds the terminal xy."""
    row = {"rank": item["rank"], "net": item["net_name"],
           "from": f"{item['from']['reference']}.{item['from']['pad']}",
           "to": f"{item['to']['reference']}.{item['to']['pad']}",
           "mm": item["distance_mm"], "role": item["net_role"], "long": item["long"]}
    if not positions:
        return row
    row["from_xy"] = item["from"]["position_mm"]
    row["to_xy"] = item["to"]["position_mm"]
    for side in ("from", "to"):
        bridged = item[side]["bridged_pads"]
        if bridged:
            row[f"{side}_bridged"] = bridged
    return row


def placement_preview_response(payload: dict[str, Any], response_profile: str = "compact",
                               *, max_connections: int = _PREVIEW_CONNECTION_LIMIT
                               ) -> dict[str, Any]:
    """Project a ``preview_pcb_placement`` result to the requested response profile.

    ``full`` is the raw preview (every moved footprint's ``pads_before``/``pads_after``,
    the whole validation, every distance row).  ``compact`` keeps the verdict and gate,
    the collision pairs (references, envelope basis + shortfall), the fan-out seal summary, the distance
    summary plus the top ``max_connections`` rows in the ``report_pcb_pad_connection_
    distances`` compact form, and per moved footprint its reference and after pose --
    with the after pad positions only when the rotation changed (the sign self-check).
    ``summary`` adds the before pose, containment/constraint findings, silk-clearance findings,
    envelope diagnostics and ``by_net``.
    """
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    if not payload.get("success"):
        return payload
    if response_profile == "full":
        return {**payload, "response_profile": "full"}
    summary = response_profile == "summary"
    validation = payload.get("placement_validation") or {}
    collisions = [_preview_collision(item) for key in _PREVIEW_COLLISION_KEYS
                  for item in (validation.get(key) or []) if isinstance(item, dict)]
    result: dict[str, Any] = {
        key: payload[key] for key in ("success", "schema_version", "evaluated_on", "mutated",
                                      "verdict") if key in payload
    }
    result["gate"] = validation.get("gate")
    result["collisions"] = collisions
    if validation.get("fanout_sealed") is not None:
        result["fanout_sealed"] = validation["fanout_sealed"]
    if validation.get("corridors_reserved") is not None:
        result["corridors_reserved"] = validation["corridors_reserved"]
    if validation.get("pair_routability_findings"):
        result["pair_routability_findings"] = validation["pair_routability_findings"]
    if summary:
        for key in ("containment_failures", "hard_constraint_violations",
                    "escape_capacity_findings", "silk_clearance_findings",
                    "envelope_diagnostics"):
            if validation.get(key):
                result[key] = validation[key]
    distance = payload.get("distance_summary") or {}
    connections = [item for item in (distance.get("connections") or []) if isinstance(item, dict)]
    result["distance"] = {
        "summary": distance.get("summary"),
        **({"by_net": distance.get("by_net")} if summary else {}),
        "connection_fields": ["rank", "net", "from", "to", "mm", "role", "long"],
        "connections": [compact_pad_distance_row(item, positions=False)
                        for item in connections[:max_connections]],
        "connections_truncated": bool(distance.get("truncated")) or len(connections) > max_connections,
    }
    moved = []
    for item in payload.get("moved_footprints") or []:
        if not isinstance(item, dict):
            continue
        before, after = item.get("before") or {}, item.get("after") or {}
        row: dict[str, Any] = {"reference": item.get("reference"), "after": after}
        if summary:
            row["before"] = before
        if before.get("rotation_deg") != after.get("rotation_deg"):
            row["pads_after"] = [
                {"pad": pad.get("pad"), "position_mm": pad.get("position_mm")}
                for pad in item.get("pads_after") or [] if isinstance(pad, dict)
            ]
        moved.append(row)
    result["moved_footprints"] = moved
    result["response_profile"] = response_profile
    return result
