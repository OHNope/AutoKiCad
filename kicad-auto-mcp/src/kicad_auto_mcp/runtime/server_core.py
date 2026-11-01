from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import __version__
from . import toolsets
from ..core.build_identity import capture_build
from ..sch.connectivity import CONTRACT_SCHEMA_VERSION
from ..core.errors import as_typed
from .mcp_runtime import mcp
from .projection import error_envelope
from ..core.read_artifacts import persist_read_artifact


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


def artifact_ref(kind: str, payload: dict[str, Any], project_path: str | None = None) -> dict[str, str]:
    """Persist payload and expose its stable ID, never its filesystem location, to MCP callers."""
    persisted = persist_read_artifact(kind, payload, project_path)
    return {key: persisted[key] for key in ("artifact_id", "response_hash")}


def bounded_preview(items: list[dict[str, Any]], max_returned: int) -> tuple[list[dict[str, Any]], bool]:
    if isinstance(max_returned, bool) or not isinstance(max_returned, int) or not 0 <= max_returned <= 100:
        raise ValueError("max_returned must be an integer between 0 and 100")
    return items[:max_returned], len(items) > max_returned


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
