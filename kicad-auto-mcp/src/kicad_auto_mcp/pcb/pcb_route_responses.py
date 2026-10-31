"""Project route and mutation payloads into stable model-facing receipts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_design_rules import project_min_clearance
from .pcb_pad_aliases import (
    build_pcb_object_alias_registry,
    is_canonical_object_id,
    pcb_object_alias_for_object_id,
    pcb_object_alias_for_value,
)
from .pcb_workspace_helpers import workspace_candidate_board
from .response_profiles import (
    LargeResponseProfile, canonical_plan_unrouted_connections, pcb_mutation_response,
    pcb_route_plan_response, persist_json_artifact, slim_artifact_ref,
)
from ..core.hash_utils import SHA256_PATTERN, file_sha256


_DROP = object()


def _is_sha256_ref(value: str) -> bool:
    """Board hashes, plan/artifact ``ref`` values and ``board_hash`` fields are backend
    binding tokens the model never decides anything from, so the shaping pass drops
    them rather than echoing them into the envelope."""
    return bool(SHA256_PATTERN.fullmatch(value))


def _shape_route_scalar(value: Any, registry: dict[str, Any]) -> Any:
    """Rewrite one scalar leaf: raw ids to aliases, sha refs dropped, everything else kept.

    A leaf that is a canonical ``kind:<uuid>`` object id or a bare kicad uuid on the
    board becomes its human alias (``U1.3``, ``track:...``, ``via:...``) via
    :func:`pcb_object_alias_for_value`.  A stale canonical id (``pad:<uuid>`` not on
    the board, ``net:0``) or a ``sha256:``/bare-hex ref is dropped.  Everything else
    -- references (``U1``), net/layer names (``GND``, ``F.Cu``) and the compact
    aliases this pass itself emits (``net:SIG``, ``track:SIG:F.Cu:...``) -- passes
    through untouched.  The ``is_canonical_object_id`` gate is deliberately first so an
    already-emitted multi-colon compact id is never mistaken for a raw id, and an
    ``artifact:`` ref id is never treated as a board object id.
    """
    if isinstance(value, str):
        if _is_sha256_ref(value):
            return _DROP
        if is_canonical_object_id(value):
            alias = pcb_object_alias_for_value(registry, value)
            if alias:
                return alias
            # A value that is already a human alias (net:SIG, board_edge:1) survives;
            # a stale canonical id drops rather than leaking.
            if value in registry.get("by_alias", {}):
                return value
            return _DROP
    return value


def _shape_route_value(value: Any, registry: dict[str, Any]) -> Any:
    """Recursively rewrite one routing-response value to the model-facing alias view.

    A dict carrying ``object_id`` (a canonical ``kind:<uuid>``) and/or ``kicad_uuid``
    emits ``alias`` (via :func:`pcb_object_alias_for_object_id`) and drops the raw
    id, mirroring :func:`_shape_intersecting_object`.  Every scalar leaf goes through
    :func:`_shape_route_scalar`, so a raw id in *any* field (``start_pad_id``,
    ``pad_ids``, ``moved_footprint_ids``, ``affected_net_pad_groups``, a ``net:<code>``)
    is aliased at any nesting depth and a sha256 ref is dropped.  Values not on the board (a candidate-track ``segment:cand-N``, a
    foreign-net id) drop the raw id rather than leak it, keeping the other human
    facts; dropped leaves use :data:`_DROP` so they vanish, never surface as null.
    """
    if isinstance(value, list):
        items = [_shape_route_value(item, registry) for item in value]
        return [item for item in items if item is not _DROP]
    if not isinstance(value, dict):
        return _shape_route_scalar(value, registry)
    shaped: dict[str, Any] = {}
    for key, child in value.items():
        if key == "object_id":
            alias = pcb_object_alias_for_object_id(registry, child)
            if alias:
                shaped["alias"] = alias
            continue
        if key == "kicad_uuid":
            continue
        if key == "plan_artifact" and isinstance(child, dict):
            # The one sha256 this pass must not drop: ``plan_artifact.sha256`` is the
            # apply's required ``expected_plan_sha256`` input, not a receipt token.  See
            # ``response_profiles._plan_artifact_ref``.  Shape the rest of the ref
            # normally, then restore the hash.
            shaped_child = _shape_route_value(child, registry)
            if isinstance(shaped_child, dict) and isinstance(child.get("sha256"), str):
                shaped_child["sha256"] = child["sha256"]
            shaped[key] = shaped_child
            continue
        shaped_value = _shape_route_value(child, registry)
        if shaped_value is not _DROP:
            shaped[key] = shaped_value
    return shaped


def shape_route_response_object_ids(board: Path, response: dict[str, Any],
                                    registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Rewrite every model-facing raw object id in a routing plan/apply response to its compact alias.

    Mirrors :func:`_shape_intersecting_object` at the routing-response level: a dict
    carrying ``object_id`` (a canonical ``kind:<uuid>``) and/or ``kicad_uuid`` emits
    ``alias`` and drops the raw id, and id lists (``moved_footprint_ids``,
    ``affected_net_pad_groups``) become lists of compact aliases.  The walk is recursive,
    so a field appearing at any nesting depth (connection blockers, a pair's
    ``blocking_objects``, inline plan/apply ``operations[].target``) is covered.  Only the
    inline model-facing envelope is rewritten -- persisted plan artifacts and ``patch-*.json`` files are never
    touched, so a ``plan_id``-bound apply still replays the byte-identical raw
    operations.  ``registry`` may be supplied to avoid a board re-read.
    """
    if not isinstance(response, dict):
        return response
    if registry is None:
        registry = build_pcb_object_alias_registry(read_pcb_graph(board))
    return _shape_route_value(response, registry)


