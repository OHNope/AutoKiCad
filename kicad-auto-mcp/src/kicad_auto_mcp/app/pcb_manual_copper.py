"""Record, apply and inspect locked manual copper under a workspace-bound justification."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import Field, model_validator

from ..core.errors import KicadAutoError
from ..core.fileio import write_json_atomic
from ..core.hash_utils import file_sha256
from ..core.models import ContractModel
from ..core.outcome import ApplyOutcome, CheckEvidence
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_check_report import full_check_report
from ..pcb.pcb_patch_macros import prepare_patch
from ..pcb.pcb_route_plans import COPPER_ADDITION_OPS
from ..pcb.pcb_routing_review import check_pad_connectivity_many
from ..pcb.pcb_workspace_helpers import candidate_workspace
from ..pcb.pcb_workspace_manifest import open_workspace, workspace_root
from ..pcb.pcb_workspace_tx import StagedApply
from . import plan_store
from .context import RequestContext, bind_target, mutation
from .pcb_apply import apply_staged, workspace_project
from .pcb_board_edits import apply_edit
from .pcb_checks import run_pcb_checks, workspace_check_inputs
from .pcb_manual_copper_evidence import Evidence, evidence_ids, resolve_evidence
from .policies import MANUAL_COPPER_APPLY

JUSTIFICATION_SCHEMA = "pcb_manual_copper_justification.v2"
_PREFIX = "manual-copper-"
ManualCopperIntent = Literal["skew_compensation", "neck", "escape", "other", "return_via", "stitching_via"]
_VIA_INTENTS = {"return_via", "stitching_via"}
_COPPER_KINDS = ("tracks", "arcs", "vias")


class LadderStep(ContractModel):
    """One cheaper repair: the plans that tried it, or why it cannot help here."""

    status: Literal["tried", "not_applicable"]
    plan_ids: list[str] = Field(default_factory=list,
                                description="Stored plans that tried the step (status tried).")
    reason: str = Field(default="", description="Why the step does not apply, or what the tried "
                                                "plans showed.")

    @model_validator(mode="after")
    def _evidence(self) -> "LadderStep":
        if self.status == "tried" and not self.plan_ids:
            raise ValueError("a tried ladder step names the plan_ids that tried it")
        if self.status == "not_applicable" and not self.reason.strip():
            raise ValueError("a not_applicable ladder step states its reason")
        return self


class ManualCopperLadder(ContractModel):
    """routing.md step 4: every cheaper repair, in ladder order, before hand copper."""

    grid_refinement: LadderStep
    budget: LadderStep
    reorder: LadderStep
    ripup: LadderStep
    displacement: LadderStep
    clearance_rule_or_neck: LadderStep


def store_dir(board: Path) -> Path:
    """The project's store: beside the active board, also for a workspace candidate."""
    workspace = candidate_workspace(Path(board))
    active = ((workspace[1].get("active_board") or {}).get("path") if workspace else None)
    return Path(active or board).expanduser().resolve().parent / ".kicad-auto" / "manual-copper"


def _invalid(message: str, **reason: Any) -> KicadAutoError:
    return KicadAutoError("invalid_manual_copper_justification", message, **reason)


def _region(region_mm: list[float]) -> tuple[float, float, float, float]:
    if len(region_mm) != 4 or region_mm[0] >= region_mm[2] or region_mm[1] >= region_mm[3]:
        raise _invalid("region_mm must be [min_x, min_y, max_x, max_y] with min below max",
                       region_mm=region_mm)
    return tuple(float(value) for value in region_mm)  # type: ignore[return-value]


def _net_names(graph: dict[str, Any]) -> dict[int, str]:
    return {int(net["code"]): str(net["name"]) for net in graph["objects"]["nets"]}


