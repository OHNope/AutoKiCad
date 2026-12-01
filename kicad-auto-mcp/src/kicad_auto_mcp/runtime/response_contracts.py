"""Wire response contracts: the structure of each tool's final response after projection.

A contract is the one truth about what a tool returns on the wire: types, required and optional
fields, the nested shapes a caller reads, the success branch per ``response_profile`` and the
shared error envelope.  ``response_fields`` is generated from it (``describe`` and
``get_tool_input_schema`` expose both), so there is no second list to keep in sync.

Tools keep returning plain dicts: FastMCP silently drops undeclared fields from typed returns.
The dispatch validates the projected payload against the contract at the boundary, after
``mcp_responses`` has dropped backend fields, because that projection runs after FastMCP's own
output validation.  A tool without a declared contract gets the generic one (an object whose
``success`` is a boolean); declaring one is how a tool's response shape becomes binding.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from jsonschema import Draft202012Validator

from ..core.errors import KicadAutoError


COMPACT_RESPONSE_CEILING_BYTES = 8192
DISCOVERY_RESPONSE_CEILING_BYTES = 16384
DISCOVERY_TOOLS = frozenset({
    "server_info", "pcb_generation_capabilities", "get_tool_input_schema",
    "get_generation_phase_contract", "pcb_routing_style_registry",
})


def compact_response_bytes(structured: Any) -> int:
    """Size of projected structured content in minified UTF-8 JSON.

    Schema lookup includes the requested schema's size; the discovery ceiling measures
    its envelope using a small schema. Full/debug projections are measured separately.
    """
    return len(json.dumps(structured, separators=(",", ":"), ensure_ascii=False).encode())


_GUARD = {"type": "string", "pattern": "^(snapshot:[0-9a-f]{16,64}|sha256:[0-9a-f]{64})$"}

ERROR_ENVELOPE: dict[str, Any] = {
    "type": "object",
    "required": ["success", "error_code", "message"],
    "properties": {
        "success": {"const": False},
        "error_code": {"type": "string"},
        "message": {"type": "string"},
        "reason": {"type": "object"},
        "recovery_action": {
            "type": "object", "required": ["kind"],
            "properties": {"kind": {"type": "string"}, "operation": {"type": "string"},
                           "arguments": {"type": "object"}},
        },
    },
}

GENERIC_SUCCESS: dict[str, Any] = {"type": "object", "properties": {"success": {"type": "boolean"}}}


@dataclass(frozen=True)
class ResponseContract:
    """``profiles`` maps a ``response_profile`` value to its success schema; ``default`` applies
    when the call names no profile or one the contract does not list.  ``error_codes`` are the
    tool-specific codes its error envelope may carry (documentation, not an exhaustive gate)."""

    profiles: dict[str, dict[str, Any]]
    error_codes: tuple[str, ...] = field(default=())


def _object(required: dict[str, Any], optional: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "object", "required": sorted(required),
            "properties": {**required, **(optional or {})}}


_PREFERENCE_TIER = _object(
    {},
    {"path": {"type": "string"}, "snapshot_ref": _GUARD, "seed_version": {"type": ["string", "integer"]},
     "counts": _object({"entries": {"type": "integer"}},
                       {"by_category": {"type": "object", "additionalProperties": {"type": "integer"}},
                        "by_level": {"type": "object", "additionalProperties": {"type": "integer"}}}),
     "entries": {"type": "array", "items": _object({"id": {"type": "string"},
                                                     "level": {"type": "string"},
                                                     "category": {"type": "string"}})}},
)
_PREFERENCE_NEED = _object(
    {"need_id": {"type": "string"}, "category": {"type": "string"},
     "status": {"enum": ["hit", "miss", "conflict", "unknown_category"]},
     "candidates": {"type": "array", "items": _object({"tier": {"type": "string"}})},
     "conflicts": {"type": "array"}, "overrides": {"type": "array"}, "avoided": {"type": "array"},
     "lock_candidates": {"type": "array"}},
    {"proposed_status": {"type": "string"}, "message": {"type": "string"}},
)
_PREFERENCE_COMMON = {"success": {"const": True}, "schema_version": {"type": "string"},
                      "scope": {"type": "string"},
                      "tables": {"type": "object", "additionalProperties": _PREFERENCE_TIER}}
_PREFERENCE_WARNINGS = {"warnings": {"type": "array", "items": {"type": "string"}}}


def _preference_listing(full: bool) -> dict[str, Any]:
    optional = {**_PREFERENCE_WARNINGS, "missing_ids": {"type": "array", "items": {"type": "string"}}}
    if full:
        return _object({**_PREFERENCE_COMMON, "response_profile": {"const": "full"},
                        "categories": {"type": "array"}, "attribute_registry": {"type": "object"}},
                       optional)
    return _object({**_PREFERENCE_COMMON, "response_profile": {"const": "summary"},
                    "categories": {"type": "array"}}, optional)


_PREFERENCE_NEEDS = _object({**_PREFERENCE_COMMON,
                             "needs": {"type": "array", "items": _PREFERENCE_NEED}},
                            _PREFERENCE_WARNINGS)

CONTRACTS: dict[str, ResponseContract] = {
    "explore_pcb_local_channels": ResponseContract(profiles={"default": _object({
        "success": {"const": True}, "candidates": {"type": "array", "items": _object({
            "guides": {"type": "object"}, "length_mm": {"type": "number"},
            "through_via_sites_mm": {"type": "array"},
        })}, "start_exits": {"type": "array"}, "end_exits": {"type": "array"},
    })}),
    "read_pcb_region_slice": ResponseContract(profiles={"default": _object({
        "success": {"const": True}, "scope": _object({
            "layers": {"type": "array", "items": {"type": "string"}},
            "nets": {"type": "array", "items": {"type": "string"}},
        }),
    })}, error_codes=("invalid_filter", "stale_snapshot")),
    "read_pcb_drc_report": ResponseContract(profiles={
        profile: _object({"success": {"const": True}, "by_type": {
            "type": "object", "additionalProperties": {"type": "integer"}}})
        for profile in ("default", "compact", "summary", "full")
    }),
    "resolve_component_preferences": ResponseContract(
        profiles={"summary": {"oneOf": [_PREFERENCE_NEEDS, _preference_listing(False)]},
                  "full": {"oneOf": [_PREFERENCE_NEEDS, _preference_listing(True)]},
                  "default": {"oneOf": [_PREFERENCE_NEEDS, _preference_listing(False)]}},
        error_codes=("invalid_scope", "invalid_filter", "unknown_category", "project_dir_required",
                     "invalid_response_profile")),
    "record_component_preferences": ResponseContract(
        profiles={"default": _object(
            {"success": {"const": True}, "scope": {"enum": ["project", "global"]},
             "snapshot_ref": _GUARD,
             "affected_ids": {"type": "array", "items": {"type": "string"}},
             "counts": _object({"entries": {"type": "integer"}})},
            {"path": {"type": "string"}, **_PREFERENCE_WARNINGS})},
        error_codes=("stale_snapshot", "global_preference_requires_user_confirmation",
                     "user_confirmation_required", "duplicate_preference_scope",
                     "unknown_preference", "project_dir_required", "invalid_scope")),
    "read_schematic_components": ResponseContract(
        profiles={"default": _object(
            {"success": {"const": True}, "schematic_path": {"type": "string"},
             "snapshot_ref": _GUARD, "count": {"type": "integer"},
             "returned_count": {"type": "integer"}, "truncated": {"type": "boolean"},
             "components": {"type": "array", "items": _object({"reference": {"type": ["string", "null"]}})}})}),
    "get_tool_input_schema": ResponseContract(
        profiles={"default": _object(
            {"success": {"const": True}, "schema_version": {"type": "string"},
             "api_id": {"type": "string"}, "schema_hash": {"type": "string"},
             "input_schema": {"type": "object"},
             "response_fields": _object({"success": {"type": "object"}, "error": {"type": "object"}}),
             "response_schema": _object({"success": {"type": "object"}, "error": {"type": "object"}})},
            {"server_version": {"type": "string"}, "build_git_sha": {"type": "string"},
             "discovery": {"type": "object"}})},
        error_codes=("unknown_api_id",)),
}


def response_contract(tool: str) -> ResponseContract:
    return CONTRACTS.get(tool) or ResponseContract(profiles={"default": GENERIC_SUCCESS})


def response_schema(tool: str) -> dict[str, Any]:
    """The tool's complete wire contract: the success schema per profile and the error envelope."""
    return {"success": dict(response_contract(tool).profiles), "error": ERROR_ENVELOPE}


