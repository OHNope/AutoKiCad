"""Recovery actions: what the caller should do next about a typed error, from project state.

The core error carries only a code and a structured reason.  This module, which knows the plan
kinds and the workflow, turns that into one action; transports only render the operation name.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..core.errors import KicadAutoError


class RecoveryAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["call_tool", "replan", "refresh_inputs", "fix_input", "ask_user", "retry",
                  "run_command"]
    operation: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)


_BY_CATEGORY = {"input": "fix_input", "stale": "refresh_inputs", "conflict": "retry",
                "provider": "retry"}


def recovery_for(exc: KicadAutoError) -> RecoveryAction | None:
    """The single next step for ``exc``, or None when only a person can decide."""
    reason = exc.reason
    if exc.code in {"plan_stale", "plan_not_found", "artifact_format_outdated",
                    "plan_not_applicable"} and reason.get("planner"):
        return RecoveryAction(kind="replan", operation=str(reason["planner"]))
    if exc.code in {"tool_not_allowed_in_phase", "workflow_gate_refused", "phase_token_invalid"}:
        return RecoveryAction(kind="call_tool", operation="get_generation_phase_contract")
    if exc.code == "manual_copper_justification_required":
        return RecoveryAction(kind="call_tool", operation="record_pcb_manual_copper_justification")
    if exc.code == "tool_not_in_profile":
        return RecoveryAction(kind="ask_user")
    if exc.code == "invalid_tool_input" and reason.get("tool"):
        return RecoveryAction(kind="call_tool", operation="get_tool_input_schema",
                              arguments={"api_id": reason["tool"]})
    if exc.code == "stale_snapshot" and reason.get("reread_operation"):
        return RecoveryAction(kind="call_tool", operation=str(reason["reread_operation"]),
                              arguments={key: value for key, value in
                                         (reason.get("reread_arguments") or {}).items()
                                         if value is not None})
    if exc.code == "build_changed":
        return RecoveryAction(kind="ask_user", operation="resume_generation_workflow")
    if exc.code in {"fine_via_assignment_pending", "fine_via_assignment_unverified"} \
            and reason.get("apply_operation"):
        return RecoveryAction(kind="call_tool", operation="apply_pcb_workspace_patch",
                              arguments={"workspace_path": reason.get("workspace_path"),
                                         "operations": [reason["apply_operation"]],
                                         "dry_run": False})
    if exc.code == "pilot_pass_required":
        return RecoveryAction(kind="replan", operation="plan_pcb_negotiated_routes")
    if exc.code in {"workspace_recovery_required", "kicad_project_open", "user_confirmation_required",
                    "global_preference_requires_user_confirmation", "project_rules_conflict"}:
        return RecoveryAction(kind="ask_user")
    if exc.code == "routing_binary_stale":
        return RecoveryAction(kind="run_command", operation="cargo build --release",
                              arguments={"cwd": reason["workspace"]})
    if exc.code == "global_binding_exists":
        return RecoveryAction(kind="run_command", operation=(
            "python3 scripts/global_library.py install-component --mpn {mpn} "
            "--project-root {project_root} --apply"),
            arguments={"mpn": reason["mpn"], "project_root": reason["project_root"],
                       "if_global_copy_wrong": "python3 scripts/global_library.py retire-binding "
                                               "--binding-id <id> --reason <why> --actor <who> "
                                               "--apply, then author from the pin table",
                       "binding_ids": reason["binding_ids"]})
    if exc.code == "project_library_conflict":
        return RecoveryAction(kind="ask_user")
    if exc.code == "checkpoint_pending":
        return RecoveryAction(kind="call_tool", operation="resume_generation_workflow")
    if exc.category == "provider" and reason.get("reason_code") == "provider_missing":
        return RecoveryAction(kind="ask_user")
    kind = _BY_CATEGORY.get(exc.category)
    return RecoveryAction(kind=kind) if kind else None