_FAILURE_NET_KEYS = frozenset({"enclosed_pad_net", "enclosing_net"})


def _with_failure_context(result: Any, board: Path, graph: dict[str, Any]) -> Any:
    """Name the net codes an enclosure carries and hint the pin-field clearance lever.

    ``enclosed_pad_net``/``enclosing_net`` arrive as net codes; they become net names.  A
    ``pin_field_width`` row whose ``clearance_for_nominal_mm`` is at or above the project fab
    floor gets a ``hint`` naming ``add_local_clearance_rule`` for that footprint.
    """
    names = {int(net.get("code") or 0): str(net.get("name") or "")
             for net in (graph.get("objects") or {}).get("nets") or []}

    def visit(value: Any) -> Any:
        if isinstance(value, list):
            return [visit(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {key: (names.get(child, child) if key in _FAILURE_NET_KEYS
                      and isinstance(child, int) and not isinstance(child, bool)
                      else visit(child)) for key, child in value.items()}

    result = visit(result)
    rows = result.get("unrouted_connections") if isinstance(result, dict) else None
    if isinstance(rows, list):
        floor = None
        for row in rows:
            if not isinstance(row, dict) or row.get("failure_kind") != "pin_field_width":
                continue
            clearance = row.get("clearance_for_nominal_mm")
            field = row.get("pin_field") or []
            reference = next((item.get("reference") for item in field
                              if isinstance(item, dict) and item.get("reference")), None)
            if not isinstance(clearance, (int, float)) or not reference:
                continue
            if floor is None:
                floor = project_min_clearance(board) or 0.0
            if floor > 0 and clearance + 1e-9 >= floor:
                row["hint"] = (f"apply_pcb_workspace_patch add_local_clearance_rule "
                               f"{{footprint: {reference}, clearance_mm: {clearance:g}}} lets the "
                               "nominal width escape")
    return result


def _board_for_response(location: str | Path) -> Path:
    """The board whose objects a response envelope names: the file for a board, else the workspace candidate."""
    resolved = Path(location).expanduser().resolve()
    if resolved.is_file() or resolved.suffix == ".kicad_pcb":
        return resolved
    return workspace_candidate_board(str(resolved))


def routing_plan_response(board: Path, payload: dict[str, Any],
                           response_profile: LargeResponseProfile,
                           artifact_backed: bool, *, kind: str) -> dict[str, Any]:
    """``pcb_route_plan_response`` followed by the alias shaping pass.

    The raw plan is persisted first (artifact stays byte-identical); only the
    inline model-facing envelope is aliased.  ``full`` is the explicit raw escape
    hatch and is returned untouched.
    """
    result = pcb_route_plan_response(payload, board, response_profile, artifact_backed, kind=kind)
    if response_profile != "full" and isinstance(result, dict):
        # ``pcb_route_plan_response`` deliberately omits opaque pad IDs from the compact
        # connection summary.  Put them back only in this private, pre-shaping copy so the
        # board-aware alias pass can turn them into ``J1.1``-style selectors; they never reach
        # the returned envelope as ``pad:<uuid>`` values.
        for key in ("start_pad_id", "end_pad_id", "root_pad_id"):
            if key not in result and key in payload:
                result[key] = payload[key]
        graph = read_pcb_graph(board)
        compact_connections = result.get("unrouted_connections")
        if isinstance(compact_connections, list):
            # The same canonical merge the compact list was built from, with net names
            # filled from the board, so every entry reads ``J2.5``/``net_name``.
            pad_nets = {str(pad.get("object_id")): pad.get("net_name")
                        for pad in (graph.get("objects") or {}).get("pads") or []
                        if isinstance(pad, dict)}
            raw_connections = canonical_plan_unrouted_connections(payload, pad_nets) or []
            for compact, raw in zip(compact_connections, raw_connections):
                if not isinstance(compact, dict) or not isinstance(raw, dict):
                    continue
                for key in ("start_pad_id", "end_pad_id", "root_pad_id", "net_name"):
                    if key not in compact and raw.get(key):
                        compact[key] = raw[key]
        result = _with_failure_context(result, board, graph)
        result = shape_route_response_object_ids(
            board, result, build_pcb_object_alias_registry(graph))
    return result


def routing_mutation_response(location: str | Path, payload: dict[str, Any],
                               response_profile: LargeResponseProfile,
                               artifact_backed: bool, *, kind: str) -> dict[str, Any]:
    """``pcb_mutation_response`` followed by the alias shaping pass.

    The full payload is persisted first (artifact stays byte-identical); only the
    inline model-facing envelope is aliased.  ``full`` is the explicit raw escape
    hatch and is returned untouched.
    """
    result = pcb_mutation_response(payload, location, response_profile, artifact_backed, kind=kind)
    if response_profile != "full" and isinstance(result, dict):
        board = _board_for_response(location)
        graph = read_pcb_graph(board)
        result = _with_failure_context(result, board, graph)
        result = shape_route_response_object_ids(
            board, result, build_pcb_object_alias_registry(graph))
    return result


def evaluator_response(board: Path, payload: dict[str, Any],
                        response_profile: LargeResponseProfile,
                        artifact_backed: bool, *, kind: str) -> dict[str, Any]:
    """Return a bounded evaluator envelope while keeping the complete report addressable."""
    candidate_hash = str((payload.get("source") or {}).get("sha256") or "")
    if not candidate_hash:
        candidate_hash = file_sha256(board)
    persisted = dict(payload)
    persisted["candidate_hash"] = candidate_hash
    artifact = persist_json_artifact(board.parent, kind, persisted) if artifact_backed else None
    if response_profile == "full":
        result = dict(payload)
        result.update({"candidate_hash": candidate_hash, "response_profile": response_profile,
                       "artifact_backed": artifact_backed})
    elif kind == "pcb-differential-pair-evaluation":
        metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
        pair_limit = 8 if response_profile == "compact" else 24
        finding_limit = 3 if response_profile == "compact" else 8
        pairs = []
        for pair in (payload.get("pairs") or [])[:pair_limit]:
            if not isinstance(pair, dict):
                continue
            geometry = pair.get("geometry") if isinstance(pair.get("geometry"), dict) else {}
            routed = geometry.get("routed") if isinstance(geometry.get("routed"), dict) else {}
            symmetry = geometry.get("symmetry") if isinstance(geometry.get("symmetry"), dict) else {}
            pairs.append({
                "pair_id": pair.get("pair_id"),
                "status": pair.get("status"),
                "identification_tier": (pair.get("identification") or {}).get("tier"),
                "lengths": {
                    "positive": routed.get("positive_length_mm"),
                    "negative": routed.get("negative_length_mm"),
                },
                "length_skew": geometry.get("length_mismatch_mm"),
                "via_counts": {
                    "positive": symmetry.get("positive_via_count"),
                    "negative": symmetry.get("negative_via_count"),
                },
                "coupled_length": geometry.get("coupled_length_mm"),
                "uncoupled_length": geometry.get("uncoupled_length_mm"),
                "longest_uncoupled_span": geometry.get("longest_uncoupled_span_mm"),
                "top_findings": list(pair.get("findings") or [])[:finding_limit],
            })
        identification = (payload.get("identification")
                          if isinstance(payload.get("identification"), dict) else {})
        result = {
            "success": payload.get("success", True),
            "schema_version": payload.get("schema_version"),
            "response_profile": response_profile,
            "candidate_hash": candidate_hash,
            "status": "blocked" if int(metrics.get("blocking_finding_count") or 0) else "review",
            "pair_count": int(metrics.get("pair_count") or 0),
            "blocking_finding_count": int(metrics.get("blocking_finding_count") or 0),
            "pairs": pairs,
            "pairs_truncated": len(payload.get("pairs") or []) > pair_limit,
            # A zero-pair result is not actionable without this bounded near-miss
            # evidence, so it belongs in the compact decision envelope.
            "near_miss_suffix_pairs": list(identification.get("near_miss_suffix_pairs") or [])[:8],
            "near_miss_hint": identification.get("near_miss_hint"),
            "artifact_backed": artifact_backed,
        }
    else:
        counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
        metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
        findings = payload.get("violations") if isinstance(payload.get("violations"), list) else payload.get("findings")
        result = {
            "success": payload.get("success", True),
            "schema_version": payload.get("schema_version"),
            "response_profile": response_profile,
            "candidate_hash": candidate_hash,
            "summary": {
                "status": payload.get("status") or payload.get("gate_status") or
                          ("pass" if payload.get("success", True) else "blocked"),
                "counts": counts,
                "metrics": metrics,
                "finding_count": len(findings) if isinstance(findings, list) else None,
                "pair_count": metrics.get("pair_count", counts.get("pair_count")),
            },
            "artifact_backed": artifact_backed,
        }
    wraps = payload.get("footprint_wraps")
    if response_profile != "full" and isinstance(wraps, dict):
        # The wrap block asks for an agent decision, so a compact envelope keeps its summary.
        result["footprint_wraps"] = {
            "wrap_count": wraps.get("wrap_count"),
            "requires_agent_decision": wraps.get("requires_agent_decision"),
            "wraps": [{key: item.get(key) for key in (
                "reference", "net_name", "coverage", "normal_span_deg", "region_mm",
                "suggested_levers")} for item in (wraps.get("wraps") or [])[:5]],
            **({"error": wraps["error"]} if wraps.get("error") else {}),
        }
    if artifact and kind == "pcb-differential-pair-evaluation" and response_profile != "full":
        result["artifact_ref"] = slim_artifact_ref(artifact)
    elif artifact:
        result["artifact"] = {key: artifact[key] for key in (
            "artifact_id", "schema_version", "workspace_relative_path", "sha256",
            "canonical_sha256", "file_sha256") if key in artifact}
        result.update({key: artifact[key] for key in (
            "artifact_id", "canonical_sha256", "file_sha256") if key in artifact})
    return result