def _fields(schema: dict[str, Any]) -> dict[str, list[str]]:
    """Top-level required/optional names; a ``oneOf`` requires only what every branch requires."""
    branches = schema.get("oneOf") or [schema]
    required = set.intersection(*(set(branch.get("required") or []) for branch in branches))
    names = {name for branch in branches for name in branch.get("properties") or {}}
    return {"required": sorted(required), "optional": sorted(names - required)}


def response_fields(tool: str) -> dict[str, Any]:
    """Wire field names generated from the contract, per success profile and for the error."""
    contract = response_contract(tool)
    return {"success": {profile: _fields(schema) for profile, schema in contract.profiles.items()},
            "error": {**_fields(ERROR_ENVELOPE), "error_codes": list(contract.error_codes)}}


def contract_errors(tool: str, payload: Any, response_profile: str | None) -> list[dict[str, str]]:
    """Every violation of the projected ``payload`` against the tool's wire contract."""
    if isinstance(payload, dict) and payload.get("success") is False and "error_code" in payload:
        schema = ERROR_ENVELOPE
    else:
        profiles = response_contract(tool).profiles
        schema = profiles.get(response_profile or "default") or profiles["default"]
    return [{"json_pointer": "/" + "/".join(str(part) for part in error.absolute_path),
             "message": error.message}
            for error in sorted(Draft202012Validator(schema).iter_errors(payload),
                                key=lambda item: list(map(str, item.absolute_path)))]


def require_wire_contract(tool: str, payload: Any, response_profile: str | None) -> None:
    """Raise ``response_contract_violation`` when the projected payload breaks its contract."""
    if errors := contract_errors(tool, payload, response_profile):
        raise KicadAutoError("response_contract_violation",
                             f"{tool} returned a response that breaks its wire contract",
                             tool=tool, violations=errors[:20], violation_count=len(errors))


__all__ = [
    "CONTRACTS", "ERROR_ENVELOPE", "GENERIC_SUCCESS", "ResponseContract", "contract_errors",
    "require_wire_contract", "response_contract", "response_fields", "response_schema",
]
