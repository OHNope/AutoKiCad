from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from .. import __version__
from . import toolsets
from ..core.build_identity import capture_build
from ..sch.connectivity import CONTRACT_SCHEMA_VERSION
from ..core.errors import as_typed
from ..core.models import WriteResult
from ..core.hash_utils import canonical_json_bytes, digest_hex, sha256_ref
from .mcp_runtime import mcp
from .projection import error_envelope
from .write_plans import plan_error_result
from ..core.fileio import json_text, write_bytes_atomic


def resolve_schematic_path(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if path.suffix != ".kicad_sch":
        raise ValueError("schematic_path must end in .kicad_sch")
    return path


def resolve_board_path(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if path.suffix != ".kicad_pcb":
        raise ValueError("board_path must end in .kicad_pcb")
    return path


def error_response(exc: Exception) -> dict[str, Any]:
    """Every failure as the one error envelope (``core.errors.as_typed`` decides the code)."""
    return error_envelope(as_typed(exc))


_RESPONSE_PROFILES = {"summary", "scoped", "full"}
_LARGE_RESPONSE_PROFILES = {"compact", "summary", "full"}


def validate_response_profile(response_profile: str) -> None:
    if response_profile not in _RESPONSE_PROFILES:
        raise ValueError("response_profile must be summary, scoped or full")


def validate_large_response_options(
    response_profile: str, artifact_backed: bool, max_failure_items: int = 5,
) -> None:
    """Validate the shared contract for APIs whose complete result is artifact-sized."""
    if response_profile not in _LARGE_RESPONSE_PROFILES:
        raise ValueError("response_profile must be compact, summary or full")
    if not isinstance(artifact_backed, bool):
        raise ValueError("artifact_backed must be a boolean")
    if (isinstance(max_failure_items, bool) or not isinstance(max_failure_items, int)
            or not 0 <= max_failure_items <= 20):
        raise ValueError("max_failure_items must be an integer between 0 and 20")


def response_artifact_fields(
    kind: str, payload: dict[str, Any], project_path: str | None, artifact_backed: bool,
) -> dict[str, Any]:
    """Persist a complete response and return its explicit local artifact pointer."""
    if not artifact_backed:
        return {"artifact_backed": False}
    return {"artifact_backed": True, **persist_read_artifact(kind, payload, project_path)}


def existing_artifact_fields(
    artifact: dict[str, str], artifact_backed: bool,
) -> dict[str, Any]:
    """Expose an already-persisted authoritative receipt without writing a duplicate."""
    if not artifact_backed:
        return {"artifact_backed": False}
    return {
        "artifact_backed": True,
        "artifact_path": artifact.get("path"),
        "response_hash": artifact.get("sha256"),
    }


def bounded_failure_preview(
    items: list[dict[str, Any]], max_failure_items: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Remove UUID member lists from model-visible diagnostics and bound the remainder."""
    compacted: list[dict[str, Any]] = []
    for item in items:
        projected: dict[str, Any] = {}
        for key, value in item.items():
            if key in {"raw", "raw_violation", "report", "graph", "netlist", "topology"}:
                continue
            if key in {
                "member_uuids", "group_member_uuids", "missing_member_uuids",
                "unowned_group_member_uuids",
            }:
                count_key = {
                    "missing_member_uuids": "missing_count",
                    "unowned_group_member_uuids": "unowned_count",
                }.get(key)
                if count_key:
                    projected[count_key] = len(value) if isinstance(value, list) else 0
                continue
            if isinstance(value, list):
                projected[key] = value[:3]
                if len(value) > 3:
                    projected[f"{key}_count"] = len(value)
                continue
            projected[key] = value
        compacted.append(projected)
    return compacted[:max_failure_items], len(compacted) > max_failure_items


def omit_ref_schematic_paths(value: Any, schematic_path: str) -> Any:
    """Copy ``value`` without the ``schematic_path`` its object refs repeat from the top level.

    A full read names the schematic once; every ``mcp_ref``/object ref that points at that same
    file drops its copy.  Refs to another file (a validation candidate) keep theirs.  The input,
    often a cached evidence document, is never mutated.
    """
    if isinstance(value, list):
        return [omit_ref_schematic_paths(item, schematic_path) for item in value]
    if not isinstance(value, dict):
        return value
    is_ref = "locator" in value and "kind" in value and value.get("schematic_path") == schematic_path
    return {key: omit_ref_schematic_paths(item, schematic_path) for key, item in value.items()
            if not (is_ref and key == "schematic_path")}


def persist_read_artifact(kind: str, payload: dict[str, Any],
                           project_path: str | None = None) -> dict[str, str]:
    """Persist complete read evidence while keeping normal MCP responses compact."""
    encoded = canonical_json_bytes(payload)
    digest = sha256_ref(encoded)
    name = digest_hex(digest)[:20]
    if project_path:
        project = Path(project_path).expanduser().resolve()
        # A not-yet-written schematic or project file still names a file: its artifacts belong
        # beside it, never in a directory created at the file's own path.
        if project.is_file() or (project.suffix and not project.is_dir()):
            project = project.parent
        root = project / ".kicad-auto" / "read-artifacts"
    else:
        root = Path(tempfile.gettempdir()) / "kicad-auto" / "read-artifacts"
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{kind}-{name}.json"
    if not target.exists():
        write_bytes_atomic(target, encoded + b"\n")
    return {"artifact_id": f"{kind}:{name}", "response_hash": digest,
            "artifact_path": str(target)}


def artifact_ref(kind: str, payload: dict[str, Any], project_path: str | None = None) -> dict[str, str]:
    """Persist payload and expose its stable ID, never its filesystem location, to MCP callers."""
    persisted = persist_read_artifact(kind, payload, project_path)
    return {key: persisted[key] for key in ("artifact_id", "response_hash")}


def bounded_preview(items: list[dict[str, Any]], max_returned: int) -> tuple[list[dict[str, Any]], bool]:
    if isinstance(max_returned, bool) or not isinstance(max_returned, int) or not 0 <= max_returned <= 100:
        raise ValueError("max_returned must be an integer between 0 and 100")
    return items[:max_returned], len(items) > max_returned


def compact_batch_result(result: WriteResult, path: Path, kind: str, *,
                          requested_count: int, selected_count: int = 0,
                          selected_placements: list[dict[str, Any]] | None = None,
                          plan_id: str | None = None,
                          max_returned: int = 20) -> dict[str, Any]:
    """Persist verbose batch diagnostics and expose a bounded MCP result.

    Batch planning can contain every rejected candidate, wire and object UUID.  Those details are
    useful for a targeted diagnosis, but must not become the default model context.
    """
    payload = result.model_dump(mode="json")
    artifact = persist_read_artifact(kind, payload, str(path))
    errors = ([] if result.success else [{
        "code": result.error_code or "batch_failed",
        "message": result.message or "batch failed",
        **{
            key: value for key, value in {
                "item_index": result.item_index,
                "field_path": result.field_path,
                "expected": result.expected,
                "received": result.received,
                "valid_items": result.valid_items,
                "invalid_items": result.invalid_items,
                "expected_snapshot": result.expected_snapshot,
                "current_snapshot": result.current_snapshot,
            }.items() if value is not None and value != []
        },
    }])
    snapshot = {
        "before_sha256": result.before_snapshot_sha256,
        "after_sha256": result.after_snapshot_sha256,
        "expected_snapshot": result.expected_snapshot,
        "current_snapshot": result.current_snapshot,
        "artifact_id": artifact["artifact_id"],
        "response_hash": artifact["response_hash"],
    }
    if selected_placements is not None:
        # Coordinates remain in the receipt artifact.  The model-visible preview carries only
        # semantic anchors and identifiers needed to accept or reject the deterministic plan.
        semantic_placements = [
            {
                key: value for key, value in placement.items()
                if key not in {"position", "positions", "start", "end", "bbox", "angle", "stub"}
            }
            for placement in selected_placements
        ]
        preview, truncated = bounded_preview(semantic_placements, max_returned)
        snapshot["selected_placements"] = preview
        snapshot["selected_placements_truncated"] = truncated
    compacted = {
        "success": result.success,
        "changed": result.changed,
        "snapshot": snapshot,
        "counts": {"requested": requested_count,
                   "selected": selected_count,
                   "blocked": len(result.blocked_items)},
        "errors": errors,
    }
    if result.error_code is not None:
        compacted["error_code"] = result.error_code
    for name in (
        "item_index", "field_path", "expected", "received", "valid_items", "invalid_items",
        "expected_snapshot", "current_snapshot",
    ):
        value = getattr(result, name, None)
        if value is not None and value != []:
            compacted[name] = value
    if plan_id:
        # Applying by plan reference is what keeps a validated batch from being sent twice.
        compacted["plan_id"] = plan_id
    return compacted


_FAILURE_DETAIL_KEYS = {"findings", "violations", "failed", "collisions", "out_of_bounds",
                        "blocked_items", "conflicts"}
#: Already-bounded previews of what a candidate introduced (``compact_milestone_checks``); they are
#: the decision evidence of a dry run, so compact keeps them whether or not the write succeeded.
_NEW_FINDING_PREVIEW_KEYS = {"new_violations", "new_findings", "new_hard_findings"}


def _check_scalars(value: Any) -> dict[str, Any]:
    return {key: item for key, item in value.items()
            if isinstance(item, (str, int, float, bool))} if isinstance(value, dict) else {}


def _compact_write_checks(checks: dict[str, Any], keep_failure_detail: bool) -> dict[str, Any]:
    """Project write verification evidence down to scalars and per-list counts.

    A batch receipt repeats its placements once per evidence section (plan, layout check, batch
    report).  All of it is reproduced verbatim in the response artifact, so the model-visible
    envelope keeps only what a gate decision needs: outcomes, and how many objects each list held.
    """
    def project(value: Any, depth: int) -> Any:
        if not isinstance(value, dict):
            return value if isinstance(value, (str, int, float, bool)) or value is None else None
        if depth >= 3:
            return {"key_count": len(value)}
        projected: dict[str, Any] = {}
        for name, item in value.items():
            if isinstance(item, list):
                # A section that already reports the true total of a bounded list keeps it.
                projected.setdefault(f"{name}_count", len(item))
                if name in _NEW_FINDING_PREVIEW_KEYS:
                    projected[name] = item
                elif keep_failure_detail and name in _FAILURE_DETAIL_KEYS and item:
                    projected[name] = [_check_scalars(entry) for entry in item[:3]]
            elif isinstance(item, dict):
                projected[name] = project(item, depth + 1)
            elif isinstance(item, (str, int, float, bool)) or item is None:
                projected[name] = item
        return projected

    return project(checks, 0)


def write_response(result: WriteResult, path: Path, kind: str,
                    response_profile: str = "compact", *,
                    plan_id: str | None = None) -> WriteResult:
    """Bound a write response to gate evidence while retaining the complete receipt on disk.

    ``compact`` (the default) drops the applied operation list, the resolved object refs and every
    per-object check list; ``summary`` adds a bounded slice of the changed refs; ``full`` is the
    historical uncompacted receipt.
    """
    if response_profile not in _LARGE_RESPONSE_PROFILES:
        raise ValueError("response_profile must be compact, summary or full")
    artifact = persist_read_artifact(kind, result.model_dump(mode="json"), str(path))
    result.counts = {"operations": len(result.plan.operations) if result.plan else 0,
                     "changed_refs": len(result.changed_refs),
                     "blocked_items": len(result.blocked_items)}
    result.response_profile = response_profile
    result.artifact_id = artifact["artifact_id"]
    result.response_hash = artifact["response_hash"]
    if plan_id:
        result.plan_id = plan_id
    if response_profile == "full":
        return result
    result.checks = _compact_write_checks(result.checks, keep_failure_detail=not result.success)
    result.blocked_items = result.blocked_items[:20]
    result.batch_layout_report = None
    result.plan = None
    result.changed_refs = result.changed_refs[:20] if response_profile == "summary" else []
    return result


write_plan_error = plan_error_result


def stale_write_result(
    *, dry_run: bool, expected: str, current: str, message: str,
    error: str = "stale_snapshot",
) -> WriteResult:
    """Build one consistent stale-snapshot response for every guarded writer."""
    return WriteResult(
        success=False,
        dry_run=dry_run,
        error_code=error,
        message=message,
        expected_snapshot=expected,
        current_snapshot=current,
        expected_snapshot_sha256=expected,
        before_snapshot_sha256=current,
        after_snapshot_sha256=current,
    )


def batch_diagnostic(
    *, index: int, field_path: str, expected: Any, received: Any,
    valid_items: int, invalid_items: list[int],
) -> dict[str, Any]:
    """Return the stable item-level diagnostic shared by all batch writers."""
    return {
        "error_code": "invalid_batch_item",
        "item_index": index,
        "field_path": field_path,
        "expected": expected,
        "received": received,
        "valid_items": valid_items,
        "invalid_items": sorted(set(invalid_items)),
    }


def library_read_base(kind: str, payload: dict[str, Any], project_path: str | None,
                       blockers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "success": True,
        "response_profile": "summary",
        "blockers": blockers or [],
        **persist_read_artifact(kind, payload, project_path),
    }


def build_git_sha() -> str | None:
    """The commit this process loaded, pinned at startup rather than read from HEAD now."""
    return capture_build()["git_sha"]


def runtime_contract() -> dict[str, Any]:
    deployed_tools = mcp.listed_tool_names()
    deployed_set = frozenset(deployed_tools)
    capability_tools = {
        capability: sorted(tool_names)
        for capability, tool_names in sorted(toolsets.CAPABILITY_TOOLS.items())
    }
    unavailable_capability_tools = {
        capability: sorted(set(tool_names) - deployed_set)
        for capability, tool_names in sorted(toolsets.CAPABILITY_TOOLS.items())
        if set(tool_names) - deployed_set
    }
    return {
        "schema_version": "kicad_auto_mcp_runtime_capabilities.v1",
        "deployed_tools": deployed_tools,
        "tool_count": len(deployed_tools),
        "capability_tools": capability_tools,
        "unavailable_capability_tools": unavailable_capability_tools,
        "contracts": {
            "connectivity_contract": CONTRACT_SCHEMA_VERSION,
            "atomic_snapshot_patch": "atomic_schematic_patch.v1",
            "net_label_anchor_placement": "net_label_anchor_placement.v1",
            "net_label_anchor_resolution": "net_label_anchor_resolution.v1",
            "batch_net_label_placement": "batch_net_label_placement.v1",
            "schematic_layout_receipt": "schematic_layout_receipt.v1",
            "semantic_presentation_coverage": "semantic_presentation_coverage.v1",
            "workflow_recovery": "receipt_chain_revalidate_and_token_rotation",
            "rigid_block_group_scope": ["symbols", "wires", "labels", "junctions",
                                        "no_connects", "texts", "rectangles"],
            "block_presentation_styles": ["title_only", "frame", "group_only"],
            "presentation_reflow_only": True,
            "power_flag_netlist_fallback": "schematic_geometry",
            "virtual_symbol_footprint_exemption": True,
            "pre_erc_graph_connectivity_gate": True,
            "background_operations": False,
            "operation_progress": False,
            "operation_cancellation": False,
            "queue_fence": False,
            "trace_spans": False,
        },
    }


__all__ = [name for name in globals() if not name.startswith("__")] + ["__version__"]
