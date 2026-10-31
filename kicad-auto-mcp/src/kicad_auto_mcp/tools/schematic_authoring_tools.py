from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from ..sch.authoring import create_schematic_file
from ..core.cli import generate_netlist as cli_netlist
from ..sch.connectivity import power_flag_rails, validate_power_flag_intent
from ..runtime.generation_workflow import (
    WorkflowGateError, authorize as authorize_generation_phase,
    inspect_workflow as inspect_generation_workflow,
)
from ..sch.library import (FootprintResolutionReceiptError, consume_footprint_resolution_receipt,
                           footprint_info, symbol_exact_mpn, symbol_info,
                           validate_symbol_footprint_contract as library_validate_contract)
from ..sch.library_index import library_index_status
from ..runtime.mcp_runtime import mcp
from ..core.models import (BatchSchematicSymbols, PowerFlagIntent, SchematicEditOperation,
                           WriteResult)
from ..sch.pins import list_pin_locations
from ..sch.schematic import load, read_graph
from ..core.sexpr_lite import child as _first_child
from ..sch.edits import PAPER_SIZES_MM
from ..sch.schematic_pin_anchors import (SchematicReadCache, anchored_power_symbol_operations,
                                         label_anchor_pin, next_power_reference,
                                         power_attachment_scene)
from ..sch.schematic_placement import (
    GRID, LAYOUT_BLOCK_ID_PROPERTY, preflight_initial_symbol_layout, symbol_half_extents,
)
from ..runtime.server_core import (error_response, resolve_schematic_path, stale_write_result,
                                   write_plan_error, write_response)
from .schematic_write_verification import _normalized_sha256, _verified_write
from ..core.snapshot_refs import snapshot_matches
from ..runtime.write_plans import (WritePlanError, consume_write_plan, finish_plan_apply,
                                   load_write_plan, persist_write_plan, plan_write_options,
                                   record_dry_run_plan, replay_write_plan)
from ..core.hash_utils import file_sha256

@mcp.tool()
def create_schematic(schematic_path: str, title: str = "") -> dict[str, Any]:
    """Create a new single-sheet schematic; existing files are never overwritten."""
    path = resolve_schematic_path(schematic_path)
    created_here = False
    try:
        created = create_schematic_file(path, title)
        created_here = True
        graph = read_graph(path)
        netlist = cli_netlist(path)
        return {"success": True, "changed": True, **created, "checks": {"reread_counts": graph["counts"], "netlist": {k: v for k, v in netlist.items() if k != "raw"}}}
    except Exception as exc:
        if created_here and path.exists():
            path.unlink()
        return error_response(exc)


def _on_grid(value: float, grid: float = 1.27) -> bool:
    return abs(float(value) / grid - round(float(value) / grid)) <= 1e-6


def _validated_symbol_arguments(path: Path, args: dict[str, Any],
                                indexes: tuple[dict[str, Any], dict[str, Any]] | None = None) -> dict[str, Any]:
    result = dict(args)
    position = result.get("position")
    if not isinstance(position, list) or len(position) != 2:
        raise ValueError(
            "symbol origin is missing: supply an anchor to derive it, or a two-element "
            f"[x, y] position; received position={position!r}"
        )
    if not all(_on_grid(value) for value in position):
        suggested = [round(round(float(value) / 1.27) * 1.27, 4) for value in position]
        raise ValueError(f"symbol origin is off-grid; original={position}, suggested={suggested}")
    lib_id = str(result.get("lib_id", ""))
    symbol_index, footprint_index = indexes or (
        library_index_status("symbol", path), library_index_status("footprint", path)
    )
    symbol = symbol_info(lib_id, path, symbol_index)
    if not symbol.get("table_resolvable"):
        raise ValueError(f"symbol is on disk but not resolvable through the effective library table: {lib_id}")
    footprint = str(result.get("footprint", "") or "")
    is_virtual_power_symbol = lib_id.startswith("power:")
    if is_virtual_power_symbol:
        if footprint:
            raise ValueError("virtual power symbols must not have a footprint")
        result.pop("footprint_resolution_id", None)
        result.pop("locked_exact_footprint", None)
        return result
    if not footprint:
        raise ValueError("footprint is required for every placed schematic symbol")
    resolution_id = result.pop("footprint_resolution_id", None)
    datasheet_evidence_hash = result.pop("datasheet_evidence_hash", None)
    locked = bool(result.pop("locked_exact_footprint", False))
    if footprint:
        if resolution_id:
            if not isinstance(datasheet_evidence_hash, str) or not datasheet_evidence_hash.strip():
                raise ValueError("datasheet_evidence_hash is required when footprint_resolution_id is used")
            receipt = consume_footprint_resolution_receipt(
                resolution_id, path, lib_id, footprint, datasheet_evidence_hash.strip(),
                symbol_exact_mpn(result.get("properties") or {}, result.get("exact_mpn")),
            )
            if receipt["footprint_lib_id"] != footprint:
                raise ValueError("footprint does not match the resolution receipt")
        elif locked:
            info = footprint_info(footprint, path, footprint_index)
            if not info.get("table_resolvable"):
                raise ValueError("locked footprint exists on disk but is not table-resolvable")
            contract = library_validate_contract(
                lib_id, footprint, project_path=path,
                _symbol_index_data=symbol_index, _footprint_index_data=footprint_index,
            )
            if not contract["valid"]:
                raise ValueError("locked footprint fails the symbol pin-pad contract")
        else:
            raise ValueError("footprint_resolution_id is required unless the exact footprint is explicitly locked")
    return result


def _require_phase_if_managed(path: Path, phase_token: str | None, operation: str,
                              allowed_phases: set[str]) -> None:
    """Guard new hard-state workflows while preserving unphased v1 project compatibility."""
    try:
        inspect_generation_workflow(path)
    except WorkflowGateError as exc:
        if "no active schematic generation workflow" in str(exc):
            return
        raise
    authorize_generation_phase(path, phase_token or "", operation, allowed_phases)


