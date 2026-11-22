"""MCP adapters for KiCad's native schematic-to-board update."""
from pathlib import Path
from typing import Any

from ..app.context import new_context
from ..app.pcb_schematic_update import (apply_update_from_schematic, create_workspace_from_update,
                                        plan_update_from_schematic)
from ..pcb.response_profiles import LargeResponseProfile, persist_json_artifact, slim_artifact_ref
from ..pcb.pcb_workspace_helpers import workspace_entry_receipt
from ..runtime.projection import compact_checks
from ..runtime.mcp_runtime import mcp
from ..runtime.server_core import error_response


@mcp.tool()
def plan_pcb_update_from_schematic(schematic_path: str, board_path: str, sch_review_path: str,
                                   semantic_analysis_handoff_path: str,
                                   final_object_binding_receipt_path: str | None = None,
                                   match_mode: str = "uuid", delete_extra_footprints: bool = True,
                                   update_footprints: bool = True, transfer_groups: bool = True,
                                   override_locks: bool = False,
                                   response_profile: LargeResponseProfile = "compact") -> dict[str, Any]:
    """Stage KiCad's native netlist update and store the exact reviewed board/project proposal.

    Requires a fresh passing schematic review. The board may be new; schematic and board must
    share a project directory and basename. No active board or schematic is changed by planning.
    """
    try:
        result = plan_update_from_schematic(new_context(), Path(schematic_path), Path(board_path),
                                          Path(sch_review_path),
                                          semantic_handoff=Path(semantic_analysis_handoff_path),
                                          final_object_binding_receipt=(Path(final_object_binding_receipt_path)
                                                                       if final_object_binding_receipt_path else None),
                                          match_mode=match_mode,
                                          delete_extra_footprints=delete_extra_footprints,
                                          update_footprints=update_footprints,
                                          transfer_groups=transfer_groups, override_locks=override_locks)
        if response_profile == "full":
            return result
        artifact = persist_json_artifact(Path(board_path).resolve().parent, "schematic-update", result)
        provider = dict(result["provider"])
        provider.pop("report")
        return {**compact_checks({**result, "provider": provider}),
                "response_artifact": slim_artifact_ref(artifact)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def apply_pcb_update_from_schematic(plan_id: str) -> dict[str, Any]:
    """Commit a fresh native schematic-to-board plan and its immutable receipt."""
    try:
        return apply_update_from_schematic(new_context(), plan_id)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def create_pcb_generation_workspace_from_schematic_update(
    receipt_path: str, workspace_root: str, semantic_analysis_handoff_path: str,
    generation_id: str | None = None, final_object_binding_receipt_path: str | None = None,
    template_manifest_path: str | None = None, preboard: bool = False,
    response_profile: LargeResponseProfile = "compact",
) -> dict[str, Any]:
    """Create a semantic-bound PCB workspace from a committed native update receipt.

    Set preboard for relative placement before a board outline exists. The receipt, reviewed
    schematic, resulting board and semantic handoff must still match their bound inputs.
    """
    try:
        result = create_workspace_from_update(
            new_context(), Path(receipt_path), Path(workspace_root),
            semantic_handoff=Path(semantic_analysis_handoff_path), generation_id=generation_id,
            final_object_binding_receipt=(Path(final_object_binding_receipt_path)
                                          if final_object_binding_receipt_path else None),
            template_manifest=Path(template_manifest_path) if template_manifest_path else None,
            preboard=preboard)
        return workspace_entry_receipt(result, response_profile)
    except Exception as exc:
        return error_response(exc)
