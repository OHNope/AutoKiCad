"""The sch-review gate a schematic must pass before PCB generation, and the hash-bound override
that admits a review whose only blockers come from the semantic design-intent preflight scope."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.fileio import write_json_atomic
from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import SHA256_PATTERN, file_sha256
from ..sch.review import collect_review_evidence, erc_violation_fingerprint
from ..sch.design_rule_report import blocking_items, design_rule_report, design_rule_summary
from ..sch.field_reads import CONSUMERS, consumer_freshness
from ..sch.rule_circuit import circuit_of
from ..sch.schematic_projection import (
    PROJECTION_FILE, PROJECTION_SCHEMA, diff_schematic_projections, schematic_projection,
)


SCH_REVIEW_SCHEMA = "sch_review.v1"


SCH_REVIEW_GATE_OVERRIDE_SCHEMA = "sch_review_gate_override.v3"
SEMANTIC_CHECK_ID = "semantic.design_intent"
_SEMANTIC_GAP_REASONS = {f"required checks failed: {SEMANTIC_CHECK_ID}",
                         f"required checks declined by user: {SEMANTIC_CHECK_ID}"}
_PERMITTED_GATE_REASONS = {"blocking review items remain", *_SEMANTIC_GAP_REASONS}


def _recheck_failures(schematic: Path, document: dict[str, Any], keep_waivers: bool,
                      include_roundtrip: bool) -> dict[str, Any]:
    """Re-run deterministic checks on the current schematic, preserving eligible ERC waivers.

    ERC violations the review waived stay waived only while they are the same violation on the
    same unchanged objects; anything else fails as it would in a fresh review.
    """
    evidence = collect_review_evidence(schematic, include_raw_netlist=False,
                                       include_roundtrip=include_roundtrip)
    waived = {item.get("violation_fingerprint") for item in document.get("review_items") or []
              if isinstance(item, dict) and item.get("category") == "erc"
              and keep_waivers and item.get("covered_by_waiver_id")}
    failures = {
        "erc": sorted({str(item.get("erc_code")) for item in evidence["mapped_erc"]["violations"]
                       if erc_violation_fingerprint(item) not in waived}),
        "static": sorted({str(item.get("code"))
                          for item in evidence["static_checks"].get("findings", [])
                          if item.get("blocking", True)}),
        "presentation": sorted({str(item.get("code"))
                                for item in evidence["presentation_lint"].get("findings", [])
                                if item.get("blocking")}),
        "unsupported_features": sorted(str(item) for item in
                                       evidence["graph"].get("unsupported_features") or []),
    }
    if include_roundtrip:
        stages = evidence["roundtrip"]["stages"]
        failures["roundtrip"] = [name for name in ("graph", "netlist", "erc") if not stages[name]["success"]]
    return {key: value for key, value in failures.items() if value}


def review_schematic_equivalence(schematic: Path, review: Path,
                                 document: dict[str, Any]) -> dict[str, Any]:
    """Decide whether a review still speaks for the schematic on disk.

    Identical bytes need nothing more. Otherwise the review's recorded projection is diffed
    against the schematic: a change to connectivity, net naming or parts blocks and names what
    changed. A presentation-only change keeps the review's conclusions about the circuit (design
    intent, MPN evidence, footprint contracts), and the deterministic checks that presentation can
    break are re-run here rather than trusted. So does adding parts that join no net, such as
    pinless mounting holes (``mechanical_additions``): the reviewed circuit is unchanged, and the
    re-run checks cover the new symbols.
    """
    gate = document.get("gate_result") or {}
    hashes = gate.get("input_hashes") or {}
    reviewed = hashes.get("schematic")
    if not isinstance(reviewed, str) or not SHA256_PATTERN.fullmatch(reviewed):
        return {"ok": False, "basis": "none",
                "reason": "sch_review does not record a valid schematic SHA-256"}
    current = schematic_snapshot_sha256(schematic)
    result: dict[str, Any] = {"reviewed_schematic_sha256": reviewed,
                              "current_schematic_sha256": current}
    recorded = hashes.get("schematic_projection")
    if reviewed == current and not recorded:
        return {**result, "ok": True, "basis": "exact"}
    artifact = review.parent / PROJECTION_FILE
    if not recorded or not artifact.is_file() or file_sha256(artifact) != recorded:
        return {**result, "ok": False, "basis": "none",
                "reason": "sch review covers a different schematic revision and records no "
                          "projection to compare it with"}
    before = json.loads(artifact.read_text(encoding="utf-8"))
    if before.get("schema_version") != PROJECTION_SCHEMA:
        return {**result, "ok": False, "basis": "none",
                "reason": f"unsupported schematic projection schema: {before.get('schema_version')}"}
    if reviewed == current:
        return {**result, "ok": True, "basis": "exact"}
    try:
        after = schematic_projection(schematic)
    except Exception as exc:  # noqa: BLE001 - an unexportable schematic cannot be shown equivalent
        return {**result, "ok": False, "basis": "none",
                "reason": f"the current schematic cannot be projected: {exc}"}
    diff = diff_schematic_projections(before, after, "semantic.design_intent")
    result["changed_fields"] = diff["by_class"]
    mechanical = diff.get("mechanical_additions")
    revisions = diff.get("mechanical_revisions")
    if not diff["fresh"] and mechanical is None and not revisions:
        return {**result, "ok": False, "basis": "field_projection",
                "reason": "the circuit changed since review: "
                          + ", ".join(layer for layer in diff["changed_layers"]
                                      if layer != "presentation"),
                "diff": diff}
    basis = "field_projection" if mechanical is None else "mechanical_additions"
    extra = {} if mechanical is None else {"mechanical_additions": mechanical["references"]}
    if revisions:
        basis, extra = "mechanical_revisions", {"mechanical_revisions": revisions}
    fields_changed = "parts" in diff["changed_layers"]
    failures = {}
    recheck = (mechanical is not None or revisions or "presentation" in diff["changed_layers"]
               or any(not consumer_freshness(before, after, name)["fresh"]
                      for name, spec in CONSUMERS.items()
                      if spec.kind == "deterministic" and not name.startswith("pcb_review.")))
    if recheck:
        keep_waivers = consumer_freshness(before, after, "erc.gate_resolved")["fresh"]
        failures = _recheck_failures(schematic, document, keep_waivers, include_roundtrip=fields_changed)
    if failures:
        return {**result, **extra, "ok": False, "basis": basis,
                "reason": "deterministic review checks failed on the changed schematic",
                "recheck_failures": failures, "presentation": diff.get("presentation", {})}
    return {**result, **extra, "ok": True, "basis": basis,
            "electrical_fingerprint": after["fingerprints"]["electrical"],
            "presentation": diff.get("presentation", {})}


def _current_design_rules(schematic: Path, review: Path, document: dict[str, Any]) -> dict[str, Any]:
    """Judge the schematic by today's design rules and answers, whatever the review saw.

    A rule added or an answer that lapsed since the review blocks only through a ``must``
    violation or an unanswered question; an item the program cannot judge and the review did not
    settle is listed.  The review's own projection is reused when it is of these bytes.
    """
    hashes = document["gate_result"]["input_hashes"]
    recorded = review.parent / PROJECTION_FILE
    if (hashes.get("schematic") == schematic_snapshot_sha256(schematic) and recorded.is_file()
            and hashes.get("schematic_projection") == file_sha256(recorded)):
        projection = json.loads(recorded.read_text(encoding="utf-8"))
    else:
        try:
            projection = schematic_projection(schematic)
        except Exception as exc:  # noqa: BLE001 - rules cannot be judged on an unexportable schematic
            return {"ok": False, "reason": f"the current schematic cannot be projected: {exc}"}
    try:
        report = design_rule_report(circuit_of(projection), schematic.parent)
    except ValueError as exc:
        return {"ok": False, "reason": str(exc)}
    summary = design_rule_summary(report)
    blocking = blocking_items(report)
    if blocking:
        return {"ok": False, "summary": summary, "blocking_items": blocking,
                "reason": "design rules block the schematic: " + ", ".join(blocking)
                          + "; review it again to see each item"}
    reviewed = tuple(str(item.get("review_id")) for item in document.get("review_items") or [])
    return {"ok": True, "summary": summary,
            "unreviewed_items": [
                item["item_id"] for item in report["open_items"]
                if not any(name.startswith(f"sch.semantic.{item['item_id']}.") for name in reviewed)]}


def _load_review(review: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    path = review.expanduser().resolve()
    if not path.is_file():
        return None, {"ok": False, "reason": "sch_review manifest does not exist", "path": str(path)}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, {"ok": False, "reason": f"sch_review manifest is unreadable: {exc}",
                      "path": str(path)}
    if not isinstance(document, dict) or document.get("schema_version") != SCH_REVIEW_SCHEMA:
        return None, {"ok": False, "path": str(path),
                      "reason": "unsupported sch_review schema_version: "
                                f"{document.get('schema_version') if isinstance(document, dict) else None}"}
    return document, None


def _sch_review_override_eligibility(schematic: Path, review: Path,
                                     equivalence: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return whether a failed review's only blockers come from the semantic preflight scope.

    Eligible gaps are a failed, partial or unknown semantic worker result and a user decline
    recorded by ``sch-review --stage decline-preflight``. ERC, static, library, grid, netlist and
    round-trip failures, semantic findings with a verdict and open confirmations stay ineligible.
    """
    path = review.expanduser().resolve()
    document, problem = _load_review(path)
    if document is None:
        return problem or {}
    gate = document.get("gate_result") or {}
    if equivalence is None:
        equivalence = review_schematic_equivalence(schematic, path, document)
    if not equivalence["ok"]:
        return {"ok": False, "reason": equivalence["reason"], "path": str(path),
                "equivalence": equivalence}
    reviewed_hash = equivalence["reviewed_schematic_sha256"]
    project = document.get("project") or {}
    project_schematic = project.get("schematic_path")
    if project_schematic and Path(str(project_schematic)).expanduser().resolve() != schematic.resolve():
        return {"ok": False, "reason": "sch_review names a different schematic path",
                "path": str(path)}
    if (gate.get("status") != "fail" or gate.get("sch2pcb_allowed") is not False or
            gate.get("required_check_coverage") != 1.0):
        return {"ok": False, "reason": "review is not a complete, failed sch2pcb gate",
                "path": str(path)}
    gate_reasons = set(gate.get("reasons") or [])
    if not gate_reasons & _SEMANTIC_GAP_REASONS or not gate_reasons <= _PERMITTED_GATE_REASONS:
        return {"ok": False, "reason": "review gate has failure reasons outside the semantic preflight scope",
                "path": str(path), "gate_reasons": sorted(str(item) for item in gate_reasons)}

    checks = document.get("check_results")
    if not isinstance(checks, list) or not checks or any(not isinstance(item, dict) for item in checks):
        return {"ok": False, "reason": "sch_review has no structured check_results",
                "path": str(path)}
    failed_checks = [item for item in checks if item.get("status") != "pass"]
    if (len(failed_checks) != 1 or failed_checks[0].get("check_id") != SEMANTIC_CHECK_ID or
            (failed_checks[0].get("status"), failed_checks[0].get("provider")) not in {
                ("fail", "isolated_semantic_agent"), ("declined", "user_decision")}):
        return {"ok": False, "reason": "review has failures outside the semantic design-intent check",
                "path": str(path),
                "failed_check_ids": [item.get("check_id") for item in failed_checks]}

    # Each semantic preflight entry must be a gap (no verdict) for this schematic: a failed,
    # partial or unknown worker result, or a recorded user decline. A result that reached a
    # verdict carries real findings and is never overridable.
    preflight_results = document.get("preflight_results")
    declines = document.get("preflight_declines") or []
    if not isinstance(preflight_results, list) or not isinstance(declines, list):
        return {"ok": False, "reason": "sch_review has no structured preflight_results",
                "path": str(path)}
    gaps: list[dict[str, str]] = []
    gap_item_ids: set[str] = set()
    for item in preflight_results:
        if not isinstance(item, dict) or item.get("scope_kind") != "semantic_review":
            continue
        result_id = str(item.get("result_id") or "")
        if item.get("assessment") != "unknown" or item.get("snapshot_sha256") != reviewed_hash:
            return {"ok": False, "reason": "semantic preflight result reached a verdict or covers "
                                           "another schematic", "path": str(path),
                    "result_id": result_id, "assessment": item.get("assessment")}
        status = item.get("worker_status")
        gaps.append({"id": result_id, "kind": ("result_unknown" if status == "complete" else
                                               "worker_partial" if status == "partial" else
                                               "worker_failed")})
        gap_item_ids |= {f"sch.preflight.worker_failed.{result_id}",
                         f"sch.preflight.preflight_unknown.{result_id}"}
    for item in declines:
        if not isinstance(item, dict) or item.get("scope_kind") != "semantic_review":
            return {"ok": False, "reason": "review declines a scope other than semantic_review",
                    "path": str(path)}
        decline_id = str(item.get("decline_id") or "")
        if item.get("snapshot_sha256") != reviewed_hash or not str(
                item.get("user_statement") or "").strip():
            return {"ok": False, "reason": "semantic review decline is not bound to this schematic",
                    "path": str(path), "decline_id": decline_id}
        gaps.append({"id": decline_id, "kind": "user_declined"})
        gap_item_ids.add(f"sch.preflight.user_declined.{decline_id}")
    declined = any(gap["kind"] == "user_declined" for gap in gaps)
    if not gaps or declined != (failed_checks[0].get("status") == "declined"):
        return {"ok": False, "reason": "semantic.design_intent has no matching preflight gap",
                "path": str(path)}

    review_items = document.get("review_items")
    if not isinstance(review_items, list) or any(not isinstance(item, dict) for item in review_items):
        return {"ok": False, "reason": "sch_review has malformed review_items", "path": str(path)}
    blockers = [item for item in review_items
                if item.get("blocking_level") in {"blocks_generation", "blocks_sch2pcb",
                                                  "blocks_release"}]
    outside = [str(item.get("review_id")) for item in blockers
               if item.get("blocking_level") != "blocks_sch2pcb" or
               item.get("review_id") not in gap_item_ids]
    if not blockers or outside:
        return {"ok": False, "reason": "review has blockers outside the semantic preflight scope",
                "path": str(path), "blocking_review_item_count": len(blockers),
                "outside_review_item_ids": sorted(outside)}
    if not isinstance(project.get("review_id"), str) or not project["review_id"].strip():
        return {"ok": False, "reason": "sch_review has no stable review_id", "path": str(path)}
    if document.get("open_confirmations") not in ([], None):
        return {"ok": False, "reason": "review contains open user confirmations", "path": str(path)}
    return {"ok": True, "path": str(path), "sha256": file_sha256(path),
            "review_id": project.get("review_id"),
            "schematic_sha256": equivalence["current_schematic_sha256"],
            "reviewed_schematic_sha256": reviewed_hash,
            "equivalence_basis": equivalence["basis"],
            "overridden_check_id": SEMANTIC_CHECK_ID,
            "semantic_gaps": sorted(gaps, key=lambda gap: gap["id"]),
            "reason_code": ("semantic_review_declined_by_user" if declined
                            else "semantic_preflight_result_incomplete"),
            "blocking_review_item_ids": sorted(str(item.get("review_id")) for item in blockers)}