def power_label_policy_violations(path: Path, labels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Identify labels that KiCad already represents with a standard power symbol."""
    violations: list[dict[str, Any]] = []
    for index, request in enumerate(labels):
        if not isinstance(request, dict) or not isinstance(request.get("text"), str):
            continue
        text = request["text"].strip()
        if not text:
            continue
        # KiCad library IDs are case-sensitive, but users commonly enter rails
        # such as gnd or vcc in lower case.
        candidates = list(dict.fromkeys((text, text.upper())))
        rail = next((candidate for candidate in candidates
                     if _is_standard_power_rail(path, candidate)), None)
        if rail is None:
            continue
        violations.append({
            "request_index": index,
            "text": request.get("text"),
            "required_rail": rail,
            "recommended_tool": ("add_schematic_symbol" if rail == "PWR_FLAG"
                                 else "add_standard_power_symbol"),
        })
    return violations


def _is_standard_power_rail(path: Path, rail: str) -> bool:
    try:
        return len(symbol_info(f"power:{rail}", path).get("pins", [])) == 1
    except ValueError:
        return False


@mcp.tool()
def add_schematic_symbol(schematic_path: str, lib_id: str | None = None,
                         reference: str | None = None,
                         position: list[float] | None = None, value: str | None = None,
                         footprint: str = "", properties: dict[str, str] | None = None, unit: Annotated[int, Field(ge=1)] = 1, angle: float = 0,
                         footprint_resolution_id: str | None = None,
                         locked_exact_footprint: bool = False,
                         power_flag_intent: PowerFlagIntent | None = None,
                         anchor: dict[str, Any] | None = None,
                         phase_token: str | None = None,
                         expected_snapshot_sha256: str | None = None,
                         plan_id: str | None = None,
                         dry_run: bool = True) -> WriteResult:
    """Add a terminal-bound PWR_FLAG; physical symbols use deterministic batch placement.

    Prefer `anchor` (a pin mcp_ref) over `position`: the flag's own pin is then placed exactly on
    the anchored terminal and its graphics face away from it, so no caller-authored coordinate is
    involved. `anchor` and `position` are mutually exclusive.  `reference` defaults to the next
    free `#FLGnnn`; `expected_snapshot_sha256` optionally binds the write to a snapshot.

    Allowed during `topology_write` and `power_flags`. Placing declared flags in `topology_write`
    lets the whole connectivity contract be prepared, committed, and prechecked against one final
    topology snapshot; `power_flags` remains open for a flag the precheck discovers late.

    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``
    (no other arguments) to write exactly the validated flag.
    """
    path = resolve_schematic_path(schematic_path)
    if plan_id:
        return _apply_power_flag_plan(path, plan_id, lib_id, phase_token, dry_run)
    if not lib_id:
        return WriteResult(success=False, dry_run=dry_run, error="ValueError",
                           message="lib_id is required, or supply plan_id")
    args = {"lib_id": lib_id, "reference": reference, "position": position, "value": value, "footprint": footprint,
            "properties": properties or {}, "unit": unit, "angle": angle,
            "footprint_resolution_id": footprint_resolution_id,
            "locked_exact_footprint": locked_exact_footprint}
    try:
        if hasattr(power_flag_intent, "model_dump"):
            power_flag_intent = power_flag_intent.model_dump()
        is_power_flag = lib_id == "power:PWR_FLAG"
        if not is_power_flag:
            raise ValueError(
                "physical symbols must use batch_add_schematic_symbols with placement_intent; "
                "caller-authored final coordinates are forbidden"
            )
        _require_phase_if_managed(
            path, phase_token, "add_schematic_symbol",
            {"topology_write", "power_flags"},
        )
        if is_power_flag:
            if not isinstance(power_flag_intent, dict):
                raise ValueError("PWR_FLAG requires typed power_flag_intent")
            reference = next_power_reference(
                {item["reference"] for item in read_graph(path)["symbols"]}, reference, prefix="#FLG")
            args["reference"] = reference
            topology = cli_netlist(path)["topology"]
            pins = list_pin_locations(path)
            pin_types = {(str(pin["reference"]), str(pin["number"])): str(pin.get("type") or "")
                         for pin in pins}
            findings = validate_power_flag_intent(
                topology, pin_types, power_flag_intent, flag_reference=reference,
                flagged_rails=power_flag_rails(read_graph(path), pins).values(),
            )
            if findings:
                raise ValueError(f"PWR_FLAG policy rejected placement: {findings}")
        # PWR_FLAG shares the single-pin anchoring geometry of the standard power-symbol API.
        attachment, operations = None, []
        if anchor is not None:
            operations, anchored, attachment = anchored_power_symbol_operations(
                path, "PWR_FLAG", reference, anchor, position,
            )
            args.update({"position": anchored["position"], "angle": anchored["angle"]})
        args = _validated_symbol_arguments(path, args)
        # The flag's own add is replaced by the validated arguments; any stub wire or re-posed
        # rail symbol planned beside it stays in the same verified write.
        operations = [operation for operation in operations
                      if not (operation["op"] == "add_symbol"
                              and operation["arguments"]["reference"] == reference)]
        operations.append({"op": "add_symbol", "arguments": args})
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run,
                           error=getattr(exc, "code", None) or type(exc).__name__,
                           error_code="invalid_batch_item" if "[" in str(exc) else None,
                           message=str(exc))
    result = _verified_write(path, operations, dry_run, False,
                             expected_snapshot_sha256=expected_snapshot_sha256)
    placement = {
        "anchored": anchor is not None, "anchor": anchor,
        "position": args["position"], "angle": args["angle"], "attachment": attachment,
    }
    result.checks["power_flag_placement"] = placement
    return record_dry_run_plan(result, path, _POWER_FLAG_PLAN_KIND, operations,
                               preserve_topology=False,
                               metadata={"power_flag_placement": placement})


_POWER_FLAG_PLAN_KIND = "add_schematic_symbol"


def _apply_power_flag_plan(path: Path, plan_id: str, lib_id: str | None,
                           phase_token: str | None, dry_run: bool) -> WriteResult:
    """Write a dry-run-validated PWR_FLAG placement without re-deriving it."""
    try:
        if lib_id is not None:
            raise ValueError("supply either lib_id and its placement or plan_id, not both")
        _require_phase_if_managed(path, phase_token, "add_schematic_symbol",
                                  {"topology_write", "power_flags"})
        plan = load_write_plan(path, plan_id, _POWER_FLAG_PLAN_KIND, file_sha256(path))
    except WritePlanError as exc:
        return write_plan_error(exc, dry_run)
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run,
                           error=getattr(exc, "code", None) or type(exc).__name__, message=str(exc))
    result = _verified_write(path, plan["operations"], dry_run, **plan_write_options(plan))
    result.checks["power_flag_placement"] = plan["metadata"].get("power_flag_placement", {})
    return finish_plan_apply(result, path, plan)


def _transaction_operation_dict(operation: Any) -> dict[str, Any]:
    """Convert the discriminated public operation into the native edit shape."""
    if hasattr(operation, "model_dump"):
        value = operation.model_dump(exclude_none=True)
    elif isinstance(operation, dict):
        value = dict(operation)
    else:
        raise ValueError("operations must contain typed objects")
    kind = str(value.pop("kind", ""))
    if not kind:
        raise ValueError("each operation requires kind")
    return {"kind": kind, **value}


def _prepare_schematic_edit_transaction(path: Path, operations: list[Any]) -> list[dict[str, Any]]:
    """Resolve anchors and validate every operation before the candidate is written."""
    prepared: list[dict[str, Any]] = []
    read_cache = None
    read_cache = SchematicReadCache(path)
    scene = None
    existing = {str(item.get("reference") or "") for item in read_cache.graph()["symbols"]}

    for index, raw in enumerate(operations):
        operation = _transaction_operation_dict(raw)
        kind = operation.pop("kind")
        try:
            if kind == "add_symbol":
                intent = operation.pop("power_flag_intent", None)
                if operation.get("lib_id") == "power:PWR_FLAG":
                    if not isinstance(intent, dict):
                        raise ValueError("power_flag_intent is required for power:PWR_FLAG")
                    topology = cli_netlist(path)["topology"]
                    pins = list_pin_locations(path)
                    pin_types = {
                        (str(pin["reference"]), str(pin["number"])): str(pin.get("type") or "")
                        for pin in pins
                    }
                    findings = validate_power_flag_intent(
                        topology, pin_types, intent,
                        flag_reference=str(operation.get("reference") or ""),
                        flagged_rails=power_flag_rails(read_graph(path), pins).values(),
                    )
                    if findings:
                        raise ValueError(f"PWR_FLAG policy rejected placement: {findings}")
                operation = _validated_symbol_arguments(path, operation)
                prepared.append({"op": "add_symbol", "arguments": operation})
            elif kind == "add_label":
                violations = power_label_policy_violations(path, [operation])
                if violations:
                    rail = violations[0]["required_rail"]
                    if rail == "PWR_FLAG":
                        raise ValueError(
                            "PWR_FLAG is not a net label; use add_schematic_symbol with "
                            "typed power_flag_intent"
                        )
                    raise ValueError(
                        f"{rail} must use the standard power:{rail} symbol; use "
                        "add_power_symbol rather than add_label"
                    )
                anchor = operation.pop("pin_mcp_ref", None)
                if anchor is not None:
                    if operation.get("position") is not None:
                        raise ValueError("add_label accepts either position or pin_mcp_ref, not both")
                    operation["position"] = list(label_anchor_pin(path, anchor, read_cache)["position"])
                if not isinstance(operation.get("position"), list):
                    raise ValueError("add_label requires position or pin_mcp_ref")
                prepared.append({"op": "add_label", "arguments": operation})
            elif kind == "add_power_symbol":
                rail = str(operation.get("rail") or "").strip()
                if not rail or rail == "PWR_FLAG":
                    raise ValueError("add_power_symbol requires a non-PWR_FLAG standard rail")
                anchor = operation.get("anchor")
                reference = next_power_reference(existing, operation.get("reference"))
                existing.add(reference)
                if anchor is not None and scene is None:
                    scene = power_attachment_scene(read_cache)
                power_operations, _, _ = anchored_power_symbol_operations(
                    path, rail, reference, anchor, operation.get("position"), read_cache, scene,
                )
                prepared.extend(power_operations)
            elif kind == "add_no_connect":
                anchor = operation.pop("pin_mcp_ref", None)
                if anchor is not None:
                    if operation.get("position") is not None:
                        raise ValueError("add_no_connect accepts either position or pin_mcp_ref, not both")
                    operation["position"] = list(label_anchor_pin(path, anchor, read_cache)["position"])
                if not isinstance(operation.get("position"), list):
                    raise ValueError("add_no_connect requires position or pin_mcp_ref")
                prepared.append({"op": "add_no_connect", "arguments": operation})
            else:
                raise ValueError(f"unsupported transaction operation kind: {kind}")
        except Exception as exc:
            # Attach the exact public batch path before the error crosses the MCP boundary.
            raise ValueError(f"operations[{index}].{kind}: {exc}") from exc
    return prepared


_EDIT_TRANSACTION_PLAN_KIND = "apply_schematic_edit_transaction"


@mcp.tool()
def apply_schematic_edit_transaction(
    schematic_path: str,
    base_snapshot: str | None = None,
    operations: list[SchematicEditOperation] | None = None,
    phase_token: str | None = None,
    plan_id: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Apply symbols, labels, standard power symbols and NC markers in one guarded transaction.

    ``base_snapshot`` is the snapshot returned by a read tool (a full SHA-256, ``sha256:``
    digest, or accepted ``snapshot:`` guard).  All operations are prevalidated and applied to one
    candidate; a failed operation rolls the whole transaction back.  The complete validation
    receipt remains available through the returned artifact fields on the underlying write result.
    A successful dry run returns ``plan_id``; apply with ``plan_id`` and ``dry_run=false``
    instead of resending ``base_snapshot``/``operations``.
    """
    path = resolve_schematic_path(schematic_path)
    try:
        _require_phase_if_managed(
            path, phase_token, "apply_schematic_edit_transaction",
            {"topology_write", "power_flags", "connectivity_contract"},
        )
        if plan_id:
            if operations or base_snapshot:
                raise ValueError("supply either base_snapshot/operations or plan_id, not both")
            result = replay_write_plan(path, plan_id, _EDIT_TRANSACTION_PLAN_KIND, dry_run,
                                       _verified_write)[0]
        else:
            if not operations or not base_snapshot:
                raise ValueError("base_snapshot and at least one operation are required, "
                                 "or supply plan_id")
            prepared = _prepare_schematic_edit_transaction(path, list(operations))
            result = record_dry_run_plan(
                _verified_write(path, prepared, dry_run, False,
                                expected_snapshot_sha256=base_snapshot,
                                validation_level="milestone"),
                path, _EDIT_TRANSACTION_PLAN_KIND, prepared, preserve_topology=False,
                validation_level="milestone",
            )
        payload = result.model_dump(mode="json")
        before = result.before_snapshot_sha256
        after = result.after_snapshot_sha256
        payload.update({
            "schema_version": "schematic_edit_transaction.v1",
            "before_snapshot": before or None,
            "after_snapshot": after or None,
            "topology_fingerprint": result.after_topology_fingerprint
            if result.after_topology_fingerprint else None,
            "changed_refs": payload.get("changed_refs", []),
            "validation": result.checks,
        })
        if not result.success and result.error == "stale_snapshot":
            payload.update({
                "error_code": "stale_snapshot",
                "expected_snapshot": result.expected_snapshot,
                "current_snapshot": result.current_snapshot,
                "rebase_possible": True,
                "next_action": "refresh_snapshot_and_retry",
            })
        return payload
    except Exception as exc:
        match = re.search(
            r"operations\[(\d+)\](?:\.([A-Za-z_][A-Za-z0-9_]*))?", str(exc),
        )
        diagnostic = {
            "success": False,
            "schema_version": "schematic_edit_transaction.v1",
            "error": type(exc).__name__,
            "error_code": "invalid_batch_item" if match else "invalid_request",
            "message": str(exc),
            "changed_refs": [],
            "validation": {},
        }
        if match:
            diagnostic.update({
                "item_index": int(match.group(1)),
                "field_path": f"operations[{match.group(1)}]"
                + (f".{match.group(2)}" if match.group(2) else ""),
                "expected": "valid schematic edit operation",
                "valid_items": int(match.group(1)),
                "invalid_items": [int(match.group(1))],
            })
        return diagnostic


_SYMBOL_WRITE_PLAN_KIND = "batch_add_schematic_symbols"


def _symbol_batch_operations(path: Path, preflight: dict[str, Any]) -> list[dict[str, Any]]:
    """The batch writes its symbols plus the page size its layout was planned on.

    The layout may auto-expand to a larger sheet (A3/A2/...); without setting the file's paper the
    rows land outside the printed page.
    """
    operations = [{"op": "add_symbol", "arguments": item} for item in preflight["prepared"]]
    planned = str(((preflight.get("layout_report") or {}).get("layout") or {}).get("sheet_size") or "")
    paper = _first_child(load(path), "paper")
    current = str(paper[1]) if paper is not None and len(paper) > 1 else "A4"
    order = list(PAPER_SIZES_MM)
    if planned in order and (current not in order or order.index(planned) > order.index(current)):
        operations.insert(0, {"op": "set_paper", "arguments": {"size": planned}})
    return operations


def _symbol_write_plan(path: Path, preflight: dict[str, Any]) -> dict[str, Any] | None:
    """Record a validated symbol batch so its apply call can reference it by ``plan_id``."""
    if not preflight.get("success"):
        return None
    return persist_write_plan(
        path, _SYMBOL_WRITE_PLAN_KIND,
        _symbol_batch_operations(path, preflight),
        preflight["input_snapshot_sha256"],
        metadata={"layout_plan_sha256":
                  (preflight.get("layout_report") or {}).get("layout", {}).get("layout_plan_sha256")},
    )


_LAYOUT_SUMMARY_KEYS = ("schema_version", "sheet_size", "sheet_bounds", "grid_mm", "layout_policy",
                        "allow_auto_reflow", "sheet_size_policy", "reflow_reason",
                        "input_snapshot_sha256", "layout_plan_sha256")


def _compact_layout_preflight(report: dict[str, Any]) -> dict[str, Any]:
    """Keep the decisions a caller acts on; the coordinates live in the plan and the artifact.

    On success the caller applies by ``plan_id`` and never re-derives geometry, so placements,
    obstacles and per-block boxes are pure context cost.  Failures keep their bounded findings,
    because those are what the caller repairs.
    """
    layout = (report.get("layout_report") or {}).get("layout") or {}
    compacted: dict[str, Any] = {
        "schema_version": report["schema_version"], "success": report["success"],
        "input_snapshot_sha256": report.get("input_snapshot_sha256"),
        "layout": {key: layout[key] for key in _LAYOUT_SUMMARY_KEYS if key in layout},
        "counts": {"placements": len(layout.get("placements", [])),
                   "blocks": len((report.get("layout_report") or {}).get("blocks", [])),
                   "rows": len((report.get("layout_report") or {}).get("rows", [])),
                   "existing_obstacles": len(
                       (report.get("layout_report") or {}).get("existing_obstacles", [])),
                   "blocked_items": len(report.get("blocked_items", []))},
        "response_profile": "compact",
    }
    for key in ("requires_whole_sheet_reflow", "reflow_applied", "error"):
        value = (report.get("layout_report") or {}).get(key)
        if value is not None:
            compacted[key] = value
    if not report["success"]:
        compacted["blocked_items"] = report.get("blocked_items", [])[:20]
        for key in ("collisions", "out_of_bounds"):
            findings = (report.get("layout_report") or {}).get(key) or []
            if findings:
                compacted[key] = [{name: value for name, value in item.items()
                                   if isinstance(value, (str, int, float, bool))}
                                  for item in findings[:5]]
    return compacted


@mcp.tool()
def preflight_batch_symbol_layout(
    schematic_path: str,
    symbols: BatchSchematicSymbols,
    layout_policy: Literal["adaptive", "strict"] = "adaptive",
    allow_auto_reflow: bool = True,
    sheet_size_policy: Literal["auto_expand", "fixed"] = "auto_expand",
    response_profile: Literal["compact", "full"] = "compact",
) -> dict[str, Any]:
    """Validate typed coordinate-free symbol intents; returns the sheet/reflow plan or conflicts.

    A successful preflight returns a server-issued ``plan_id``.  Pass it to
    ``batch_add_schematic_symbols`` instead of resending ``symbols``: the server applies the exact
    operations it validated, and refuses the plan if the schematic moved in between.

    ``response_profile`` defaults to ``compact``: the sheet/reflow decision, counts and bounded
    failure findings.  ``full`` adds every placement, obstacle and block region.
    """
    symbols = [item.model_dump() if hasattr(item, "model_dump") else item for item in symbols]
    try:
        path = resolve_schematic_path(schematic_path)
        report = _batch_symbol_layout_preflight(
            path, symbols, layout_policy=layout_policy,
            allow_auto_reflow=allow_auto_reflow, sheet_size_policy=sheet_size_policy,
        )
        plan = _symbol_write_plan(path, report)
        # ``prepared`` is the caller's own payload with server-chosen origins folded in.  It lives
        # in the write plan; echoing it back would double the cost of every preflight.
        report.pop("prepared", None)
        if response_profile == "compact":
            report = _compact_layout_preflight(report)
        if plan:
            report["plan_id"] = plan["plan_id"]
            report["operation_count"] = plan["operation_count"]
        return report
    except Exception as exc:
        return {"schema_version": "batch_schematic_symbol_layout_preflight.v1", "success": False,
                "blocked_items": [{"reference": None, "code": type(exc).__name__, "message": str(exc)}],
                "layout_report": None}


def _blocked_item(
    item: dict[str, Any], index: int, code: str, message: str, *,
    field_path: str | None = None, expected: Any = None, received: Any = None,
) -> dict[str, Any]:
    return {
        "index": index,
        "reference": str(item.get("reference") or "") or None,
        "lib_id": str(item.get("lib_id") or "") or None,
        "code": code,
        "message": message,
        **({"field_path": field_path} if field_path else {}),
        **({"expected": expected} if expected is not None else {}),
        **({"received": received} if received is not None else {}),
    }


def _symbol_batch_field(index: int, item: dict[str, Any], message: str) -> tuple[str, str, Any]:
    """Map a symbol preflight failure to the public batch item contract."""
    lowered = message.casefold()
    if "datasheet_evidence_hash" in lowered:
        return (f"symbols[{index}].datasheet_evidence_hash",
                "sha256:<64 lowercase hex characters>", item.get("datasheet_evidence_hash"))
    if "footprint_resolution" in lowered or "resolution receipt" in lowered:
        return (f"symbols[{index}].footprint_resolution_id",
                "valid footprint resolution receipt ID", item.get("footprint_resolution_id"))
    if "footprint" in lowered:
        return (f"symbols[{index}].footprint", "library_id string", item.get("footprint"))
    if "lib_id" in lowered or "symbol" in lowered:
        return (f"symbols[{index}].lib_id", "library_id string", item.get("lib_id"))
    if "reference" in lowered:
        return (f"symbols[{index}].reference", "unique schematic reference string", item.get("reference"))
    return (f"symbols[{index}]", "valid batch symbol object", item)


_LAYOUT_BLOCK_ID = LAYOUT_BLOCK_ID_PROPERTY
_LAYOUT_ROW = "kicad_auto_layout_row"
_LAYOUT_ORDER = "kicad_auto_layout_order"


def _layout_text_bbox(position: list[float] | None, text: str) -> list[float] | None:
    if not position:
        return None
    width = max(2.54, len(text) * 0.9)
    return [round(float(position[0]) - width / 2, 4), round(float(position[1]) - 0.635, 4),
            round(float(position[0]) + width / 2, 4), round(float(position[1]) + 0.635, 4)]


def _union_bbox(boxes: list[list[float]]) -> list[float] | None:
    if not boxes:
        return None
    return [min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes)]


