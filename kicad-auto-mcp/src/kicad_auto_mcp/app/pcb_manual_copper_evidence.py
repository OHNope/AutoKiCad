"""Resolve manual-copper citations against the workspace and measure their local net coverage."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from ..core.errors import KicadAutoError
from ..core.geometry import box_contains, position_xy
from ..core.hash_utils import file_sha256
from ..core.models import ContractModel
from ..pcb.pcb_pad_aliases import PadAliasError, resolve_pad_ref
from ..pcb.pcb_reference_plane import TRANSITION_CHECK
from ..pcb.pcb_route_plans import plan_unrouted_connections
from . import plan_store
from .pcb_checks import ALL, CONNECTIVITY, COURTYARD, DRC, PADS, run_pcb_checks, workspace_check_inputs


class RoutingPlan(ContractModel):
    kind: Literal["routing_plan"]
    plan_id: str


class UnmetTargets(ContractModel):
    kind: Literal["plan_unmet_targets"]
    plan_id: str
    target_ids: list[str] = Field(min_length=1)


class CheckFinding(ContractModel):
    kind: Literal["check_finding"]
    finding_id: str


class ReviewFinding(ContractModel):
    kind: Literal["review_finding"]
    review_path: str
    finding_id: str


Evidence = Annotated[RoutingPlan | UnmetTargets | CheckFinding | ReviewFinding, Field(discriminator="kind")]
_EVIDENCE_LIST = TypeAdapter(list[Evidence])


def _refuse(item, message):
    raise KicadAutoError("invalid_manual_copper_justification", message,
                         evidence=item.model_dump(mode="json"))


def _intersects(region, box):
    return (box and len(box) == 4 and region[0] <= box[2] and region[1] <= box[3]
            and region[2] >= box[0] and region[3] >= box[1])


def _owner(item):
    fid = item.finding_id
    prefixes = {**{key: key for key in ALL}, "pcb.drc": DRC, "pcb.connectivity": CONNECTIVITY,
                "pcb.drc.unconnected_items": CONNECTIVITY, "pcb.footprint.courtyard": COURTYARD,
                "pcb.footprint.mechanical_pad": PADS}
    for prefix in sorted(prefixes, key=len, reverse=True):
        if fid == prefix or fid.startswith(prefix + "."):
            return prefixes[prefix]
    _refuse(item, "No L1 check owns this finding id")


def _finding(item, root, manifest, board, region, cache):
    fid = item.finding_id
    if isinstance(item, CheckFinding):
        owner = _owner(item)
        if owner not in cache:
            inputs = workspace_check_inputs(root, manifest, board, board)
            cache[owner] = run_pcb_checks(inputs, check_ids={owner})
        report = cache[owner]
        finding = next((f for f in report["findings"] if f["finding_id"] == fid), None)
        if not finding:
            _refuse(item, "Finding absent from current L1 check")
        nets = set(finding["nets"])
        boxes = [finding["bbox_mm"]]
        measured = {}
        if owner == TRANSITION_CHECK:
            rows = report["evidence"]["pcb_board_checks.json"]["checks"][owner]["findings"]
            measured = next(f["measured"] for f in rows if f["finding_id"] == fid)
    else:
        path = Path(item.review_path).expanduser().resolve()
        try:
            review = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _refuse(item, "Unreadable PCB review bundle")
        if (review.get("schema_version") != "pcb_review.v1" or
                review.get("gate_result", {}).get("input_hashes", {}).get("board") != file_sha256(board)):
            _refuse(item, "Review is not bound to the current candidate")
        finding = next((f for f in review["review_items"] if f["review_id"] == fid), None)
        if not finding:
            _refuse(item, "Finding absent from cited review")
        evidence = finding["evidence"]
        nets = set(evidence["nets"])
        boxes = evidence["locations"]
        measured = evidence.get("measured", {})
    local_nets = set(nets)
    if fid.startswith(TRANSITION_CHECK + ".") and measured.get("case") == "same_net_planes_unjoined":
        local_nets.add(measured["before"][1])
    box = next((b for b in boxes if isinstance(b, list) and _intersects(region, b)), None)
    if box is None:
        _refuse(item, "Finding has no bounding box intersecting the record")
    return {"level": finding["level"], "bbox_mm": box, "nets": sorted(nets)}, local_nets


def _routing_plan(item, plan, pads, nets, region):
    if plan.result.status not in {"failed", "partial"}:
        _refuse(item, "Routing evidence requires a failed or partial plan")
    pad_nets = {oid: pad["net_name"] for oid, pad in pads.items()}
    connections = [row for row in plan_unrouted_connections(plan.body, pad_nets)
                   if row.get("net_name") in nets]
    local = {row["net_name"] for row in connections
             for oid in (row.get("start_pad_id"), row.get("end_pad_id"))
             if oid in pads and box_contains(region, position_xy(pads[oid]))}
    return {"plan_kind": plan.kind, "planner": plan.planner, "status": plan.result.status,
            "failure_kind": plan.result.failure_kind, "open_count": plan.result.open_count,
            "unrouted_connections": connections}, local


def _unmet_targets(item, plan, graph, pads, nets, region):
    body = plan.body
    if plan.kind == "stitching-vias":
        unmet = {t["target_id"]: t for t in body.get("unserved_layer_changes", [])}
    elif plan.kind == "plane-fanout":
        unmet = {t["pad"]: t for t in body.get("pads", []) if t["status"] == "unserved"}
    else:
        _refuse(item, "Plan has no citable unmet targets")

    local = set()
    via_target = False
    for tid in item.target_ids:
        if tid not in unmet:
            _refuse(item, f"Target {tid} is not in the plan's unmet list")
        target = unmet[tid]
        names = {body["net_name"]}
        if plan.kind == "plane-fanout":
            try:
                pad = pads[resolve_pad_ref(graph, tid)]
            except PadAliasError:
                _refuse(item, f"Unserved pad {tid} cannot be located on the candidate")
            position = position_xy(pad)
        else:
            names.add(target["net"])
            position = target["position"]
            via_target |= target["reason"] == "no_legal_site_within_radius"
        if not names & nets or not box_contains(region, position):
            _refuse(item, f"Target {tid} does not touch the record's nets and region")
        local.update(names)
    return {"plan_kind": plan.kind}, local, via_target


def resolve_evidence(root, manifest, board, graph, items: list[Evidence], nets, region, via_only):
    pads = {p["object_id"]: p for p in graph["objects"]["pads"]}
    records, covered, checks = [], set(), {}
    qualifies = False
    for item in _EVIDENCE_LIST.validate_python(items):
        if isinstance(item, (CheckFinding, ReviewFinding)):
            detail, local = _finding(item, root, manifest, board, region, checks)
            qualifies |= not via_only
        else:
            plan = plan_store.read(root, item.plan_id)
            if isinstance(item, RoutingPlan):
                detail, local = _routing_plan(item, plan, pads, nets, region)
                qualifies |= not via_only
            else:
                detail, local, via_target = _unmet_targets(item, plan, graph, pads, nets, region)
                qualifies |= via_only and via_target
        if not local & nets:
            _refuse(item, "Evidence does not touch a justified net inside the record's region")
        covered.update(local & nets)
        records.append({**item.model_dump(mode="json"), **detail})
    if not qualifies or covered != nets:
        raise KicadAutoError("invalid_manual_copper_justification",
                             "Evidence must cover every net and support the intent",
                             uncovered_nets=sorted(nets - covered), evidence=evidence_ids(records))
    return records


def evidence_ids(records):
    return [{k: item[k] for k in ("kind", "plan_id", "target_ids", "review_path", "finding_id")
             if k in item} for item in records]