def create_sch_review_gate_override(schematic: Path, review: Path,
                                    expected_schematic_sha256: str,
                                    expected_sch_review_sha256: str,
                                    reason: str) -> dict[str, Any]:
    """Record the user's confirmation that the semantic design-intent gap may be skipped.

    ``reason`` is the user's instruction, recorded verbatim.
    """
    schematic = schematic.expanduser().resolve()
    review = review.expanduser().resolve()
    if not reason.strip():
        raise ValueError("reason must record the user's verbatim instruction")
    eligibility = _sch_review_override_eligibility(schematic, review)
    if not eligibility.get("ok"):
        return {"success": False, "status": "blocked", "stage": "sch_review_gate_override",
                "eligibility": eligibility}
    actual_schematic_hash = schematic_snapshot_sha256(schematic)
    actual_review_hash = file_sha256(review)
    if expected_schematic_sha256 != actual_schematic_hash:
        raise ValueError("expected_schematic_sha256 does not match the current schematic")
    if expected_sch_review_sha256 != actual_review_hash:
        raise ValueError("expected_sch_review_sha256 does not match the selected sch_review")
    override_id = f"sch-review-gate-override-{uuid.uuid4().hex}"
    target_dir = schematic.parent / ".kicad-auto" / "confirmations" / "sch-review-gate-overrides"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{override_id}.json"
    document = {
        "schema_version": SCH_REVIEW_GATE_OVERRIDE_SCHEMA,
        "override_id": override_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "authority": {"kind": "explicit_user_instruction"},
        "reason": reason,
        "inputs": {"schematic_path": str(schematic),
                   "schematic_sha256": actual_schematic_hash,
                   "sch_review_path": str(review),
                   "sch_review_sha256": actual_review_hash,
                   "reviewed_schematic_sha256": eligibility["reviewed_schematic_sha256"],
                   "equivalence_basis": eligibility["equivalence_basis"],
                   "review_id": eligibility.get("review_id")},
        "scope": {"kind": "sch2pcb_gate_override",
                  "check_id": eligibility["overridden_check_id"],
                  "semantic_gaps": eligibility["semantic_gaps"],
                  "blocking_review_item_ids": eligibility["blocking_review_item_ids"],
                  "reason_code": eligibility["reason_code"]},
    }
    write_json_atomic(target, document)
    return {"success": True, "status": "confirmed_override_recorded",
            "override_id": override_id, "path": str(target), "sha256": file_sha256(target),
            "schema_version": SCH_REVIEW_GATE_OVERRIDE_SCHEMA, "scope": document["scope"],
            "inputs": document["inputs"]}


