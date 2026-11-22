"""The PCB generation capability manifest: every workspace entry, mutation, gate and evidence
surface an agent can discover before touching a board.

Only facts the code cannot answer about itself are written down here (algorithm names, checks,
metric names, phase order).  Everything that names tools is derived when the manifest is built:

* tool lists ("which tools accept ``copper_mode``", "which applies replay a ``plan_id``") come
  from the live FastMCP registry's input schemas;
* planner -> apply pairs come from :data:`plan_store.PLAN_KINDS`, the registry the apply tools
  load their plans through, restricted to applies in the PCB groups;
* the ``tools`` section is :data:`toolsets.GROUPS` restricted to the PCB groups;
* supported operations come from the patch-operation unions.

Adding or reshaping a tool therefore never requires editing this module.
"""

from __future__ import annotations

from typing import Any

from .. import __version__
from ..app import plan_store
from ..app.pcb_capabilities import capability_manifest
from ..core.read_artifacts import validate_large_response_options
from ..runtime import toolsets
from ..core.kicad_ipc import kicad_runtime_identity
from ..core.errors import ProviderUnavailable
from ..runtime.mcp_responses import TOOL_VISIBILITY
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_board import ALLOWED_OPERATIONS as PCB_M0_OPERATIONS
from ..pcb.pcb_contracts import PcbWorkspacePatchOperation, patch_operation_names
from ..pcb.pcb_routing_policy import select_capability_sections
from ..pcb.pcb_workspace_helpers import (capability_code_fingerprint, template_manifest_lookup,
                                         template_manifest_store)
from ..pcb.response_profiles import LargeResponseProfile

_WORKSPACE_PATCH_OPERATIONS = patch_operation_names(PcbWorkspacePatchOperation)
#: Toolset groups the PCB manifest describes.
_PCB_GROUPS = tuple(name for name in toolsets.GROUPS if name.startswith("pcb"))


# --------------------------------------------------------------------------- derivation


def _registry() -> dict[str, dict[str, Any]]:
    """Every registered tool's input schema, independent of the active profile/phase filter."""
    return {name: TOOL_VISIBILITY.get_any_tool(name).parameters
            for name in sorted(TOOL_VISIBILITY.all_tool_names())}


def _fields(schema: dict[str, Any]) -> set[str]:
    """Argument names a tool accepts, including fields of its structured arguments."""
    names = set(schema.get("properties", {}))
    for model in (schema.get("$defs") or {}).values():
        names |= set(model.get("properties", {}))
    return names


def _accepting(registry: dict[str, dict[str, Any]], tools: frozenset[str], field: str) -> list[str]:
    return sorted(name for name in tools if field in _fields(registry[name]))


def _derived(registry: dict[str, dict[str, Any]]) -> dict[str, Any]:
    pcb_tools = frozenset().union(*(toolsets.GROUPS[name] for name in _PCB_GROUPS)) \
        & frozenset(registry)

    def defaults_to(name: str, field: str, value: Any) -> bool:
        spec = registry[name].get("properties", {}).get(field)
        return isinstance(spec, dict) and spec.get("default") == value

    layout_apply = registry["layout_pcb_workspace"]
    kinds = [kind for kind in plan_store.PLAN_KINDS.values() if kind.apply_operation in pcb_tools]
    return {
        "tools": {group: sorted(toolsets.GROUPS[group] & frozenset(registry))
                  for group in _PCB_GROUPS},
        "plan_apply": {
            "contract": "plan tool owns every planning argument and persists a hash-bound plan; "
                        "the apply takes only plan_id plus apply-time arguments and replays it",
            "pairs": {kind.apply_operation: kind.planner for kind in kinds},
            "apply_arguments": {kind.apply_operation: sorted(registry[kind.apply_operation]
                                                             .get("properties", {}))
                                for kind in kinds},
        },
        "copper_mode": _accepting(registry, pcb_tools, "copper_mode"),
        "pin_access_reservation": _accepting(registry, pcb_tools, "pin_access_reservation"),
        "thermal_spoke_reservation": _accepting(registry, pcb_tools, "thermal_spoke_reservation"),
        "style_profile": _accepting(registry, pcb_tools, "style_profile"),
        "plan_id": sorted(name for name in pcb_tools if "plan_id" in registry[name].get("properties", {})),
        "ordinary_signal_defaults": sorted(
            name for name in pcb_tools
            if defaults_to(name, "layer", "auto") and defaults_to(name, "allow_vias", True)),
        "layout_apply_requires": [name for name in layout_apply.get("required", [])
                                  if name != "workspace_path"],
    }


# --------------------------------------------------------------------------- manifest