def _symbol_layout_snapshot(path: Path, indexes: tuple[dict[str, Any], dict[str, Any]]) -> dict[str, Any]:
    """Read all occupied schematic geometry before initial/incremental symbol placement.

    The snapshot is intentionally conservative: unknown geometry is a preflight failure rather
    than a reason to place through an existing object.  Layout ownership is persisted as hidden
    symbol properties so a later batch can reconstruct stable functional-block regions.
    """
    graph = read_graph(path)
    obstacles: list[dict[str, Any]] = []
    member_boxes: dict[str, list[list[float]]] = {}
    member_metadata: dict[str, tuple[int, int]] = {}
    for symbol in graph["symbols"]:
        position = symbol.get("position")
        if not position:
            raise ValueError(f"existing symbol {symbol.get('reference')} has no position")
        try:
            info = symbol_info(str(symbol.get("lib_id") or ""), path, indexes[0])
            half_width, half_height = symbol_half_extents(info, float(symbol.get("angle", 0)))
        except Exception as exc:
            raise ValueError(f"cannot resolve existing symbol obstacle {symbol.get('reference')}: {exc}") from exc
        body = [round(float(position[0]) - half_width, 4), round(float(position[1]) - half_height, 4),
                round(float(position[0]) + half_width, 4), round(float(position[1]) + half_height, 4)]
        obstacles.append({"kind": "symbol_body", "reference": symbol["reference"], "uuid": symbol.get("uuid"),
                          "bbox": body, "locked": True})
        props = {str(field.get("name")): str(field.get("value")) for field in symbol.get("properties", [])}
        block_id = props.get(_LAYOUT_BLOCK_ID)
        if block_id:
            try:
                member_metadata[block_id] = (int(props[_LAYOUT_ROW]), int(props[_LAYOUT_ORDER]))
            except (KeyError, ValueError) as exc:
                raise ValueError(f"existing block {block_id} has invalid persisted row/order metadata") from exc
            member_boxes.setdefault(block_id, []).append(body)
        for field in symbol.get("properties", []):
            if field.get("visible"):
                bbox = _layout_text_bbox(field.get("position"), str(field.get("value") or ""))
                if bbox:
                    obstacles.append({"kind": "field", "reference": symbol["reference"],
                                      "field": field.get("name"), "bbox": bbox, "locked": True})
                    if block_id:
                        member_boxes.setdefault(block_id, []).append(bbox)
    for pin in list_pin_locations(path):
        position = pin.get("position")
        if position:
            x, y = float(position[0]), float(position[1])
            obstacles.append({"kind": "pin_endpoint", "reference": pin.get("reference"),
                              "pin": pin.get("number"), "bbox": [x - GRID / 2, y - GRID / 2,
                                                                     x + GRID / 2, y + GRID / 2],
                              "locked": True})
    for wire in graph["wires"]:
        start, end = wire.get("start"), wire.get("end")
        if start and end:
            clearance = 2.54
            obstacles.append({"kind": "wire_clearance", "uuid": wire.get("uuid"),
                              "bbox": [min(start[0], end[0]) - clearance, min(start[1], end[1]) - clearance,
                                       max(start[0], end[0]) + clearance, max(start[1], end[1]) + clearance],
                              "locked": True})
    for label in graph["labels"]:
        bbox = _layout_text_bbox(label.get("position"), str(label.get("text") or ""))
        if bbox:
            obstacles.append({"kind": "label", "uuid": label.get("uuid"), "text": label.get("text"),
                              "bbox": bbox, "locked": True})
    for text in graph["texts"]:
        bbox = _layout_text_bbox(text.get("position"), str(text.get("text") or ""))
        if bbox:
            obstacles.append({"kind": "text", "uuid": text.get("uuid"), "bbox": bbox, "locked": True})
    for rectangle in graph["rectangles"]:
        if rectangle.get("start") and rectangle.get("end"):
            start, end = rectangle["start"], rectangle["end"]
            obstacles.append({"kind": "frame_region", "uuid": rectangle.get("uuid"),
                              "bbox": [min(start[0], end[0]), min(start[1], end[1]),
                                       max(start[0], end[0]), max(start[1], end[1])], "locked": True})
    regions = []
    for block_id, boxes in sorted(member_boxes.items()):
        bbox = _union_bbox(boxes)
        if bbox is not None:
            row, order = member_metadata[block_id]
            region = {"block_id": block_id, "row": row, "order": order, "bbox": bbox,
                      "stable": True, "members_locked": True}
            regions.append(region)
            obstacles.append({"kind": "functional_block_region", **region, "locked": True})
    by_uuid = {str(item["uuid"]): item["bbox"] for item in obstacles
               if item.get("uuid") and isinstance(item.get("bbox"), list)}
    for group in graph.get("groups", []):
        block_id = str(group.get("name") or "")
        if not block_id or block_id in member_metadata:
            continue
        bbox = _union_bbox([by_uuid[member] for member in group.get("members", []) if member in by_uuid])
        if bbox is None:
            continue
        region = {"block_id": block_id, "row": None, "order": None, "bbox": bbox,
                  "stable": True, "members_locked": True, "source": "native_group"}
        regions.append(region)
        obstacles.append({"kind": "functional_block_region", **region, "locked": True})
    # The file's paper is the smallest sheet the layout may plan on: a caller who already widened
    # the page must not be judged against A4.
    paper = _first_child(load(path), "paper")
    return {"schema_version": "schematic_layout_snapshot.v1", "snapshot_sha256": graph["file_sha256"],
            "paper": str(paper[1]) if paper is not None and len(paper) > 1 else "A4",
            "obstacles": obstacles, "block_regions": regions,
            "counts": {"symbols": len(graph["symbols"]), "wires": len(graph["wires"]),
                       "labels": len(graph["labels"]), "fields": sum(len(item.get("properties", [])) for item in graph["symbols"]),
                       "block_regions": len(regions)}}


