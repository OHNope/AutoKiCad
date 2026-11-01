from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from ..sch.blocks import unused_pin_plan
from ..core.cli import generate_netlist as cli_netlist
from ..sch.connectivity import (POWER_FLAG_SOURCE_KINDS, power_flag_rails,
                                validate_power_flag_intent)
from ..sch.edits import apply_operations
from ..sch.library import (
    consume_footprint_resolution_receipt, footprint_info, symbol_exact_mpn,
    validate_symbol_footprint_contract as library_validate_contract,
)
from ..app.sch_workflow import authorize_if_governed
from ..app.context import new_context
from ..runtime.mcp_runtime import mcp
from ..core.models import LabelAnchor, MaxReturned, NetLabelRequest, SafeErcFix, WriteResult
from ..sch.object_aliases import build_object_alias_registry, is_kicad_uuid, resolve_alias
from ..sch.presentation_contracts import SchematicPatchOperation
from ..sch.pins import list_pin_locations
from ..sch.schematic import read_graph
from ..runtime.server_core import (batch_diagnostic, bounded_preview, compact_batch_result,
                                   resolve_schematic_path, stale_write_result, write_plan_error)
from .schematic_write_verification import _normalized_sha256, _point_on_grid, _verified_write
from ..core.snapshot_refs import snapshot_matches
from ..runtime.write_plans import (WritePlanError, consume_write_plan, finish_plan_apply,
                                   load_write_plan, persist_write_plan, plan_write_options,
                                   record_dry_run_plan, replay_write_plan)
from .schematic_authoring_tools import power_label_policy_violations

from ..core.hash_utils import file_sha256
from ..sch.schematic_pin_anchors import (SchematicReadCache, anchored_power_symbol_operations,
                                         label_anchor_pin, label_anchor_wire, next_power_reference,
                                         power_attachment_scene, rail_power_lib_id, wire_end_angle)
from ..sch.schematic_power_attachment import plan_pin_power_attachment

def _replay_write_plan(path: Path, plan_id: str, kind: str, dry_run: bool,
                       ) -> tuple[WriteResult, dict[str, Any] | None]:
    return replay_write_plan(path, plan_id, kind, dry_run, _verified_write)


@mcp.tool()
def add_standard_power_symbol(schematic_path: str, rail: str | None = None,
                              position: list[float] | None = None,
                              reference: str | None = None, anchor: dict[str, Any] | None = None,
                              endpoint: Literal["start", "end"] | None = None,
                              lib_id: str | None = None,
                              phase_token: str | None = None,
                              expected_snapshot_sha256: str | None = None,
                              request_id: str | None = None,
                              plan_id: str | None = None,
                              dry_run: bool = True) -> WriteResult:
    """Add one power symbol anchored to a pin mcp_ref or a wire mcp_ref + ``endpoint``.

    A pin anchor applies the shared pose rules: the symbol never faces into the owner body, and a
    PWR_FLAG already on the pin is moved with it to an outward stub
    (reported under ``checks.power_symbol_placement.attachment``).  A wire anchor puts the symbol
    on that wire end, facing the way the wire runs.  ``position`` is a legacy escape hatch.

    ``rail`` is the net name (the symbol's Value).  A project rail without its own ``power:``
    symbol, e.g. a same-voltage independent domain ``+3V3_EXT``, passes ``lib_id`` naming the
    graphic to draw (``power:+3V3``); KiCad names the net by Value, so the nets stay distinct.
    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false`` (no
    other arguments).  Applying the request directly needs ``expected_snapshot_sha256`` and a
    non-empty ``request_id``.
    """
    if plan_id:
        try:
            path = resolve_schematic_path(schematic_path)
            authorize_if_governed(new_context(), path, phase_token, "add_standard_power_symbol",
                                      {"topology_write"})
            if rail is not None:
                raise ValueError("supply either rail and its anchor or plan_id, not both")
        except Exception as exc:
            return WriteResult(success=False, dry_run=dry_run,
                               error=getattr(exc, "code", None) or type(exc).__name__,
                               message=str(exc))
        result, plan = _replay_write_plan(path, plan_id, "add_standard_power_symbol", dry_run)
        if plan is not None:
            result.checks["power_symbol_placement"] = plan["metadata"]["power_symbol_placement"]
        result.request_id = request_id
        return result
    normalized = str(rail or "").strip()
    if not normalized:
        return WriteResult(success=False, dry_run=dry_run, error="ValueError",
                           message="rail is required, or supply plan_id")
    if normalized == "PWR_FLAG":
        return WriteResult(
            success=False, dry_run=dry_run, error="pwr_flag_policy_required",
            message=("PWR_FLAG cannot use the generic power-symbol API; use add_schematic_symbol "
                     "with typed power_flag_intent during topology_write or power_flags"),
        )
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), 
            path, phase_token, "add_standard_power_symbol", {"topology_write"},
        )
        if not dry_run and (not expected_snapshot_sha256 or not str(request_id or "").strip()):
            raise ValueError(
                "write requires plan_id, or expected_snapshot_sha256 and a non-empty request_id"
            )
        existing = {item["reference"] for item in read_graph(path)["symbols"]}
        chosen_reference = next_power_reference(existing, reference)
        operations, args, attachment = anchored_power_symbol_operations(
            path, normalized, chosen_reference, anchor, position, endpoint=endpoint, lib_id=lib_id,
        )
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run,
                           error=getattr(exc, "code", None) or type(exc).__name__, message=str(exc))
    result = _verified_write(
        path, operations, dry_run, False,
        expected_snapshot_sha256=expected_snapshot_sha256,
    )
    result.request_id = request_id
    result.operation_id = f"op-{uuid.uuid4().hex}" if request_id else None
    placement = {
        "anchored": anchor is not None, "anchor": anchor,
        "position": args["position"], "angle": args["angle"], "attachment": attachment,
    }
    result.checks["power_symbol_placement"] = {**placement, "apply_required": bool(dry_run)}
    return record_dry_run_plan(result, path, "add_standard_power_symbol", operations,
                               preserve_topology=False,
                               metadata={"power_symbol_placement": placement})


_POWER_WRITE_PLAN_KIND = "batch_add_standard_power_symbols"