def _inspect_sch_review_gate_override(schematic: Path, review: Path,
                                      review_gate: dict[str, Any], override: Path,
                                      eligibility: dict[str, Any]) -> dict[str, Any]:
    path = override.expanduser().resolve()
    if not path.is_file():
        return {"ok": False, "reason": "sch_review gate override does not exist", "path": str(path)}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "reason": f"sch_review gate override is unreadable: {exc}",
                "path": str(path)}
    if not isinstance(document, dict):
        return {"ok": False, "reason": "sch_review gate override must be an object", "path": str(path)}
    inputs = document.get("inputs") or {}
    scope = document.get("scope") or {}
    if not isinstance(inputs, dict) or not isinstance(scope, dict):
        return {"ok": False, "reason": "sch_review gate override inputs/scope are malformed",
                "path": str(path)}
    if document.get("schema_version") != SCH_REVIEW_GATE_OVERRIDE_SCHEMA:
        return {"ok": False, "reason": "unsupported sch_review gate override schema", "path": str(path)}
    if inputs.get("schematic_path") != str(schematic.expanduser().resolve()):
        return {"ok": False, "reason": "override is bound to a different schematic path", "path": str(path)}
    if inputs.get("sch_review_path") != str(review.expanduser().resolve()):
        return {"ok": False, "reason": "override is bound to a different sch_review path", "path": str(path)}
    if inputs.get("schematic_sha256") != schematic_snapshot_sha256(schematic):
        return {"ok": False, "reason": "override is bound to a different schematic", "path": str(path)}
    if inputs.get("sch_review_sha256") != review_gate.get("sha256"):
        return {"ok": False, "reason": "override is bound to a different sch_review", "path": str(path)}
    if not eligibility.get("ok"):
        return {"ok": False, "reason": "current sch_review is outside the permitted override scope",
                "path": str(path), "eligibility": eligibility}
    if (inputs.get("review_id") != review_gate.get("review_id") or
            inputs.get("reviewed_schematic_sha256") != eligibility.get("reviewed_schematic_sha256") or
            scope.get("check_id") != SEMANTIC_CHECK_ID or
            scope.get("semantic_gaps") != eligibility.get("semantic_gaps") or
            scope.get("blocking_review_item_ids") != eligibility.get("blocking_review_item_ids") or
            scope.get("reason_code") != eligibility.get("reason_code") or
            not isinstance(document.get("authority"), dict) or
            document["authority"].get("kind") != "explicit_user_instruction" or
            not str(document.get("reason", "")).strip()):
        return {"ok": False, "reason": "override scope or authority is invalid", "path": str(path)}
    return {"ok": True, "path": str(path), "sha256": file_sha256(path),
            "override_id": document.get("override_id"), "scope": scope,
            "reviewed_schematic_sha256": eligibility.get("reviewed_schematic_sha256")}