def _batch_symbol_layout_preflight(path: Path, symbols: list[dict[str, Any]], *,
                                   layout_policy: str = "adaptive", allow_auto_reflow: bool = True,
                                   sheet_size_policy: str = "auto_expand") -> dict[str, Any]:
    """Run the exact no-write preparation sequence used by the atomic batch writer."""
    blocked_items: list[dict[str, Any]] = []
    try:
        indexes = (library_index_status("symbol", path), library_index_status("footprint", path))
    except Exception as exc:
        return {"schema_version": "batch_schematic_symbol_layout_preflight.v1", "success": False,
                "blocked_items": [{"index": None, "reference": None, "lib_id": None,
                                   "code": "library_index_unavailable", "message": str(exc)}],
                "layout_report": None}

    layout_invalid: set[int] = set()
    references: dict[str, int] = {}
    block_keys: dict[str, tuple[tuple[int, int, str], int]] = {}
    member_orders: dict[str, dict[int, int]] = {}
    for index, item in enumerate(symbols):
        if not isinstance(item, dict):
            continue
        reference = str(item.get("reference") or "").strip()
        if not reference:
            blocked_items.append(_blocked_item(item, index, "invalid_reference",
                                               "initial layout requires a non-empty symbol reference"))
            layout_invalid.add(index)
        elif reference in references:
            previous = references[reference]
            blocked_items.append(_blocked_item(item, index, "duplicate_reference",
                                               f"duplicate symbol reference: {reference}"))
            blocked_items.append(_blocked_item(symbols[previous], previous, "duplicate_reference",
                                               f"duplicate symbol reference: {reference}"))
            layout_invalid.update({index, previous})
        else:
            references[reference] = index

        intent = item.get("placement_intent")
        if not isinstance(intent, dict):
            blocked_items.append(_blocked_item(item, index, "placement_intent_required",
                                               "placement_intent is required"))
            layout_invalid.add(index)
            continue
        block_id = str(intent.get("block_id") or "").strip()
        if not block_id:
            blocked_items.append(_blocked_item(item, index, "block_id_required",
                                               "placement_intent.block_id is required"))
            layout_invalid.add(index)
            continue
        try:
            row, order, member_order = (int(intent["row"]), int(intent["order"]),
                                        int(intent["member_order"]))
        except (KeyError, TypeError, ValueError):
            blocked_items.append(_blocked_item(item, index, "placement_order_invalid",
                                               "placement_intent row/order/member_order must be integers"))
            layout_invalid.add(index)
            continue
        flow = str(intent.get("flow") or "left_to_right")
        if min(row, order, member_order) < 0:
            blocked_items.append(_blocked_item(item, index, "placement_order_invalid",
                                               "placement intent ordering values must be non-negative"))
            layout_invalid.add(index)
        if flow not in {"left_to_right", "top_to_bottom"}:
            blocked_items.append(_blocked_item(item, index, "placement_flow_invalid",
                                               "initial placement flow must be left_to_right or top_to_bottom"))
            layout_invalid.add(index)
        key = (row, order, flow)
        if block_id in block_keys and block_keys[block_id][0] != key:
            previous = block_keys[block_id][1]
            blocked_items.append(_blocked_item(item, index, "block_intent_inconsistent",
                                               f"inconsistent placement intent for block {block_id}"))
            blocked_items.append(_blocked_item(symbols[previous], previous, "block_intent_inconsistent",
                                               f"inconsistent placement intent for block {block_id}"))
            layout_invalid.update({index, previous})
        else:
            block_keys[block_id] = (key, index)
        existing_orders = member_orders.setdefault(block_id, {})
        if member_order in existing_orders:
            previous = existing_orders[member_order]
            blocked_items.append(_blocked_item(item, index, "member_order_duplicate",
                                               f"duplicate member_order in block {block_id}"))
            blocked_items.append(_blocked_item(symbols[previous], previous, "member_order_duplicate",
                                               f"duplicate member_order in block {block_id}"))
            layout_invalid.update({index, previous})
        else:
            existing_orders[member_order] = index

    try:
        layout_snapshot = _symbol_layout_snapshot(path, indexes)
    except Exception as exc:
        return {"schema_version": "batch_schematic_symbol_layout_preflight.v1", "success": False,
                "blocked_items": [{"index": None, "reference": None, "lib_id": None,
                                   "code": "existing_geometry_unreadable", "message": str(exc)}],
                "layout_report": {"schema_version": "batch_schematic_symbol_layout_preflight.v1",
                                  "success": False, "existing_obstacles": [], "candidate_regions": [],
                                  "collisions": [], "out_of_bounds": [], "suggested_rows": [],
                                  "requires_whole_sheet_reflow": False}}

    layout_inputs: list[dict[str, Any]] = []
    eligible: dict[int, dict[str, Any]] = {}
    for index, item in enumerate(symbols):
        if not isinstance(item, dict):
            blocked_items.append({"index": index, "reference": None, "lib_id": None,
                                  "code": "invalid_symbol_item", "message": "symbol item must be an object"})
            continue
        local_error = index in layout_invalid
        if item.get("lib_id") == "power:PWR_FLAG":
            blocked_items.append(_blocked_item(item, index, "batch_pwr_flag_forbidden",
                                               "batch PWR_FLAG creation is forbidden; use add_schematic_symbol with typed power_flag_intent during topology_write or power_flags"))
            local_error = True
        if "position" in item:
            blocked_items.append(_blocked_item(item, index, "caller_coordinates_forbidden",
                                               "caller-authored symbol coordinates are forbidden; provide placement_intent"))
            local_error = True
        try:
            info = symbol_info(str(item.get("lib_id") or ""), path, indexes[0])
            half_width, half_height = symbol_half_extents(info, float(item.get("angle", 0)))
        except Exception as exc:
            blocked_items.append(_blocked_item(item, index, "symbol_resolution_failed", str(exc)))
            local_error = True
        if not local_error:
            eligible[index] = item
            layout_inputs.append({**item, "half_width": half_width, "half_height": half_height,
                                  "pins": info.get("pins", [])})

    try:
        layout_report = (preflight_initial_symbol_layout(
            layout_inputs, existing_obstacles=layout_snapshot,
            input_snapshot_sha256=layout_snapshot["snapshot_sha256"],
            layout_policy=layout_policy, allow_auto_reflow=allow_auto_reflow,
            sheet_size_policy=sheet_size_policy,
        ) if layout_inputs else {
            "schema_version": "batch_schematic_symbol_layout_preflight.v1", "success": False,
            "layout": None, "blocks": [], "rows": [], "suggested_rows": [],
            "collisions": [], "out_of_bounds": [], "existing_obstacles": layout_snapshot["obstacles"],
            "candidate_regions": [], "requires_whole_sheet_reflow": False,
            "error": "no symbols were eligible for layout after batch validation",
        })
    except Exception as exc:
        layout_report = {"schema_version": "batch_schematic_symbol_layout_preflight.v1", "success": False,
                         "layout": None, "blocks": [], "rows": [], "suggested_rows": [],
                         "collisions": [], "out_of_bounds": [], "existing_obstacles": layout_snapshot["obstacles"],
                         "candidate_regions": [], "requires_whole_sheet_reflow": False, "error": str(exc)}
        blocked_items.append({"index": None, "reference": None, "lib_id": None,
                              "code": "placement_intent_invalid", "message": str(exc)})

    positions = ({entry["reference"]: entry["position"]
                  for entry in (layout_report or {}).get("layout", {}).get("placements", [])}
                 if layout_report and layout_report.get("success") else {})
    for index, item in eligible.items():
        arguments = dict(item)
        intent = arguments.pop("placement_intent", None)
        arguments.pop("position", None)
        arguments["position"] = positions.get(str(item.get("reference") or ""), [12.7, 12.7])
        properties = dict(arguments.get("properties") or {})
        if isinstance(intent, dict):
            properties.update({_LAYOUT_BLOCK_ID: str(intent["block_id"]),
                               _LAYOUT_ROW: str(intent["row"]), _LAYOUT_ORDER: str(intent["order"])})
        arguments["properties"] = properties
        try:
            _validated_symbol_arguments(path, arguments, indexes)
        except FootprintResolutionReceiptError as exc:
            field_path, expected, received = _symbol_batch_field(index, item, str(exc))
            blocked = _blocked_item(
                item, index, "footprint_resolution_receipt_rejected", str(exc),
                field_path=field_path, expected=expected, received=received,
            )
            blocked["diagnostic"] = exc.diagnostic
            blocked_items.append(blocked)
        except Exception as exc:
            field_path, expected, received = _symbol_batch_field(index, item, str(exc))
            blocked_items.append(_blocked_item(
                item, index, "symbol_validation_failed", str(exc),
                field_path=field_path, expected=expected, received=received,
            ))

    if layout_report and not layout_report.get("success"):
        for finding in [*layout_report.get("out_of_bounds", []), *layout_report.get("collisions", [])]:
            references = set(str(value) for value in finding.get("references", []) if value)
            block_id = str(finding.get("block_id") or "")
            for item_index, item in eligible.items():
                intent = item.get("placement_intent") or {}
                if (str(item.get("reference") or "") in references or
                        (block_id and str(intent.get("block_id") or "") == block_id)):
                    blocked_items.append(_blocked_item(
                        item, item_index, str(finding.get("code") or "layout_bounds"),
                        str(finding.get("message") or "layout preflight failed"),
                    ))

    prepared = []
    if not blocked_items and layout_report:
        for item_index, item in enumerate(symbols):
            try:
                arguments = dict(item)
                intent = arguments.pop("placement_intent", None)
                arguments["position"] = positions[str(item.get("reference") or "")]
                properties = dict(arguments.get("properties") or {})
                if isinstance(intent, dict):
                    properties.update({_LAYOUT_BLOCK_ID: str(intent["block_id"]),
                                       _LAYOUT_ROW: str(intent["row"]),
                                       _LAYOUT_ORDER: str(intent["order"])})
                arguments["properties"] = properties
                prepared.append(_validated_symbol_arguments(path, arguments, indexes))
            except Exception as exc:
                message = str(exc)
                field = "footprint" if "footprint" in message.lower() else (
                    "lib_id" if "symbol" in message.lower() else "items"
                )
                blocked_items.append(_blocked_item(
                    item, item_index, "invalid_batch_item", message,
                    field_path=f"symbols[{item_index}].{field}",
                    expected=("library_id string" if field in {"footprint", "lib_id"}
                              else "validated symbol item"),
                    received=item.get(field),
                ))
    return {"schema_version": "batch_schematic_symbol_layout_preflight.v1",
            "success": not blocked_items and bool(layout_report and layout_report.get("success")),
            "blocked_items": blocked_items, "layout_report": layout_report,
            "prepared": prepared, "input_snapshot_sha256": layout_snapshot["snapshot_sha256"]}


