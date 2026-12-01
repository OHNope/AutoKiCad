"""The checks a schematic write is judged by: fast structural checks and full milestone checks
(netlist, ERC, static, presentation), their deltas against the baseline, and the baseline caches."""

from __future__ import annotations

import hashlib
from collections import Counter
from pathlib import Path
from typing import Any
from ..core.cli import generate_netlist as cli_netlist, run_erc as cli_erc
from .connectivity import schematic_wire_groups
from .pins import pin_definitions, pin_locations_from_root, symbol_definition
from .presentation import lint_schematic_presentation
from ..core.snapshot_refs import normalize_snapshot_guard
from ..core.hash_utils import file_sha256
from .review import (ensure_schematic_validation_inputs, map_erc_objects,
                     schematic_validation_cache_key, static_schematic_checks)
from .schematic_drawing import SchematicDrawing
from .schematic import editor_lock_files, load, point_key, read_sheet_graph
from ..core.read_artifacts import persist_read_artifact


BASELINE_CHECK_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


BASELINE_CHECK_CACHE_LIMIT = 16


# A committed candidate can seed the next write's delta. Full reads still need evidence
# collected at the real path, including provider output and object locators.
_WRITE_BASELINES: dict[tuple[str, str], dict[str, Any]] = {}


MILESTONE_RESULT_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}


MILESTONE_RESULT_CACHE_LIMIT = 48


VALIDATION_LEVELS = {"fast", "milestone"}


MILESTONE_REASONS = {"initial_topology", "critical_repair", "final_publish"}


def schematic_editor_state(path: Path) -> dict[str, Any]:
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


def erc_finding_keys(erc: dict[str, Any]) -> set[str]:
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