def inspect_sch_review_gate(schematic: Path, review: Path,
                            gate_override: Path | None = None) -> dict[str, Any]:
    """Check a published schematic review actually cleared this schematic for sch2pcb.

    The adapter contract requires a passing, fresh review before the manual schematic-to-board
    update. Fresh means the same bytes, or a schematic that differs only in presentation and still
    passes every deterministic check (see ``review_schematic_equivalence``).
    """
    path = review.expanduser().resolve()
    document, problem = _load_review(path)
    if document is None:
        return problem or {}
    gate = document.get("gate_result") or {}
    equivalence = review_schematic_equivalence(schematic, path, document)
    result = {
        "ok": False, "path": str(path), "sha256": file_sha256(path),
        "review_id": (document.get("project") or {}).get("review_id"),
        "status": gate.get("status"), "sch2pcb_allowed": gate.get("sch2pcb_allowed"),
        "required_check_coverage": gate.get("required_check_coverage"),
        "reviewed_schematic_sha256": equivalence.get("reviewed_schematic_sha256"),
        "current_schematic_sha256": equivalence.get("current_schematic_sha256"),
        "equivalence": equivalence,
    }
    if not equivalence["ok"]:
        return {**result, "reason": equivalence["reason"]}
    rules = _current_design_rules(schematic, path, document)
    result["schematic_design_rules"] = rules
    if not rules["ok"]:
        return {**result, "reason": rules["reason"]}
    if gate.get("status") != "pass" or gate.get("sch2pcb_allowed") is not True:
        if gate_override is not None:
            eligibility = _sch_review_override_eligibility(schematic, path, equivalence)
            override = _inspect_sch_review_gate_override(schematic, path, result, gate_override,
                                                         eligibility)
            if eligibility.get("ok") and override.get("ok"):
                return {**result, "ok": True,
                        "reason": "explicit user override for the semantic design-intent "
                                  f"review gap ({eligibility['reason_code']})",
                        "override": override}
            return {**result, "reason": "sch review has not granted sch2pcb_allowed",
                    "override_eligibility": eligibility, "override_validation": override}
        return {**result, "reason": "sch review has not granted sch2pcb_allowed"}
    if gate.get("required_check_coverage") != 1.0:
        return {**result, "reason": "sch review required-check coverage is not complete"}
    return {**result, "ok": True, "reason": None}