@mcp.tool()
def batch_add_schematic_symbols(
    schematic_path: str,
    symbols: BatchSchematicSymbols = [],
    phase_token: str | None = None,
    expected_snapshot_sha256: str | None = None,
    layout_policy: Literal["adaptive", "strict"] = "adaptive",
    allow_auto_reflow: bool = True,
    sheet_size_policy: Literal["auto_expand", "fixed"] = "auto_expand",
    plan_id: str | None = None,
    response_profile: Literal["compact", "summary", "full"] = "compact",
    dry_run: bool = True,
) -> WriteResult:
    """Atomically add symbols using semantic ordering and adaptive, coordinate-free layout.

    ``layout_policy`` is ``adaptive`` or ``strict``; automatic row expansion/reflow and
    A4→A3→A2 sheet selection are controlled by the two explicit public policy fields.

    Supply either ``symbols`` or the ``plan_id`` returned by a successful dry run or by
    ``preflight_batch_symbol_layout``.  Applying by ``plan_id`` writes the exact operations the
    server already validated, so the batch never has to be transmitted twice; the plan is rejected
    if the schematic changed since it was validated, and it can only be applied once.

    ``response_profile`` defaults to ``compact``: counts, snapshot hashes and gate outcomes, with
    the complete receipt — operations, placements, layout report — kept as ``artifact_id``.
    """
    symbols = [item.model_dump() if hasattr(item, "model_dump") else item for item in symbols]
    path = resolve_schematic_path(schematic_path)
    try:
        if plan_id and symbols:
            raise ValueError("supply either symbols or plan_id, not both")
        _require_phase_if_managed(path, phase_token, "batch_add_schematic_symbols", {"topology_write"})
        if plan_id:
            return _apply_symbol_write_plan(path, plan_id, response_profile, dry_run)
        if not symbols:
            raise ValueError("symbols must contain at least one symbol request, or supply plan_id")
        preflight = _batch_symbol_layout_preflight(
            path, symbols, layout_policy=layout_policy, allow_auto_reflow=allow_auto_reflow,
            sheet_size_policy=sheet_size_policy,
        )
    except Exception as exc:
        return WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__, message=str(exc))
    actual_snapshot = preflight.get("input_snapshot_sha256")
    expected_snapshot = (
        _normalized_sha256(expected_snapshot_sha256)
        if expected_snapshot_sha256 is not None else None
    )
    if expected_snapshot is not None and not snapshot_matches(actual_snapshot, expected_snapshot):
        stale = stale_write_result(
            dry_run=dry_run, expected=expected_snapshot, current=actual_snapshot,
            message="schematic snapshot does not match expected_snapshot_sha256",
        )
        stale.batch_layout_report = preflight.get("layout_report")
        return write_response(
            stale,
            path, "batch-symbol-placement", response_profile)
    if not preflight["success"]:
        messages = list(dict.fromkeys(
            str(item.get("message") or "") for item in preflight["blocked_items"]
        ))
        item_diagnostics = next(
            (item for item in preflight["blocked_items"]
             if isinstance(item.get("index"), int)),
            None,
        )
        invalid_items = sorted({int(item["index"]) for item in preflight["blocked_items"]
                                if isinstance(item.get("index"), int)})
        item_diagnostics = item_diagnostics or {}
        diagnostic_index = item_diagnostics.get("index")
        diagnostic_field = item_diagnostics.get("field_path")
        if isinstance(diagnostic_index, int) and not diagnostic_field:
            diagnostic_field = f"symbols[{diagnostic_index}]"
        return write_response(
            WriteResult(success=False, dry_run=dry_run, error="batch_preflight_failed",
                        error_code="invalid_batch_item" if isinstance(diagnostic_index, int)
                        else "batch_preflight_failed",
                        message="batch symbol preflight blocked the atomic write: " + "; ".join(messages[:3]),
                        blocked_items=preflight["blocked_items"],
                        item_index=diagnostic_index,
                        field_path=diagnostic_field,
                        expected=item_diagnostics.get("expected", "valid batch symbol object"),
                        received=item_diagnostics.get("received"),
                        valid_items=max(0, len(symbols) - len(invalid_items)),
                        invalid_items=invalid_items,
                        batch_layout_report=preflight["layout_report"],
                        checks={"batch_symbol_preflight": preflight}),
            path, "batch-symbol-placement", response_profile)
    plan = _symbol_write_plan(path, preflight)
    result = _verified_write(
        path, _symbol_batch_operations(path, preflight), dry_run, False,
        expected_snapshot_sha256=actual_snapshot,
    )
    result.checks["initial_layout"] = preflight["layout_report"]["layout"]
    result.batch_layout_report = preflight["layout_report"]
    if result.success and not dry_run:
        consume_write_plan(path, plan["plan_id"], {"applied_by": "symbols",
                                                   "after_snapshot_sha256": result.after_snapshot_sha256})
    return write_response(result, path, "batch-symbol-placement", response_profile,
                           plan_id=plan["plan_id"])


