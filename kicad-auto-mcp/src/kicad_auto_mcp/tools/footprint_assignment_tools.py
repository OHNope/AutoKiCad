"""MCP tools that produce and refresh the library-contract artifact, footprint_assignment.json."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.cli import generate_netlist
from ..sch.component_roles import schematic_components
from ..core.fileio import write_json_atomic
from ..sch.footprint_assignment_builder import (FootprintAssignmentBuildError,
                                                build_footprint_assignment_document,
                                                project_path_for_schematic,
                                                schematic_assignment_errors)
from ..app.sch_workflow import (LIBRARY_CONTRACT_REFRESH_PHASES, WorkflowGateError,
                                           authorize as authorize_phase,
                                           refresh_library_contract)
from ..core.hash_utils import file_sha256
from ..app.context import new_context
from ..runtime.mcp_runtime import mcp
from ..core.models import FootprintAssignmentRow
from ..runtime.server_core import error_response, resolve_schematic_path


def _rows(rows: list[FootprintAssignmentRow] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row.model_dump() if hasattr(row, "model_dump") else dict(row) for row in rows]


def _summary(document: dict[str, Any]) -> dict[str, Any]:
    items = document["items"]
    return {"item_count": len(items),
            "receipt_count": document["producer"]["receipt_count"],
            "generic_count": sum(1 for item in items if not item.get("exact_mpn")),
            "core_device_count": sum(1 for item in items if item.get("core_device"))}


def _build_failure(exc: FootprintAssignmentBuildError) -> dict[str, Any]:
    return {"success": False, "error": "FootprintAssignmentBuildError", "message": str(exc),
            "row_errors": exc.errors, "written": False}


@mcp.tool()
def build_footprint_assignment(
    schematic_path: str, phase_token: str, rows: list[FootprintAssignmentRow],
) -> dict[str, Any]:
    """library_contract producer: write footprint_assignment.json from per-reference rows.

    One row per placed non-power symbol; give resolution_id or locked_exact_footprint=true.
    Each receipt is revalidated against the row (expired ones are refused) and written inline;
    object_ref_id is object.<reference>. All-or-nothing: row_errors and nothing written on
    failure. Submit the returned output_artifacts to complete_schematic_generation_phase.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        state = authorize_phase(new_context(), 
            path, phase_token, "build_footprint_assignment", {"library_contract"},
        )
        document = build_footprint_assignment_document(
            project_path_for_schematic(path), str(state["generation_id"]), _rows(rows),
            {"api": "build_footprint_assignment", "workflow_id": state["workflow_id"]},
        )
        target = Path(state["generation_staging"]) / "footprint_assignment.json"
        write_json_atomic(target, document)
        return {"success": True, **_summary(document),
                "output_artifacts": [{"kind": "library_contract_receipt", "path": str(target),
                                      "sha256": file_sha256(target)}]}
    except FootprintAssignmentBuildError as exc:
        return _build_failure(exc)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def refresh_library_contract_artifacts(
    schematic_path: str, phase_token: str, rows: list[FootprintAssignmentRow], reason: str,
) -> dict[str, Any]:
    """Rebuild footprint_assignment.json after topology_write without restarting the run.

    For expired receipts or a malformed artifact. Same rows as build_footprint_assignment; they
    must match the placed symbols' library IDs and MPNs, and the bound topology must be
    unchanged. Rebinds the library_contract receipt, discards semantic_analysis and later
    receipts (they bind the old hash), and returns a rotated phase_token.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        state = authorize_phase(new_context(), 
            path, phase_token, "refresh_library_contract_artifacts",
            set(LIBRARY_CONTRACT_REFRESH_PHASES),
        )
        document = build_footprint_assignment_document(
            project_path_for_schematic(path), str(state["generation_id"]), _rows(rows),
            {"api": "refresh_library_contract_artifacts", "workflow_id": state["workflow_id"]},
        )
        mismatches = schematic_assignment_errors(document, schematic_components(path))
        if mismatches:
            raise WorkflowGateError(
                "refreshed rows do not describe the placed symbols; a refresh cannot change "
                "topology or part bindings: " + "; ".join(mismatches[:20])
            )
        result = refresh_library_contract(
            path, phase_token, document, reason,
            topology_fingerprint=lambda schematic: generate_netlist(schematic)["topology_fingerprint"],
        )
        refresh = result["refresh"]
        return {"success": True, "phase": result["phase"], "sequence": result["sequence"],
                "status": result["status"], "phase_token": result["phase_token"],
                **_summary(document),
                "discarded_receipt_count": refresh["discarded_receipt_count"],
                "topology": refresh["topology"],
                "library_contract_receipt": refresh["after_artifact"],
                "superseded_copy": refresh["superseded_copy"],
                "next_tool": "get_generation_phase_contract"}
    except FootprintAssignmentBuildError as exc:
        return _build_failure(exc)
    except Exception as exc:
        return error_response(exc)