@mcp.tool()
def batch_add_standard_power_symbols(schematic_path: str, symbols: list[dict[str, Any]] = [],
                                     phase_token: str | None = None,
                                     expected_snapshot_sha256: str | None = None,
                                     request_id: str | None = None,
                                     plan_id: str | None = None,
                                     dry_run: bool = True, max_returned: MaxReturned = 20) -> dict[str, Any]:
    """Atomically preview or add power symbols with a bounded response and artifact-backed detail.

    ``symbols`` items: ``{rail, anchor, endpoint?, lib_id?, reference?}``.  ``anchor`` is a pin
    mcp_ref, or a wire mcp_ref with ``endpoint`` ``start``/``end`` (the symbol sits on that wire
    end).  ``rail`` is the net name (Value); a project rail with no ``power:<rail>`` symbol
    (``+3V3_EXT``) passes ``lib_id`` naming the graphic (``power:+3V3``).

    A declared PWR_FLAG is ``{rail: "PWR_FLAG", anchor: <source pin mcp_ref>, power_flag_intent}``
    (the same typed intent as ``add_schematic_symbol``).  Requests on one pin are posed together,
    so a rail and its flag share a slot whatever their order; the intent is checked against the
    topology the whole batch produces.

    A successful dry run returns ``plan_id``.  Apply it with ``plan_id`` and ``dry_run=false``
    instead of resending ``symbols``: the plan carries the snapshot binding the server validated,
    is refused once the schematic moves, and applies only once (``request_id`` is optional and
    only echoed).  Applying ``symbols`` directly needs ``expected_snapshot_sha256`` and a
    non-empty ``request_id``.
    """
    path = resolve_schematic_path(schematic_path)
    try:
        authorize_if_governed(new_context(), 
            path, phase_token, "batch_add_standard_power_symbols", {"topology_write"},
        )
        bounded_preview([], max_returned)
        if plan_id:
            if symbols:
                raise ValueError("supply either symbols or plan_id, not both")
            plan = load_write_plan(path, plan_id, _POWER_WRITE_PLAN_KIND, file_sha256(path))
            return _apply_power_symbol_plan(path, plan, request_id, dry_run, max_returned)
        if not dry_run and (not expected_snapshot_sha256 or not str(request_id or "").strip()):
            raise ValueError(
                "managed write requires expected_snapshot_sha256 and a non-empty request_id"
            )
        if not symbols:
            raise ValueError("symbols must contain at least one power-symbol request, or a plan_id")
        read_cache = SchematicReadCache(path)
        existing = {item["reference"] for item in read_cache.graph()["symbols"]}
        scene = power_attachment_scene(read_cache)
        operations = []
        placements = []

        def item_failure(index: int, exc: Exception) -> dict[str, Any]:
            item = symbols[index]
            message = str(exc).lower()
            if getattr(exc, "code", None):
                field_name, expected_value = "anchor", "pin with an overlap-free power-symbol pose"
            elif "power_flag" in message or "pwr_flag" in message:
                field_name, expected_value = "power_flag_intent", "typed power_flag_intent"
            elif "reference" in message or "duplicate" in message:
                field_name, expected_value = "reference", "unique schematic reference string"
            elif "lib_id" in message or "library symbol" in message:
                field_name, expected_value = "lib_id", "single-pin power: symbol drawing the rail"
            elif "anchor" in message or "endpoint" in message:
                field_name, expected_value = "anchor", "pin mcp_ref, or wire mcp_ref with endpoint"
            elif "position" in message:
                field_name, expected_value = "position", "two-element [x, y] position"
            else:
                field_name, expected_value = "rail", "standard power rail string"
            diagnostic = batch_diagnostic(
                index=index, field_path=f"symbols[{index}].{field_name}",
                expected=expected_value, received=(item.get(field_name)
                                                   if isinstance(item, dict) else item),
                valid_items=len(placements), invalid_items=[index],
            )
            result = WriteResult(
                success=False, dry_run=dry_run,
                error=getattr(exc, "code", None) or "batch_preflight_failed",
                message=str(exc), **diagnostic,
            )
            return compact_batch_result(
                result, path, "batch-power-symbol-placement",
                requested_count=len(symbols),
            )

        # A rail symbol and the PWR_FLAG on the same pin are posed together, whatever their order
        # in the request, so the flag never has to squeeze in beside an already-placed rail.
        steps: list[Any] = []
        pin_groups: dict[tuple[str, str], dict[str, Any]] = {}
        flag_requests: list[dict[str, Any]] = []
        for index, item in enumerate(symbols):
            try:
                if not isinstance(item, dict):
                    raise ValueError("power-symbol request must be an object")
                rail = str(item.get("rail") or "").strip()
                if not rail:
                    raise ValueError("rail must be a standard rail, or PWR_FLAG with power_flag_intent")
                is_flag = rail == "PWR_FLAG"
                anchor = item.get("anchor")
                if is_flag:
                    intent = item.get("power_flag_intent")
                    if hasattr(intent, "model_dump"):
                        intent = intent.model_dump()
                    if not isinstance(intent, dict):
                        raise ValueError("PWR_FLAG requires a typed power_flag_intent")
                    if not isinstance(anchor, dict) or anchor.get("kind") != "pin":
                        raise ValueError("PWR_FLAG requires an anchor pin mcp_ref on its source pin")
                reference = next_power_reference(existing, item.get("reference"),
                                                 prefix="#FLG" if is_flag else "#PWR")
                existing.add(reference)
                if is_flag:
                    flag_requests.append({"index": index, "reference": reference, "intent": intent})
                if isinstance(anchor, dict) and anchor.get("kind") == "pin":
                    if item.get("position") is not None or item.get("endpoint") is not None:
                        raise ValueError("a pin anchor takes neither position nor endpoint")
                    pin = label_anchor_pin(path, anchor, read_cache)
                    key = (str(pin["reference"]), str(pin["number"]))
                    if key not in pin_groups:
                        pin_groups[key] = {"pin": pin, "members": []}
                        steps.append(key)
                    pin_groups[key]["members"].append({
                        "index": index, "reference": reference, "rail": rail, "anchor": anchor,
                        "lib_id": ("power:PWR_FLAG" if is_flag else
                                   rail_power_lib_id(path, rail, read_cache, item.get("lib_id"))),
                    })
                else:
                    steps.append((index, reference))
            except Exception as exc:
                return item_failure(index, exc)
        for step in steps:
            if isinstance(step, tuple) and isinstance(step[0], int):
                index, reference = step
                item = symbols[index]
                try:
                    item_operations, args, attachment = anchored_power_symbol_operations(
                        path, str(item["rail"]).strip(), reference, item.get("anchor"),
                        item.get("position"), read_cache, scene,
                        endpoint=item.get("endpoint"), lib_id=item.get("lib_id"),
                    )
                except Exception as exc:
                    return item_failure(index, exc)
                operations.extend(item_operations)
                placements.append({"request_index": index, "reference": reference,
                                   "rail": item["rail"], "lib_id": args["lib_id"],
                                   "position": args["position"], "angle": args["angle"],
                                   "anchored": item.get("anchor") is not None,
                                   "attachment": attachment})
                continue
            group = pin_groups[step]
            try:
                plan = plan_pin_power_attachment(scene, group["pin"], [
                    {"lib_id": member["lib_id"], "reference": member["reference"],
                     "value": member["rail"]} for member in group["members"]])
            except Exception as exc:
                return item_failure(group["members"][-1]["index"], exc)
            operations.extend(plan["operations"])
            added = {operation["arguments"]["reference"]: operation["arguments"]
                     for operation in plan["operations"] if operation["op"] == "add_symbol"}
            for member in group["members"]:
                args = added[member["reference"]]
                placements.append({"request_index": member["index"],
                                   "reference": member["reference"], "rail": member["rail"],
                                   "lib_id": args["lib_id"], "position": args["position"],
                                   "angle": args["angle"], "anchored": True,
                                   "attachment": plan["placement"]})
        placements.sort(key=lambda placement: placement["request_index"])
        if flag_requests:
            rejected = _batch_power_flag_findings(path, operations, flag_requests)
            if rejected:
                index, findings = rejected
                return item_failure(index, ValueError(
                    f"PWR_FLAG policy rejected placement: {findings}"))
    except Exception as exc:
        result = WriteResult(success=False, dry_run=dry_run,
                             error=getattr(exc, "code", None) or type(exc).__name__, message=str(exc))
        return compact_batch_result(result, path, "batch-power-symbol-placement",
                                     requested_count=len(symbols), max_returned=max_returned)
    plan = persist_write_plan(path, _POWER_WRITE_PLAN_KIND, operations, file_sha256(path),
                              metadata={"placements": placements})
    result = _verified_write(
        path, operations, dry_run, False,
        expected_snapshot_sha256=expected_snapshot_sha256,
    )
    result.request_id = request_id
    result.operation_id = f"op-{uuid.uuid4().hex}" if request_id else None
    result.checks["batch_power_symbol_placement"] = {
        "atomic": True, "count": len(placements), "placements": placements,
        "apply_required": bool(dry_run),
    }
    if dry_run and result.success:
        result.message = ("preview only; apply this batch with plan_id and request_id, "
                          "or resend it with dry_run=false")
    if result.success and not dry_run:
        consume_write_plan(path, plan["plan_id"], {"applied_by": "symbols",
                                                   "after_snapshot_sha256": result.after_snapshot_sha256})
    return compact_batch_result(
        result, path, "batch-power-symbol-placement", requested_count=len(symbols),
        selected_count=len(placements), selected_placements=placements if dry_run else None,
        plan_id=plan["plan_id"] if result.success else None, max_returned=max_returned,
    )


def _batch_power_flag_findings(path: Path, operations: list[dict[str, Any]],
                               flag_requests: list[dict[str, Any]]
                               ) -> tuple[int, list[dict[str, Any]]] | None:
    """Validate each batch PWR_FLAG's typed intent against the topology the batch produces.

    A flag declared together with its rail symbol has no rail to stand on before the batch, so the
    policy is checked on a scratch copy with every planned operation applied: the source pin must
    be on the declared rail, the rail must have no real power output, and the flag must land on
    that rail.  Returns the first offending request index and its findings.
    """
    fd, name = tempfile.mkstemp(prefix=f".{path.stem}.power-flags-", suffix=".kicad_sch",
                                dir=path.parent)
    os.close(fd)
    candidate = Path(name)
    try:
        shutil.copy2(path, candidate)
        apply_operations(candidate, operations, dry_run=False)
        topology = cli_netlist(candidate)["topology"]
        pins = list_pin_locations(candidate)
        flag_rails = power_flag_rails(read_graph(candidate), pins)
    finally:
        candidate.unlink(missing_ok=True)
    pin_types = {(str(pin["reference"]), str(pin["number"])): str(pin.get("type") or "")
                 for pin in pins}
    for request in flag_requests:
        reference, intent = request["reference"], request["intent"]
        findings = validate_power_flag_intent(
            topology, pin_types, intent, flag_reference=reference,
            flagged_rails=(rail for other, rail in flag_rails.items() if other != reference and rail),
        )
        expected = str(intent.get("rail") or "").lstrip("/")
        if flag_rails.get(reference) != expected:
            findings.append({"code": "pwr_flag_rail_mismatch", "rule_id": "pwr_flag",
                             "blocking": True, "reference": reference,
                             "expected_rail": expected, "actual_rail": flag_rails.get(reference)})
        if findings:
            return request["index"], findings
    return None