def _apply_symbol_write_plan(path: Path, plan_id: str, response_profile: str,
                             dry_run: bool) -> WriteResult:
    """Write a previously validated symbol batch without retransmitting it."""
    try:
        plan = load_write_plan(path, plan_id, _SYMBOL_WRITE_PLAN_KIND, file_sha256(path))
    except WritePlanError as exc:
        return write_plan_error(exc, dry_run)
    result = _verified_write(path, plan["operations"], dry_run, False,
                             expected_snapshot_sha256=plan["base_snapshot_sha256"])
    result.checks["write_plan"] = {"plan_id": plan_id, "kind": _SYMBOL_WRITE_PLAN_KIND,
                                   "revalidated": True,
                                   "layout_plan_sha256": plan.get("metadata", {}).get("layout_plan_sha256")}
    if result.success and not dry_run:
        consume_write_plan(path, plan_id, {"applied_by": "plan_id",
                                           "after_snapshot_sha256": result.after_snapshot_sha256})
    return write_response(result, path, "batch-symbol-placement", response_profile, plan_id=plan_id)


@mcp.tool()
def delete_schematic_symbol(schematic_path: str, target: dict[str, Any], dry_run: bool = True) -> WriteResult:
    """Delete one exactly resolved symbol; connected remnants are exposed by post-write checks."""
    return _verified_write(resolve_schematic_path(schematic_path), [{"op": "delete_symbol", "target": target}], dry_run, False)



__all__ = [name for name in globals() if not name.startswith("__")]
