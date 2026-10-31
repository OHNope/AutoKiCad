"""Verified schematic writes: every schematic mutation is applied to a same-directory candidate
copy, checked against the topology/ERC/static baseline at the requested validation level, and
only then swapped in.  Owns the baseline caches, fast and milestone checks and their deltas."""

from __future__ import annotations

import os
import shutil
import tempfile
import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import Any, Literal
from ..core.cli import generate_netlist as cli_netlist, run_erc as cli_erc
from ..sch.connectivity import schematic_wire_groups
from ..sch.edits import SCHEMATIC_GRID_MM, apply_operations, normalize_schematic_move_operations
from ..core.models import PatchOperation, PatchPlan, WriteResult
from ..sch.pins import pin_definitions, pin_locations_from_root, symbol_definition
from ..sch.presentation import lint_schematic_presentation
from ..core.snapshot_refs import normalize_snapshot_guard, snapshot_matches
from ..core.hash_utils import file_sha256
from ..sch.review import map_erc_objects, static_schematic_checks
from ..sch.schematic import editor_lock_files, load, point_key, read_graph
from ..core.profiling import stage as profile_stage
from ..runtime.server_core import persist_read_artifact, stale_write_result


_BASELINE_CHECK_CACHE: dict[str, dict[str, Any]] = {}


_BASELINE_CHECK_CACHE_LIMIT = 16


_MILESTONE_RESULT_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


_MILESTONE_RESULT_CACHE_LIMIT = 48


_VALIDATION_LEVELS = {"fast", "milestone"}


_MILESTONE_REASONS = {"initial_topology", "critical_repair", "final_publish"}


def _editor_state(path: Path) -> dict[str, Any]:
    locks = editor_lock_files(path)
    if not path.exists():
        return {"schematic_path": str(path), "state": "not_created", "disk_sha256": None,
                "eeschema_may_be_open": False, "lock_files": locks,
                "unsaved_gui_changes_possible": False, "gui_conflict": False,
                "gui_state_not_conflicting": True,
                "gui_snapshot_matches_disk": None, "gui_reload_verified": False,
                "gui_editor_diagnostics_clean": None}
    return {"schematic_path": str(path), "state": "exists",
            "disk_sha256": file_sha256(path),
            "eeschema_may_be_open": bool(locks), "lock_files": locks,
            "unsaved_gui_changes_possible": bool(locks),
            "gui_conflict": bool(locks), "gui_state_not_conflicting": not locks,
            "gui_snapshot_matches_disk": None, "gui_reload_verified": False,
            "gui_editor_diagnostics_clean": None}


def _stable_erc_items(items: Any) -> list[tuple[Any, Any]]:
    # KiCad assigns the pin of a virtual symbol (PWR_FLAG, power symbols) a fresh random UUID on
    # every ERC run, so the raw item list differs between two runs of the same file.  An item is
    # identified by its description and position instead.
    return [(item.get("description"), repr(item.get("pos")))
            for item in items or [] if isinstance(item, dict)]


