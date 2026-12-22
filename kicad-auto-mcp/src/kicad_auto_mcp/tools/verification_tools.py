from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import __version__
from ..core.cli import generate_netlist as cli_netlist, run_erc as cli_erc
from ..sch.connectivity import (
    CONTRACT_SCHEMA_VERSION, audit_erc_project_policy, contract_expected_nc_pins,
    local_connection_findings, marked_no_connect_pins, power_flag_rails, validate_contract, validate_contract_shape,
    validate_power_flag_intent,
)
from ..sch.design_rule_report import blocking_items, schematic_design_rules
from ..sch.confirmation_projection import confirmation_queue_path, confirmation_state_sha256
from ..sch.confirmation_rules import (check_cited_confirmations, cited_confirmation_ids,
                                      load_confirmation_queue)
from ..app.sch_workflow import WorkflowGateError, authorize as authorize_phase
from ..core.hash_utils import SHA256_PATTERN, file_sha256
from ..core.models import MaxFailureItems
from ..sch.library import footprint_info
from ..app.context import new_context
from ..core.read_artifacts import validate_large_response_options
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_semantic_inputs import inspect_semantic_analysis_handoff
from ..core.schematic_files import schematic_snapshot_sha256
from ..sch.pins import list_pin_locations
from ..sch.presentation import lint_schematic_presentation
from ..sch.power_flag_erc import missing_power_flag_candidates
from ..sch.reroute import reroute
from ..sch.footprint_pad_roles import FOOTPRINT_PAD_ROLE_CODES
from ..sch.review import (connectivity_contract_nc_binding, erc_evidence,
                          footprint_pad_role_findings, judged_evidence, map_erc_objects,
                          roundtrip_check_summary, roundtrip_evidence, schematic_validation_cache_key,
                          static_evidence,
                          static_schematic_checks)
from ..sch.schematic import read_graph
from ..sch.schematic_drawing import SchematicDrawing
from ..sch.semantic_presentation import (validate_semantic_presentation_coverage as
                                         validate_semantic_coverage)
from ..sch.sch_write_checks import (MILESTONE_REASONS, MILESTONE_RESULT_CACHE,
                                           MILESTONE_RESULT_CACHE_LIMIT, full_candidate_checks,
                                           cached_baseline_checks, schematic_editor_state,
                                           erc_finding_keys, finding_keys_of)
from ..app.sch_workflow import (complete_phase_with_git_checkpoint, generation_artifact_root,
                                persist_generation_artifact)
from ..app.policies import (SCHEMATIC_ERC, SCHEMATIC_MILESTONE, SCHEMATIC_ROUNDTRIP,
                            SCHEMATIC_ROUNDTRIP_WITHOUT_ERC, SCHEMATIC_STATIC, boolean_policy)
from ..app.sch_edits import write_schematic
from ..core.errors import KicadAutoError
from ..runtime.projection import validation_summary, write_response
from ..runtime.server_core import (artifact_ref, bounded_failure_preview, error_response,
                                   existing_artifact_fields, resolve_schematic_path,
                                   response_artifact_fields)
from .presentation_tools import _require_presentation_phase, _workflow_semantic_handoff
from ..core.profiling import mark_cache_hit
from ..sch.source_evidence import validate_source_evidence_closure_file
from ..core.fileio import load_project_document
from ..pcb.pcb_design_rules import project_sibling


_POWER_FLAG_VALIDATION_CACHE: dict[
    tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]
] = {}
_POWER_FLAG_VALIDATION_CACHE_LIMIT = 16


def _failed_result_reasons(
    result: dict[str, Any],
    *,
    error_code: str,
    failure_type: str,
    message: str,
    json_pointer: str,
    suggested_correction: str,
) -> list[dict[str, Any]]:
    """Preserve provider diagnostics and fail closed when a failed result is otherwise empty."""
    reasons = result.get("failure_reasons")
    if isinstance(reasons, list) and reasons:
        structured = [item for item in reasons if isinstance(item, dict)]
        if structured:
            return structured
    if result.get("error_code"):
        return [{"error_code": result["error_code"], "message": result.get("message"),
                 **(result.get("reason") or {})}]
    findings = result.get("findings")
    if result.get("success") is False and not findings:
        return [{
            "error_code": error_code,
            "failure_type": failure_type,
            "message": message,
            "json_pointer": json_pointer,
            "conflicting_path": None,
            "expected": True,
            "actual": False,
            "suggested_correction": suggested_correction,
        }]
    return []


_VERIFICATION_CHECK_CORRECTIONS = {
    "save_ok": ("provider", "Save a readable schematic snapshot before final verification."),
    "reopen_ok": ("netlist", "Correct the schematic parse error and reopen the saved snapshot."),
    "parse_ok": ("netlist", "Correct the schematic parse error before retrying verification."),
    "netlist_ok": ("netlist", "Correct netlist export errors before retrying verification."),
    "erc_ok": ("netlist", "Resolve ERC or project ERC-policy findings, then rerun verification."),
    "static_integrity_ok": ("contract", "Resolve blocking static findings before retrying."),
    "native_format_ok": ("schema", "Save the schematic in the supported native KiCad format."),
    "presentation_ok": ("contract", "Resolve blocking presentation or semantic coverage findings."),
    "library_resolution_ok": ("provider", "Resolve all symbol and library references."),
    "footprint_contracts_ok": ("contract", "Resolve footprint contract findings."),
    "grid_integrity_ok": ("contract", "Move off-grid objects onto the supported schematic grid."),
    "required_pin_closure_ok": ("contract", "Resolve connectivity-contract and required-pin findings."),
    "semantic_handoff_ready": ("contract", "Publish a fresh ready semantic handoff with complete coverage."),
    "evidence_closure_ok": ("contract", "Audit and repair the final semantic/source evidence closure."),
    "design_rules_ok": ("contract", "Fix each design-rule violation in the drawing; answer each question or "
                        "record the user's exception in schematic-rule-answers.json."),
    "gui_state_not_conflicting": ("provider", "Close or reload conflicting unsaved KiCad editor state."),
}


def _verification_failure_reasons(
    generation_checks: dict[str, bool], contract: dict[str, Any],
) -> list[dict[str, Any]]:
    reasons = _failed_result_reasons(
        contract,
        error_code="connectivity_contract_failed_without_diagnostics",
        failure_type="contract",
        message="The connectivity contract failed without provider findings.",
        json_pointer="/contract",
        suggested_correction="Inspect and correct the connectivity contract before retrying.",
    )
    for check, passed in generation_checks.items():
        if passed:
            continue
        failure_type, correction = _VERIFICATION_CHECK_CORRECTIONS.get(
            check, ("provider", "Inspect the failed verification check before retrying.")
        )
        reasons.append({
            "error_code": f"verification_{check}_failed",
            "failure_type": failure_type,
            "message": f"Final verification check {check} failed.",
            "json_pointer": f"/generation_checks/{check}",
            "conflicting_path": None,
            "expected": True,
            "actual": False,
            "suggested_correction": correction,
        })
    return reasons


@mcp.tool()
def generate_netlist(schematic_path: str, include_raw: bool = False,
                     response_profile: Literal["summary", "full"] = "summary") -> dict[str, Any]:
    """Export a netlist summary by default; complete topology is persisted for scoped reads."""
    try:
        if response_profile not in {"summary", "full"}:
            raise ValueError("response_profile must be summary or full")
        path = resolve_schematic_path(schematic_path)
        snapshot = schematic_snapshot_sha256(path)
        result = cli_netlist(path)
        if schematic_snapshot_sha256(path) != snapshot:
            raise KicadAutoError("stale_snapshot", "schematic changed during netlist export")
        if response_profile == "full":
            if not include_raw:
                result.pop("raw", None)
            return {**result, "snapshot_ref": snapshot}
        topology = result.get("topology", {})
        return {
            "success": bool(result.get("success")),
            "snapshot_ref": snapshot,
            "topology_fingerprint": result.get("topology_fingerprint"),
            "counts": {"components": len(topology.get("components", [])),
                       "nets": len(topology.get("nets", []))},
            **artifact_ref("netlist", result, str(path)),
        }
    except Exception as exc:
        return error_response(exc)


