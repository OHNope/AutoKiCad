"""Fixed projections of the shared envelopes onto the wire; no acceptance is recomputed here."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from ..app.recovery import recovery_for
from ..core.errors import KicadAutoError
from ..core.outcome import ApplyOutcome, ValidationReport
from ..core.read_artifacts import persist_read_artifact
from ..pcb.pcb_check_report import compact_check_report
from ..pcb.response_profiles import persist_json_artifact, placement_gate_response


def error_envelope(exc: KicadAutoError) -> dict[str, Any]:
    """The one error shape every tool, the dispatch gate and the CLI return."""
    envelope: dict[str, Any] = {"success": False, "error_code": exc.code, "message": exc.message}
    if exc.reason:
        envelope["reason"] = exc.reason
    recovery = recovery_for(exc)
    if recovery is not None:
        envelope["recovery_action"] = recovery.model_dump(exclude_defaults=True)
    return envelope


def validation_summary(report: ValidationReport) -> dict[str, Any]:
    """A report as the wire carries it: the derived verdict and one compact line per check."""
    entries = {}
    for name, entry in report.entries.items():
        line: dict[str, Any] = {"requirement": entry.requirement, "status": entry.status}
        if entry.reason_code:
            line["reason_code"] = entry.reason_code
        if entry.evidence is not None and entry.evidence.counts:
            line["counts"] = entry.evidence.counts
        entries[name] = line
    return {"policy_id": report.policy_id, "verdict": report.verdict, "checks": entries}


#: An apply's response: the bounded summary, or that plus the complete outcome.
ApplyResponseProfile = Literal["compact", "full"]

#: How many remaining items and per-operation results a compact apply response inlines.
APPLY_INLINE_LIMIT = 20


def apply_response(outcome: ApplyOutcome, response_profile: str = "compact", *,
                   artifact_root: Path) -> dict[str, Any]:
    """An apply as the wire carries it.

    ``previewed``, ``committed`` and ``no_change`` are ``success: true``; ``rejected`` and
    ``not_applicable`` are the error envelope with the outcome's summary beside it, so the
    dispatch returns them as ``isError``.  ``full`` adds the complete outcome.
    """
    body: dict[str, Any] = {
        "operation": outcome.operation, "operation_id": outcome.operation_id,
        "status": outcome.status, "applied": outcome.status == "committed",
        "complete": outcome.complete,
    }
    if outcome.plan is not None:
        body["plan_id"] = outcome.plan.plan_id
    if outcome.validation.entries:
        body["validation"] = validation_summary(outcome.validation)
    written = {item.name: {"before": item.before, "after": item.after}
               for item in outcome.effects.written if item.before != item.after}
    if written or outcome.effects.operations:
        body["effects"] = {"operations": outcome.effects.operations, "written": written}
    if outcome.remaining:
        body["remaining_count"] = len(outcome.remaining)
        body["remaining"] = outcome.remaining[:APPLY_INLINE_LIMIT]
    if outcome.receipt is not None:
        body["receipt"] = outcome.receipt.artifact_id
    if outcome.failure_evidence is not None:
        body["failure_evidence"] = outcome.failure_evidence.artifact_id
    detail = {key: value for key, value in outcome.detail.items() if key != "operation_results"}
    if response_profile != "full" and outcome.operation == "apply_pcb_workspace_patch" and "checks" in detail:
        detail["checks"] = compact_check_report(detail["checks"])
    if detail:
        body["detail"] = (detail if response_profile == "full"
                          else compact_checks(detail, keep_failure_detail=outcome.rejection is not None))
    if response_profile != "full" and outcome.detail:
        if outcome.receipt is not None and outcome.receipt.schema_version == "patch_receipt.v3":
            body["detail_artifact"] = outcome.receipt.artifact_id
        else:
            ref = persist_json_artifact(artifact_root, "apply-detail", {
                "schema_version": "pcb_apply_detail.v1", "detail": outcome.detail})
            body["detail_artifact"] = ref["artifact_id"]
    if response_profile == "full":
        body["outcome"] = outcome.model_dump(mode="json")
    return _with_rejection(outcome, body)


# --- schematic writes ---------------------------------------------------------------------------

_FAILURE_DETAIL_KEYS = {"findings", "violations", "failed", "collisions", "out_of_bounds",
                        "blocked_items", "conflicts"}
#: Bounded finding previews and project lock filenames carry actionable evidence by value.
_VERBATIM_LIST_KEYS = {"new_violations", "new_findings", "new_hard_findings",
                       "kicad_open_lock_files"}


def _check_scalars(value: Any) -> dict[str, Any]:
    return {key: item for key, item in value.items()
            if isinstance(item, (str, int, float, bool))} if isinstance(value, dict) else {}


def compact_checks(checks: dict[str, Any], keep_failure_detail: bool = False) -> dict[str, Any]:
    """Project write verification evidence down to scalars and per-list counts.

    A batch receipt repeats its placements once per evidence section (plan, layout check, batch
    report).  All of it is reproduced verbatim in the response artifact, so the model-visible
    envelope keeps only what a gate decision needs: outcomes, and how many objects each list held.
    """
    def project(value: Any, depth: int) -> Any:
        if not isinstance(value, dict):
            return value if isinstance(value, (str, int, float, bool)) or value is None else None
        if depth >= 3:
            return {"key_count": len(value)}
        projected: dict[str, Any] = {}
        for name, item in value.items():
            if isinstance(item, list):
                # A section that already reports the true total of a bounded list keeps it.
                projected.setdefault(f"{name}_count", len(item))
                if name in _VERBATIM_LIST_KEYS:
                    projected[name] = item
                elif keep_failure_detail and name in _FAILURE_DETAIL_KEYS and item:
                    projected[name] = [_check_scalars(entry) for entry in item[:3]]
            elif isinstance(item, dict):
                if depth == 0 and name == "placement_validation" and "gate" in item:
                    projected[name] = placement_gate_response(item)
                elif depth == 2 and name == "custom_rules" and "status" in item:
                    projected[name] = {"status": item["status"]}
                else:
                    projected[name] = project(item, depth + 1)
            elif isinstance(item, (str, int, float, bool)) or item is None:
                projected[name] = item
        return projected

    return project(checks, 0)


#: The detail keys every schematic write carries; anything else is the tool's own result.
_WRITE_DETAIL_KEYS = frozenset({"operations", "changed_refs", "checks", "topology", "snapshot"})


def _write_body(outcome: ApplyOutcome, artifact: dict[str, str]) -> dict[str, Any]:
    detail = outcome.detail
    written = outcome.effects.written[0] if outcome.effects.written else None
    snapshot = {**detail.get("snapshot", {}),
                "artifact_id": artifact["artifact_id"], "response_hash": artifact["response_hash"]}
    body: dict[str, Any] = {
        "operation_id": outcome.operation_id, "status": outcome.status,
        "applied": outcome.status == "committed",
        "changed": outcome.status in {"committed", "previewed"} and written is not None
        and written.before != written.after,
        "snapshot": snapshot,
    }
    if outcome.validation.entries:
        body["validation"] = validation_summary(outcome.validation)
    if "topology" in detail:
        body["topology"] = detail["topology"]
    return body


def _with_rejection(outcome: ApplyOutcome, body: dict[str, Any]) -> dict[str, Any]:
    if outcome.rejection is None:
        return {"success": True, **body}
    rejection = outcome.rejection
    error = KicadAutoError(rejection.error_code, rejection.message,
                           **({"check": rejection.check} if rejection.check else {}),
                           **rejection.reason)
    return {**error_envelope(error), **body}


def write_response(outcome: ApplyOutcome, path: Path, kind: str,
                   response_profile: str = "compact", *,
                   plan_id: str | None = None) -> dict[str, Any]:
    """A schematic write bounded to its gate evidence; the complete outcome stays on disk.

    ``compact`` keeps the verdicts, the topology and counts; ``summary`` adds a bounded slice of
    the changed refs; ``full`` adds the complete outcome.
    """
    if response_profile not in {"compact", "summary", "full"}:
        raise ValueError("response_profile must be compact, summary or full")
    artifact = persist_read_artifact(kind, outcome.model_dump(mode="json"), str(path))
    detail = outcome.detail
    body = _write_body(outcome, artifact)
    body.update({"response_profile": response_profile,
                 "counts": {"operations": len(detail.get("operations", [])),
                            "changed_refs": len(detail.get("changed_refs", [])),
                            "blocked_items": len(detail.get("blocked_items", []))},
                 "checks": compact_checks(detail.get("checks", {}),
                                                 keep_failure_detail=outcome.rejection is not None)})
    for key, value in detail.items():
        if key in _WRITE_DETAIL_KEYS or (key == "batch_layout_report" and response_profile != "full"):
            continue
        body[key] = value[:20] if key == "blocked_items" else value
    if response_profile == "summary":
        body["changed_refs"] = detail.get("changed_refs", [])[:20]
    if response_profile == "full":
        body["outcome"] = outcome.model_dump(mode="json")
    if plan_id:
        body["plan_id"] = plan_id
    return _with_rejection(outcome, body)


def compact_batch_result(outcome: ApplyOutcome, path: Path, kind: str, *,
                         requested_count: int, selected_count: int = 0,
                         selected_placements: list[dict[str, Any]] | None = None,
                         plan_id: str | None = None, max_returned: int = 20) -> dict[str, Any]:
    """A batch write: verdicts, counts and the selected placements' semantic anchors only.

    Batch planning holds every rejected candidate, wire and object UUID; that stays in the
    artifact, never in the default model context.
    """
    if isinstance(max_returned, bool) or not 0 <= max_returned <= 100:
        raise ValueError("max_returned must be an integer from 0 to 100")
    artifact = persist_read_artifact(kind, outcome.model_dump(mode="json"), str(path))
    body = _write_body(outcome, artifact)
    if selected_placements is not None:
        # Coordinates stay in the artifact; the preview carries the anchors a caller accepts or
        # rejects the deterministic plan by.
        semantic = [{key: value for key, value in placement.items()
                     if key not in {"position", "positions", "start", "end", "bbox", "angle",
                                    "stub"}}
                    for placement in selected_placements]
        body["snapshot"]["selected_placements"] = semantic[:max_returned]
        body["snapshot"]["selected_placements_truncated"] = len(semantic) > max_returned
    body["counts"] = {"requested": requested_count, "selected": selected_count,
                      "blocked": len(outcome.detail.get("blocked_items", []))}
    if plan_id:
        # Applying by plan reference keeps a validated batch from being sent twice.
        body["plan_id"] = plan_id
    return _with_rejection(outcome, body)
