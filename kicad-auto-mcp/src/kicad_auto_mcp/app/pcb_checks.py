"""Read-only deterministic PCB checks for workspace feedback and frozen review evidence."""

from __future__ import annotations

from dataclasses import dataclass, field
from os.path import commonpath
from pathlib import Path
from typing import Any

from ..core.errors import ProviderUnavailable
from ..core.hash_utils import file_sha256
from ..pcb import pcb_schematic_parity as parity
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_body_spacing import DEFAULT_MIN_BODY_GAP_MM
from ..pcb.pcb_check_drc import CONNECTIVITY, DRC, PARITY, connectivity_report, measure_drc
from ..pcb.pcb_check_report import CheckReport
from ..pcb.pcb_design_rules import design_rules_fingerprint
from ..pcb.pcb_layout_checks import (COURTYARD, ESCAPE, OVERLAP, PADS, ROLES, SPACING, STYLE, WRAP,
                                     placement_checks, routing_checks)
from ..pcb.pcb_review_checks import FIX_KIND, run_board_checks
from ..pcb.pcb_review_policy import required_checks
from ..pcb.pcb_semantic_inputs import board_semantic_documents
from ..pcb.pcb_workspace_manifest import open_workspace

PARSE = "pcb.file.parseable"
ALL = {PARSE, STYLE, ROLES, ESCAPE, PADS, SPACING, COURTYARD, OVERLAP, WRAP,
       DRC, CONNECTIVITY, PARITY, *FIX_KIND}


@dataclass(frozen=True)
class PcbCheckInputs:
    board: Path
    project_dir: Path
    semantic_anchor: Path
    schematic_root: Path
    schematic: dict = field(default_factory=dict)
    component_roles: dict | None = None
    min_body_gap_mm: float = DEFAULT_MIN_BODY_GAP_MM
    via_plating_mm: float | None = None
    timeout: int = 120


def run_pcb_checks(inputs: PcbCheckInputs, *, check_ids: set[str] | None = None) -> dict[str, Any]:
    selected = ALL if check_ids is None else check_ids
    if not selected or selected - ALL:
        raise ValueError(f"invalid PCB check selection: {selected}")
    if not inputs.min_body_gap_mm >= 0 or (inputs.via_plating_mm is not None and not inputs.via_plating_mm > 0):
        raise ValueError("body gap must be nonnegative and via plating must be positive")
    board = inputs.board
    project_board = inputs.project_dir / inputs.semantic_anchor.name
    digest = file_sha256(board)
    report = CheckReport(digest, design_rules_fingerprint(project_board),
                         selected & set(required_checks(parity.is_bound(inputs.schematic))))
    try:
        graph = read_pcb_graph(board)
    except (ValueError, OSError) as exc:
        for key in sorted(selected):
            report.check(key, "fail" if key == PARSE else "unknown", reason=str(exc), mode="shadow")
        report.finding(PARSE, PARSE, str(exc), "manual_review", "Repair the unreadable board.")
        return report.finish()
    if digest != graph["source"]["sha256"]:
        raise ValueError("board changed during graph extraction")
    report.index_graph(graph)
    report.evidence["pcb_graph.json"] = graph
    if PARSE in selected:
        unsupported = graph.get("unsupported_features") or []
        report.check(PARSE, "unknown" if unsupported else "pass",
                     reason=str(unsupported) if unsupported else "")
    placement_checks(report, board, inputs.semantic_anchor, inputs.component_roles,
                     inputs.min_body_gap_mm, graph, selected)
    if CONNECTIVITY in selected:
        report.evidence["pcb_connectivity.json"] = connectivity_report(graph)
    drc_checks = selected & {DRC, CONNECTIVITY, PARITY}
    if drc_checks == {PARITY} and not parity.is_bound(inputs.schematic):
        report.check(PARITY, "not_applicable", reason="No schematic is bound.", mode="shadow")
    elif drc_checks:
        try:
            measure_drc(report, board, project_board, inputs.schematic_root, inputs.schematic,
                        drc_checks, inputs.timeout)
        except (ProviderUnavailable, FileNotFoundError) as exc:
            for key in sorted(drc_checks):
                if key == PARITY and not parity.is_bound(inputs.schematic):
                    report.check(key, "not_applicable", mode="shadow", reason="No schematic is bound.")
                else:
                    report.check(key, "unknown", mode="shadow", reason=str(exc))
    routing_checks(report, board, graph, selected)
    if selected.intersection(FIX_KIND):
        checks = run_board_checks(board, graph, via_plating_mm=inputs.via_plating_mm,
                                  semantic_anchor=inputs.semantic_anchor, project_board=project_board,
                                  check_ids=selected.intersection(FIX_KIND))
        report.evidence["pcb_board_checks.json"] = checks
        for key, row in checks["checks"].items():
            report.check(key, row["status"], reason=row["reason"], level=row["level"],
                         labels=[f["finding_id"] for f in row["findings"]])
            for f in row["findings"]:
                nets = sorted({p["plane_net"] for p in f["measured"].get("affected_planes", [])})
                report.finding(key, f["finding_id"], f["message"], FIX_KIND[key],
                               f"Inspect the measured region and apply {FIX_KIND[key]}.",
                               level=f["level"], outcome=f["outcome"], box=f["bbox_mm"],
                               objects=f["objects"], nets=nets or ([f["net_name"]] if f.get("net_name") else []))
    if (file_sha256(board) != digest
            or design_rules_fingerprint(project_board) != report.report["design_rules_digest"]):
        raise ValueError("board or rules changed during checks")
    return report.finish()


def workspace_check_inputs(root: Path, manifest: dict, board: Path, measured: Path, *,
                           min_body_gap_mm: float = DEFAULT_MIN_BODY_GAP_MM,
                           via_plating_mm: float | None = None) -> PcbCheckInputs:
    closure = manifest.get("input_closure") or {}
    schematic = Path(closure["schematic_path"]) if closure.get("schematic_path") else None
    binding_root = Path(commonpath([root, schematic.parent])) if schematic else root
    binding = parity.discover(binding_root, board) if schematic else {}
    docs = board_semantic_documents(board)
    return PcbCheckInputs(measured, measured.parent, board, binding_root, binding,
                          docs.get("component_roles"), min_body_gap_mm, via_plating_mm)


def check_workspace(workspace: Path, min_body_gap_mm: float, via_plating_mm: float | None) -> dict:
    root, manifest, board = open_workspace(workspace)
    inputs = workspace_check_inputs(root, manifest, board, board, min_body_gap_mm=min_body_gap_mm,
                                    via_plating_mm=via_plating_mm)
    report = run_pcb_checks(inputs)
    if report["board_sha256"] != manifest["candidate_board"]["sha256"]:
        raise ValueError("candidate changed after opening the workspace")
    return report