def record_justification(ctx: RequestContext, workspace: Path, *, nets: list[str],
                         region_mm: list[float], intent: ManualCopperIntent, evidence: list[Evidence],
                         geometry_facts: list[str], render_path: Path, reason: str, judgement: str,
                         ladder: ManualCopperLadder | None = None) -> dict[str, Any]:
    """Write one immutable justification for ``workspace``; returns its id, path and hash."""
    region = _region(region_mm)
    via_only = intent in _VIA_INTENTS
    if via_only == (ladder is not None):
        raise _invalid("Routing intents require the six-step ladder; via intents omit it", intent=intent)
    if not all(text.strip() for text in [reason, judgement, *geometry_facts]) or not geometry_facts:
        raise _invalid("reason, judgement and at least one geometry fact are required")
    render = Path(render_path).expanduser().resolve()
    if not render.is_file():
        raise _invalid(f"render {render} does not exist", render_path=str(render))
    root = workspace_root(workspace)
    identity = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    project = bind_target(ctx, workspace_project(identity))
    with mutation(ctx, project, root):
        root, manifest, candidate = open_workspace(root)
        graph = read_pcb_graph(candidate)
        known = set(_net_names(graph).values())
        unknown = sorted(set(nets) - known)
        if not nets or unknown:
            raise _invalid("nets must name board nets", unknown=unknown)
        records = resolve_evidence(root, manifest, candidate, graph, evidence, set(nets), region, via_only)
        for _step, entry in ladder or ():
            for plan_id in entry.plan_ids:
                plan_store.read(root, plan_id)
        justification_id = f"{_PREFIX}{uuid.uuid4().hex}"
        path = store_dir(candidate) / f"{justification_id}.json"
        write_json_atomic(path, {
            "schema_version": JUSTIFICATION_SCHEMA, "justification_id": justification_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "workspace": {"generation_id": manifest.get("generation_id"), "path": str(root),
                          "candidate_sha256": manifest["candidate_board"]["sha256"]},
            "nets": sorted(set(nets)), "region_mm": list(region), "intent": intent,
            "evidence": records, **({"ladder": ladder.model_dump(mode="json")} if ladder else {}),
            "geometry_facts": [text.strip() for text in geometry_facts],
            "render": {"path": str(render), "sha256": file_sha256(render)},
            "reason": reason.strip(), "judgement": judgement.strip()})
    return {"success": True, "status": "justification_recorded",
            "justification_id": justification_id, "path": str(path), "sha256": file_sha256(path)}


def load_justification(candidate: Path, manifest: dict[str, Any],
                       justification_id: str) -> tuple[dict[str, Any], Path]:
    """The record ``justification_id`` of this workspace, or a refusal."""
    path = store_dir(candidate) / f"{justification_id}.json"
    if not justification_id.startswith(_PREFIX) or not path.is_file():
        raise _invalid(f"no manual-copper justification {justification_id}",
                       manual_copper_id=justification_id)
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema_version") != JUSTIFICATION_SCHEMA:
        raise _invalid(f"justification {justification_id} has another format",
                       schema_version=document.get("schema_version"))
    if document["workspace"]["generation_id"] != manifest.get("generation_id"):
        raise _invalid(f"justification {justification_id} belongs to another workspace",
                       workspace=document["workspace"])
    return document, path


def _points(operation: dict[str, Any]) -> list[list[float]]:
    arguments = operation["arguments"]
    if operation["op"] == "add_via":
        return [arguments["at"]]
    return [arguments[key] for key in ("start", "mid", "end") if key in arguments]


