"""Public, machine-readable contract helpers for the generation bundle CLI."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import workflow_state_path, file_sha256 as _sha256  # noqa: E402


SCHEMA_DIR = Path(__file__).resolve().parents[1] / "references" / "schemas"
SPECIFIC_SCHEMAS = {
    "handoff_manifest": "sch_generation_handoff.v1.schema.json",
    "generation_report": "sch_generation_report.v1.schema.json",
    "footprint_assignment": "footprint_assignment.v1.schema.json",
    "placement_analysis_evidence": "placement_analysis_evidence.v1.schema.json",
    "project_spec": "project_spec.v1.schema.json",
    "topology_spec": "topology_spec.v1.schema.json",
}


def load_schema(artifact: str, artifact_versions: dict[str, str]) -> dict:
    """Return the public JSON Schema for a generation artifact."""
    if artifact == "handoff_manifest":
        return json.loads(
            (SCHEMA_DIR / SPECIFIC_SCHEMAS[artifact]).read_text(encoding="utf-8")
        )
    if artifact not in artifact_versions:
        supported = ", ".join(["handoff_manifest", *sorted(artifact_versions)])
        raise ValueError(f"unknown artifact {artifact!r}; supported artifacts: {supported}")
    specific = SPECIFIC_SCHEMAS.get(artifact)
    if specific:
        return json.loads((SCHEMA_DIR / specific).read_text(encoding="utf-8"))
    schema = json.loads(
        (SCHEMA_DIR / "generation_artifact.v1.schema.json").read_text(encoding="utf-8")
    )
    schema = copy.deepcopy(schema)
    schema["$id"] = f"{artifact}.v1"
    schema["title"] = f"{artifact}.json"
    schema["properties"]["schema_version"] = {"const": artifact_versions[artifact]}
    return schema


def public_contract(artifact_versions: dict[str, str], checks: tuple[str, ...]) -> dict:
    """Describe command effects, state transitions, schemas, and exit statuses."""
    return {
        "schema_version": "sch_generation_bundle_contract.v1",
        "cli": "bundle.py",
        "compatibility": {
            "migration_policy": (
                "No implicit schema migration. Unsupported schema_version values are rejected."
            ),
            "normalization_policy": (
                "finalize imports semantic compatibility views into generation-owned artifacts; "
                "it does not rewrite the source semantic handoff."
            ),
        },
        "commands": {
            "schema": {
                "mutates": [],
                "result": "Prints one JSON Schema selected by --artifact.",
                "inputs": {"artifact": "One name from artifacts."},
            },
            "validate-artifact": {
                "mutates": [],
                "result": (
                    "Validates staging artifacts against the schemas `schema` prints (bundled "
                    "$refs only, no network), checks generation_id against the staging name, and "
                    "applies the phase gate's footprint_assignment content rules. Cross-artifact "
                    "closure stays with explain/attach-semantic/finalize."
                ),
                "inputs": {
                    "staging": "Generation staging directory.",
                    "artifact": (
                        "Repeatable artifact kind, including connectivity_contract; default is "
                        "every known artifact present at the staging root."
                    ),
                    "path": "Optional file outside the staging root; requires exactly one artifact.",
                },
                "exit_status": {
                    "0": "every validated artifact passed",
                    "2": "JSON errors per artifact (JSON Pointer + message), or a requested file is missing",
                },
            },
            "contract": {
                "mutates": [],
                "result": "Prints this machine-readable CLI contract.",
                "inputs": {},
            },
            "report": {
                "mutates": [
                    "regenerates generation_report.json",
                    "regenerates generation_report.md",
                    "copies requested datasheet page images into report-assets/",
                ],
                "result": (
                    "Compiles a JSON technical report and a Markdown technical report from the "
                    "persisted generation artifacts. Source URLs, page locators, PDF hashes, "
                    "cache provenance, and unresolved evidence gaps are retained."
                ),
                "inputs": {
                    "staging": "Existing generation staging directory.",
                    "state": "Optional draft/candidate_ready/partial/blocked/failed state.",
                    "no_assets": "Optional flag to skip PDF page-image materialization.",
                },
                "authority": (
                    "The report is a projection; handoff manifest, schematic, source artifacts, "
                    "and verification receipts remain authoritative."
                ),
            },
            "explain": {
                "mutates": [],
                "result": (
                    "Evaluates the selected state and returns structured gaps, source receipts, "
                    "artifact origin fields (authoritative_path/staging_copy_path), "
                    "and suggested actions. It does not create a schematic snapshot."
                ),
                "gap_fields": [
                    "gap_id", "code", "message", "source_receipts", "suggested_action",
                    "artifact_kind", "authoritative_path", "staging_copy_path", "classification",
                ],
                "inputs": {
                    "staging": "Existing generation staging directory.",
                    "state": "Target generation state.",
                    "phase_token": (
                        "Required for candidate_ready when an active hard-state workflow has "
                        "reached immutable_publish."
                    ),
                },
            },
            "init": {
                "mutates": ["creates staging artifacts", "creates handoff_manifest.json"],
                "result": (
                    "Creates the one canonical .kicad-auto/staging/gen-<id> directory; "
                    "never overwrites an existing one. The workflow must bind this directory."
                ),
                "generation_id_rule": "gen-<id>",
            },
            "assign-footprint": {
                "mutates": ["footprint_assignment.json"],
                "result": (
                    "Per-object CLI form of the build_footprint_assignment MCP tool, which is the "
                    "library_contract producer inside a generation workflow. Revalidates one "
                    "footprint resolution_id, builds the object's footprint_assignment.v1 item "
                    "from it (candidates, package evidence, contract result, receipt, index hash "
                    "and exact component binding) with object_ref_id object.<Reference>, "
                    "validates the artifact with the same content rules as attach-semantic, and "
                    "replaces any earlier item for that object."
                ),
                "inputs": {
                    "staging": "Generation staging directory without an attached semantic handoff.",
                    "object_ref": (
                        "Optional; must equal the canonical object.<Reference> of the symbol."
                    ),
                    "resolution_id": (
                        "resolution_id from resolve_footprints_batch or "
                        "create_footprint_resolution_receipt for this object."
                    ),
                    "selection_reason": "Why this footprint was selected.",
                    "reference": "Schematic reference; required when object_refs.json lacks the object.",
                    "core_device": "Optional flag marking a core device for placement evidence.",
                },
                "exit_status": {
                    "0": "item written",
                    "2": (
                        "JSON errors on stdout and the artifact is unchanged; receipt_status names "
                        "a stale, expired, retired or missing receipt."
                    ),
                },
            },
            "attach-semantic": {
                "mutates": ["handoff_manifest.json"],
                "copies": [],
                "result": (
                    "Stores a project-relative handoff path, SHA-256, analysis ID, state, topology "
                    "fingerprint, and placement-evidence hash. The semantic handoff and its "
                    "artifacts remain in place and are not copied."
                ),
                "footprint_assignment_validation": (
                    "Attachment locks footprint_assignment.json's hash, so it first validates that "
                    "artifact's content with the candidate_ready rules against the object inventory "
                    "finalize will persist. Any footprint_assignment.json: error fails the command "
                    "with exit 2."
                ),
                "generated_compile_required_input_hashes": [
                    "project_spec", "parameter_results", "connectivity_contract",
                    "source_refs", "footprint_assignment", "placement_analysis_evidence",
                ],
                "explain": {
                    "mutates": [],
                    "result": (
                        "Validates the same schema, topology, placement-evidence, generated "
                        "input-binding closure and footprint_assignment.json content as "
                        "attachment, then prints structured JSON with every error."
                    ),
                    "exit_status": {"0": "attachment closure passed", "2": "closure gaps remain"},
                },
            },
            "finalize": {
                "mutates": [
                    "normalizes semantic compatibility views into generation-owned artifacts",
                    "copies verification_receipt.json and final_object_binding_receipt.json",
                    "writes candidate_ready checks and verification evidence",
                    "updates handoff_manifest.json",
                    "materializes schematic_snapshot.kicad_sch during final validation",
                ],
                "result": (
                    "Prepares candidate_ready staging only. Omitted semantic and verification "
                    "receipt paths are resolved from the bound workflow artifact chain; an omitted "
                    "binding receipt is derived from the final schematic once its projection shows "
                    "the analysed circuit unchanged. It does not publish or complete the "
                    "immutable_publish workflow phase."
                ),
                "required_inputs": ["staging"],
                "optional_overrides": [
                    "verification_receipt", "semantic_handoff", "binding_receipt",
                ],
            },
            "finalize-and-publish": {
                "mutates": [
                    "retains and validates semantic, final-binding, and verification receipts",
                    "normalizes candidate_ready compatibility artifacts",
                    "atomically renames staging into .kicad-auto/generations/<generation_id>",
                    "updates state.json and completes the immutable_publish workflow receipt",
                ],
                "result": (
                    "Performs the normal bind/finalize/validate/publish chain in one invocation; "
                    "published receipt artifacts remain independently hash-bound and the structured "
                    "result returns the sole terminal_receipt for the completed workflow."
                ),
                "required_inputs": [
                    "staging", "semantic_handoff", "verification_receipt", "phase_token",
                ],
                "optional_overrides": ["binding_receipt"],
                "state": "candidate_ready",
            },
            "validate": {
                "mutates": [
                    "materializes schematic_snapshot.kicad_sch for candidate_ready, partial, or blocked"
                ],
                "result": "Prints validation status and the prepared manifest; does not publish.",
            },
            "publish": {
                "mutates": [
                    "materializes and validates the final snapshot",
                    "atomically renames staging into .kicad-auto/generations/<generation_id>",
                    "atomically updates .kicad-auto/state.json",
                    "completes the immutable_publish workflow receipt when active and candidate_ready",
                ],
                "precondition": "The selected state passes validation; destination must not exist.",
                "rollback": (
                    "Validation failure leaves staging unpublished. After the atomic rename, the "
                    "published generation is immutable and is not migrated in place."
                ),
            },
        },
        "states": {
            "candidate_ready": {
                "meaning": "Fully verified generation candidate; not sch2pcb_ready.",
                "required_generation_checks": list(checks),
                "requires": [
                    "all generation artifacts",
                    "placement evidence with explicit PCB-only gaps",
                    "schematic_ready semantic handoff",
                    "fresh unique final object binding receipt",
                    "fresh verification receipt and evidence",
                    "immutable_publish phase authority when a hard-state workflow exists",
                ],
            },
            "partial": {
                "meaning": "Parseable candidate with fresh semantic handoff and degraded coverage."
            },
            "blocked": {
                "meaning": "Parseable evidence exists, but generation cannot safely finish."
            },
            "failed": {"meaning": "No safe schematic candidate exists; diagnostics only."},
        },
        "artifacts": {
            name: {
                "schema_version": version,
                "schema_command": f"bundle.py schema --artifact {name}",
            }
            for name, version in sorted(artifact_versions.items())
        }
        | {
            "handoff_manifest": {
                "schema_version": "sch_generation_handoff.v1",
                "schema_command": "bundle.py schema --artifact handoff_manifest",
            }
        },
        "exit_status": {
            "0": "Command completed successfully; for explain/validate, the target state has no gaps.",
            "2": (
                "Contract, input, validation, freshness, state, filesystem, JSON, or publication "
                "precondition failure. explain returns structured gaps; other command errors are "
                "reported on stderr."
            ),
        },
    }


def collect_source_receipts(staging: Path, manifest: dict) -> list[dict]:
    """Report the receipt inputs that establish candidate readiness."""
    project = manifest.get("project", {})
    root = (staging / str(project.get("project_root", ""))).resolve()
    semantic = manifest.get("semantic_analysis")
    semantic = semantic if isinstance(semantic, dict) else {}
    descriptors = [
        ("semantic_handoff", root / str(semantic.get("handoff_path", "")),
         semantic.get("handoff_sha256")),
        ("object_binding_receipt",
         staging / str(semantic.get("object_binding_receipt_path", "")),
         semantic.get("object_binding_receipt_sha256")),
        ("verification_receipt", staging / "verification_receipt.json", None),
        ("placement_analysis_evidence", staging / "placement_analysis_evidence.json", None),
    ]
    receipts = []
    for kind, path, expected_hash in descriptors:
        path = path.resolve()
        present = path.is_file()
        actual_hash = _sha256(path) if present else None
        status = "missing"
        if present:
            status = "fresh" if not expected_hash or expected_hash == actual_hash else "stale"
        receipts.append({
            "kind": kind,
            "path": str(path),
            "status": status,
            "expected_sha256": expected_hash,
            "actual_sha256": actual_hash,
        })
    return receipts


def _gap_details(message: str) -> tuple[str, str, list[str]]:
    mappings = [
        (r"confirmation state|confirmation_state|confirmation queue",
         "confirmation_freshness", "Recompute the normalized confirmation projection, then rebind or rerun only the affected semantic partitions.", []),
        (r"verification_receipt|verification evidence|generation check not passed",
         "verification_closure", "Run bundle.py finalize with fresh verifier, semantic, and binding receipts.",
         ["verification_receipt"]),
        (r"semantic_analysis|semantic handoff",
         "semantic_closure", "Publish a fresh semantic handoff, then run attach-semantic or finalize.",
         ["semantic_handoff"]),
        (r"object[_ ]binding|final object binding",
         "object_binding_closure", "Run finalize without --binding-receipt to bind the semantic objects from the final schematic; a refusal names the objects that no longer bind.",
         ["object_binding_receipt"]),
        (r"footprint_assignment",
         "footprint_assignment", "Rebuild footprint_assignment.json with build_footprint_assignment (library_contract) or refresh_library_contract_artifacts (after topology_write) from fresh resolution receipts.",
         []),
        (r"placement_analysis_evidence|placement evidence",
         "placement_evidence", "Collect fresh placement evidence and republish semantic analysis.",
         ["placement_analysis_evidence"]),
        (r"immutable_publish|phase token|workflow receipt chain|workflow verification",
         "workflow_authority", "Advance the workflow to immutable_publish and retry with its fresh phase token.",
         []),
        (r"missing required artifact",
         "artifact_closure", "Create the named artifact using bundle.py schema --artifact <name>.",
         []),
        (r"schematic",
         "schematic_snapshot", "Restore or regenerate the current safe schematic, then refresh all bound receipts.",
         []),
    ]
    for pattern, code, action, receipts in mappings:
        if re.search(pattern, message, re.IGNORECASE):
            return code, action, receipts
    slug = re.sub(r"[^a-z0-9]+", "_", message.lower()).strip("_")[:80]
    return f"validation_{slug or 'unknown'}", "Correct this validation error and rerun bundle.py explain.", []


def _artifact_kind_from_message(message: str) -> str | None:
    """Map a validation message to the compatibility copy it inspected."""
    known_kinds = {
        "semantic_manifest", "constraint_set", "source_refs", "object_refs",
        "footprint_assignment", "confidence_annotations", "pcb_guidance", "coverage",
        "analysis_errors", "signal_intent", "component_roles", "parameter_results", "project_spec", "topology_spec",
        "placement_analysis_evidence", "verification_receipt",
        "final_object_binding_receipt", "semantic_handoff",
    }
    for kind in sorted(known_kinds, key=len, reverse=True):
        if re.search(rf"\b{re.escape(kind)}(?:\.json)?\b", message, re.IGNORECASE):
            return kind
    match = re.search(
        r"(?:^|[ /])([a-z][a-z0-9_]*)(?:\.json)?(?::|\s|$)",
        message, re.IGNORECASE,
    )
    if match and match.group(1) in known_kinds:
        return match.group(1)
    lowered = message.lower()
    for token, kind in (
        ("final object binding", "final_object_binding_receipt"),
        ("verification receipt", "verification_receipt"),
        ("semantic handoff", "semantic_handoff"),
        ("semantic_analysis", "semantic_handoff"),
    ):
        if token in lowered:
            return kind
    return None


def _project_root(staging: Path, manifest: dict) -> Path:
    project = manifest.get("project", {}) if isinstance(manifest, dict) else {}
    return (staging / str(project.get("project_root", ""))).resolve()


def _read_json_object(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _workflow_artifact_records(root: Path, manifest: dict, kind: str) -> list[dict]:
    project = manifest.get("project", {}) if isinstance(manifest, dict) else {}
    schematic = (root / str(project.get("schematic_path", ""))).resolve()
    state_path = workflow_state_path(schematic)
    workflow_dir = state_path.parent
    paths: list[Path] = [state_path]
    if workflow_dir.is_dir():
        paths.extend(sorted(workflow_dir.glob("*.json")))
    records: list[dict] = []
    seen_paths: set[Path] = set()
    for workflow_path in paths:
        workflow_path = workflow_path.resolve()
        if workflow_path in seen_paths or not workflow_path.is_file():
            continue
        seen_paths.add(workflow_path)
        workflow = _read_json_object(workflow_path)
        if not workflow or workflow.get("generation_id") != manifest.get("generation_id"):
            continue
        snapshots = [
            receipt.get("output_snapshot", {})
            for receipt in reversed(workflow.get("receipts", []))
            if isinstance(receipt, dict)
        ]
        snapshots.insert(0, workflow.get("phase_input", {}))
        for snapshot in snapshots:
            artifacts = snapshot.get("artifacts", []) if isinstance(snapshot, dict) else []
            for artifact in artifacts:
                if not isinstance(artifact, dict) or artifact.get("kind") != kind:
                    continue
                path = Path(str(artifact.get("path", ""))).expanduser()
                if not path.is_absolute():
                    path = (root / path).resolve()
                else:
                    path = path.resolve()
                records.append({
                    "path": path,
                    "sha256": artifact.get("sha256"),
                    "workflow_path": workflow_path,
                })
    return records


def _authoritative_artifact(staging: Path, manifest: dict, kind: str) -> dict:
    root = _project_root(staging, manifest)
    semantic = manifest.get("semantic_analysis", {}) if isinstance(manifest, dict) else {}
    semantic = semantic if isinstance(semantic, dict) else {}
    staging_candidates: list[Path] = []
    if kind == "semantic_handoff":
        value = semantic.get("handoff_path")
        if isinstance(value, str) and value:
            staging_candidates.append((root / value).resolve())
    elif kind == "final_object_binding_receipt":
        value = semantic.get("object_binding_receipt_path")
        if isinstance(value, str) and value:
            staging_candidates.append((staging / value).resolve())
    else:
        staging_candidates.append((staging / f"{kind}.json").resolve())

    authoritative: list[dict] = []
    for record in _workflow_artifact_records(root, manifest, "semantic_analysis_handoff" if kind == "semantic_handoff" else kind):
        path = record["path"]
        authoritative.append(record)
    handoff_path = next((path for path in staging_candidates if path.is_file() and kind == "semantic_handoff"), None)
    if handoff_path is None and isinstance(semantic.get("handoff_path"), str):
        candidate = (root / semantic["handoff_path"]).resolve()
        if candidate.is_file():
            handoff_path = candidate
    if kind == "semantic_handoff" and handoff_path is not None:
        authoritative.append({
            "path": handoff_path,
            "sha256": semantic.get("handoff_sha256"),
            "workflow_path": handoff_path,
        })
    if kind != "semantic_handoff" and handoff_path is not None:
        handoff = _read_json_object(handoff_path)
        for artifact in handoff.get("artifacts", []) if isinstance(handoff, dict) else []:
            if not isinstance(artifact, dict) or artifact.get("kind") != kind:
                continue
            path = (handoff_path.parent / str(artifact.get("path", ""))).resolve()
            authoritative.append({"path": path, "sha256": artifact.get("sha256"),
                                  "workflow_path": handoff_path})
    selected = next((item for item in authoritative if item["path"].is_file()), None)
    if selected is None and authoritative:
        selected = authoritative[0]
    staging_copy = staging_candidates[0] if staging_candidates else None
    result = {
        "artifact_kind": kind,
        "authoritative_path": str(selected["path"]) if selected else None,
        "authoritative_sha256": selected.get("sha256") if selected else None,
        "staging_copy_path": str(staging_copy) if staging_copy else None,
    }
    if selected and selected["path"].is_file() and selected.get("sha256"):
        result["authoritative_hash_valid"] = _sha256(selected["path"]) == selected["sha256"]
    else:
        result["authoritative_hash_valid"] = None
    if result["authoritative_path"]:
        auth_path = Path(result["authoritative_path"])
        copy_path = Path(result["staging_copy_path"]) if result["staging_copy_path"] else None
        if not auth_path.is_file() or result["authoritative_hash_valid"] is not True:
            # Never recommend finalization when the source artifact itself is missing or
            # hash-unverifiable; there is nothing safe to refresh from.
            result["classification"] = "authoritative_artifact_defect"
        elif copy_path and copy_path != auth_path:
            copy_hash = _sha256(copy_path) if copy_path.is_file() else None
            if copy_hash != result["authoritative_sha256"]:
                result["classification"] = "staging_copy_stale"
                result["suggested_action"] = (
                    f"Run bundle.py finalize to refresh the staging compatibility copy for "
                    f"{kind} from authoritative artifact {auth_path}."
                )
            else:
                result["classification"] = "authoritative_artifact_defect"
        else:
            result["classification"] = "authoritative_artifact_defect"
    else:
        result["classification"] = "unresolved"
    return result


def build_explanation(staging: Path, state: str, manifest: dict,
                      errors: list[str]) -> dict:
    """Convert validator errors into stable structured diagnostics."""
    gaps = []
    actions = []
    for index, message in enumerate(errors):
        code, action, receipt_kinds = _gap_details(message)
        artifact_kind = _artifact_kind_from_message(message)
        origin = _authoritative_artifact(staging, manifest, artifact_kind) if artifact_kind else {}
        if origin.get("classification") == "staging_copy_stale":
            action = origin["suggested_action"]
        elif origin.get("classification") == "authoritative_artifact_defect":
            action = (
                f"Correct authoritative {artifact_kind} at {origin['authoritative_path']} "
                f"and rerun bundle.py finalize/validate."
            )
        gap = {
            "gap_id": f"gap.{index + 1}",
            "code": code,
            "message": message,
            "source_receipts": receipt_kinds,
            "suggested_action": action,
        }
        if origin:
            gap.update({
                "artifact_kind": origin.get("artifact_kind"),
                "authoritative_path": origin.get("authoritative_path"),
                "staging_copy_path": origin.get("staging_copy_path"),
                "classification": origin.get("classification", "unresolved"),
            })
        gaps.append(gap)
        if action not in actions:
            actions.append(action)
    return {
        "schema_version": "sch_generation_bundle_explanation.v1",
        "ok": not errors,
        "state": state,
        "staging": str(staging),
        "generation_id": manifest.get("generation_id"),
        "gaps": gaps,
        "source_receipts": collect_source_receipts(staging, manifest),
        "suggested_actions": actions,
    }