def finding_keys_of(result: dict[str, Any], blocking_only: bool = True) -> set[str]:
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
    itself is ``milestone_check_delta``; this only decides what the response carries.  Each section keeps
    its outcome scalars, totals and the (bounded) findings the candidate introduced relative to
    ``before`` -- the same keys the delta compares.  The complete candidate reports are persisted
    once and referenced by ``full_report``.
    """
    reports = {key: after[key] for key in ("erc", "static_checks", "presentation_lint")}
    persisted = persist_read_artifact("schematic-milestone-checks", reports, str(path))
    erc = after["erc"]
    erc_violations = _erc_violations(erc)
    before_erc = erc_finding_keys(before["erc"])
    new_erc = [{
        **_scalar_fields(item, omit=frozenset({"uuid"})),
        "items": [entry.get("alias") or entry.get("description")
                  for entry in item.get("items", []) if isinstance(entry, dict)],
    } for key, item in erc_violations if key not in before_erc]
    static, lint = after["static_checks"], after["presentation_lint"]
    before_static = finding_keys_of(before["static_checks"])
    before_lint = finding_keys_of(before["presentation_lint"])
    path_fields = frozenset({"schematic_path", "snapshot_ref"})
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


def full_candidate_checks(path: Path,
                      expected_nc_pins: set[tuple[str, str]] = frozenset()) -> dict[str, Any]:
    drawing = SchematicDrawing.read(path)
    netlist = cli_netlist(path)
    erc = cli_erc(path)
    erc["mapped"] = map_erc_objects(path, erc, drawing=drawing)
    presentation = lint_schematic_presentation(path, drawing=drawing)
    static = static_schematic_checks(path, expected_nc_pins, drawing=drawing, netlist=netlist,
                                     presentation=presentation)
    return {"graph": drawing.graph, "netlist": netlist, "erc": erc, "static_checks": static,
            "presentation_lint": presentation}


def point_on_grid(point: list[float] | None, grid: float = 1.27) -> bool:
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


def fast_candidate_checks(path: Path) -> dict[str, Any]:
    """Run local structural checks without netlist export, ERC, static, or full lint."""
    graph = read_sheet_graph(path)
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
        if not point_on_grid(point):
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
        if not point_on_grid(pin.get("position")):
            findings.append({"code": "off_grid_pin", "reference": pin.get("reference"),
                             "pin": pin.get("number"), "position": pin.get("position")})
    wire_endpoints: set[tuple[float, float]] = set()
    for wire in graph["wires"]:
        start, end = wire.get("start"), wire.get("end")
        if start == end:
            findings.append({"code": "zero_length_wire", "start": start})
        for point in (start, end):
            if not point_on_grid(point):
                findings.append({"code": "off_grid_wire_endpoint", "position": point})
            if point:
                wire_endpoints.add(tuple(point))
    for label in graph["labels"]:
        point = label.get("position")
        if not point_on_grid(point):
            findings.append({"code": "off_grid_label", "text": label.get("text"),
                             "position": point})
        if point and tuple(point) not in wire_endpoints:
            findings.append({"code": "floating_label", "text": label.get("text"),
                             "position": point})
    no_connect_positions: set[tuple[float, float]] = set()
    for item in graph["no_connects"]:
        point = item.get("position")
        if not point_on_grid(point):
            findings.append({"code": "off_grid_no_connect", "position": point})
        if point and tuple(point) in no_connect_positions:
            findings.append({"code": "duplicate_no_connect", "position": point})
        if point:
            no_connect_positions.add(tuple(point))
    return {"success": True, "schema_version": "schematic_fast_candidate_checks.v1",
            "snapshot_ref": graph["file_sha256"], "graph": graph, "pins": pins,
            "fast_topology_fingerprint": _fast_topology_fingerprint(graph, pins),
            "findings": findings, "counts": dict(Counter(item["code"] for item in findings)),
            "acceptable": not findings}


def fast_check_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    def keys(result: dict[str, Any]) -> set[str]:
        return {hashlib.sha256(repr(item).encode()).hexdigest()
                for item in result.get("findings", [])}

    before_keys, after_keys = keys(before), keys(after)
    return {"new_fast_findings": len(after_keys - before_keys),
            "resolved_fast_findings": len(before_keys - after_keys),
            "unchanged_fast_findings": len(before_keys & after_keys),
            "acceptable": not (after_keys - before_keys)}


def verify_fast_connection_intent(checks: dict[str, Any],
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


def normalized_sha256(value: str) -> str:
    try:
        return normalize_snapshot_guard(value)
    except ValueError as exc:
        raise ValueError(
            "expected_snapshot_ref must be a SHA-256 digest or snapshot:<16-64 hex characters>"
        ) from exc


def cached_baseline_checks(path: Path, *, key: tuple[str, str] | None = None) -> tuple[dict[str, Any], bool]:
    key = schematic_validation_cache_key(path) if key is None else key
    cached = BASELINE_CHECK_CACHE.get(key)
    if cached is not None:
        return cached, True
    checks = full_candidate_checks(path)
    ensure_schematic_validation_inputs(path, key)
    while len(BASELINE_CHECK_CACHE) >= BASELINE_CHECK_CACHE_LIMIT:
        BASELINE_CHECK_CACHE.pop(next(iter(BASELINE_CHECK_CACHE)))
    BASELINE_CHECK_CACHE[key] = checks
    return checks, False


def write_baseline_checks(path: Path) -> tuple[dict[str, Any], bool]:
    key = schematic_validation_cache_key(path, relocating=True)
    cached = _WRITE_BASELINES.get(key)
    return (cached, True) if cached is not None else cached_baseline_checks(path)


def remember_write_baseline(key: tuple[str, str], checks: dict[str, Any]) -> None:
    """Store only the data consumed by the next milestone write's comparison."""
    while len(_WRITE_BASELINES) >= BASELINE_CHECK_CACHE_LIMIT:
        _WRITE_BASELINES.pop(next(iter(_WRITE_BASELINES)))
    _WRITE_BASELINES[key] = {
        "netlist": {"topology_fingerprint": checks["netlist"]["topology_fingerprint"]},
        "erc": {"report": checks["erc"]["report"]},
        "static_checks": {"findings": checks["static_checks"]["findings"]},
        "presentation_lint": {"findings": checks["presentation_lint"]["findings"]},
    }


def milestone_check_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_erc, after_erc = erc_finding_keys(before["erc"]), erc_finding_keys(after["erc"])
    before_static, after_static = finding_keys_of(before["static_checks"]), finding_keys_of(after["static_checks"])
    before_presentation = finding_keys_of(before["presentation_lint"])
    after_presentation = finding_keys_of(after["presentation_lint"])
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