def _bind_additions(operations: list[dict[str, Any]], document: dict[str, Any],
                    graph: dict[str, Any]) -> list[dict[str, Any]]:
    """The operations with every copper addition checked against the record, and locked."""
    names = _net_names(graph)
    nets = set(document["nets"])
    x0, y0, x1, y1 = document["region_mm"]
    bound: list[dict[str, Any]] = []
    for index, operation in enumerate(operations):
        if document["intent"] in _VIA_INTENTS and operation.get("op") != "add_via":
            raise _invalid("Via-placement justifications admit only add_via", index=index,
                           manual_copper_id=document["justification_id"])
        if operation.get("op") not in COPPER_ADDITION_OPS:
            bound.append(operation)
            continue
        arguments = operation["arguments"]
        net = arguments.get("net_name") or names.get(arguments.get("net"))
        outside = [point for point in _points(operation)
                   if not (x0 <= point[0] <= x1 and y0 <= point[1] <= y1)]
        if net not in nets or outside:
            raise KicadAutoError(
                "manual_copper_outside_justification",
                f"operations[{index}] is not covered by {document['justification_id']}: hand "
                "copper stays on its nets and inside its region_mm",
                index=index, net=net, nets=sorted(nets), outside_points=outside,
                region_mm=document["region_mm"])
        bound.append({**operation, "arguments": {**arguments, "locked": True}})
    return bound


def _copper_ids(graph: dict[str, Any]) -> set[str]:
    return {str(item["kicad_uuid"]) for kind in _COPPER_KINDS for item in graph["objects"][kind]}


def _net_pairs(graph: dict[str, Any], nets: set[str]) -> list[tuple[str, str]]:
    by_net: dict[str, list[str]] = {}
    for pad in graph["objects"]["pads"]:
        if pad.get("net_name") in nets:
            by_net.setdefault(str(pad["net_name"]), []).append(str(pad["object_id"]))
    return [(pads[0], pad) for _, pads in sorted(by_net.items()) for pad in sorted(pads)[1:]]


def prepare_hand_patch(operations: list[dict[str, Any]], manual_copper_id: str | None,
                       *, preview_checks: bool = False) -> Callable[[Path, dict[str, Any], Path], StagedApply]:
    """``apply_pcb_workspace_patch``: hand copper only under a justification of this workspace."""
    def prepare(root: Path, manifest: dict[str, Any], candidate: Path) -> StagedApply:
        if not manual_copper_id:
            if any(item.get("op") in COPPER_ADDITION_OPS for item in operations):
                raise KicadAutoError(
                    "manual_copper_justification_required",
                    "a patch that adds tracks, arcs or vias is manual copper: record its "
                    "justification first and pass its manual_copper_id")
            return prepare_patch(operations)(root, manifest, candidate)
        document, path = load_justification(candidate, manifest, manual_copper_id)
        graph = read_pcb_graph(candidate)
        staged = prepare_patch(_bind_additions(operations, document, graph))(
            root, manifest, candidate)
        before = _copper_ids(graph)
        pairs = _net_pairs(graph, set(document["nets"]))
        joined = {pair for pair, check in zip(pairs, check_pad_connectivity_many(
            candidate, pairs, board_graph=graph)) if check["connected"]}

        def judge(staged_board: Path, staged_graph: dict[str, Any]) -> CheckEvidence:
            checks = check_pad_connectivity_many(staged_board, pairs, board_graph=staged_graph)
            opened = [check for pair, check in zip(pairs, checks)
                      if pair in joined and not check["connected"]]
            return CheckEvidence(
                check="connectivity", status="rejected" if opened else "verified",
                subject={"board": file_sha256(staged_board)}, provider="routing-review",
                counts={"pairs": len(checks), "opened": len(opened),
                        "open": sum(1 for check in checks if not check["connected"])},
                detail={"check_id": "pcb.connectivity.manual_copper_no_regression",
                        "opened": opened, "pad_checks": checks})

        def attach(_patch_id: str, _evidence: dict[str, CheckEvidence], _staged: Path,
                   staged_graph: dict[str, Any]) -> tuple[dict[str, bytes], dict[str, Any]]:
            return {}, {"manual_copper": {
                "justification_id": manual_copper_id, "sha256": file_sha256(path),
                "objects": sorted(_copper_ids(staged_graph) - before)}}

        if preview_checks:
            patch_detail = staged.detail

            def detail(measured: Path, graph: dict) -> dict:
                result = patch_detail(measured, graph) if patch_detail else {}
                inputs = workspace_check_inputs(root, manifest, candidate, measured)
                return {**result, "checks": full_check_report(run_pcb_checks(inputs))}

            staged.detail = detail
        staged.judges = {"connectivity": judge}
        staged.attach = attach
        return staged
    return prepare