def _apply_power_symbol_plan(path: Path, plan: dict[str, Any], request_id: str | None,
                             dry_run: bool, max_returned: int) -> dict[str, Any]:
    """Write a previously validated power-symbol batch without retransmitting it."""
    placements = plan.get("metadata", {}).get("placements", [])
    result = _verified_write(path, plan["operations"], dry_run, False,
                             expected_snapshot_sha256=plan["base_snapshot_sha256"])
    result.request_id = request_id
    result.operation_id = f"op-{uuid.uuid4().hex}" if request_id else None
    result.checks["batch_power_symbol_placement"] = {
        "atomic": True, "count": len(placements), "placements": placements,
        "apply_required": bool(dry_run), "plan_id": plan["plan_id"], "revalidated": True,
    }
    if result.success and not dry_run:
        consume_write_plan(path, plan["plan_id"], {"applied_by": "plan_id",
                                                   "after_snapshot_sha256": result.after_snapshot_sha256})
    return compact_batch_result(
        result, path, "batch-power-symbol-placement", requested_count=len(placements),
        selected_count=len(placements), selected_placements=placements if dry_run else None,
        plan_id=plan["plan_id"], max_returned=max_returned,
    )


@mcp.tool()
def batch_delete_schematic_symbols(schematic_path: str,
                                   targets: list[dict[str, Any]] | None = None,
                                   phase_token: str | None = None,
                                   plan_id: str | None = None,
                                   dry_run: bool = True) -> dict[str, Any]:
    """Atomically delete component references or legacy UUID-backed symbol refs.

    ``targets`` items: ``{kind: "symbol", locator: {reference: "#PWR012"}}`` (a symbol mcp_ref
    as returned by the read tools), or ``{kind: "symbol", uuid}``.  Power symbols are deleted the
    same way as components.

    In a managed generation workflow this is a topology edit (for example replacing the power
    symbol on a connector pin), so it needs the active ``topology_write`` phase token.  A
    successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false`` (no
    targets).
    """
    path = resolve_schematic_path(schematic_path)
    targets = targets or []
    try:
        authorize_if_governed(new_context(), path, phase_token, "batch_delete_schematic_symbols",
                                  {"topology_write"})
        if plan_id:
            if targets:
                raise ValueError("supply either targets or plan_id, not both")
            result, plan = _replay_write_plan(path, plan_id, "batch_delete_schematic_symbols",
                                              dry_run)
            count = len(plan["operations"]) if plan else 0
            return compact_batch_result(result, path, "batch-symbol-deletion",
                                         requested_count=count, selected_count=count,
                                         plan_id=plan_id if plan else None)
        if not targets:
            raise ValueError("targets must contain at least one symbol reference, or plan_id")
        invalid_index = next(
            (index for index, target in enumerate(targets)
             if not isinstance(target, dict) or target.get("kind") != "symbol"),
            None,
        )
        if invalid_index is not None:
            target = targets[invalid_index]
            diagnostic = batch_diagnostic(
                index=invalid_index, field_path=f"targets[{invalid_index}].kind",
                expected="symbol", received=(target.get("kind") if isinstance(target, dict) else target),
                valid_items=invalid_index, invalid_items=[invalid_index],
            )
            result = WriteResult(
                success=False, dry_run=dry_run, error="batch_preflight_failed",
                message="each target must be a symbol reference or symbol selector", **diagnostic,
            )
            return compact_batch_result(
                result, path, "batch-symbol-deletion", requested_count=len(targets),
            )
        graph = SchematicReadCache(path).graph()
        by_uuid = {str(symbol.get("uuid") or ""): symbol for symbol in graph["symbols"]}
        by_reference = {str(symbol.get("reference") or ""): symbol for symbol in graph["symbols"]}
        normalized_targets: list[dict[str, Any]] = []
        for index, target in enumerate(targets):
            try:
                target_uuid = str(target.get("uuid") or "")
                locator = target.get("locator", {})
                reference = str(
                    locator.get("reference") or target.get("reference") or target.get("alias") or ""
                )
                symbol = by_uuid.get(target_uuid) if target_uuid else by_reference.get(reference)
                if not symbol or (locator.get("reference")
                                  and locator["reference"] != symbol.get("reference")):
                    raise ValueError(
                        "symbol target is stale, missing, ambiguous, or does not match its locator"
                    )
                normalized_targets.append({
                    "kind": "symbol", "uuid": symbol.get("uuid"),
                    "locator": {"reference": symbol.get("reference")},
                })
            except Exception as exc:
                diagnostic = batch_diagnostic(
                    index=index, field_path=f"targets[{index}]",
                    expected="existing symbol UUID or reference selector", received=target,
                    valid_items=len(normalized_targets), invalid_items=[index],
                )
                result = WriteResult(
                    success=False, dry_run=dry_run, error="batch_preflight_failed",
                    message=str(exc), **diagnostic,
                )
                return compact_batch_result(
                    result, path, "batch-symbol-deletion", requested_count=len(targets),
                )
        operations = [{"op": "delete_symbol", "target": target} for target in normalized_targets]
    except Exception as exc:
        result = WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
        return compact_batch_result(result, path, "batch-symbol-deletion",
                                     requested_count=len(targets))
    result = record_dry_run_plan(_verified_write(path, operations, dry_run, False), path,
                                 "batch_delete_schematic_symbols", operations,
                                 preserve_topology=False)
    return compact_batch_result(result, path, "batch-symbol-deletion",
                                 requested_count=len(targets), selected_count=len(targets),
                                 plan_id=result.plan_id)


@mcp.tool()
def annotate_schematic(schematic_path: str, dry_run: bool = True) -> WriteResult:
    """Fill only unannotated references while preserving every existing reference."""
    return _verified_write(resolve_schematic_path(schematic_path), [{"op": "annotate_symbols"}], dry_run, False)


@mcp.tool()
def autoplace_schematic_fields(schematic_path: str, references: list[str] | None = None,
                               block_id: str | None = None, phase_token: str | None = None,
                               plan_id: str | None = None, dry_run: bool = True) -> WriteResult:
    """Place visible fields beside each symbol on the side with the least overlap.

    Without ``references``/``block_id`` every non-power symbol is placed.  ``references`` (U3, R2)
    and/or ``block_id`` (a native group name) limit the pass; fields outside it stay put and act
    as obstacles.  Electrical geometry is untouched.  A successful dry run returns ``plan_id``;
    apply with ``plan_id`` and ``dry_run=false`` (no other arguments).
    """
    path = resolve_schematic_path(schematic_path)
    try:
        authorize_if_governed(new_context(), path, phase_token, "autoplace_schematic_fields", {"presentation"})
        if plan_id:
            if references is not None or block_id is not None:
                raise ValueError("supply either references/block_id or plan_id, not both")
            return _replay_write_plan(path, plan_id, "autoplace_schematic_fields", dry_run)[0]
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    arguments = {key: value for key, value in (("references", references), ("block_id", block_id))
                 if value is not None}
    operations = [{"op": "autoplace_fields", "arguments": arguments}]
    return record_dry_run_plan(_verified_write(path, operations, dry_run, True), path,
                               "autoplace_schematic_fields", operations, preserve_topology=True)


def _patch_operations(path: Path, operations: list[Any]) -> list[dict[str, Any]]:
    """Plain dicts, with each ``set_graphic_geometry`` alias target resolved to its UUID."""
    dumped = [item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else dict(item)
              for item in operations]
    graphic = [item for item in dumped if item.get("op") == "set_graphic_geometry"
               and not is_kicad_uuid((item.get("target") or {}).get("uuid"))]
    if graphic:
        registry = build_object_alias_registry(path)
        for item in graphic:
            resolved = resolve_alias(item.get("target") or {}, registry)
            if registry["kinds"].get(resolved) not in {"rectangle", "text"}:
                raise ValueError("set_graphic_geometry targets a sheet rectangle or text")
            item["target"] = {"uuid": resolved}
    return dumped


@mcp.tool()
def apply_schematic_patch(schematic_path: str, operations: list[SchematicPatchOperation],
                          preserve_topology: bool = False, dry_run: bool = True) -> WriteResult:
    """Plan or atomically apply structured primitive edits with netlist and ERC verification.

    ``operations`` take the ops and shapes of ``apply_atomic_schematic_patch``.
    """
    path = resolve_schematic_path(schematic_path)
    try:
        operations = _patch_operations(path, operations)
    except ValueError as exc:
        return WriteResult(success=False, dry_run=dry_run, error="invalid_target", message=str(exc))
    for operation in operations:
        if operation.get("op") == "add_label":
            return WriteResult(success=False, dry_run=dry_run,
                               error="validated_high_level_tool_required",
                               message=("label placement requires add_schematic_net_label with "
                                        "a pin or wire mcp_ref anchor"))
        if operation.get("op") == "add_symbol" or (
            operation.get("op") == "edit_symbol_properties" and
            "Footprint" in operation.get("arguments", {}).get("properties", {})
        ):
            return WriteResult(success=False, dry_run=dry_run, error="validated_high_level_tool_required",
                               message="symbol creation and footprint edits require library/receipt validation")
    return _verified_write(path, operations, dry_run, preserve_topology)


_TARGETED_PATCH_OPERATIONS = {
    "delete_wire", "delete_label", "delete_no_connect", "delete_junction", "delete_text",
    "delete_rectangle", "edit_symbol_properties", "set_field_position", "set_field_visibility", "transform_symbol",
    "delete_symbol", "set_symbol_attributes", "set_graphic_geometry",
}