def _compact(manifest: dict[str, Any]) -> dict[str, Any]:
    layout = manifest["layout"]
    routing = manifest["routing"]
    zones = manifest["zones"]
    compact = {
        key: manifest[key] for key in (
            "success", "schema_version", "milestone", "execution_modes", "supported_layers",
            "via_types", "operations", "workspace_patch_only_operations", "dry_run",
            "staged_candidate_write",
            "roundtrip_reread", "drc", "active_board_isolation_audit", "lifecycle",
            "schematic_to_board", "unsupported",
        )
    }
    compact["response_profile"] = "compact"
    compact["response_contract"] = {
        "profiles": ["compact", "summary", "full"], "default": "compact",
        "compact_fields": ["placement_receipt", "artifact_refs"],
        "graph_slice_tool": "read_pcb_generation_graph_slice",
        "region_slice_tool": "read_pcb_region_slice",
        "artifact_tools": ["list_pcb_generation_artifacts", "read_pcb_generation_artifact",
                           "read_pcb_generation_artifact_slices"],
    }
    compact["plan_apply"] = {key: manifest["plan_apply"][key] for key in ("contract", "pairs")}
    compact["layout"] = {
        key: layout[key] for key in (
            "legalization", "relative_constraints", "routability_metrics", "net_aware_objective",
            "candidate_search", "automatic_graph_inference",
            "preboard_global_layout", "preboard_relative_displacement", "operations",
            "lazy_legalization_candidates", "acceptance_report", "annealing", "default_anneal_iterations",
            "repair_loop", "plan_reuse", "constraints", "clearance_resolution",
            "validation_scopes", "curved_envelope_legalization",
        ) if key in layout
    }
    compact["routing"] = {
        key: routing[key] for key in (
            "ordinary_two_pad_signal", "layers", "moves", "ordinary_multi_pad_signal",
            "via_layer_transition", "global_planning", "global_capacity_model",
            "global_planning_output", "routing_obstacles",
            "pad_escape_model", "layout_feedback_schema",
            "negotiated_multi_net_routing", "preboard_search_window", "ripup_scope",
            "deterministic", "connectivity_check",
            "multi_pad_default_strategy",
        ) if key in routing
    }
    compact["routing"]["copper_mode"] = {
        key: routing["copper_mode"][key] for key in ("values", "default")}
    compact["routing"]["pin_access_reservation"] = {
        "default": routing["pin_access_reservation"]["default"]}
    compact["routing"]["plane_fanout_tool"] = routing["plane_fanout"]["tool"]
    compact["routing"]["local_clearance_rule_op"] = routing["local_clearance_rule"]["patch_op"]
    compact["pad_distance_displacement"] = manifest["pad_distance_displacement"]
    compact["board_outline"] = manifest["board_outline"]
    compact["zones"] = {
        key: zones[key] for key in (
            "add", "update_exact_uuid", "remove_exact_uuid", "layers", "default_phase",
            "ordinary_routing_feedback", "fill", "filled_polygon_geometry_extraction", "postfill_analysis",
        ) if key in zones
    }
    compact["extensions"] = {
        "style_profile": manifest["style_profile"]["registry_tool"],
        "route_quality": manifest["route_quality"]["tool"],
        "differential_pairs": manifest["differential_pairs"]["tool"],
        "special_routing": manifest["special_routing"]["planner"],
        "multilayer_routing": manifest["multilayer_routing"]["planner"],
    }
    return compact


@mcp.tool()
def pcb_generation_capabilities(response_profile: LargeResponseProfile = "compact",
                                sections: list[str] | None = None) -> dict[str, Any]:
    """Return a compact capability projection; request ``full`` only for explicit debugging.

    Pass ``sections`` with the top-level keys the call actually needs (for example
    ``["pad_distance_displacement"]``) to skip the rest of the tree; the response then also lists
    ``available_sections`` so the next call can name a different one without reading the whole
    manifest first.  ``plan_apply.pairs`` maps every apply tool to the planner whose
    ``plan_id`` it replays.

    The manifest is a pure function of the MCP server version, a sha256 over the server's Python
    sources and the KiCad version, so it is cached across runs in ``template-manifest.json``
    (``~/.kicad-auto/cache`` by default, overridable with ``KICAD_AUTO_TEMPLATE_MANIFEST``) and is
    rebuilt only when one of those changes.  ``sections`` and ``response_profile`` still project against the cached full tree.
    """
    try:
        validate_large_response_options(response_profile, True)
        identity = kicad_runtime_identity()
        zone_fill_version = identity["version"]
        zone_fill = {"supported": True, "provider": "kicad-ipc", "kicad_version": zone_fill_version}
        supported_operations = PCB_M0_OPERATIONS | _WORKSPACE_PATCH_OPERATIONS
        unsupported = ["analytic_exact_curved_placement", "automatic_meander_synthesis",
                       "three_dimensional_mechanical_access"]
        stamp = {"server_version": __version__, "kicad_version": zone_fill_version,
                 "code_fingerprint": capability_code_fingerprint()}
    except ProviderUnavailable as exc:
        zone_fill = {"supported": False, "provider": None, "reason": str(exc)}
        supported_operations = (PCB_M0_OPERATIONS | _WORKSPACE_PATCH_OPERATIONS) - {"fill_zones"}
        unsupported = ["zone_fill", "analytic_exact_curved_placement",
                       "automatic_meander_synthesis", "three_dimensional_mechanical_access"]
        # A cache written from a KiCad-present run is refused here: the live probe raised, so the
        # cached zone_fill/fill_zones fields would describe an install that no longer exists.
        stamp = {"server_version": __version__, "kicad_version": None,
                 "code_fingerprint": capability_code_fingerprint()}

    manifest = template_manifest_lookup(stamp)
    if manifest is None:
        manifest = capability_manifest(_derived(_registry()), supported_operations, zone_fill,
                                       unsupported)
        template_manifest_store(stamp, manifest)

    if response_profile == "full":
        manifest["response_profile"] = "full"
        return select_capability_sections(manifest, sections)
    return select_capability_sections(_compact(manifest), sections)


__all__ = ["pcb_generation_capabilities"]