def apply_workspace_patch(ctx: RequestContext, workspace: Path, operations: list[dict[str, Any]],
                          manual_copper_id: str | None, *, dry_run: bool,
                          run_drc: bool) -> ApplyOutcome:
    """A direct patch (DRC advises) or, under a justification, manual copper (DRC and
    connectivity required, ``run_drc`` ignored)."""
    prepare = prepare_hand_patch(operations, manual_copper_id, preview_checks=dry_run)
    if manual_copper_id:
        return apply_staged(ctx, workspace, operation="apply_pcb_workspace_patch",
                            policy=MANUAL_COPPER_APPLY, prepare=prepare, dry_run=dry_run)
    return apply_edit(ctx, workspace, "apply_pcb_workspace_patch", prepare, dry_run=dry_run,
                      run_drc=run_drc)


def _created_ids(manifest, justification_id):
    return {oid for patch in manifest.get("patches", [])
            if patch.get("manual_copper", {}).get("justification_id") == justification_id
            for oid in patch["manual_copper"]["objects"]}


def list_manual_copper(workspace: Path, justification_id: str) -> dict:
    _, manifest, candidate = open_workspace(workspace)
    document, _ = load_justification(candidate, manifest, justification_id)
    created = _created_ids(manifest, justification_id)
    graph = read_pcb_graph(candidate)
    if graph["source"]["sha256"] != manifest["candidate_board"]["sha256"]:
        raise ValueError("candidate changed while listing manual copper")
    objects = [{"type": kind[:-1], **item, "locked": bool(item.get("locked"))}
               for kind in _COPPER_KINDS for item in graph["objects"][kind]
               if item["kicad_uuid"] in created]
    return {**{k: document[k] for k in ("justification_id", "intent", "nets", "region_mm")},
            "evidence": evidence_ids(document["evidence"]), "objects": objects,
            "missing_object_ids": sorted(created - {item["kicad_uuid"] for item in objects})}


def manual_copper_spans(board: Path, graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Every recorded justification of ``board``'s project with the copper of it on ``board``.

    ``objects_on_board`` lists the hand-drawn tracks, arcs and vias (KiCad UUIDs) the record's
    workspace patches created that ``board`` still carries; ``null`` when that workspace is gone,
    so the spans cannot be told.  A record with no copper on the board is left out.
    """
    directory = store_dir(board)
    if not directory.is_dir():
        return []
    present = _copper_ids(graph)
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob(f"{_PREFIX}*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("schema_version") == "pcb_manual_copper_justification.v1":
            continue  # Published historical records are not v2 review inputs.
        if document.get("schema_version") != JUSTIFICATION_SCHEMA:
            raise ValueError(f"{path} is not a {JUSTIFICATION_SCHEMA} record")
        manifest_path = Path(document["workspace"]["path"]) / "workspace.json"
        objects: list[str] | None = None
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            created = _created_ids(manifest, document["justification_id"])
            objects = sorted(created & present)
            if not objects:
                continue
        rows.append({"justification_id": document["justification_id"], "path": str(path),
                     "sha256": file_sha256(path), "objects_on_board": objects,
                     "evidence": evidence_ids(document["evidence"]),
                     **{key: document[key] for key in (
                         "intent", "nets", "region_mm", "reason",
                         "judgement", "geometry_facts", "render")}})
    return rows


__all__ = ["JUSTIFICATION_SCHEMA", "LadderStep", "ManualCopperIntent", "ManualCopperLadder",
           "apply_workspace_patch", "list_manual_copper", "load_justification", "manual_copper_spans",
           "prepare_hand_patch", "record_justification", "store_dir"]