def _erc_compact_summary(mapped: dict[str, Any], top_n: int) -> dict[str, Any]:
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1 or top_n > 100:
        raise ValueError("top_n must be an integer between 1 and 100")
    violations = mapped.get("violations", [])
    if not isinstance(violations, list):
        violations = []
    by_type: Counter[str] = Counter()
    by_reference: Counter[str] = Counter()
    summarized: list[dict[str, Any]] = []
    for violation in violations:
        if not isinstance(violation, dict):
            continue
        rule = str(violation.get("rule_id") or violation.get("type") or violation.get("code") or "unknown")
        by_type[rule] += 1
        references: set[str] = set()
        candidates = [violation.get("mcp_ref"), *list(violation.get("object_refs") or []),
                      *list(violation.get("items") or [])]
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            locator = candidate.get("locator", candidate)
            if isinstance(locator, dict) and locator.get("reference"):
                references.add(str(locator["reference"]))
            if candidate.get("reference"):
                references.add(str(candidate["reference"]))
        if violation.get("reference"):
            references.add(str(violation["reference"]))
        for reference in references:
            by_reference[reference] += 1
        summarized.append({
            "type": rule, "severity": violation.get("severity"),
            "message": violation.get("message"), "references": sorted(references),
            "id": violation.get("id") or violation.get("hash"),
        })
    return {
        "by_type": dict(sorted(by_type.items())),
        "by_reference": dict(sorted(by_reference.items())),
        "top_N": summarized[:top_n],
    }


@mcp.tool()
def run_erc(schematic_path: str, response_profile: Literal["summary", "full"] = "summary", detail_level: Literal["summary", "full"] | None = None,
            top_n: Annotated[int, Field(ge=1, le=100)] = 10) -> dict[str, Any]:
    """Run ERC with compact by-type/by-reference rollups; full detail stays artifact-backed."""
    try:
        if detail_level is not None:
            if detail_level not in {"summary", "full"}:
                raise ValueError("detail_level must be summary or full")
            if response_profile != "summary" and response_profile != detail_level:
                raise ValueError("response_profile and detail_level disagree")
            response_profile = detail_level
        if response_profile not in {"summary", "full"}:
            raise ValueError("response_profile must be summary or full")
        path = resolve_schematic_path(schematic_path)
        snapshot = {"schematic": schematic_snapshot_sha256(path)}
        result = cli_erc(path)
        result["mapped"] = map_erc_objects(path, result)
        if schematic_snapshot_sha256(path) != snapshot["schematic"]:
            raise KicadAutoError("stale_snapshot", "schematic changed during ERC")
        validation = validation_summary(SCHEMATIC_ERC.report(
            {"erc": erc_evidence(result, snapshot)}, snapshot, None))
        if response_profile == "full":
            return {**result, "success": True, "validation": validation}
        mapped = result["mapped"]
        return {
            "success": True,
            "validation": validation,
            "snapshot_ref": snapshot["schematic"],
            "counts": {"violations": int(mapped.get("count", 0))},
            **_erc_compact_summary(mapped, top_n),
            **artifact_ref("erc", result, str(path)),
        }
    except Exception as exc:
        return error_response(exc)