def _erc_violations(erc: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(delta key, violation)`` for every ERC violation the candidate gate compares."""
    return [
        (hashlib.sha256(repr((sheet.get("path"), item.get("type"), item.get("severity"),
                              item.get("description"),
                              _stable_erc_items(item.get("items")))).encode()).hexdigest(), item)
        for sheet in erc.get("report", {}).get("sheets", [])
        for item in sheet.get("violations", [])
        if item.get("severity") in {"error", "warning"}
        # KiCad's CLI evaluates a temporary candidate under a different KIPRJMOD and can
        # therefore emit these two library-configuration warnings even when the source project
        # passed the authoritative static library-resolution check.  They are not electrical
        # regressions introduced by a schematic edit; keep them visible in full ERC reports but
        # exclude them from the candidate delta gate (static_checks remains the source of truth).
        and item.get("type") not in {"lib_symbol_issues", "footprint_link_issues"}
    ]


def _erc_keys(erc: dict[str, Any]) -> set[str]:
    return {key for key, _ in _erc_violations(erc)}


def _stable_object_refs(refs: Any) -> Any:
    # Candidate checks run on a temporary copy, so every object ref names a different
    # schematic_path (and a fingerprint derived from it) than the baseline.  Compare the object,
    # not the file it was read from.
    if not isinstance(refs, list):
        return refs
    return [{key: value for key, value in ref.items() if key not in {"schematic_path", "fingerprint"}}
            if isinstance(ref, dict) else ref for ref in refs]


def _findings(result: dict[str, Any], blocking_only: bool = True) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(delta key, finding)`` for every static/lint finding the candidate gate compares."""
    return [
        (hashlib.sha256(repr((item.get("code"), item.get("reference"), item.get("position"),
                              item.get("positions"),
                              _stable_object_refs(item.get("object_refs")))).encode()).hexdigest(),
         item)
        for item in result.get("findings", [])
        if not blocking_only or item.get("blocking")
    ]


def _finding_keys(result: dict[str, Any], blocking_only: bool = True) -> set[str]:
    return {key for key, _ in _findings(result, blocking_only)}


#: New findings a compact milestone receipt lists inline; the rest are counted.
_NEW_FINDING_PREVIEW = 5


def _scalar_fields(item: dict[str, Any], *, omit: frozenset[str] = frozenset()) -> dict[str, Any]:
    return {key: value for key, value in item.items()
            if key not in omit and isinstance(value, (str, int, float, bool))}


def _bounded(rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    section: dict[str, Any] = {f"{name}_count": len(rows)}
    if rows:
        section[name] = rows[:_NEW_FINDING_PREVIEW]
        section[f"{name}_truncated"] = len(rows) > _NEW_FINDING_PREVIEW
    return section


def compact_milestone_checks(before: dict[str, Any], after: dict[str, Any],
                             path: Path) -> dict[str, Any]:
    """Project a milestone candidate's ERC/static/lint reports to counts and new findings.

    The single shared shaper for every milestone-validated writer, dry run or apply.  The gate
    itself is ``_check_delta``; this only decides what the response carries.  Each section keeps
    its outcome scalars, totals and the (bounded) findings the candidate introduced relative to
    ``before`` -- the same keys the delta compares.  The complete candidate reports are persisted
    once and referenced by ``full_report``.
    """
    reports = {key: after[key] for key in ("erc", "static_checks", "presentation_lint")}
    persisted = persist_read_artifact("schematic-milestone-checks", reports, str(path))
    erc = after["erc"]
    erc_violations = _erc_violations(erc)
    before_erc = _erc_keys(before["erc"])
    new_erc = [{
        **_scalar_fields(item, omit=frozenset({"uuid"})),
        "items": [entry.get("alias") or entry.get("description")
                  for entry in item.get("items", []) if isinstance(entry, dict)],
    } for key, item in erc_violations if key not in before_erc]
    static, lint = after["static_checks"], after["presentation_lint"]
    before_static = _finding_keys(before["static_checks"])
    before_lint = _finding_keys(before["presentation_lint"])
    path_fields = frozenset({"schematic_path", "snapshot_ref", "snapshot_sha256"})
    sections = {
        "erc": {"success": erc.get("success"), "violation_count": len(erc_violations),
                "by_type": dict(Counter(str(item.get("type")) for _, item in erc_violations)),
                **_bounded(new_erc, "new_violations")},
        "static_checks": {**_scalar_fields(static, omit=path_fields),
                          "blocking_count": len(_findings(static)),
                          "finding_count": len(static.get("findings", [])),
                          **_bounded([_scalar_fields(item) for key, item in _findings(static)
                                      if key not in before_static],
                                     "new_findings")},
        "presentation_lint": {**_scalar_fields(lint, omit=path_fields),
                              "finding_count": len(lint.get("findings", [])),
                              **_bounded([_scalar_fields(item) for key, item in _findings(lint)
                                          if key not in before_lint],
                                         "new_hard_findings")},
    }
    sections["full_report"] = {"path": persisted["artifact_path"],
                               "sha256": persisted["response_hash"]}
    return sections


def _candidate_checks(path: Path,
                      expected_nc_pins: set[tuple[str, str]] = frozenset()) -> dict[str, Any]:
    graph = read_graph(path)
    netlist = cli_netlist(path)
    erc = cli_erc(path)
    erc["mapped"] = map_erc_objects(path, erc)
    static = static_schematic_checks(path, expected_nc_pins=expected_nc_pins)
    presentation = lint_schematic_presentation(path, graph=graph)
    return {"graph": graph, "netlist": netlist, "erc": erc, "static_checks": static,
            "presentation_lint": presentation}


def _point_on_grid(point: list[float] | None, grid: float = 1.27) -> bool:
    return bool(point) and all(abs((coordinate / grid) - round(coordinate / grid)) < 1e-6
                               for coordinate in point[:2])


def _fast_topology_fingerprint(graph: dict[str, Any], pins: list[dict[str, Any]]) -> str:
    """Fingerprint visible pin/wire/label relations without invoking KiCad netlist/ERC."""
    wire_groups = schematic_wire_groups(graph, pins)
    find = wire_groups.find
    labels_by_name: dict[str, list[tuple[float, float]]] = {}
    for label in graph["labels"]:
        if label.get("position"):
            labels_by_name.setdefault(str(label["text"]).lstrip("/"), []).append(point_key(label["position"]))
    for positions in labels_by_name.values():
        for point in positions[1:]:
            wire_groups.union(positions[0], point)
    groups: dict[tuple[float, float], dict[str, Any]] = {}
    for pin in pins:
        root = find(point_key(pin["position"]))
        groups.setdefault(root, {"pins": [], "labels": [], "no_connect": False})["pins"].append(
            f'{pin["reference"]}:{pin["number"]}'
        )
    for label in graph["labels"]:
        if label.get("position"):
            root = find(point_key(label["position"]))
            groups.setdefault(root, {"pins": [], "labels": [], "no_connect": False})["labels"].append(
                str(label["text"]).lstrip("/")
            )
    for item in graph["no_connects"]:
        if item.get("position"):
            root = find(point_key(item["position"]))
            groups.setdefault(root, {"pins": [], "labels": [], "no_connect": False})["no_connect"] = True
    normalized = sorted((sorted(value["pins"]), sorted(set(value["labels"])), value["no_connect"])
                        for value in groups.values() if value["pins"] or value["labels"] or value["no_connect"])
    return hashlib.sha256(repr(normalized).encode()).hexdigest()


def _fast_candidate_checks(path: Path) -> dict[str, Any]:
    """Run local structural checks without netlist export, ERC, static, or full lint."""
    graph = read_graph(path)
    root = load(path)
    pins = pin_locations_from_root(root, path)
    findings: list[dict[str, Any]] = []
    references = [item["reference"] for item in graph["symbols"]]
    for reference, count in Counter(references).items():
        if count > 1:
            findings.append({"code": "duplicate_reference", "reference": reference})
    positioned: dict[tuple[float, float], list[str]] = {}
    for symbol in graph["symbols"]:
        point = symbol.get("position")
        if not _point_on_grid(point):
            findings.append({"code": "off_grid_symbol", "reference": symbol["reference"],
                             "position": point})
        if point and not symbol.get("is_power_symbol"):
            positioned.setdefault(tuple(point), []).append(symbol["reference"])
        if not symbol.get("is_power_symbol") and not any(
                pin["reference"] == symbol["reference"] for pin in pins):
            # A resolved library symbol that defines no pins at all (mounting hole, fiducial,
            # logo) is pinless by design; only a missing definition or a unit without pins is
            # an unresolved symbol.
            definition = symbol_definition(root, str(symbol.get("lib_id") or ""))
            if definition is None or pin_definitions(definition):
                findings.append({"code": "symbol_without_resolved_pins",
                                 "reference": symbol["reference"]})
    for point, items in positioned.items():
        if len(items) > 1:
            findings.append({"code": "obvious_symbol_overlap", "references": sorted(items),
                             "position": list(point)})
    for pin in pins:
        if not _point_on_grid(pin.get("position")):
            findings.append({"code": "off_grid_pin", "reference": pin.get("reference"),
                             "pin": pin.get("number"), "position": pin.get("position")})
    wire_endpoints: set[tuple[float, float]] = set()
    for wire in graph["wires"]:
        start, end = wire.get("start"), wire.get("end")
        if start == end:
            findings.append({"code": "zero_length_wire", "start": start})
        for point in (start, end):
            if not _point_on_grid(point):
                findings.append({"code": "off_grid_wire_endpoint", "position": point})
            if point:
                wire_endpoints.add(tuple(point))
    for label in graph["labels"]:
        point = label.get("position")
        if not _point_on_grid(point):
            findings.append({"code": "off_grid_label", "text": label.get("text"),
                             "position": point})
        if point and tuple(point) not in wire_endpoints:
            findings.append({"code": "floating_label", "text": label.get("text"),
                             "position": point})
    no_connect_positions: set[tuple[float, float]] = set()
    for item in graph["no_connects"]:
        point = item.get("position")
        if not _point_on_grid(point):
            findings.append({"code": "off_grid_no_connect", "position": point})
        if point and tuple(point) in no_connect_positions:
            findings.append({"code": "duplicate_no_connect", "position": point})
        if point:
            no_connect_positions.add(tuple(point))
    return {"success": True, "schema_version": "schematic_fast_candidate_checks.v1",
            "snapshot_sha256": graph["file_sha256"], "graph": graph, "pins": pins,
            "fast_topology_fingerprint": _fast_topology_fingerprint(graph, pins),
            "findings": findings, "counts": dict(Counter(item["code"] for item in findings)),
            "acceptable": not findings}


def _fast_check_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    def keys(result: dict[str, Any]) -> set[str]:
        return {hashlib.sha256(repr(item).encode()).hexdigest()
                for item in result.get("findings", [])}

    before_keys, after_keys = keys(before), keys(after)
    return {"new_fast_findings": len(after_keys - before_keys),
            "resolved_fast_findings": len(before_keys - after_keys),
            "unchanged_fast_findings": len(before_keys & after_keys),
            "acceptable": not (after_keys - before_keys)}


def _verify_fast_connection_intent(checks: dict[str, Any],
                                   connections: list[dict[str, str]]) -> dict[str, Any]:
    graph, pins = checks["graph"], checks["pins"]
    wires = [(tuple(item["start"]), tuple(item["end"])) for item in graph["wires"]]
    labels = {(str(item["text"]).lstrip("/"), tuple(item["position"]))
              for item in graph["labels"] if item.get("position")}
    failed = []
    for item in connections:
        reference, pin_id, net = str(item["reference"]), str(item["pin"]), str(item["net"]).lstrip("/")
        matches = [pin for pin in pins if pin["reference"] == reference
                   and (str(pin["number"]) == pin_id or str(pin["name"]) == pin_id)]
        passed = False
        if len(matches) == 1:
            pin_point = tuple(matches[0]["position"])
            for start, end in wires:
                other = end if start == pin_point else start if end == pin_point else None
                if other is not None and (net, other) in labels:
                    passed = True
                    break
        if not passed:
            failed.append({"reference": reference, "pin": pin_id, "net": net})
    return {"passed": not failed, "failed": failed}


def _normalized_sha256(value: str) -> str:
    try:
        return normalize_snapshot_guard(value)
    except ValueError as exc:
        raise ValueError(
            "expected_snapshot_sha256 must be a SHA-256 digest or snapshot:<16-64 hex characters>"
        ) from exc


def _cached_baseline_checks(path: Path) -> tuple[dict[str, Any], bool]:
    snapshot = file_sha256(path)
    cached = _BASELINE_CHECK_CACHE.get(snapshot)
    if cached is not None:
        return cached, True
    checks = _candidate_checks(path)
    while len(_BASELINE_CHECK_CACHE) >= _BASELINE_CHECK_CACHE_LIMIT:
        _BASELINE_CHECK_CACHE.pop(next(iter(_BASELINE_CHECK_CACHE)))
    _BASELINE_CHECK_CACHE[snapshot] = checks
    return checks, False


def _remember_baseline(path: Path, checks: dict[str, Any]) -> None:
    snapshot = file_sha256(path)
    while len(_BASELINE_CHECK_CACHE) >= _BASELINE_CHECK_CACHE_LIMIT and snapshot not in _BASELINE_CHECK_CACHE:
        _BASELINE_CHECK_CACHE.pop(next(iter(_BASELINE_CHECK_CACHE)))
    _BASELINE_CHECK_CACHE[snapshot] = checks


def _check_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_erc, after_erc = _erc_keys(before["erc"]), _erc_keys(after["erc"])
    before_static, after_static = _finding_keys(before["static_checks"]), _finding_keys(after["static_checks"])
    before_presentation = _finding_keys(before["presentation_lint"])
    after_presentation = _finding_keys(after["presentation_lint"])
    return {
        "new_erc_violations": len(after_erc - before_erc),
        "resolved_erc_violations": len(before_erc - after_erc),
        "unchanged_erc_violations": len(before_erc & after_erc),
        "new_static_findings": len(after_static - before_static),
        "resolved_static_findings": len(before_static - after_static),
        "unchanged_static_findings": len(before_static & after_static),
        "new_presentation_hard_findings": len(after_presentation - before_presentation),
        "resolved_presentation_hard_findings": len(before_presentation - after_presentation),
        "acceptable": not (after_erc - before_erc or after_static - before_static or
                           after_presentation - before_presentation),
    }


def _verified_write(path: Path, operations: list[dict[str, Any]], dry_run: bool,
                    preserve_topology: bool,
                    expected_connections: list[dict[str, str]] | None = None,
                    validation_level: Literal["fast", "milestone"] = "fast",
                    expected_snapshot_sha256: str | None = None,
                    accept_new_findings: bool = False) -> WriteResult:
    if validation_level not in _VALIDATION_LEVELS:
        return WriteResult(success=False, dry_run=dry_run, error="invalid_validation_level",
                           message="validation_level must be fast or milestone")
    required_checks = (["parse", "grid", "connection_intent", "obvious_overlap"]
                       if validation_level == "fast"
                       else ["parse", "netlist", "erc", "static", "presentation_lint"])
    normalized_operations: list[dict[str, Any]] = []
    for operation in operations:
        item = dict(operation)
        target = item.get("target")
        if isinstance(target, dict) and not target.get("locator"):
            selector = target.get("reference") or target.get("alias")
            if selector:
                target = {**target, "locator": {"reference": str(selector)}}
                item["target"] = target
        normalized_operations.append(item)
    operations, grid_snap_adjustments = normalize_schematic_move_operations(normalized_operations)
    patch_plan = PatchPlan(operations=[PatchOperation.model_validate(item) for item in operations],
                           preserve_topology=preserve_topology, required_checks=required_checks)
    try:
        expected_snapshot = (_normalized_sha256(expected_snapshot_sha256)
                             if expected_snapshot_sha256 else None)
        before_snapshot = file_sha256(path)
        if expected_snapshot is not None and not snapshot_matches(before_snapshot, expected_snapshot):
            return stale_write_result(
                dry_run=dry_run, expected=expected_snapshot, current=before_snapshot,
                message="schematic snapshot does not match expected_snapshot_sha256",
            )
        editor_state = _editor_state(path)
        if editor_state["unsaved_gui_changes_possible"]:
            return WriteResult(success=False, dry_run=dry_run, error="gui_state_conflict",
                               message="KiCad lock/session state indicates possible unsaved editor changes",
                               checks={"editor_state": editor_state})
        if validation_level == "milestone":
            before_checks, baseline_cache_hit = _cached_baseline_checks(path)
            before = before_checks["netlist"]["topology_fingerprint"]
        else:
            before_checks, baseline_cache_hit = _fast_candidate_checks(path), False
            before = before_checks["fast_topology_fingerprint"]
        fd, candidate_name = tempfile.mkstemp(prefix=f".{path.stem}.candidate-", suffix=".kicad_sch", dir=path.parent)
        os.close(fd)
        candidate = Path(candidate_name)
        try:
            shutil.copy2(path, candidate)
            applied = apply_operations(candidate, operations, dry_run=False)
            if validation_level == "milestone":
                after_checks = _candidate_checks(candidate)
                after = after_checks["netlist"]["topology_fingerprint"]
                topology_match = before == after
                delta = _check_delta(before_checks, after_checks)
            else:
                after_checks = _fast_candidate_checks(candidate)
                after = after_checks["fast_topology_fingerprint"]
                topology_match = before == after
                delta = _fast_check_delta(before_checks, after_checks)
            if expected_connections:
                if validation_level == "milestone":
                    memberships = {
                        (str(net.get("name", "")).lstrip("/"), str(node.get("reference")), str(node.get("pin")))
                        for net in after_checks["netlist"].get("topology", {}).get("nets", [])
                        for node in net.get("nodes", [])
                    }
                    failed = [item for item in expected_connections
                              if (str(item["net"]).lstrip("/"), str(item["reference"]), str(item["pin"]))
                              not in memberships]
                    intent = {"passed": not failed, "failed": failed}
                else:
                    intent = _verify_fast_connection_intent(after_checks, expected_connections)
                delta["intended_net_membership"] = intent
                delta["acceptable"] = delta["acceptable"] and intent["passed"]
            if preserve_topology and not topology_match:
                return WriteResult(success=False, dry_run=dry_run, changed=False, plan=patch_plan,
                                   before_topology_fingerprint=before, after_topology_fingerprint=after,
                                   topology_match=False, rolled_back=not dry_run, checks={"delta": delta},
                                   error="topology_changed")
            if validation_level == "milestone":
                level_checks = compact_milestone_checks(before_checks, after_checks, path)
            else:
                level_checks = {"fast_candidate_checks": {
                    key: after_checks[key] for key in ("schema_version", "snapshot_sha256",
                                                       "counts", "findings", "acceptable")
                }}
            if not delta["acceptable"] and not accept_new_findings:
                return WriteResult(success=False, dry_run=dry_run, changed=False, plan=patch_plan,
                                   before_topology_fingerprint=before, after_topology_fingerprint=after,
                                   topology_match=topology_match, rolled_back=not dry_run,
                                   checks={"delta": delta, **level_checks},
                                   error="candidate_validation_failed",
                                   message=f"candidate introduced new {validation_level} validation findings")
            if validation_level == "milestone":
                _remember_baseline(candidate, after_checks)
            if not dry_run:
                current_snapshot = file_sha256(path)
                if expected_snapshot is not None and not snapshot_matches(current_snapshot, expected_snapshot):
                    return stale_write_result(
                        dry_run=False, expected=expected_snapshot, current=current_snapshot,
                        message="schematic changed while the atomic patch was validating",
                    )
                with profile_stage("write"):
                    os.replace(candidate, path)
            after_snapshot = file_sha256(path) if not dry_run else file_sha256(candidate)
            contract_required = any(
                item.get("op") == "add_symbol" or (
                    item.get("op") == "edit_symbol_properties"
                    and "Footprint" in item.get("arguments", {}).get("properties", {})
                ) for item in operations
            )
            common_checks = {"validation_level": validation_level,
                             "baseline_cache_hit": baseline_cache_hit, "delta": delta,
                             "grid_snap": {
                                 "grid_mm": SCHEMATIC_GRID_MM,
                                 "adjustment_count": len(grid_snap_adjustments),
                                 "adjustments": grid_snap_adjustments,
                             },
                             "reread_counts": after_checks["graph"]["counts"],
                             "prewrite_contract_validation": {
                                 "required": contract_required,
                                 "status": "passed" if contract_required else "not_applicable",
                                 "provider": "validated_high_level_path" if contract_required else None,
                             },
                             "topology_fingerprint_provider": (
                                 "kicad_netlist" if validation_level == "milestone"
                                 else "structural_fast_non_authoritative"
                             ), **level_checks}
            return WriteResult(success=True, dry_run=dry_run, changed=bool(operations), plan=patch_plan,
                               changed_refs=applied["changed_refs"], before_topology_fingerprint=before,
                               after_topology_fingerprint=after, topology_match=topology_match,
                               expected_snapshot_sha256=expected_snapshot,
                               before_snapshot_sha256=before_snapshot,
                               after_snapshot_sha256=after_snapshot,
                               checks=common_checks)
        finally:
            candidate.unlink(missing_ok=True)
    except Exception as exc:
        result = WriteResult(success=False, dry_run=dry_run, error=type(exc).__name__,
                             error_code=("invalid_batch_item" if re.search(
                                 r"(?:items|symbols|labels|components|targets)\[\d+\]", str(exc)
                             ) else None), message=str(exc))
        match = re.search(
            r"(?:items|symbols|labels|components|targets)\[(\d+)\](?:\.([A-Za-z_][A-Za-z0-9_]*))?",
            str(exc),
        )
        if match:
            result.item_index = int(match.group(1))
            result.field_path = match.group(0)
            result.invalid_items = [result.item_index]
        return result


# The server facade star-imports tool modules; these privates are patched through it in tests.
__all__ = [
    "_BASELINE_CHECK_CACHE",
    "_BASELINE_CHECK_CACHE_LIMIT",
    "_MILESTONE_RESULT_CACHE",
    "_MILESTONE_RESULT_CACHE_LIMIT",
    "_VALIDATION_LEVELS",
    "_MILESTONE_REASONS",
    "_editor_state",
    "_erc_keys",
    "_finding_keys",
    "_erc_violations",
    "_findings",
    "compact_milestone_checks",
    "_candidate_checks",
    "_point_on_grid",
    "_fast_topology_fingerprint",
    "_fast_candidate_checks",
    "_fast_check_delta",
    "_verify_fast_connection_intent",
    "_normalized_sha256",
    "_cached_baseline_checks",
    "_remember_baseline",
    "_check_delta",
    "_verified_write",
]
