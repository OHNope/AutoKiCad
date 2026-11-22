"""The PCB review check policy and the dependency fingerprint every review conclusion binds.

One table owns which checks a review must cover, each check's implementation version and its
thresholds.  The thresholds here are provisional (5 mm, 2 mm, 0.3 mm come from the 2026-11-03
prototype on 19 dataset boards) until they are calibrated on real boards; a calibrated value
replaces the number here and bumps that check's ``version``.  A threshold from this table backs at
most a ``should`` finding: ``must`` comes only from a datasheet window, a project config value or a
user rule carried in the inputs.

A review records :func:`review_dependencies` of the board it read: the hash of every input it
consumed (board, design rules, semantic handoff, signal paths, stackup) plus the policy digest
(required checks, check versions, thresholds).  Review resume, bundle compile and publication each
recompute it, and any difference makes the review stale, so a policy upgrade or a changed
``signal_paths`` invalidates a review whose board and ``.kicad_pro`` did not move.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.fileio import load_project_document
from ..core.hash_utils import canonical_json_sha256, file_sha256
from .pcb_design_rules import design_rules_fingerprint
from .pcb_layer_roles import board_stackup
from .pcb_semantic_inputs import board_semantic_documents

DEPENDENCIES_SCHEMA = "pcb_review_dependencies.v1"
CHECK_STATUSES = ("pass", "fail", "unknown", "not_applicable")
#: ``always``: every review; ``schematic_bound``: only when a schematic is bound for parity.
CHECK_POLICY: dict[str, dict[str, Any]] = {
    "pcb.routing.style_gate": {"required": "always", "version": "v1", "thresholds": {}},
    "pcb.file.parseable": {"required": "always", "version": "v1", "thresholds": {}},
    "pcb.drc.clean": {"required": "always", "version": "v1", "thresholds": {}},
    "pcb.connectivity.complete": {"required": "always", "version": "v1", "thresholds": {}},
    "pcb.placement.component_roles": {"required": "always", "version": "v1", "thresholds": {}},
    "pcb.schematic.parity": {"required": "schematic_bound", "version": "v1", "thresholds": {}},
    "pcb.signal_path.series_termination": {
        "required": "always", "version": "v1",
        "thresholds": {"max_distance_mm": 5.0, "max_track_mm": 7.5}},
    "pcb.signal_path.xsignal_length": {
        "required": "always", "version": "v1",
        "thresholds": {"max_detour_ratio": 1.5, "detour_floor_mm": 3.0}},
    "pcb.signal_path.match_group": {
        "required": "always", "version": "v2", "thresholds": {"estimated_skew_fraction": 0.01}},
    "pcb.signal_path.branch_stub": {
        "required": "always", "version": "v1", "thresholds": {"max_stub_mm": 5.0}},
    "pcb.reference_plane.adjacent_coverage": {
        "required": "always", "version": "v1",
        "thresholds": {"sample_step_mm": 0.2, "min_gap_mm": 0.5}},
    "pcb.reference_plane.transition": {
        "required": "always", "version": "v1", "thresholds": {"return_radius_mm": 2.0}},
    "pcb.reference_plane.split_crossing": {
        "required": "always", "version": "v1", "thresholds": {"sample_step_mm": 0.2}},
    "pcb.reference_plane.via_slot": {
        "required": "always", "version": "v2",
        "thresholds": {"min_web_mm": 0.3, "min_slot_mm": 2.5}},
    "pcb.stackup.signal_over_power": {"required": "always", "version": "v1", "thresholds": {}},
    "pcb.power.via_current": {
        "required": "always", "version": "v1",
        # IPC-2221 internal-conductor fit; the defaults only ever back a ``should``.
        "thresholds": {"default_temperature_rise_c": 10.0, "default_plating_mm": 0.025,
                       "cluster_radius_mm": 2.0}},
    "pcb.power.entry_current": {
        "required": "always", "version": "v1",
        # IPC-2221 conductor fit at each rail source pad; the defaults only ever back a ``should``.
        "thresholds": {"default_temperature_rise_c": 10.0, "default_plating_mm": 0.025,
                       "default_outer_copper_mm": 0.035, "default_inner_copper_mm": 0.0175,
                       "ring_step_mm": 0.01}},
}
#: Signal class weights for region triage and for the class-weighted ``should`` findings.
SIGNAL_CLASS_WEIGHT = {"clock": 3.0, "high_speed": 3.0, "data": 2.0, "analog": 2.0,
                       "low_speed": 1.0, None: 1.0}
#: Classes whose evidence-backed reference-plane findings may reach ``must``.
MUST_ELIGIBLE_CLASSES = frozenset({"clock", "high_speed"})
#: Region triage (C-10): how findings group into regions and how regions rank.  Ranking never
#: changes a check's status; it only picks the ``top_k`` regions the model reads as renders.
TRIAGE_POLICY: dict[str, Any] = {
    "version": "v1", "top_k": 3, "margin_mm": 2.0,
    # A merge that would make a region wider or taller than this, or hold more findings, is not
    # taken, so one region never swallows the board.
    "max_region_span_mm": 30.0, "max_region_findings": 25,
    "severity_weight": {"must": 3.0, "should": 1.0},
    # Electrical confidence deductions per net, ``(weight per finding, cap)``, folded into the
    # routing-review per-net confidence the same way its geometric deductions are.
    "electrical_deductions": {"return_path": [0.10, 0.30], "plane_damage": [0.10, 0.20],
                              "series_termination": [0.20, 0.30]},
    #: Nets whose combined confidence is below this get a routing item of their own.
    "route_item_below": 0.8,
}


def thresholds(check_id: str) -> dict[str, Any]:
    return dict(CHECK_POLICY[check_id]["thresholds"])


def required_checks(schematic_bound: bool) -> list[str]:
    return [check_id for check_id, policy in CHECK_POLICY.items()
            if policy["required"] == "always"
            or (policy["required"] == "schematic_bound" and schematic_bound)]


def policy_digest() -> str:
    return canonical_json_sha256({"checks": CHECK_POLICY,
                                  "signal_class_weight": {str(key): value for key, value
                                                          in SIGNAL_CLASS_WEIGHT.items()},
                                  "must_eligible_classes": sorted(MUST_ELIGIBLE_CLASSES),
                                  "triage": TRIAGE_POLICY})


def _power_budgets(board: Path) -> Any:
    project = board.with_suffix(".kicad_pro")
    owned = load_project_document(project).get("kicad_auto") if project.is_file() else None
    return (owned or {}).get("power_budgets") if isinstance(owned, dict) else None


def review_dependencies(board: Path) -> dict[str, Any]:
    """``{inputs: {kind: sha256}, policy: digest, fingerprint}`` of a review of ``board``.

    The semantic handoff is read through ``board_semantic_documents``: ``{}`` (no handoff, a legal
    board-only entry) records ``"none"``; an invalid binding raises and no review is bound to it.
    """
    board = Path(board)
    documents = board_semantic_documents(board)
    guidance = documents.get("pcb_guidance") or {}
    inputs = {
        "board": file_sha256(board),
        "design_rules": design_rules_fingerprint(board),
        "semantic_handoff": canonical_json_sha256(documents) if documents else "none",
        "signal_paths": (canonical_json_sha256(guidance["signal_paths"])
                         if "signal_paths" in guidance else "none"),
        "stackup": canonical_json_sha256(board_stackup(board)),
        "power_budgets": canonical_json_sha256(_power_budgets(board)),
    }
    policy = policy_digest()
    return {"schema_version": DEPENDENCIES_SCHEMA, "inputs": inputs, "policy": policy,
            "fingerprint": canonical_json_sha256({"inputs": inputs, "policy": policy})}


def dependency_drift(recorded: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """The input kinds (and ``policy``) whose hash differs; ``[]`` when the fingerprints agree."""
    if recorded.get("schema_version") != DEPENDENCIES_SCHEMA:
        return ["schema_version"]
    if recorded.get("fingerprint") == current["fingerprint"]:
        return []
    old = recorded.get("inputs") or {}
    drift = sorted(kind for kind in current["inputs"] if old.get(kind) != current["inputs"][kind])
    if recorded.get("policy") != current["policy"]:
        drift.append("policy")
    return drift or ["fingerprint"]


_LEVEL_RANK = {"should": 1, "must": 2}


def class_level(signal_class: str | None, evidence: bool) -> str:
    """``must`` only for a clock/high-speed object whose intent carries evidence, else ``should``."""
    return "must" if evidence and signal_class in MUST_ELIGIBLE_CLASSES else "should"


def check_summary(findings: list[dict[str, Any]], *, unknown_reason: str = "",
                  not_applicable_reason: str = "") -> dict[str, Any]:
    """``{status, level, reason}`` of one check from its per-object findings.

    Each finding has ``outcome`` (``fail``/``unknown``) and ``level``.  ``not_applicable`` is only
    for a legitimately absent input; ``unknown_reason`` (the check could not be computed at all)
    is a ``must``-level unknown, so a required check that cannot run blocks.  Otherwise the status
    is ``fail`` when any object failed, ``unknown`` when any could not be decided, else ``pass``,
    and ``level`` is the highest level among those objects.
    """
    if not_applicable_reason:
        return {"status": "not_applicable", "level": None, "reason": not_applicable_reason}
    if unknown_reason:
        return {"status": "unknown", "level": "must", "reason": unknown_reason}
    open_findings = [item for item in findings if item["outcome"] in {"fail", "unknown"}]
    if not open_findings:
        return {"status": "pass", "level": None, "reason": ""}
    status = "fail" if any(item["outcome"] == "fail" for item in open_findings) else "unknown"
    level = max((item["level"] for item in open_findings), key=_LEVEL_RANK.__getitem__)
    counts = {outcome: sum(item["outcome"] == outcome for item in open_findings)
              for outcome in ("fail", "unknown")}
    return {"status": status, "level": level,
            "reason": f"{counts['fail']} object(s) failed, {counts['unknown']} undecided"}