def _validate_connectivity_contract_evidence(
    path: Path, manifest: dict[str, Any], require_power_flags_present: bool,
    *, repeated_pin_rule: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Collect one graph/netlist snapshot and return aggregate validation plus reusable topology.

    ``repeated_pin_rule`` is off only for a block-scoped manifest, which carries no
    ``required_pins`` to declare a repeated signal pin with.
    """
    snapshot_before = schematic_snapshot_sha256(path)
    netlist = cli_netlist(path)
    pins = list_pin_locations(path)
    graph = read_graph(path)
    pin_types = {(str(pin["reference"]), str(pin["number"])): str(pin.get("type") or "")
                 for pin in pins}
    memberships: dict[tuple[str, str], list[str]] = {}
    for net in netlist["topology"].get("nets", []):
        name = str(net.get("name") or "").lstrip("/")
        for node in net.get("nodes", []):
            memberships.setdefault(
                (str(node.get("reference") or ""), str(node.get("pin") or "")), []
            ).append(name)
    actual_power_flags: dict[str, str] = {}
    for symbol in graph["symbols"]:
        if symbol.get("lib_id") != "power:PWR_FLAG":
            continue
        reference = str(symbol.get("reference") or "")
        nets = sorted({name for (ref, _), names in memberships.items() if ref == reference
                       for name in names})
        actual_power_flags[reference] = nets[0] if len(nets) == 1 else ""
    net_by_pin = {key: names[0] for key, names in memberships.items() if len(names) == 1}
    graph_power_flags = power_flag_rails(graph, pins, net_by_pin)
    for reference, rail in graph_power_flags.items():
        if not actual_power_flags.get(reference):
            actual_power_flags[reference] = rail
    explicit_nc = marked_no_connect_pins(graph, pins)
    result = validate_contract(
        netlist["topology"], manifest, explicit_nc, pin_types, actual_power_flags,
        require_power_flags_present, symbol_pins=pins if repeated_pin_rule else None,
    )
    snapshot_after = schematic_snapshot_sha256(path)
    if snapshot_before != snapshot_after:
        raise KicadAutoError("stale_snapshot", "schematic changed during connectivity validation",
                             expected_snapshot=snapshot_before, current_snapshot=snapshot_after)
    return {
        **result,
        "schematic_path": str(path),
        "snapshot_ref": snapshot_after,
        "topology_fingerprint": netlist["topology_fingerprint"],
    }, netlist["topology"]


@mcp.tool()
def validate_connectivity_contract(
    schematic_path: str, manifest: dict[str, Any], require_power_flags_present: bool = True,
) -> dict[str, Any]:
    """Validate a typed design-intent connectivity manifest before ERC."""
    try:
        result, _ = _validate_connectivity_contract_evidence(
            resolve_schematic_path(schematic_path), manifest, require_power_flags_present,
        )
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def validate_schematic_functional_block_connectivity(
    schematic_path: str, manifest: dict[str, Any], block_id: str, phase_token: str,
) -> dict[str, Any]:
    """Export the current netlist and evaluate one typed block's rail/pin-set assertions."""
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_phase(new_context(),
            path, phase_token, "validate_schematic_functional_block_connectivity",
            {"topology_write"},
        )
        if manifest.get("schema_version") != CONTRACT_SCHEMA_VERSION:
            raise ValueError(f"manifest schema_version must be {CONTRACT_SCHEMA_VERSION}")
        matches = [item for item in manifest.get("functional_blocks", [])
                   if item.get("block_id") == block_id]
        if len(matches) != 1:
            raise ValueError("block_id must resolve exactly once in functional_blocks")
        scoped = {
            "schema_version": CONTRACT_SCHEMA_VERSION,
            "ground_net": manifest.get("ground_net"),
            "power_rails": manifest.get("power_rails"),
            "functional_blocks": matches,
            "required_block_kinds": [matches[0].get("kind")],
            "devices": [], "decoupling_capacitors": [], "required_pins": [], "power_flags": [],
        }
        try:
            result, _ = _validate_connectivity_contract_evidence(
                path, scoped, False, repeated_pin_rule=False,
            )
        except Exception as exc:
            result = error_response(exc)
        receipt = {
            "schema_version": "functional_block_connectivity_receipt.v1",
            "block_id": block_id,
            "manifest_sha256": "sha256:" + hashlib.sha256(json.dumps(
                manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            ).encode()).hexdigest(),
            "schematic_sha256": schematic_snapshot_sha256(path),
            "topology_fingerprint": result.get("topology_fingerprint"),
            "status": "passed" if result.get("success") else "failed",
            "functional_block_results": result.get("functional_block_results", []),
            "findings": result.get("findings", []),
            "failure_reasons": _failed_result_reasons(
                result,
                error_code="functional_block_validation_failed_without_diagnostics",
                failure_type="contract",
                message="Functional-block connectivity validation failed without findings.",
                json_pointer="/functional_blocks",
                suggested_correction=(
                    "Inspect the block contract and provider output before retrying."
                ),
            ),
        }
        artifact = persist_generation_artifact(
            path, "functional_block_connectivity_receipt", receipt,
        )
        return {**result, "receipt": artifact}
    except Exception as exc:
        return error_response(exc)


def _load_contract_file(
    schematic: Path, contract_path: str, contract_sha256: str,
) -> tuple[dict[str, Any], Path, str]:
    path = Path(contract_path).expanduser().resolve()
    try:
        path.relative_to(schematic.parent.resolve())
    except ValueError as exc:
        raise ValueError("contract_path must remain inside the schematic project") from exc
    if not path.is_file():
        raise ValueError("contract_path must name an existing JSON file")
    actual_sha256 = file_sha256(path)
    if contract_sha256 != actual_sha256:
        raise ValueError("connectivity contract hash mismatch")
    try:
        contract = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("connectivity contract must contain valid JSON") from exc
    if not isinstance(contract, dict):
        raise ValueError("connectivity contract root must be an object")
    return contract, path, actual_sha256


def _load_connectivity_preparation_receipt(
    schematic: Path, receipt_id: str,
) -> tuple[dict[str, Any], dict[str, str]]:
    if not isinstance(receipt_id, str) or not SHA256_PATTERN.fullmatch(receipt_id):
        raise ValueError("receipt_id must be a sha256-bound preparation receipt ID")
    root = generation_artifact_root(schematic)
    matches: list[tuple[Path, dict[str, Any]]] = []
    for candidate in root.glob("connectivity_preparation_receipt-*.json"):
        if file_sha256(candidate) != receipt_id:
            continue
        document = json.loads(candidate.read_text(encoding="utf-8"))
        if (isinstance(document, dict)
                and document.get("schema_version") == "connectivity_preparation_receipt.v1"):
            matches.append((candidate, document))
    if len(matches) != 1:
        raise WorkflowGateError(
            "receipt_id must identify exactly one connectivity preparation receipt"
        )
    path, receipt = matches[0]
    if receipt.get("schematic_path") != str(schematic.resolve()):
        raise WorkflowGateError("connectivity preparation receipt schematic binding mismatch")
    contract, contract_path, contract_sha256 = _load_contract_file(
        schematic,
        str(receipt.get("contract_path") or ""),
        str(receipt.get("contract_sha256") or ""),
    )
    if contract.get("schema_version") != CONTRACT_SCHEMA_VERSION:
        raise WorkflowGateError("prepared connectivity contract schema is unsupported")
    binding = {
        "kind": "connectivity_preparation_receipt",
        "path": str(path),
        "sha256": receipt_id,
        "contract_path": str(contract_path),
        "contract_sha256": contract_sha256,
    }
    return receipt, binding


def _contract_confirmation_findings(schematic: Path, contract: Any) -> list[dict[str, Any]]:
    """Blocking findings for confirmations a contract cites that cannot serve as authority.

    Citations are ``confirmation_id`` / ``confirmation_ids`` fields or ``conf.*`` ids in any
    string, so a pin assignment justified by a superseded or source-unverified decision fails
    before it is frozen into the gate.
    """
    cited: set[str] = set()

    def collect(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                collect(child, str(child_key))
        elif isinstance(value, list):
            for child in value:
                collect(child, key)
        elif isinstance(value, str):
            if key in {"confirmation_id", "confirmation_ids"} and value.strip():
                cited.add(value.strip())
            cited.update(cited_confirmation_ids(value))

    collect(contract)
    if not cited:
        return []
    try:
        problems = check_cited_confirmations(
            load_confirmation_queue(confirmation_queue_path(schematic)), cited,
        )
    except ValueError as exc:
        problems = [{"code": "confirmation_queue_invalid", "confirmation_id": None,
                     "message": str(exc)}]
    return [{**problem, "rule_id": problem.get("confirmation_id"), "blocking": True}
            for problem in problems]


@mcp.tool()
def prepare_connectivity_contract(
    schematic_path: str, contract_path: str, contract_sha256: str,
) -> dict[str, Any]:
    """Validate one hash-bound contract and persist reusable aggregate connectivity evidence."""
    try:
        path = resolve_schematic_path(schematic_path)
        contract, resolved_contract_path, resolved_contract_sha = _load_contract_file(
            path, contract_path, contract_sha256,
        )
        validate_contract_shape(contract)
        aggregate, local_topology = _validate_connectivity_contract_evidence(
            path, contract, False,
        )
        local_requirements = contract.get("local_connection_requirements")
        local_connections = (
            local_connection_findings(path, local_requirements, local_topology)
            if not aggregate.get("error") else {
                "success": False,
                "schema_version": "local_connection_contract_validation.v1",
                "findings": [],
                "counts": {},
                "waived": [],
            }
        )
        confirmation_findings = _contract_confirmation_findings(path, contract)
        findings = [
            *list(aggregate.get("findings", [])),
            *list(local_connections.get("findings", [])),
            *confirmation_findings,
        ]
        failure_reasons = _failed_result_reasons(
            aggregate,
            error_code="connectivity_preparation_failed_without_diagnostics",
            failure_type="contract",
            message="Connectivity preparation failed without provider diagnostics.",
            json_pointer="/aggregate",
            suggested_correction="Correct the frozen contract or topology, then prepare it once.",
        )
        if confirmation_findings:
            failure_reasons = [*failure_reasons, {
                "error_code": "connectivity_contract_cites_unusable_confirmation",
                "failure_type": "contract",
                "message": "; ".join(item["message"] for item in confirmation_findings),
                "json_pointer": "",
                "conflicting_path": None,
                "expected": "decided, non-superseded, source-verified confirmations",
                "actual": sorted(str(item.get("confirmation_id")) for item in confirmation_findings),
                "suggested_correction": (
                    "Cite the superseding confirmation, verify the transcribed table against "
                    "its cited source, or cite the source evidence directly."
                ),
            }]
        passed = (bool(aggregate.get("success")) and not local_connections.get("findings")
                  and not confirmation_findings)
        receipt = {
            "schema_version": "connectivity_preparation_receipt.v1",
            "schematic_path": str(path),
            "schematic_sha256": schematic_snapshot_sha256(path),
            "contract_path": str(resolved_contract_path),
            "contract_sha256": resolved_contract_sha,
            "contract_schema_version": contract.get("schema_version"),
            "topology_fingerprint": aggregate.get("topology_fingerprint"),
            "aggregate_connectivity": {
                "success": bool(aggregate.get("success")),
                "schema_version": aggregate.get("schema_version"),
                "functional_block_results": aggregate.get(
                    "functional_block_results", []
                ),
                "counts": aggregate.get("counts", {}),
                "findings": aggregate.get("findings", []),
            },
            "local_connections": local_connections,
            "findings": findings,
            "failure_reasons": failure_reasons,
            "status": "passed" if passed else "failed",
        }
        artifact = persist_generation_artifact(
            path, "connectivity_preparation_receipt", receipt,
        )
        return {
            "success": passed,
            "prepared": passed,
            "receipt_id": artifact["sha256"],
            "receipt": artifact,
            "topology_fingerprint": receipt["topology_fingerprint"],
            "counts": {
                "contract_findings": len(aggregate.get("findings", [])),
                "local_connection_blocking": len(local_connections.get("findings", [])),
                "confirmation_citation_blocking": len(confirmation_findings),
            },
            "findings": findings,
            "failure_reasons": failure_reasons,
        }
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def commit_connectivity_gate(
    schematic_path: str, receipt_id: str, phase_token: str,
) -> dict[str, Any]:
    """Bind a passed preparation receipt and run only the static workflow gate."""
    try:
        path = resolve_schematic_path(schematic_path)
        authorize_phase(new_context(),
            path, phase_token, "commit_connectivity_gate", {"connectivity_contract"},
        )
        prepared, binding = _load_connectivity_preparation_receipt(path, receipt_id)
        if prepared.get("status") != "passed":
            raise WorkflowGateError("connectivity preparation receipt did not pass")
        if prepared.get("schematic_sha256") != schematic_snapshot_sha256(path):
            raise WorkflowGateError("connectivity preparation receipt is stale")
        contract, _, _ = _load_contract_file(
            path, binding["contract_path"], binding["contract_sha256"],
        )
        # A pin the contract declares expected_nc may carry its NC marker; the static rule only
        # waives that for power_out pins (an unused module supply output), never power_in.
        static_checks = static_schematic_checks(
            path, expected_nc_pins=contract_expected_nc_pins(contract),
        )
        static_count = len(finding_keys_of(static_checks, blocking_only=True))
        gate_passed = static_count == 0
        failure_reasons = []
        if static_count:
            failure_reasons.append({
                "error_code": "connectivity_static_integrity_not_clean",
                "failure_type": "netlist",
                "message": "Blocking static schematic findings prevent connectivity approval.",
                "json_pointer": "/counts/static_blocking",
                "conflicting_path": None,
                "expected": 0,
                "actual": static_count,
                "suggested_correction": (
                    "Reopen topology_write and resolve the blocking static findings."
                ),
            })
        receipt = {
            "schema_version": "connectivity_contract_receipt.v2",
            "preparation_receipt_id": receipt_id,
            "contract_sha256": binding["contract_sha256"],
            "schematic_sha256": schematic_snapshot_sha256(path),
            "topology_fingerprint": prepared.get("topology_fingerprint"),
            "provider": {"name": "kicad-auto-mcp", "version": __version__},
            "counts": {
                "contract_findings": len(prepared.get("findings", [])),
                "static_blocking": static_count,
            },
            "failure_reasons": failure_reasons,
            "status": "passed" if gate_passed else "failed",
        }
        artifact = persist_generation_artifact(
            path, "connectivity_contract_receipt", receipt,
        )
        result: dict[str, Any] = {
            "success": gate_passed,
            "gate_passed": gate_passed,
            "receipt": artifact,
            "preparation_receipt_id": receipt_id,
            "counts": receipt["counts"],
            "failure_reasons": failure_reasons,
        }
        if gate_passed:
            transition = complete_phase_with_git_checkpoint(
                path, phase_token, [binding, artifact],
            )
            result.update({
                "next_phase": transition["phase"],
                "phase_token": transition["phase_token"],
                "git_checkpoint": transition["git_checkpoint"],
            })
        return result
    except Exception as exc:
        return error_response(exc)


def _validate_power_flags_only(
    path: Path, contract: dict[str, Any],
) -> dict[str, Any]:
    snapshot_before = schematic_snapshot_sha256(path)
    netlist = cli_netlist(path)
    pins = list_pin_locations(path)
    graph = read_graph(path)
    pin_types = {
        (str(pin["reference"]), str(pin["number"])): str(pin.get("type") or "")
        for pin in pins
    }
    memberships: dict[tuple[str, str], list[str]] = {}
    for net in netlist["topology"].get("nets", []):
        name = str(net.get("name") or "").lstrip("/")
        for node in net.get("nodes", []):
            memberships.setdefault(
                (str(node.get("reference") or ""), str(node.get("pin") or "")), []
            ).append(name)
    actual_flags: dict[str, str] = {}
    for symbol in graph["symbols"]:
        if symbol.get("lib_id") != "power:PWR_FLAG":
            continue
        reference = str(symbol.get("reference") or "")
        nets = sorted({
            name
            for (member_reference, _), names in memberships.items()
            if member_reference == reference
            for name in names
        })
        actual_flags[reference] = nets[0] if len(nets) == 1 else ""
    net_by_pin = {key: names[0] for key, names in memberships.items() if len(names) == 1}
    for reference, rail in power_flag_rails(graph, pins, net_by_pin).items():
        if not actual_flags.get(reference):
            actual_flags[reference] = rail
    findings: list[dict[str, Any]] = []
    declared: dict[str, dict[str, Any]] = {}
    for intent in contract.get("power_flags", []):
        reference = str(intent.get("reference") or "").strip()
        if not reference or reference in declared:
            raise ValueError("power_flags require unique non-empty references")
        declared[reference] = intent
        findings.extend(validate_power_flag_intent(
            netlist["topology"], pin_types, intent, flag_reference=reference,
            flagged_rails=(rail for ref, rail in actual_flags.items()
                           if ref != reference and rail),
        ))
        expected_rail = str(intent.get("rail") or "").lstrip("/")
        if actual_flags.get(reference) != expected_rail:
            # A declared flag whose symbol does not exist yet is the expected state of this phase:
            # the contract names the flags, then the phase places them.  Calling that a "rail
            # mismatch" told the caller to fix a rail it had got right.
            not_yet_placed = reference not in actual_flags
            findings.append({
                "code": ("pwr_flag_symbol_not_yet_placed" if not_yet_placed
                         else "pwr_flag_rail_mismatch"),
                "rule_id": "pwr_flag",
                "blocking": True,
                "reference": reference,
                "expected_rail": expected_rail,
                "actual_rail": actual_flags.get(reference),
                **({"remediation": "add_schematic_symbol with lib_id=power:PWR_FLAG, typed "
                                   "power_flag_intent and an anchor on the declared source pin"}
                   if not_yet_placed else {}),
            })
    for reference, rail in sorted(actual_flags.items()):
        if reference not in declared:
            findings.append({
                "code": "undeclared_pwr_flag",
                "rule_id": "pwr_flag",
                "blocking": True,
                "reference": reference,
                "rail": rail,
            })
    erc = cli_erc(path)
    missing_candidates = missing_power_flag_candidates(
        erc, netlist["topology"], pins, graph, actual_flags,
    )
    for candidate in missing_candidates:
        findings.append({
            "code": "missing_power_flag_candidate",
            "rule_id": "pwr_flag",
            "blocking": True,
            "rail": candidate["rail"],
            "source_kind": candidate["source_kind"],
            "candidate_source_objects": candidate["candidate_source_objects"],
        })
    snapshot_after = schematic_snapshot_sha256(path)
    if snapshot_before != snapshot_after:
        raise KicadAutoError("stale_snapshot", "schematic changed during power-flag validation",
                             expected_snapshot=snapshot_before, current_snapshot=snapshot_after)
    return {
        "success": not findings,
        "schema_version": "power_flag_contract_validation.v1",
        "findings": findings,
        "missing_power_flag_candidates": missing_candidates,
        "erc_power_driver_check": {
            "success": bool(erc.get("success")),
            "missing_candidate_count": len(missing_candidates),
        },
        "topology_fingerprint": netlist.get("topology_fingerprint"),
    }


def _load_power_flag_contract_for_committed_receipt(
    path: Path, receipt_id: str, state: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    prepared, binding = _load_connectivity_preparation_receipt(path, receipt_id)
    if prepared.get("status") != "passed":
        raise WorkflowGateError("connectivity preparation receipt did not pass")
    connectivity_receipts = [
        item for item in state.get("receipts", [])
        if item.get("phase") == "connectivity_contract"
    ]
    if len(connectivity_receipts) != 1:
        raise WorkflowGateError("power_flags requires one passed connectivity receipt")
    artifacts = connectivity_receipts[0].get("output_snapshot", {}).get("artifacts", [])
    committed_artifacts = [
        item for item in artifacts
        if item.get("kind") == "connectivity_contract_receipt"
    ]
    if (len(committed_artifacts) != 1
            or not Path(committed_artifacts[0].get("path", "")).is_file()):
        raise WorkflowGateError("connectivity receipt artifact is missing")
    committed = json.loads(
        Path(committed_artifacts[0]["path"]).read_text(encoding="utf-8")
    )
    if (committed.get("preparation_receipt_id") != receipt_id
            or committed.get("status") != "passed"):
        raise WorkflowGateError(
            "power_flags preparation receipt differs from the committed gate"
        )
    contract, _, _ = _load_contract_file(
        path, binding["contract_path"], binding["contract_sha256"],
    )
    return contract, binding


def _validate_power_flags_for_committed_receipt(
    path: Path, receipt_id: str, state: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    contract, binding = _load_power_flag_contract_for_committed_receipt(
        path, receipt_id, state,
    )
    return _validate_power_flags_only(path, contract), binding


def _power_flag_validation_cache_key(path: Path, receipt_id: str) -> tuple[str, str, str]:
    return str(path.resolve()), receipt_id, schematic_snapshot_sha256(path)


def _cache_power_flag_validation(
    path: Path, receipt_id: str, validation: dict[str, Any], binding: dict[str, Any],
) -> None:
    key = _power_flag_validation_cache_key(path, receipt_id)
    stale = [item for item in _POWER_FLAG_VALIDATION_CACHE
             if item[:2] == key[:2] and item != key]
    for item in stale:
        _POWER_FLAG_VALIDATION_CACHE.pop(item, None)
    while len(_POWER_FLAG_VALIDATION_CACHE) >= _POWER_FLAG_VALIDATION_CACHE_LIMIT:
        _POWER_FLAG_VALIDATION_CACHE.pop(next(iter(_POWER_FLAG_VALIDATION_CACHE)))
    _POWER_FLAG_VALIDATION_CACHE[key] = (deepcopy(validation), deepcopy(binding))


def _cached_power_flag_validation(
    path: Path, receipt_id: str,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    cached = _POWER_FLAG_VALIDATION_CACHE.get(
        _power_flag_validation_cache_key(path, receipt_id),
    )
    if cached is None:
        return None
    mark_cache_hit(True)
    return deepcopy(cached[0]), deepcopy(cached[1])


@mcp.tool()
def precheck_power_flags(
    schematic_path: str, receipt_id: str, phase_token: str,
) -> dict[str, Any]:
    """Read-only bounded ERC power-driver/PWR_FLAG precheck before phase closure."""
    try:
        path = resolve_schematic_path(schematic_path)
        state = authorize_phase(new_context(),
            path, phase_token, "precheck_power_flags", {"power_flags"},
        )
        validation, binding = _validate_power_flags_for_committed_receipt(path, receipt_id, state)
        _cache_power_flag_validation(path, receipt_id, validation, binding)
        findings = validation.get("findings", [])
        pending = [item for item in findings
                   if item.get("code") == "pwr_flag_symbol_not_yet_placed"]
        # The precheck is the phase's work list, not a gate.  Declared-but-unplaced flags are the
        # normal starting state, so report them as outstanding work rather than as a failed attempt
        # the caller has to count against its failure budget.
        return {
            **validation,
            "precheck_passed": bool(validation.get("success")),
            "outstanding_work_only": bool(pending) and len(pending) == len(findings),
            "pending_power_flag_placements": pending,
            "preparation_receipt_id": receipt_id,
            "workflow_advanced": False,
            "cache_hit": False,
        }
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def close_power_flags(
    schematic_path: str, receipt_id: str, phase_token: str,
) -> dict[str, Any]:
    """Close PWR_FLAG policy from a receipt without revalidating the full contract."""
    try:
        path = resolve_schematic_path(schematic_path)
        state = authorize_phase(new_context(),
            path, phase_token, "close_power_flags", {"power_flags"},
        )
        cached = _cached_power_flag_validation(path, receipt_id)
        if cached is None:
            validation, binding = _validate_power_flags_for_committed_receipt(
                path, receipt_id, state,
            )
            _cache_power_flag_validation(path, receipt_id, validation, binding)
        else:
            validation, cached_binding = cached
            # Receipt/contract integrity stays fail-closed on a cache hit.  Only the expensive
            # netlist/ERC portion is reused.
            _, binding = _load_power_flag_contract_for_committed_receipt(
                path, receipt_id, state,
            )
            if binding != cached_binding:
                raise WorkflowGateError("power-flag cache binding changed after precheck")
        gate_passed = bool(validation.get("success"))
        receipt = {
            "schema_version": "power_flag_receipt.v2",
            "preparation_receipt_id": receipt_id,
            "contract_sha256": binding["contract_sha256"],
            "schematic_sha256": schematic_snapshot_sha256(path),
            "topology_fingerprint": validation.get("topology_fingerprint"),
            "status": "passed" if gate_passed else "failed",
            "findings": validation.get("findings", []),
            "failure_reasons": _failed_result_reasons(
                validation,
                error_code="power_flag_validation_failed_without_diagnostics",
                failure_type="contract",
                message="Power-flag validation failed without findings.",
                json_pointer="/power_flags",
                suggested_correction="Correct only the declared PWR_FLAG closure, then retry.",
            ),
        }
        artifact = persist_generation_artifact(path, "power_flag_receipt", receipt)
        response = {
            **validation,
            "gate_passed": gate_passed,
            "receipt": artifact,
            "preparation_receipt_id": receipt_id,
            "cache_hit": cached is not None,
        }
        if gate_passed:
            transition = complete_phase_with_git_checkpoint(
                path, phase_token, [artifact],
            )
            response.update({
                "next_phase": transition["phase"],
                "phase_token": transition["phase_token"],
                "git_checkpoint": transition["git_checkpoint"],
            })
        return response
    except Exception as exc:
        return error_response(exc)


EVIDENCE_CLOSURE_SCHEMA = "evidence_closure_receipt.v1"


def _closure_failure(
    code: str, message: str, pointer: str, *, expected: Any = True, actual: Any = False,
) -> dict[str, Any]:
    return {
        "error_code": code,
        "failure_type": "contract",
        "message": message,
        "json_pointer": pointer,
        "conflicting_path": None,
        "expected": expected,
        "actual": actual,
        "suggested_correction": "Repair the bound artifact or rerun the affected generation stage.",
    }


def _record_closure_artifact(
    entry: Any, *, base: Path, label: str, failures: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        failures.append(_closure_failure(
            "evidence_artifact_invalid", f"{label} must be an object", label,
        ))
        return None
    kind = str(entry.get("kind") or "")
    raw_path = entry.get("path")
    expected = str(entry.get("sha256") or "")
    if not kind or not isinstance(raw_path, str) or not raw_path:
        failures.append(_closure_failure(
            "evidence_artifact_binding_missing", f"{label} is missing kind or path", label,
        ))
        return None
    candidate = Path(raw_path).expanduser()
    resolved = (base / candidate if not candidate.is_absolute() else candidate).resolve()
    if not resolved.is_file():
        failures.append(_closure_failure(
            "evidence_artifact_missing", f"bound evidence artifact is missing: {resolved}",
            f"{label}.path", actual=str(resolved),
        ))
        return {"kind": kind, "path": str(resolved), "sha256": expected}
    actual = file_sha256(resolved)
    if expected and actual != expected:
        failures.append(_closure_failure(
            "evidence_artifact_hash_mismatch",
            f"bound evidence artifact hash mismatch: {kind}", f"{label}.sha256",
            expected=expected, actual=actual,
        ))
    return {"kind": kind, "path": str(resolved), "sha256": actual}


def _build_evidence_closure(
    path: Path, semantic_handoff_path: Path, workflow_state: dict[str, Any], *,
    final_object_binding_receipt: Path | None = None,
) -> dict[str, Any]:
    """Build one hash-bound source/evidence closure without creating mapping sidecars.

    This is the generation gate: the final ``sch_semantic_analysis_handoff.v1``, every semantic
    artifact, every workflow receipt artifact, the confirmation projection, and the current
    schematic all have to agree.
    """
    path = path.expanduser().resolve()
    handoff = semantic_handoff_path.expanduser().resolve()
    failures: list[dict[str, Any]] = []
    semantic_artifacts: list[dict[str, Any]] = []
    workflow_artifacts: list[dict[str, Any]] = []
    semantic_document: dict[str, Any] = {}
    current_schematic = schematic_snapshot_sha256(path) if path.is_file() else ""
    topology_fingerprint: str | None = None
    source_closure: dict[str, Any] | None = None

    if not handoff.is_file():
        failures.append(_closure_failure(
            "semantic_handoff_missing", "final semantic handoff is missing",
            "/semantic_handoff/path", actual=str(handoff),
        ))
    else:
        try:
            loaded = json.loads(handoff.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("semantic handoff root must be an object")
            semantic_document = loaded
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            failures.append(_closure_failure(
                "semantic_handoff_invalid", str(exc), "/semantic_handoff", actual=type(exc).__name__,
            ))

    if semantic_document.get("schema_version") == "sch_semantic_analysis_handoff.v1":
        try:
            # Fails closed on a changed circuit or an object that no longer binds.
            inspect_semantic_analysis_handoff(
                path, handoff, final_object_binding_receipt=final_object_binding_receipt,
            )
            # The generation pipeline's own circuit identity; the handoff binds a projection.
            topology_fingerprint = cli_netlist(path)["topology_fingerprint"]
            source_closure = validate_source_evidence_closure_file(
                schematic_path=path, semantic_handoff_path=handoff,
            )
            if not source_closure.get("gate_passed"):
                failures.extend(
                    item for item in source_closure.get("findings", []) if isinstance(item, dict)
                )
        except Exception as exc:
            failures.append(_closure_failure(
                "semantic_handoff_validation_failed", str(exc), "/semantic_handoff",
                actual=type(exc).__name__,
            ))
    else:
        failures.append(_closure_failure(
            "semantic_handoff_schema_invalid",
            "evidence closure requires sch_semantic_analysis_handoff.v1",
            "/semantic_handoff/schema_version",
            expected="sch_semantic_analysis_handoff.v1",
            actual=semantic_document.get("schema_version"),
        ))

    if semantic_document:
        for index, entry in enumerate(semantic_document.get("artifacts", [])):
            artifact = _record_closure_artifact(
                entry, base=handoff.parent, label=f"/semantic_handoff/artifacts/{index}",
                failures=failures,
            )
            if artifact is not None:
                semantic_artifacts.append(artifact)

    seen_workflow: set[tuple[str, str]] = set()
    for receipt_index, receipt in enumerate(workflow_state.get("receipts", [])):
        if not isinstance(receipt, dict):
            failures.append(_closure_failure(
                "workflow_receipt_invalid", "workflow receipt is not an object",
                f"/workflow/receipts/{receipt_index}",
            ))
            continue
        snapshot = receipt.get("output_snapshot", {})
        for artifact_index, entry in enumerate(snapshot.get("artifacts", [])):
            artifact = _record_closure_artifact(
                entry, base=path.parent, label=(
                    f"/workflow/receipts/{receipt_index}/output_snapshot/artifacts/{artifact_index}"
                ), failures=failures,
            )
            if artifact is None:
                continue
            key = (artifact["kind"], artifact["path"])
            if key not in seen_workflow:
                seen_workflow.add(key)
                workflow_artifacts.append(artifact)

    queue_path = confirmation_queue_path(path)
    queue_document: dict[str, Any] = {"items": []}
    if queue_path.is_file():
        try:
            loaded_queue = json.loads(queue_path.read_text(encoding="utf-8"))
            if not isinstance(loaded_queue, dict) or not isinstance(loaded_queue.get("items"), list):
                raise ValueError("confirmation queue must contain an items array")
            queue_document = loaded_queue
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            failures.append(_closure_failure(
                "confirmation_queue_invalid", str(exc), "/confirmation_state", actual=str(queue_path),
            ))
    current_confirmation = confirmation_state_sha256(queue_document)
    bound_confirmation = str(semantic_document.get("confirmation_state_sha256") or "")
    if bound_confirmation and bound_confirmation != current_confirmation:
        failures.append(_closure_failure(
            "confirmation_state_stale", "confirmation state changed after semantic analysis",
            "/semantic_handoff/confirmation_state_sha256",
            expected=current_confirmation, actual=bound_confirmation,
        ))

    handoff_ref = file_sha256(handoff) if handoff.is_file() else ""
    passed = not failures
    return {
        "schema_version": EVIDENCE_CLOSURE_SCHEMA,
        "status": "passed" if passed else "failed",
        "gate_passed": passed,
        "schematic_sha256": current_schematic,
        "topology_fingerprint": topology_fingerprint,
        "semantic_handoff": {
            "path": str(handoff),
            "sha256": handoff_ref,
            "analysis_id": semantic_document.get("analysis_id"),
            "project_schematic_sha256": semantic_document.get("project", {}).get("schematic_sha256"),
        },
        "semantic_artifacts": semantic_artifacts,
        "workflow_artifacts": workflow_artifacts,
        "confirmation_state": {
            "path": str(queue_path),
            "present": queue_path.is_file(),
            "sha256": current_confirmation,
            "bound_sha256": bound_confirmation or None,
        },
        "source_evidence_closure": source_closure or {
            "schema_version": "source_evidence_closure.v1",
            "status": "not_applicable",
            "gate_passed": False,
        },
        "failure_reasons": failures,
    }


@mcp.tool()
def audit_generation_evidence_closure(
    schematic_path: str, semantic_handoff_path: str, phase_token: str,
    response_profile: Literal["compact", "summary", "full"] = "compact",
    artifact_backed: bool = True, max_failure_items: MaxFailureItems = 5,
    final_object_binding_receipt_path: str | None = None,
) -> dict[str, Any]:
    """Audit the final semantic handoff and all source/workflow evidence before final verification."""
    try:
        validate_large_response_options(response_profile, artifact_backed, max_failure_items)
        path = resolve_schematic_path(schematic_path)
        workflow_state = authorize_phase(new_context(),
            path, phase_token, "audit_generation_evidence_closure", {"erc_static_roundtrip"},
        )
        closure = _build_evidence_closure(
            path, Path(semantic_handoff_path), workflow_state,
            final_object_binding_receipt=(
                Path(final_object_binding_receipt_path).expanduser().resolve()
                if final_object_binding_receipt_path else None
            ),
        )
        artifact = persist_generation_artifact(path, "evidence_closure_receipt", closure)
        preview, truncated = bounded_failure_preview(
            closure.get("failure_reasons", []), max_failure_items,
        )
        result: dict[str, Any] = {
            "success": bool(closure.get("gate_passed")),
            "gate_passed": bool(closure.get("gate_passed")),
            "response_profile": response_profile,
            "receipt": artifact,
            "snapshot_ref": closure.get("schematic_sha256"),
            "topology_fingerprint": closure.get("topology_fingerprint"),
            **existing_artifact_fields(artifact, artifact_backed),
        }
        if not closure.get("gate_passed"):
            result["failure_reasons"] = preview
            result["failure_reasons_truncated"] = truncated
        if response_profile == "summary":
            result["counts"] = {
                "semantic_artifacts": len(closure.get("semantic_artifacts", [])),
                "workflow_artifacts": len(closure.get("workflow_artifacts", [])),
                "failure_count": len(closure.get("failure_reasons", [])),
            }
        elif response_profile == "full":
            result["closure"] = closure
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def finalize_schematic_verification(
    schematic_path: str, contract_receipt_id: str, phase_token: str,
    response_profile: Literal["compact", "summary", "full"] = "compact",
    artifact_backed: bool = True,
    max_failure_items: MaxFailureItems = 5,
    semantic_handoff_path: str | None = None,
    evidence_closure_receipt_path: str | None = None,
    final_object_binding_receipt_path: str | None = None,
) -> dict[str, Any]:
    """Run final closure; keep complete contract/check evidence in the receipt artifact."""
    try:
        validate_large_response_options(response_profile, artifact_backed, max_failure_items)
        path = resolve_schematic_path(schematic_path)
        workflow_state = authorize_phase(new_context(),
            path, phase_token, "finalize_schematic_verification", {"erc_static_roundtrip"},
        )
        prepared, contract_binding = _load_connectivity_preparation_receipt(
            path, contract_receipt_id,
        )
        if prepared.get("status") != "passed":
            raise WorkflowGateError("connectivity preparation receipt did not pass")
        manifest, _, _ = _load_contract_file(
            path, contract_binding["contract_path"], contract_binding["contract_sha256"],
        )
        contract = validate_connectivity_contract(
            schematic_path, manifest, require_power_flags_present=True,
        )
        project_path = project_sibling(path, ".kicad_pro")
        if project_path is None:
            raise ValueError("final ERC verification requires a parseable .kicad_pro")
        project_policy_findings = audit_erc_project_policy(load_project_document(project_path))
        checks = full_candidate_checks(path, expected_nc_pins=contract_expected_nc_pins(manifest))
        selected_semantic_handoff_path = (
            Path(semantic_handoff_path).expanduser().resolve()
            if semantic_handoff_path
            else _workflow_semantic_handoff(workflow_state)
        )
        semantic_handoff = json.loads(
            selected_semantic_handoff_path.read_text(encoding="utf-8")
        )
        closure = _build_evidence_closure(
            path, selected_semantic_handoff_path, workflow_state,
            final_object_binding_receipt=(
                Path(final_object_binding_receipt_path).expanduser().resolve()
                if final_object_binding_receipt_path else None
            ),
        )
        closure_artifact: dict[str, str]
        if evidence_closure_receipt_path:
            supplied = Path(evidence_closure_receipt_path).expanduser().resolve()
            supplied_binding = {
                "kind": "evidence_closure_receipt",
                "path": str(supplied),
                "sha256": file_sha256(supplied) if supplied.is_file() else "",
            }
            supplied_document: dict[str, Any] = {}
            try:
                supplied_document = json.loads(supplied.read_text(encoding="utf-8"))
                supplied_semantic = supplied_document.get("semantic_handoff", {})
                if supplied_document.get("status") != "passed":
                    raise ValueError("evidence closure receipt is not passed")
                if (not isinstance(supplied_semantic, dict)
                        or str(supplied_semantic.get("path") or "")
                        != str(selected_semantic_handoff_path)
                        or supplied_semantic.get("sha256") != file_sha256(selected_semantic_handoff_path)):
                    raise ValueError("evidence closure receipt semantic handoff binding mismatch")
                if not closure.get("gate_passed"):
                    raise ValueError("fresh evidence closure audit failed")
                closure_artifact = supplied_binding
            except Exception as exc:
                closure["gate_passed"] = False
                closure["status"] = "failed"
                closure.setdefault("failure_reasons", []).append(_closure_failure(
                    "evidence_closure_receipt_invalid", str(exc),
                    "/evidence_closure_receipt_path", actual=str(supplied),
                ))
                closure_artifact = persist_generation_artifact(
                    path, "evidence_closure_receipt", closure,
                )
        else:
            closure_artifact = persist_generation_artifact(
                path, "evidence_closure_receipt", closure,
            )
        semantic_presentation = validate_semantic_coverage(
            path, selected_semantic_handoff_path, graph=checks["graph"],
        )
        erc_count = len(erc_finding_keys(checks["erc"]))
        static_count = len(finding_keys_of(checks["static_checks"], blocking_only=True))
        presentation_count = (len(finding_keys_of(checks["presentation_lint"], blocking_only=True)) +
                              int(semantic_presentation["counts"]["blocking_count"]))
        static_codes = {
            str(item.get("code")) for item in checks["static_checks"].get("findings", [])
            if item.get("blocking")
        }
        editor_state = schematic_editor_state(path)
        design_rules = schematic_design_rules(path)
        semantic_ready = ((semantic_handoff.get("coverage") or {}).get("readiness") or {}).get(
            "schematic_ready") is True
        generation_checks = {
            "save_ok": path.is_file(),
            "reopen_ok": bool(checks["graph"].get("success")),
            "parse_ok": bool(checks["graph"].get("success")),
            "netlist_ok": bool(checks["netlist"].get("success")),
            "erc_ok": bool(checks["erc"].get("success")) and erc_count == 0
                      and not project_policy_findings,
            "static_integrity_ok": bool(checks["static_checks"].get("success"))
                                   and static_count == 0,
            "native_format_ok": "non_native_schematic_format" not in static_codes,
            "presentation_ok": presentation_count == 0,
            "library_resolution_ok": bool(
                checks["static_checks"].get("library_resolution_clean")
            ),
            "footprint_contracts_ok": not bool(static_codes & {
                "missing_footprint", "unresolved_footprint_link",
                "invalid_footprint_contract", *FOOTPRINT_PAD_ROLE_CODES,
            }),
            "grid_integrity_ok": bool(checks["static_checks"].get("grid_integrity_clean")),
            "required_pin_closure_ok": bool(contract.get("success")) and not bool(
                static_codes & {"required_pin_marked_no_connect", "no_connect_collision"}
            ),
            "semantic_handoff_ready": semantic_ready,
            "evidence_closure_ok": bool(closure.get("gate_passed")),
            "design_rules_ok": not blocking_items(design_rules),
            "gui_state_not_conflicting": bool(editor_state.get("gui_state_not_conflicting")),
        }
        gate_passed = all(generation_checks.values())
        failure_reasons = _verification_failure_reasons(generation_checks, contract)
        for section, text in (("violations", "says"), ("questions", "question")):
            failure_reasons.extend({
                "error_code": f"design_rule_{section}", "failure_type": "contract",
                "message": f"{item['item_id']}: {item[text]}",
                "json_pointer": f"/design_rules/{section}/{index}",
            } for index, item in enumerate(design_rules[section]))
        receipt = {
            "schema_version": "verification_receipt.v1",
            "schematic_sha256": schematic_snapshot_sha256(path),
            "topology_fingerprint": checks["netlist"].get("topology_fingerprint"),
            "semantic_handoff_sha256": (
                file_sha256(selected_semantic_handoff_path)
            ),
            "contract_schema_version": manifest.get("schema_version"),
            "contract_receipt_id": contract_receipt_id,
            "contract_sha256": contract_binding["contract_sha256"],
            "contract_findings": contract.get("findings", []),
            "project_erc_policy_findings": project_policy_findings,
            "counts": {"erc_violations": erc_count, "static_blocking": static_count,
                       "presentation_blocking": presentation_count},
            "semantic_presentation_coverage": semantic_presentation,
            "evidence_closure": closure,
            "design_rules": design_rules,
            "roundtrip": {
                "parse_ok": bool(checks["graph"].get("success")),
                "netlist_ok": bool(checks["netlist"].get("success")),
                "erc_execution_ok": bool(checks["erc"].get("success")),
                "static_execution_ok": bool(checks["static_checks"].get("success")),
            },
            "generation_checks": generation_checks,
            "failure_reasons": failure_reasons,
            "verification_evidence": {
                "disk_snapshot_sha256": (
                    schematic_snapshot_sha256(path)
                ),
                "cli_erc_clean": generation_checks["erc_ok"],
                "library_resolution_clean": generation_checks["library_resolution_ok"],
                "gui_reload_verified": bool(editor_state.get("gui_reload_verified")),
                "gui_editor_diagnostics_clean": editor_state.get(
                    "gui_editor_diagnostics_clean"
                ),
            },
            "status": "passed" if gate_passed else "failed",
        }
        artifact = persist_generation_artifact(path, "verification_receipt", receipt)
        failure_preview, failures_truncated = bounded_failure_preview(
            failure_reasons, max_failure_items,
        )
        policy, evidence = boolean_policy("sch.finalize", generation_checks)
        response = {
            "success": True,
            "validation": validation_summary(policy.report(evidence, {}, None)),
            "response_profile": response_profile,
            "receipt": artifact,
            "counts": receipt["counts"],
            "snapshot_ref": receipt["schematic_sha256"],
            "topology_fingerprint": receipt["topology_fingerprint"],
            **existing_artifact_fields(artifact, artifact_backed),
        }
        if not gate_passed:
            response["failure_reasons"] = failure_preview
            response["failure_reasons_truncated"] = failures_truncated
        if response_profile == "summary":
            response["generation_checks"] = generation_checks
        elif response_profile == "full":
            response.update({"contract": contract,
                             "failure_reasons": failure_reasons,
                             "verification_receipt": receipt})
        if gate_passed:
            transition = complete_phase_with_git_checkpoint(
                path, phase_token, [closure_artifact, artifact],
            )
            response.update({"next_phase": transition["phase"],
                             "phase_token": transition["phase_token"],
                             "git_checkpoint": transition["git_checkpoint"]})
        return response
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def run_schematic_static_checks(schematic_path: str,
                                connectivity_contract_path: str | None = None) -> dict[str, Any]:
    """Find electrical/static issues without spatial-overlap diagnostics.

    The deterministic result includes ``schematic.flow_through.same_net``: a blocking ``must``
    finding when same-name passive pins on opposite sides of one symbol resolve to one net. This
    catches flow-through ESD arrays, common-mode parts, beads, series resistors, and current
    shunts whose two sides were accidentally collapsed. It is a schematic check, not a PCB
    routing-length check. ``schematic.repeated_signal_pin.same_net`` warns when same-name
    bidirectional pins of one non-connector symbol share a non-rail net (one GPIO brought out
    twice).
    ``connectivity_contract_path`` makes an NC on a contract-declared ``expected_nc`` power_out
    pin non-blocking; a power_in NC stays blocking.
    """
    try:
        expected_nc = (connectivity_contract_nc_binding(Path(connectivity_contract_path))
                       ["expected_nc_pins"] if connectivity_contract_path else [])
        path = resolve_schematic_path(schematic_path)
        snapshot = {"schematic": schematic_snapshot_sha256(path)}
        result = static_schematic_checks(path, expected_nc_pins=expected_nc)
        result["validation"] = validation_summary(SCHEMATIC_STATIC.report(
            {"static_checks": static_evidence(result, snapshot)}, snapshot, None))
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def check_footprint_pad_nets(schematic_path: str) -> dict[str, Any]:
    """Check footprint lands that reuse a pin number against the schematic nets.

    Flags a large or off-row pad (hold-down, mounting tab, exposed pad) sharing a number with a
    normal contact whose net is not ground/unconnected, and verifies the project's
    ``libraries/manifest.json`` ``grounded_hold_down_lands[].mapped_schematic_gnd_pin`` against
    the footprint pads and a ground net.  Same codes as ``run_schematic_static_checks``; run it
    after authoring or renumbering a project-local footprint.
    """
    try:
        path = resolve_schematic_path(schematic_path)
        graph = read_graph(path)
        footprint_pads: dict[str, list[dict[str, Any]]] = {}
        unresolved = []
        for footprint in sorted({str(item.get("footprint") or "") for item in graph["symbols"]} - {""}):
            try:
                footprint_pads[footprint] = footprint_info(footprint, path)["pads"]
            except Exception as exc:
                unresolved.append({"footprint": footprint, "reason": str(exc)})
        findings = footprint_pad_role_findings(path, graph, footprint_pads)
        return {"success": True, "schematic_path": str(path), "findings": findings,
                "blocking_count": sum(1 for item in findings if item.get("blocking")),
                "checked_footprints": sorted(footprint_pads), "unresolved_footprints": unresolved}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def run_schematic_presentation_lint(schematic_path: str, minimum_block_gap: float = 5.08,
                                    response_profile: Literal["summary", "full"] = "summary") -> dict[str, Any]:
    """Score readability. Summary shows the first eight listed findings; full shows all listed by the lint."""
    try:
        report = lint_schematic_presentation(resolve_schematic_path(schematic_path), minimum_block_gap)
        if response_profile == "summary":
            report["findings"] = report["findings"][:8]
            report["metrics"]["listed_finding_count"] = len(report["findings"])
            report["truncated"] = report["metrics"]["finding_count"] > len(report["findings"])
        return report
    except Exception as exc:
        return error_response(exc)


def _milestone_response(path: Path, result: dict[str, Any], profile: str) -> dict[str, Any]:
    if profile == "full":
        return {**result, "response_profile": profile}
    checks = result["checks"]
    netlist = checks["netlist"]
    topology = netlist.get("topology") or {}
    summary = {key: value for key, value in result.items() if key != "checks"}
    summary["checks"] = {"netlist": {"success": netlist.get("success"),
                                     "net_count": len(topology.get("nets", [])),
                                     "component_count": len(topology.get("components", []))}}
    evidence = {key: value for key, value in result.items() if key != "cache_hit"}
    return {**summary, "response_profile": profile,
            **response_artifact_fields("schematic-milestone", evidence, str(path), True)}


@mcp.tool()
def validate_schematic_milestone(
    schematic_path: str,
    milestone: Literal["initial_topology", "critical_repair", "final_publish"],
    response_profile: Literal["compact", "full"] = "compact",
) -> dict[str, Any]:
    """Run one complete netlist/ERC/static/presentation validation at a declared milestone."""
    try:
        if milestone not in MILESTONE_REASONS:
            raise ValueError("milestone must be initial_topology, critical_repair, or final_publish")
        path = resolve_schematic_path(schematic_path)
        snapshot = schematic_snapshot_sha256(path)
        validation_key = schematic_validation_cache_key(path)
        cache_key = (*validation_key, milestone)
        cached = MILESTONE_RESULT_CACHE.get(cache_key)
        if cached is not None:
            return _milestone_response(path, {**cached, "cache_hit": True}, response_profile)
        checks, _ = cached_baseline_checks(path, key=validation_key)
        erc_count = len(erc_finding_keys(checks["erc"]))
        static_count = len(finding_keys_of(checks["static_checks"], blocking_only=True))
        presentation_count = len(finding_keys_of(checks["presentation_lint"], blocking_only=True))
        state = {"schematic": snapshot}
        report = SCHEMATIC_MILESTONE.report({
            "netlist": judged_evidence("netlist", checks["netlist"], False, state),
            "erc": judged_evidence("erc", checks["erc"], erc_count > 0, state,
                                   violations=erc_count),
            "static_checks": judged_evidence("static_checks", checks["static_checks"],
                                             static_count > 0, state, blocking=static_count),
            "presentation_lint": judged_evidence("presentation_lint", checks["presentation_lint"],
                                                 presentation_count > 0, state,
                                                 blocking=presentation_count),
        }, state, None)
        result = {"success": True, "validation": validation_summary(report),
                  "schema_version": "schematic_milestone_validation.v2",
                  "validation_level": "milestone", "milestone": milestone,
                  "snapshot_ref": snapshot,
                  "topology_fingerprint": checks["netlist"].get("topology_fingerprint"),
                  "counts": {"erc_violations": erc_count, "static_blocking": static_count,
                             "presentation_blocking": presentation_count},
                  "checks": {"netlist": checks["netlist"], "erc": checks["erc"],
                             "static_checks": checks["static_checks"],
                             "presentation_lint": checks["presentation_lint"]},
                  "baseline_cached": True, "cache_hit": False}
        while len(MILESTONE_RESULT_CACHE) >= MILESTONE_RESULT_CACHE_LIMIT:
            MILESTONE_RESULT_CACHE.pop(next(iter(MILESTONE_RESULT_CACHE)))
        MILESTONE_RESULT_CACHE[cache_key] = result
        return _milestone_response(path, result, response_profile)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def reroute_schematic_net(schematic_path: str, scope: dict[str, Any], net: str | None = None,
                          phase_token: str | None = None,
                          dry_run: bool = True) -> dict[str, Any]:
    """Orthogonalize exact existing wire segments without choosing electrical connectivity.

    The reroute runs on a staged copy; a netlist topology change refuses it and nothing is
    written."""
    try:
        path = resolve_schematic_path(schematic_path)
        _require_presentation_phase(path, phase_token, "reroute_schematic_net")
        plan: dict[str, Any] = {}

        def mutate(staged: Path) -> dict[str, Any]:
            result = reroute(staged, scope, dry_run=False)
            plan["plan"] = result.get("plan")
            return {"changed_refs": []}

        outcome = write_schematic(path, [], dry_run=dry_run, preserve_topology=True,
                                  validation_level="milestone", accept_new_findings=True,
                                  mutate=mutate)
        outcome.detail.update({"net": net, **plan})
        return write_response(outcome, path, "reroute-schematic-net")
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def roundtrip_schematic(
    schematic_path: str, run_electrical_rules: bool = True,
    response_profile: Literal["compact", "summary", "full"] = "compact",
    artifact_backed: bool = True,
    changed_refs: list[dict[str, Any]] | None = None,
    affected_nets: list[str] | None = None,
    previous_topology_fingerprint: str | None = None,
    previous_check_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Verify a write; default to a bounded envelope backed by the complete stage artifact."""
    try:
        validate_large_response_options(response_profile, artifact_backed)
        path = resolve_schematic_path(schematic_path)
        drawing = SchematicDrawing.read(path)
        graph = drawing.graph
        netlist = cli_netlist(path)
        netlist.pop("raw", None)
        erc = cli_erc(path) if run_electrical_rules else None
        if erc is not None:
            erc["mapped"] = map_erc_objects(path, erc, drawing=drawing)
        presentation = lint_schematic_presentation(path, drawing=drawing)
        static_checks = static_schematic_checks(path, drawing=drawing, netlist=netlist, presentation=presentation)
        if schematic_snapshot_sha256(path) != graph["snapshot_ref"]:
            raise KicadAutoError("stale_snapshot", "schematic changed during round-trip checks")
        policy = SCHEMATIC_ROUNDTRIP if run_electrical_rules else SCHEMATIC_ROUNDTRIP_WITHOUT_ERC
        report = policy.report(roundtrip_evidence(graph, netlist, erc, static_checks, presentation),
                               {"schematic": str(graph["snapshot_ref"])}, None,
                               not_requested=set() if run_electrical_rules else {"erc"})
        full = {"success": True, "validation": validation_summary(report),
                "stages": {"parse_and_reread": graph, "netlist": netlist,
                           "erc": erc, "static_checks": static_checks,
                           "presentation_lint": presentation}}
        artifact = response_artifact_fields(
            "schematic-roundtrip", full, str(path), artifact_backed,
        )
        if response_profile == "full":
            return {**full, "response_profile": response_profile, **artifact}
        summary = roundtrip_check_summary(
            graph, netlist, erc or {}, static_checks, presentation,
            changed_refs=changed_refs, affected_nets=affected_nets,
            previous_topology_fingerprint=previous_topology_fingerprint,
            previous_check_counts=previous_check_counts,
        )
        summary.update({"success": True, "validation": full["validation"],
                        "response_profile": response_profile, **artifact})
        if response_profile == "compact":
            summary["scope_counts"] = {"changed_refs": len(changed_refs or []),
                                       "affected_nets": len(affected_nets or [])}
            summary.pop("changed_refs", None)
            summary.pop("affected_nets", None)
            summary.pop("recommended_scopes", None)
        return summary
    except Exception as exc:
        return error_response(exc)


__all__ = [name for name in globals() if not name.startswith("__")]