def _stable_patch_targets(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    invalid = []
    for index, operation in enumerate(operations):
        if operation.get("op") not in _TARGETED_PATCH_OPERATIONS:
            continue
        target = operation.get("target") or {}
        if not target.get("uuid") and not target.get("alias") and not target.get("reference") \
                and not target.get("locator"):
            invalid.append({"index": index, "op": operation.get("op"),
                            "reason": "target must contain a reference, alias, locator or legacy UUID"})
    return invalid


@mcp.tool()
def apply_atomic_schematic_patch(
    schematic_path: str, operations: list[SchematicPatchOperation], expected_snapshot_sha256: str,
    request_id: str, preserve_topology: bool = False, dry_run: bool = True,
) -> WriteResult:
    """CAS-protected atomic patch; targets may use references/locators or legacy mcp_refs.

    ``op`` is one of the published names; an unknown one is rejected with the list.
    ``set_graphic_geometry`` moves/resizes a sheet rectangle or block frame (``start``/``end``) or
    a text (``position``); ``snap_to_grid: true`` snaps the given or current coordinates to the
    1.27 mm grid. Its target is ``{alias}`` (e.g. ``rectangle:1``) or ``{uuid}``. A graphic edit
    leaves the circuit unchanged, so it keeps the semantic handoff and sch-review fresh.
    Labels are added with ``add_schematic_net_label``, not here.
    """
    path = resolve_schematic_path(schematic_path)
    try:
        operations = _patch_operations(path, operations)
    except ValueError as exc:
        return WriteResult(success=False, dry_run=dry_run, error="invalid_target", message=str(exc),
                           expected_snapshot_sha256=expected_snapshot_sha256, request_id=request_id)
    if any(operation.get("op") == "add_label" for operation in operations):
        return WriteResult(success=False, dry_run=dry_run,
                           error="validated_high_level_tool_required",
                           message=("label placement requires add_schematic_net_label with "
                                    "a pin or wire mcp_ref anchor"),
                           expected_snapshot_sha256=expected_snapshot_sha256,
                           request_id=request_id)
    invalid = _stable_patch_targets(operations)
    if invalid:
        return WriteResult(success=False, dry_run=dry_run, error="stable_target_required",
                           message="atomic patch target validation failed",
                           expected_snapshot_sha256=expected_snapshot_sha256,
                           request_id=request_id, checks={"invalid_targets": invalid})
    operation_id = f"op-{uuid.uuid4().hex}"
    result = _verified_write(
        path, operations, dry_run, preserve_topology,
        expected_snapshot_sha256=expected_snapshot_sha256,
    )
    result.request_id = request_id
    result.operation_id = operation_id
    result.checks["atomic_patch"] = {
        "schema_version": "atomic_schematic_patch.v1", "request_id": request_id,
        "operation_id": operation_id, "state": "completed" if result.success else "rejected",
        "queue_fence": expected_snapshot_sha256,
    }
    return result


@mcp.tool()
def add_schematic_wire(schematic_path: str, start: list[float] | None = None,
                       end: list[float] | None = None, phase_token: str | None = None,
                       plan_id: str | None = None, dry_run: bool = True) -> WriteResult:
    """Add one exact wire segment.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    path = resolve_schematic_path(schematic_path)
    try:
        authorize_if_governed(new_context(), path, phase_token, "add_schematic_wire", {"topology_write"})
        if plan_id:
            if start is not None or end is not None:
                raise ValueError("supply either start/end or plan_id, not both")
            return _replay_write_plan(path, plan_id, "add_schematic_wire", dry_run)[0]
        if start is None or end is None:
            raise ValueError("start and end are required, or supply plan_id")
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    operations = [{"op": "add_wire", "arguments": {"start": start, "end": end}}]
    return record_dry_run_plan(_verified_write(path, operations, dry_run, False), path,
                               "add_schematic_wire", operations, preserve_topology=False)


def _label_collision_index(path: Path, graph: dict[str, Any],
                           read_cache: SchematicReadCache | None = None) -> dict[tuple[float, float], list[dict[str, Any]]]:
    index: dict[tuple[float, float], list[dict[str, Any]]] = {}

    def add(position: list[float], item: dict[str, Any]) -> None:
        index.setdefault(tuple(position), []).append(item)

    for kind in ("labels", "junctions", "no_connects"):
        for item in graph[kind]:
            if item.get("position"):
                add(item["position"], {"kind": kind[:-1] if kind.endswith("s") else kind,
                                       "mcp_ref": item.get("mcp_ref")})
    for pin in (read_cache.pins() if read_cache else list_pin_locations(path)):
        add(pin["position"], {"kind": "pin", "mcp_ref": pin["mcp_ref"]})
    for wire in graph["wires"]:
        for endpoint in ("start", "end"):
            add(wire[endpoint], {"kind": "wire_endpoint", "endpoint": endpoint,
                                 "wire": wire["mcp_ref"]})
    return index


def _candidate_collisions(candidate: dict[str, Any], index: dict[tuple[float, float], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    collisions = list(index.get(tuple(candidate["position"]), []))
    own_wire_uuid = candidate.get("allow_wire_uuid")
    return [item for item in collisions
            if not (item["kind"] == "wire_endpoint" and
                    item["wire"].get("uuid") == own_wire_uuid)]


def _stub_lengths(preferred: int) -> list[int]:
    if isinstance(preferred, bool) or not isinstance(preferred, int) or not 1 <= preferred <= 16:
        raise ValueError("stub_grid_steps must be an integer between 1 and 16")
    return [preferred] + [length for length in range(1, 17) if length != preferred]


def _resolve_net_label_request(path: Path, request: dict[str, Any],
                               index: dict[tuple[float, float], list[dict[str, Any]]],
                               read_cache: SchematicReadCache | None = None) -> dict[str, Any]:
    anchor = request.get("anchor")
    if not isinstance(anchor, dict) or anchor.get("kind") not in {"pin", "wire"}:
        raise ValueError("anchor must be a pin or wire mcp_ref")
    endpoint = request.get("endpoint")
    label_type = request.get("label_type", "label")
    if label_type not in {"label", "global_label", "hierarchical_label"}:
        raise ValueError("unsupported label_type")
    if endpoint not in {None, "start", "end"}:
        raise ValueError("endpoint must be start or end")
    graph = read_cache.graph() if read_cache else read_graph(path)
    candidates: list[dict[str, Any]] = []
    rebound = False

    if anchor["kind"] == "pin":
        if endpoint is not None:
            raise ValueError("endpoint applies only to a wire anchor")
        pin = label_anchor_pin(path, anchor, read_cache)
        start = [float(value) for value in pin["position"]]
        attached = [(wire, side) for wire in graph["wires"] for side in ("start", "end")
                    if wire[side] == start]
        if attached:
            # The wire point on the pin is not a usable label location.  Rebind to
            # its remote endpoint, which is exactly the endpoint a caller would
            # have had to discover after the pin was connected.
            for wire, side in attached:
                remote = "end" if side == "start" else "start"
                position, other = list(wire[remote]), list(wire[side])
                candidates.append({"source": "wired_pin_endpoint", "anchor_kind": "wire",
                                   "anchor": wire["mcp_ref"], "endpoint": remote,
                                   "position": position, "angle": wire_end_angle(other, position),
                                   "allow_wire_uuid": wire.get("uuid"),
                                   "migrated_from_pin": pin["mcp_ref"]})
        else:
            angle = int(pin["outward_angle"]) % 360
            delta = {0: (1.27, 0.0), 90: (0.0, -1.27), 180: (-1.27, 0.0),
                     270: (0.0, 1.27)}.get(angle)
            if delta is None:
                raise ValueError("pin outward angle must be cardinal")
            for length in _stub_lengths(request.get("stub_grid_steps", 2)):
                position = [round(start[0] + delta[0] * length, 6),
                            round(start[1] + delta[1] * length, 6)]
                if not _point_on_grid(start) or not _point_on_grid(position):
                    raise ValueError("resolved pin stub is off the 1.27 mm grid")
                candidates.append({"source": "pin_stub", "anchor_kind": "pin", "anchor": pin["mcp_ref"],
                                   "position": position, "angle": angle,
                                   "stub": {"start": start, "end": position, "grid_steps": length}})
    else:
        wire, rebound = label_anchor_wire(path, anchor, read_cache)
        endpoints = [endpoint] if endpoint else ["start", "end"]
        for side in endpoints:
            position = list(wire[side])
            other = list(wire["end" if side == "start" else "start"])
            if not _point_on_grid(position):
                raise ValueError("resolved wire endpoint is off the 1.27 mm grid")
            candidates.append({"source": "wire_endpoint", "anchor_kind": "wire", "anchor": wire["mcp_ref"],
                               "endpoint": side, "position": position,
                               "angle": wire_end_angle(other, position),
                               "allow_wire_uuid": wire.get("uuid")})

    for candidate in candidates:
        candidate["conflicts"] = _candidate_collisions(candidate, index)
        candidate["available"] = not candidate["conflicts"]
        candidate.pop("allow_wire_uuid", None)
    return {"anchor": candidates[0]["anchor"] if candidates else anchor,
            "anchor_rebound": rebound, "candidates": candidates}


def _resolve_net_label_anchors(path: Path, labels: list[dict[str, Any]]) -> dict[str, Any]:
    read_cache = SchematicReadCache(path)
    graph = read_cache.graph()
    index = _label_collision_index(path, graph, read_cache)
    resolved = []
    for request_index, request in enumerate(labels):
        report: dict[str, Any] = {"request_index": request_index}
        try:
            if not isinstance(request, dict):
                raise ValueError("each label request must be an object")
            report.update(_resolve_net_label_request(path, request, index, read_cache))
        except Exception as exc:
            report.update({"error": type(exc).__name__, "message": str(exc), "candidates": []})
        resolved.append(report)
    return {"schema_version": "net_label_anchor_resolution.v1", "schematic_path": str(path),
            "snapshot_sha256": graph["file_sha256"], "labels": resolved}


@mcp.tool()
def resolve_net_label_anchors(schematic_path: str, labels: list[NetLabelRequest],
                              expected_snapshot_sha256: str | None = None) -> dict[str, Any]:
    """Resolve typed pin/wire anchors; wire requests require endpoint, pin requests forbid it."""
    path = resolve_schematic_path(schematic_path)
    labels = [item.model_dump() if hasattr(item, "model_dump") else item for item in labels]
    expected = _normalized_sha256(expected_snapshot_sha256) if expected_snapshot_sha256 else None
    current = file_sha256(path)
    if expected and not snapshot_matches(current, expected):
        stale = stale_write_result(
            dry_run=True, expected=expected, current=current,
            message="schematic snapshot does not match expected_snapshot_sha256",
        )
        return {
            **stale.model_dump(mode="json"),
            "schema_version": "net_label_anchor_resolution.v1",
            "labels": [],
        }
    report = _resolve_net_label_anchors(path, labels)
    report["success"] = not any(item.get("error") for item in report["labels"])
    return report


def _candidate_placement(request: dict[str, Any], candidate: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    label_type = request.get("label_type", "label")
    operations: list[dict[str, Any]] = []
    if stub := candidate.get("stub"):
        operations.append({"op": "add_wire", "arguments": {"start": stub["start"], "end": stub["end"]}})
    operations.append({"op": "add_label", "arguments": {
        "text": request["text"], "position": candidate["position"], "label_type": label_type,
        "angle": candidate["angle"],
    }})
    placement = {"schema_version": "net_label_anchor_placement.v1",
                 "anchor_kind": candidate["anchor_kind"], "anchor": candidate["anchor"],
                 "position": candidate["position"], "angle": candidate["angle"], "grid_mm": 1.27,
                 "coordinate_provider": ("deterministic_pin_stub_resolver" if stub
                                         else "deterministic_wire_endpoint_resolver")}
    if stub:
        placement["stub"] = stub
    if candidate.get("endpoint"):
        placement["endpoint"] = candidate["endpoint"]
    if candidate.get("migrated_from_pin"):
        placement["migrated_from_pin"] = candidate["migrated_from_pin"]
    return operations, placement


_NET_LABEL_WRITE_PLAN_KIND = "batch_add_schematic_net_labels"


@mcp.tool()
def batch_add_schematic_net_labels(
    schematic_path: str, labels: list[NetLabelRequest] = [], phase_token: str | None = None,
    expected_snapshot_sha256: str | None = None, plan_id: str | None = None,
    dry_run: bool = True, max_returned: MaxReturned = 20,
) -> dict[str, Any]:
    """Atomically place signal labels; standard power rails require their KiCad symbols.

    A successful dry run returns ``plan_id``; apply it instead of resending ``labels``.  The plan
    is bound to the snapshot it was validated against and can only be applied once.
    """
    path = resolve_schematic_path(schematic_path)
    labels = [item.model_dump() if hasattr(item, "model_dump") else item for item in labels]
    try:
        bounded_preview([], max_returned)
        authorize_if_governed(new_context(), path, phase_token, "batch_add_schematic_net_labels", {"topology_write"})
        if plan_id:
            if labels:
                raise ValueError("supply either labels or plan_id, not both")
            plan = load_write_plan(path, plan_id, _NET_LABEL_WRITE_PLAN_KIND, file_sha256(path))
            return _apply_net_label_plan(path, plan, dry_run, max_returned)
        if not labels:
            raise ValueError("labels must contain at least one label request, or a plan_id")
        for index, request in enumerate(labels):
            if (not isinstance(request, dict)
                    or not isinstance(request.get("text"), str)
                    or not request["text"]):
                received = request.get("text") if isinstance(request, dict) else request
                diagnostic = batch_diagnostic(
                    index=index, field_path=f"labels[{index}].text",
                    expected="non-empty label text string", received=received,
                    valid_items=index, invalid_items=[index],
                )
                result = WriteResult(
                    success=False, dry_run=dry_run, error="batch_preflight_failed",
                    message="each label request requires non-empty text", **diagnostic,
                )
                return compact_batch_result(
                    result, path, "batch-net-label-placement",
                    requested_count=len(labels),
                )
        power_labels = power_label_policy_violations(path, labels)
        if power_labels:
            first_rail = power_labels[0]["required_rail"]
            if first_rail == "PWR_FLAG":
                message = ("PWR_FLAG is not a net label; use add_schematic_symbol with typed "
                           "power_flag_intent instead")
                rule = "pwr_flag_requires_typed_symbol"
            else:
                message = (f"{first_rail} must be placed with the standard power:{first_rail} "
                           "symbol; use add_standard_power_symbol instead of a net label")
                rule = "standard_rail_requires_standard_power_symbol"
            result = WriteResult(
                success=False, dry_run=dry_run, error="standard_power_symbol_required",
                message=message,
                blocked_items=power_labels,
                checks={"power_symbol_policy": {
                    "schema_version": "power_symbol_policy.v1",
                    "rule": rule,
                    "violations": power_labels,
                }},
            )
            return compact_batch_result(result, path, "batch-net-label-placement",
                                         requested_count=len(labels))
        expected = _normalized_sha256(expected_snapshot_sha256) if expected_snapshot_sha256 else None
        current = file_sha256(path)
        if expected and not snapshot_matches(current, expected):
            result = stale_write_result(
                dry_run=dry_run, expected=expected, current=current,
                message="schematic snapshot does not match expected_snapshot_sha256",
            )
            return compact_batch_result(result, path, "batch-net-label-placement",
                                         requested_count=len(labels))
        resolution = _resolve_net_label_anchors(path, labels)
    except Exception as exc:
        result = WriteResult(success=False, dry_run=dry_run,
                             error=getattr(exc, "code", None) or type(exc).__name__, message=str(exc))
        return compact_batch_result(result, path, "batch-net-label-placement",
                                     requested_count=len(labels))

    operations: list[dict[str, Any]] = []
    placements: list[dict[str, Any]] = []
    reserved: set[tuple[float, float]] = set()
    blocked: list[dict[str, Any]] = []
    for request, report in zip(labels, resolution["labels"], strict=True):
        candidates = report.get("candidates", [])
        selected = next((candidate for candidate in candidates
                         if candidate["available"] and tuple(candidate["position"]) not in reserved), None)
        if selected is None:
            alternatives = [candidate for candidate in candidates
                            if candidate["available"] and tuple(candidate["position"]) not in reserved]
            conflicts = []
            for candidate in candidates:
                objects = list(candidate.get("conflicts", []))
                if tuple(candidate.get("position", [])) in reserved:
                    objects.append({"kind": "pending_batch_label",
                                    "position": candidate["position"]})
                if objects:
                    conflicts.append({"position": candidate.get("position"), "objects": objects})
            report["selection_error"] = "no_collision_free_anchor"
            blocked.append({"request_index": report["request_index"], "text": request.get("text"),
                            "conflicts": conflicts,
                            "alternative_candidates": alternatives})
            continue
        reserved.add(tuple(selected["position"]))
        report["selected_candidate"] = selected
        candidate_operations, placement = _candidate_placement(request, selected)
        operations.extend(candidate_operations)
        placements.append(placement)
    if blocked:
        first_error = next((item.get("message") for item in resolution["labels"] if item.get("error")), None)
        first_index = int(blocked[0].get("request_index", 0))
        diagnostic = batch_diagnostic(
            index=first_index, field_path=f"labels[{first_index}].anchor",
            expected="resolvable pin or wire anchor with a collision-free endpoint",
            received=labels[first_index].get("anchor") if isinstance(labels[first_index], dict) else labels[first_index],
            valid_items=len(placements), invalid_items=[
                int(item.get("request_index", 0)) for item in blocked
            ],
        )
        result = WriteResult(success=False, dry_run=dry_run, error="net_label_anchor_unresolvable",
                             message=first_error or "one or more labels have no collision-free anchor",
                             blocked_items=blocked,
                             checks={"net_label_anchor_resolution": resolution},
                             **diagnostic)
        return compact_batch_result(result, path, "batch-net-label-placement",
                                     requested_count=len(labels))

    plan = persist_write_plan(path, _NET_LABEL_WRITE_PLAN_KIND, operations, file_sha256(path),
                              metadata={"placements": placements})
    result = _verified_write(path, operations, dry_run, False,
                             expected_snapshot_sha256=expected_snapshot_sha256)
    result.checks["net_label_anchor_resolution"] = resolution
    result.checks["net_label_placements"] = placements
    result.checks["batch_net_label_placement"] = {
        "schema_version": "batch_net_label_placement.v1", "count": len(placements),
        "atomic": True,
    }
    if result.success and not dry_run:
        consume_write_plan(path, plan["plan_id"], {"applied_by": "labels",
                                                   "after_snapshot_sha256": result.after_snapshot_sha256})
    return compact_batch_result(
        result, path, "batch-net-label-placement", requested_count=len(labels),
        # counts.selected reports what the call planned or wrote; only the verbose per-label
        # preview is dry-run-only.  Reporting 0 on apply made a successful write look like a no-op.
        selected_count=len(placements),
        selected_placements=placements if dry_run else None,
        plan_id=plan["plan_id"] if result.success else None, max_returned=max_returned,
    )


def _apply_net_label_plan(path: Path, plan: dict[str, Any], dry_run: bool,
                          max_returned: int) -> dict[str, Any]:
    """Write a previously validated net-label batch without retransmitting it."""
    placements = plan.get("metadata", {}).get("placements", [])
    result = _verified_write(path, plan["operations"], dry_run, False,
                             expected_snapshot_sha256=plan["base_snapshot_sha256"])
    result.checks["net_label_placements"] = placements
    result.checks["batch_net_label_placement"] = {
        "schema_version": "batch_net_label_placement.v1", "count": len(placements),
        "atomic": True, "plan_id": plan["plan_id"], "revalidated": True,
    }
    if result.success and not dry_run:
        consume_write_plan(path, plan["plan_id"], {"applied_by": "plan_id",
                                                   "after_snapshot_sha256": result.after_snapshot_sha256})
    return compact_batch_result(
        result, path, "batch-net-label-placement", requested_count=len(placements),
        selected_count=len(placements), selected_placements=placements if dry_run else None,
        plan_id=plan["plan_id"], max_returned=max_returned,
    )


@mcp.tool()
def add_schematic_net_label(
    schematic_path: str, text: str | None = None, anchor: LabelAnchor | None = None,
    endpoint: Literal["start", "end"] | None = None,
    label_type: Literal["label", "global_label", "hierarchical_label"] = "label",
    stub_grid_steps: Annotated[int, Field(ge=1, le=16)] = 2,
    phase_token: str | None = None, expected_snapshot_sha256: str | None = None,
    plan_id: str | None = None, dry_run: bool = True,
) -> WriteResult:
    """Place one label from a typed pin/wire mcp_ref; no caller coordinate is accepted.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    if hasattr(anchor, "model_dump"):
        anchor = anchor.model_dump()
    if plan_id and (text is not None or anchor is not None):
        return WriteResult(success=False, dry_run=dry_run, error="ValueError",
                           message="supply either text/anchor or plan_id, not both")
    if not plan_id and (not text or not isinstance(anchor, dict)):
        return WriteResult(success=False, dry_run=dry_run, error="ValueError",
                           message="text and anchor are required, or supply plan_id")
    if isinstance(anchor, dict) and anchor.get("kind") == "wire" and endpoint is None:
        return WriteResult(success=False, dry_run=dry_run, error="ValueError",
                           message="wire anchor requires endpoint=start or endpoint=end")
    # Keep the compatibility tool's rich one-item receipt while the batch API stays compact.
    path = resolve_schematic_path(schematic_path)
    compact = batch_add_schematic_net_labels(
        schematic_path, [] if plan_id else [{
            "text": text, "anchor": anchor, "endpoint": endpoint,
            "label_type": label_type, "stub_grid_steps": stub_grid_steps,
        }],
        phase_token=phase_token, expected_snapshot_sha256=expected_snapshot_sha256,
        plan_id=plan_id, dry_run=dry_run,
    )
    if "artifact_id" not in compact.get("snapshot", {}):
        return WriteResult(success=False, dry_run=dry_run, error=compact.get("error_code"),
                           error_code=compact.get("error_code"),
                           message=(compact.get("errors") or [{}])[0].get("message"))
    artifact_id = compact["snapshot"]["artifact_id"]
    artifact_path = path.parent / ".kicad-auto" / "read-artifacts" / (
        f"batch-net-label-placement-{artifact_id.rsplit(':', 1)[1]}.json"
    )
    result = WriteResult.model_validate_json(artifact_path.read_text(encoding="utf-8"))
    result.plan_id = compact.get("plan_id")
    placements = result.checks.get("net_label_placements", [])
    if placements:
        result.checks["net_label_placement"] = placements[0]
    return result


@mcp.tool()
def add_no_connect(schematic_path: str, position: list[float] | None = None,
                   pin_mcp_ref: dict[str, Any] | None = None,
                   phase_token: str | None = None,
                   expected_snapshot_sha256: str | None = None,
                   request_id: str | None = None,
                   plan_id: str | None = None,
                   dry_run: bool = True) -> WriteResult:
    """Add an NC marker at an explicit position or, preferably, a structured pin mcp_ref.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``
    instead of resending the marker (``request_id`` is optional and only echoed).  Applying a
    marker directly needs ``expected_snapshot_sha256`` and a non-empty ``request_id``.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), 
            path, phase_token, "add_no_connect",
            {"topology_write", "connectivity_contract"},
        )
        if plan_id:
            if position is not None or pin_mcp_ref is not None:
                raise ValueError("supply either position/pin_mcp_ref or plan_id, not both")
            result = _replay_write_plan(path, plan_id, "add_no_connect", dry_run)[0]
            result.request_id = request_id
            return result
        if not dry_run and (not expected_snapshot_sha256 or not str(request_id or "").strip()):
            raise ValueError(
                "managed write requires plan_id, or expected_snapshot_sha256 and a non-empty "
                "request_id"
            )
        if pin_mcp_ref is not None:
            if position is not None:
                raise ValueError("add_no_connect accepts either position or pin_mcp_ref, not both")
            if pin_mcp_ref.get("kind") != "pin":
                raise ValueError("pin_mcp_ref must have kind=pin")
            position = [float(value) for value in label_anchor_pin(path, pin_mcp_ref)["position"]]
        if not isinstance(position, list) or len(position) != 2:
            raise ValueError("add_no_connect requires a pin_mcp_ref or [x, y] position")
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    operations = [{"op": "add_no_connect", "arguments": {"position": position}}]
    result = _verified_write(
        path, operations, dry_run, False,
        expected_snapshot_sha256=expected_snapshot_sha256,
    )
    result.request_id = request_id
    result.operation_id = f"op-{uuid.uuid4().hex}" if request_id else None
    return record_dry_run_plan(result, path, "add_no_connect", operations,
                               preserve_topology=False)


@mcp.tool()
def apply_safe_erc_fix(schematic_path: str, fix: SafeErcFix | None = None,
                       phase_token: str | None = None, plan_id: str | None = None,
                       dry_run: bool = True) -> WriteResult:
    """Apply only NC, typed PWR_FLAG, or provably isolated power-symbol ERC repairs atomically.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``
    instead of resending ``fix``.
    """
    try:
        if hasattr(fix, "model_dump"):
            fix = fix.model_dump(exclude_none=True)
        path = resolve_schematic_path(schematic_path)
        authorize_if_governed(new_context(), 
            path, phase_token, "apply_safe_erc_fix",
            {"connectivity_contract", "power_flags", "erc_static_roundtrip"},
        )
        if plan_id:
            if fix is not None:
                raise ValueError("supply either fix or plan_id, not both")
            result, plan = _replay_write_plan(path, plan_id, "apply_safe_erc_fix", dry_run)
            if plan is not None:
                result.checks["safe_erc_fix"] = plan["metadata"]["safe_erc_fix"]
            return result
        if not isinstance(fix, dict):
            raise ValueError("fix is required, or supply plan_id")
        operations, check = _safe_erc_fix_operations(path, fix)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run,
                           error=getattr(exc, "code", None) or type(exc).__name__, message=str(exc))
    result = _verified_write(path, operations, dry_run, False)
    result.checks["safe_erc_fix"] = check
    return record_dry_run_plan(result, path, "apply_safe_erc_fix", operations,
                               preserve_topology=False, metadata={"safe_erc_fix": check})


def _safe_erc_fix_operations(path: Path, fix: dict[str, Any],
                             ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The native operations of one safe ERC repair and the check evidence it reports."""
    kind = str(fix.get("kind") or "")
    if kind == "no_connects":
        plan = unused_pin_plan(path, fix.get("required_pins", []), fix.get("references"))
        return plan["operations"], {"kind": kind, "plan": plan}
    if kind == "delete_isolated_power_symbols":
        targets = fix.get("targets")
        if not isinstance(targets, list) or not targets:
            raise ValueError("delete_isolated_power_symbols requires non-empty targets")
        graph = read_graph(path)
        symbols = {item.get("uuid"): item for item in graph["symbols"]}
        symbols_by_reference = {
            str(item.get("reference") or ""): item for item in graph["symbols"]
        }
        wires = graph["wires"]
        labels = graph["labels"]
        normalized_targets: list[dict[str, Any]] = []
        for target in targets:
            if not isinstance(target, dict) or target.get("kind") != "symbol":
                raise ValueError("isolated power-symbol targets must be symbol references")
            locator = target.get("locator", {})
            target_uuid = str(target.get("uuid") or "")
            reference = str(
                locator.get("reference") or target.get("reference") or target.get("alias") or ""
            )
            symbol = symbols.get(target_uuid) if target_uuid else symbols_by_reference.get(reference)
            if not symbol or not str(symbol.get("lib_id") or "").startswith("power:"):
                raise ValueError("safe deletion is limited to existing standard power symbols")
            normalized_targets.append({
                "kind": "symbol", "uuid": symbol.get("uuid"),
                "locator": {"reference": symbol.get("reference")},
            })
            positions = [pin["position"] for pin in list_pin_locations(path, symbol["reference"])]
            if any(point in (wire["start"], wire["end"]) for point in positions for wire in wires) or any(
                point == label.get("position") for point in positions for label in labels
            ):
                raise ValueError("power symbol is not isolated and cannot be auto-deleted")
        return ([{"op": "delete_symbol", "target": target} for target in normalized_targets],
                {"kind": kind, "target_count": len(targets)})
    if kind == "pwr_flags":
        flags = fix.get("flags")
        if not isinstance(flags, list) or not flags:
            raise ValueError("pwr_flags requires a non-empty flags array")
        read_cache = SchematicReadCache(path)
        existing = {item["reference"] for item in read_cache.graph()["symbols"]}
        scene = power_attachment_scene(read_cache)
        operations = []
        attachments = []
        for item in flags:
            if not isinstance(item, dict):
                raise ValueError("each PWR_FLAG repair must be an object")
            intent = item.get("intent")
            if not isinstance(intent, dict) or not all(str(intent.get(key) or "").strip()
                                                       for key in ("rail", "reason", "source_kind")):
                raise ValueError("PWR_FLAG repair requires typed intent with rail, reason, and source_kind")
            if (intent.get("source_kind") not in POWER_FLAG_SOURCE_KINDS
                    or not isinstance(intent.get("source_objects"), list)):
                raise ValueError("PWR_FLAG repair is limited to typed external_supply or "
                                 "passive_conversion_output intent")
            reference = next_power_reference(existing, item.get("reference"), prefix="#FLG")
            existing.add(reference)
            anchor = item.get("anchor")
            item_operations, _, attachment = anchored_power_symbol_operations(
                path, "PWR_FLAG", reference, anchor, None, read_cache, scene,
            )
            operations.extend(item_operations)
            attachments.append(attachment)
        return operations, {"kind": kind, "flag_count": len(flags),
                            "typed_intent_required": True, "attachments": attachments}
    raise ValueError("safe ERC fix kind must be no_connects, pwr_flags, or delete_isolated_power_symbols")


@mcp.tool()
def delete_schematic_objects(schematic_path: str, targets: list[dict[str, Any]] | None = None,
                             preserve_topology: bool = False, phase_token: str | None = None,
                             plan_id: str | None = None, dry_run: bool = True) -> WriteResult:
    """Delete exact wire, label, junction, no-connect, free-text or rectangle targets.

    Each target is ``{"kind": ..., "locator": {...}}``; the locator must match exactly:

    - ``wire``: ``{"start": [x, y], "end": [x, y]}``
    - ``label`` (local/global/hierarchical): ``{"text": ..., "position": [x, y]}``
    - ``junction`` / ``no_connect``: ``{"position": [x, y]}``
    - ``text`` (a free schematic note, not a field): ``{"text": ..., "position": [x, y]}``
    - ``rectangle``: ``{"start": [x, y], "end": [x, y]}``

    An unsupported kind or a target that matches nothing fails the whole batch.  A successful
    dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false`` (no targets).
    """
    path = resolve_schematic_path(schematic_path)
    try:
        authorize_if_governed(new_context(), path, phase_token, "delete_schematic_objects", {"topology_write"})
        if plan_id:
            if targets:
                raise ValueError("supply either targets or plan_id, not both")
            return _replay_write_plan(path, plan_id, "delete_schematic_objects", dry_run)[0]
        if not targets:
            raise ValueError("targets must contain at least one object, or supply plan_id")
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    mapping = {"wire": "delete_wire", "label": "delete_label", "junction": "delete_junction",
               "no_connect": "delete_no_connect", "text": "delete_text",
               "rectangle": "delete_rectangle"}
    unsupported = [str(target.get("kind")) for target in targets
                   if not isinstance(target, dict) or target.get("kind") not in mapping]
    if unsupported:
        return WriteResult(success=False, dry_run=dry_run, error="unsupported_target",
                           message=(f"unsupported target kind(s) {unsupported}; "
                                    f"supported: {sorted(mapping)}"))
    operations = [{"op": mapping[target["kind"]], "target": target} for target in targets]
    return record_dry_run_plan(_verified_write(path, operations, dry_run, preserve_topology),
                               path, "delete_schematic_objects", operations,
                               preserve_topology=preserve_topology)


def _target_symbol(graph: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    locator = target.get("locator", target)
    matches = [item for item in graph["symbols"]
               if (target.get("uuid") and item.get("uuid") == target["uuid"]) or
               (locator.get("reference") and item.get("reference") == locator["reference"])]
    if len(matches) != 1:
        raise ValueError("symbol target is ambiguous or missing")
    return matches[0]


def _symbol_exact_mpn(symbol: dict[str, Any], edits: dict[str, str]) -> str | None:
    """Exact MPN of a placed symbol after ``edits``: its MPN field, never its Value."""
    fields = symbol.get("properties") or {}
    if isinstance(fields, list):  # read_graph returns [{"name", "value", ...}]
        fields = {str(item.get("name")): item.get("value") for item in fields if isinstance(item, dict)}
    return symbol_exact_mpn({**fields, **edits})


def _check_footprint_edit(path: Path, target: dict[str, Any], properties: dict[str, str],
                          footprint_resolution_id: str | None,
                          locked_exact_footprint: bool) -> None:
    """Reject a Footprint edit without a current receipt or an explicit valid exact lock."""
    if "Footprint" not in properties:
        return
    symbol = _target_symbol(read_graph(path), target)
    lib_id = symbol["lib_id"]
    footprint = str(properties["Footprint"] or "")
    if not footprint:
        raise ValueError("Footprint property cannot be empty for a placed schematic symbol")
    if footprint_resolution_id:
        receipt = consume_footprint_resolution_receipt(
            footprint_resolution_id, path, lib_id, footprint,
            expected_exact_mpn=_symbol_exact_mpn(symbol, properties),
        )
        if receipt["footprint_lib_id"] != footprint:
            raise ValueError("Footprint property does not match the resolution receipt")
    elif locked_exact_footprint:
        info = footprint_info(footprint, path)
        if not info.get("table_resolvable") or not library_validate_contract(
            lib_id, footprint, project_path=path,
        )["valid"]:
            raise ValueError("locked footprint is unresolved or violates the pin-pad contract")
    else:
        raise ValueError("footprint_resolution_id is required for Footprint edits")


_EDIT_PROPERTIES_PLAN_KIND = "edit_schematic_symbol_properties"


_EDIT_KEYS = {"target", "properties", "delete_properties", "footprint_resolution_id",
              "locked_exact_footprint"}
_MAX_PROPERTY_EDITS = 500


def _normalized_property_edits(edits: Any) -> list[dict[str, Any]]:
    """Validate the ``edits`` list: each item targets one symbol with sets and/or deletes."""
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty array")
    if len(edits) > _MAX_PROPERTY_EDITS:
        raise ValueError(f"edits must contain at most {_MAX_PROPERTY_EDITS} items")
    normalized = []
    for index, edit in enumerate(edits):
        label = f"edits[{index}]"
        if not isinstance(edit, dict):
            raise ValueError(f"{label} must be an object")
        unknown = sorted(set(edit) - _EDIT_KEYS)
        if unknown:
            raise ValueError(f"{label} has unknown keys {unknown}")
        target = edit.get("target")
        properties = edit.get("properties") or {}
        deletes = edit.get("delete_properties") or []
        if not isinstance(target, dict):
            raise ValueError(f"{label}.target is required")
        if not isinstance(properties, dict) or not isinstance(deletes, list):
            raise ValueError(f"{label}: properties must be an object, delete_properties an array")
        if not properties and not deletes:
            raise ValueError(f"{label}: set properties or delete_properties")
        both = sorted(set(properties) & {str(name) for name in deletes})
        if both:
            raise ValueError(f"{label}: {both} are both set and deleted")
        normalized.append({
            "target": target, "properties": {str(k): str(v) for k, v in properties.items()},
            "delete_properties": [str(name) for name in deletes],
            "footprint_resolution_id": edit.get("footprint_resolution_id"),
            "locked_exact_footprint": bool(edit.get("locked_exact_footprint", False)),
        })
    return normalized


def _check_property_edits(path: Path, edits: list[dict[str, Any]]) -> None:
    for index, edit in enumerate(edits):
        try:
            _check_footprint_edit(path, edit["target"], edit["properties"],
                                  edit["footprint_resolution_id"], edit["locked_exact_footprint"])
        except ValueError as exc:
            raise ValueError(f"edits[{index}]: {exc}" if len(edits) > 1 else str(exc)) from exc


def _edit_symbol_properties(path: Path, edits: list[dict[str, Any]] | None,
                            plan_id: str | None, dry_run: bool) -> WriteResult:
    try:
        if plan_id:
            if edits is not None:
                raise ValueError("supply either the edit or plan_id, not both")
            plan = load_write_plan(path, plan_id, _EDIT_PROPERTIES_PLAN_KIND, file_sha256(path))
            # A receipt can expire between the dry run and the apply; check it again.
            _check_property_edits(path, plan["metadata"]["property_edits"])
        else:
            if edits is None:
                raise ValueError("target and properties (or edits) are required, or supply plan_id")
            edits = _normalized_property_edits(edits)
            _check_property_edits(path, edits)
    except WritePlanError as exc:
        return write_plan_error(exc, dry_run)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    if plan_id:
        result = _verified_write(path, plan["operations"], dry_run, **plan_write_options(plan))
        return finish_plan_apply(result, path, plan)
    operations = [{"op": "edit_symbol_properties", "target": edit["target"],
                   "arguments": {"properties": edit["properties"],
                                 **({"delete_properties": edit["delete_properties"]}
                                    if edit["delete_properties"] else {})}}
                  for edit in edits]
    preserve_topology = not any({"Reference", "Value", "Footprint"} & edit["properties"].keys()
                                for edit in edits)
    return record_dry_run_plan(
        _verified_write(path, operations, dry_run, preserve_topology), path,
        _EDIT_PROPERTIES_PLAN_KIND, operations, preserve_topology=preserve_topology,
        metadata={"property_edits": edits},
    )


@mcp.tool()
def edit_schematic_symbol_properties(schematic_path: str, target: dict[str, Any] | None = None,
                                     properties: dict[str, str] | None = None,
                                     footprint_resolution_id: str | None = None,
                                     locked_exact_footprint: bool = False,
                                     phase_token: str | None = None,
                                     plan_id: str | None = None,
                                     dry_run: bool = True,
                                     delete_properties: list[str] | None = None,
                                     edits: list[dict[str, Any]] | None = None) -> WriteResult:
    """Edit symbol fields; Footprint must remain non-empty and use a current receipt or explicit exact lock.

    ``delete_properties`` removes fields (never Reference/Value/Footprint/Datasheet/Description;
    a missing field fails).  ``edits`` batches many symbols into one plan: items
    ``{target, properties?, delete_properties?, footprint_resolution_id?,
    locked_exact_footprint?}``, instead of the top-level single-target arguments.
    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``
    instead of resending the edit.
    """
    path = resolve_schematic_path(schematic_path)
    try:
        authorize_if_governed(new_context(), path, phase_token, "edit_schematic_symbol_properties",
                                  {"topology_write"})
        single = (target, properties, delete_properties, footprint_resolution_id)
        if edits is not None and (any(value is not None for value in single)
                                  or locked_exact_footprint):
            raise ValueError("supply either edits or the single-target arguments, not both")
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    if edits is None and any(value is not None for value in (target, properties, delete_properties)):
        edits = [{"target": target, "properties": properties,
                  "delete_properties": delete_properties,
                  "footprint_resolution_id": footprint_resolution_id,
                  "locked_exact_footprint": locked_exact_footprint}]
    return _edit_symbol_properties(path, edits, plan_id, dry_run)


@mcp.tool()
def set_schematic_symbol_attributes(schematic_path: str, target: dict[str, Any],
                                    dnp: bool | None = None, in_bom: bool | None = None,
                                    in_pos_files: bool | None = None,
                                    exclude_from_sim: bool | None = None,
                                    dry_run: bool = True) -> WriteResult:
    """Set a placed symbol's assembly attributes (DNP, BOM, position files, simulation).

    Topology is unchanged and verified so.  The PCB footprint carries matching flags: set them
    with the workspace op ``set_footprint_attributes`` (or update the PCB from the schematic);
    DRC schematic parity reports any mismatch.  ``on_board`` is not settable here -- dropping a
    footprint from the board is a topology decision.
    """
    attributes = {name: value for name, value in (("dnp", dnp), ("in_bom", in_bom),
                                                  ("in_pos_files", in_pos_files),
                                                  ("exclude_from_sim", exclude_from_sim))
                  if value is not None}
    if not attributes:
        return WriteResult(success=False, dry_run=dry_run, error="ValueError",
                           message="set at least one of dnp, in_bom, in_pos_files, exclude_from_sim")
    operation = {"op": "set_symbol_attributes", "target": target,
                 "arguments": {"attributes": attributes}}
    return _verified_write(resolve_schematic_path(schematic_path), [operation], dry_run, True)


@mcp.tool()
def assign_validated_footprint(schematic_path: str, target: dict[str, Any] | None = None,
                               resolution_id: str | None = None, plan_id: str | None = None,
                               dry_run: bool = True) -> WriteResult:
    """Assign only the exact footprint bound into an opaque, fresh resolution receipt.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    path = resolve_schematic_path(schematic_path)
    if plan_id:
        if target is not None or resolution_id is not None:
            return WriteResult(success=False, dry_run=dry_run, error="ValueError",
                               message="supply either target/resolution_id or plan_id, not both")
        return _edit_symbol_properties(path, None, plan_id, dry_run)
    try:
        if not isinstance(target, dict) or not resolution_id:
            raise ValueError("target and resolution_id are required, or supply plan_id")
        symbol = _target_symbol(read_graph(path), target)
        receipt = consume_footprint_resolution_receipt(
            resolution_id, path, symbol["lib_id"],
            expected_exact_mpn=_symbol_exact_mpn(symbol, {}),
        )
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    return _edit_symbol_properties(
        path, [{"target": target, "properties": {"Footprint": receipt["footprint_lib_id"]},
                "footprint_resolution_id": resolution_id}], None, dry_run,
    )


@mcp.tool()
def set_schematic_field_position(schematic_path: str, target: dict[str, Any], field: str, position: list[float], angle: float = 0, dry_run: bool = True) -> WriteResult:
    """Move a symbol property field; its final position snaps to the 1.27 mm schematic grid."""
    operation = {"op": "set_field_position", "target": target, "arguments": {"field": field, "position": position, "angle": angle}}
    return _verified_write(resolve_schematic_path(schematic_path), [operation], dry_run, True)


@mcp.tool()
def set_schematic_field_visibility(
    schematic_path: str, target: dict[str, Any] | None = None, field: str | None = None,
    visible: bool | None = None, phase_token: str | None = None, plan_id: str | None = None,
    dry_run: bool = True,
) -> WriteResult:
    """Show or hide one existing symbol property field without changing electrical topology.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``.
    """
    path = resolve_schematic_path(schematic_path)
    try:
        authorize_if_governed(new_context(), path, phase_token, "set_schematic_field_visibility",
                                  {"topology_write", "power_flags"})
        if plan_id:
            if target is not None or field is not None or visible is not None:
                raise ValueError("supply either target/field/visible or plan_id, not both")
            return _replay_write_plan(path, plan_id, "set_schematic_field_visibility", dry_run)[0]
        if not isinstance(target, dict) or not field or visible is None:
            raise ValueError("target, field and visible are required, or supply plan_id")
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    operations = [{"op": "set_field_visibility", "target": target,
                   "arguments": {"field": field, "visible": visible}}]
    return record_dry_run_plan(_verified_write(path, operations, dry_run, True), path,
                               "set_schematic_field_visibility", operations,
                               preserve_topology=True)


@mcp.tool()
def move_schematic_symbol(schematic_path: str, target: dict[str, Any], position: list[float], dry_run: bool = True) -> WriteResult:
    """Move a symbol on the 1.27 mm grid and drag attached electrical geometry and fields."""
    operation = {"op": "transform_symbol", "target": target, "arguments": {"position": position}}
    return _verified_write(resolve_schematic_path(schematic_path), [operation], dry_run, True)


@mcp.tool()
def rotate_schematic_symbol(schematic_path: str, target: dict[str, Any], angle: Annotated[float, Field(multiple_of=90)], dry_run: bool = True) -> WriteResult:
    """Set symbol rotation and move attached electrical endpoints to the transformed pin locations."""
    if angle % 90:
        return WriteResult(success=False, dry_run=dry_run, error="invalid_rotation", message="angle must be a multiple of 90 degrees")
    operation = {"op": "transform_symbol", "target": target, "arguments": {"angle": angle}}
    return _verified_write(resolve_schematic_path(schematic_path), [operation], dry_run, True)



__all__ = [name for name in globals() if not name.startswith("__")]
