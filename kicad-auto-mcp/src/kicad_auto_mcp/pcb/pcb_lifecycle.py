from __future__ import annotations

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .pcb_workspace_manifest import workspace_root
from ..core.errors import KicadAutoError
from ..core.cli import resave_pcb_native, run_pcb_drc
from .pcb_board import read_pcb_graph
from .pcb_review_policy import dependency_drift, review_dependencies
from .pcb_drc_phase import drc_severity_summary
from .pcb_input_equivalence import (NATIVE_FORMAT_TOLERANCE_MM, _board_tree,
                                    _board_tree_difference, active_board_status)
from .pcb_publication_ledger import (KiCadProjectOpenError, kicad_open_locks, ledger_changes,
                                     record_publication, record_publication_confirmation,
                                     verify_publication_confirmation)
from .pcb_workspace_tx import workspace_input_issues
from .pcb_generation import copy_design_rule_sidecar
from .pcb_project_rules import (ProjectRulesConflictError, plan_project_rules,
                                restore_project_rules, write_project_rules)
from ..core.fileio import json_text, write_bytes_atomic, write_json_atomic
from ..core.transaction import commit_files
from ..core.hash_utils import file_sha256, sha256_ref
from ..core.library_tables import rebase_project_library_tables
from .pcb_pad_aliases import build_pcb_object_alias_registry
from .pcb_review_helpers import (
    build_uuid_alias_map, drc_unconnected_digest, drc_violation_digest,
)
from .pcb_board_outline_intent import load_intent, outline_verdict, require_outline_intent

REVIEW_SCHEMA = "pcb_review.v1"




def _workspace(workspace: Path) -> tuple[Path, Path, dict[str, Any], Path, Path]:
    root = workspace_root(workspace)
    manifest_path = root / "workspace.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    candidate = root / manifest["candidate_board"]["path"]
    active = Path(manifest["active_board"]["path"]).expanduser().resolve()
    return root, manifest_path, manifest, candidate, active


def inspect_workspace(workspace: Path) -> dict[str, Any]:
    root, _, manifest, candidate, active = _workspace(workspace)
    candidate_hash = file_sha256(candidate) if candidate.is_file() else None
    candidate_fresh = candidate_hash == manifest["candidate_board"]["sha256"]
    active_status = active_board_status(root, manifest)
    active_fresh = active_status["fresh"]
    closure_issues = workspace_input_issues(root, manifest)
    for plan in manifest.get("layout_plans") or []:
        if not isinstance(plan, dict) or not isinstance(plan.get("plan_id"), str):
            closure_issues.append("layout_plan_binding")
            continue
        relative = plan.get("workspace_relative_path") or plan.get("path")
        relative_path = Path(relative) if isinstance(relative, str) else None
        plan_path = (root / relative_path).resolve() if relative_path is not None else root
        if (relative_path is None or relative_path.is_absolute() or ".." in relative_path.parts or
                plan_path.parent != (root / "plans").resolve() or
                not plan_path.is_file() or
                plan.get("sha256") != file_sha256(plan_path)):
            closure_issues.append(f"layout_plan:{plan['plan_id']}")
    closure_fresh = not closure_issues
    resumable = candidate_fresh and active_fresh and closure_fresh and \
        manifest.get("state") not in {"published_to_active", "corrupt"}
    return {
        "success": True, "schema_version": "pcb_generation_workspace_status.v1",
        "workspace": str(root), "generation_id": manifest.get("generation_id"),
        "state": manifest.get("state"), "resumable": resumable,
        "freshness": {"candidate": candidate_fresh, "active": active_fresh,
                      "input_closure": closure_fresh, "closure_issues": closure_issues,
                      **({"active_difference": active_status["difference"]}
                         if "difference" in active_status else {})},
        "patch_count": len(manifest.get("patches", [])),
        "checkpoint_count": len(manifest.get("checkpoints", [])),
        "publication": manifest.get("publication"),
    }


def resume_workspace(workspace: Path) -> dict[str, Any]:
    root, manifest_path, manifest, _, _ = _workspace(workspace)
    status = inspect_workspace(root)
    if not status["resumable"]:
        return {"success": False, "status": "stale", "workspace": str(root),
                "freshness": status["freshness"]}
    manifest["state"] = "candidate_ready"
    manifest["resumed_at"] = datetime.now(timezone.utc).isoformat()
    # A workspace created before library tables were carried over still checks the candidate
    # without the project's footprint libraries; backfill them (an existing table is kept).
    library_tables = sync_workspace_library_tables(root, manifest)
    write_json_atomic(manifest_path, manifest)
    return {"success": True, "status": "candidate_ready", "workspace": str(root),
            "manifest": manifest, "library_tables": library_tables}


def sync_workspace_library_tables(root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Write the active project's library tables into ``root`` when they are missing."""
    active = Path(str((manifest.get("active_board") or {}).get("path") or ""))
    if not active.name:
        return []
    receipts = rebase_project_library_tables(active.parent, root)
    if any(item.get("status") == "written" for item in receipts):
        manifest["library_tables"] = receipts
    return receipts


def _checkpoint_review_vector(root: Path, candidate: Path,
                              supplied: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Accept a vector only when its source/freshness/scope bind it to this candidate."""
    unknown = {
        "must_violation_count": None, "unrouted_net_count": None,
        "drc_count": None, "regression_count": None,
        "source": None, "freshness": "unknown", "scope": None,
    }
    if not isinstance(supplied, dict):
        return "unknown", unknown
    source = supplied.get("source")
    freshness = supplied.get("freshness")
    scope = supplied.get("scope")
    counts = ("must_violation_count", "unrouted_net_count", "drc_count", "regression_count")
    if not source or freshness != "fresh" or scope is None or any(
            isinstance(supplied.get(key), bool) or not isinstance(supplied.get(key), int) or
            supplied.get(key) < 0 for key in counts):
        return "unknown", unknown
    board_hash = supplied.get("board_sha256")
    if board_hash is None:
        return "unknown", unknown
    if board_hash != file_sha256(candidate):
        return "stale", {**unknown, "source": source, "freshness": "stale", "scope": scope}
    if isinstance(source, dict) and isinstance(source.get("path"), str):
        raw_source_path = Path(source["path"]).expanduser()
        source_path = (raw_source_path if raw_source_path.is_absolute() else root / raw_source_path).resolve()
        if root not in source_path.parents:
            return "stale", {**unknown, "source": source, "freshness": "stale", "scope": scope}
        if not source_path.is_file() or (
                source.get("sha256") and source["sha256"] != file_sha256(source_path)):
            return "stale", {**unknown, "source": source, "freshness": "stale", "scope": scope}
    vector = {key: supplied[key] for key in counts}
    vector.update({"source": source, "freshness": "fresh", "scope": scope})
    return "fresh", vector


def checkpoint_workspace(workspace: Path, checkpoint_id: str | None = None,
                         review_vector: dict[str, Any] | None = None,
                         dry_run: bool = True, *, operation_id: str) -> dict[str, Any]:
    """Snapshot the candidate under ``checkpoints/<id>`` as one journaled commit (manifest last).

    The caller holds the project's writer lock."""
    root, manifest_path, manifest, candidate, _ = _workspace(workspace)
    status = inspect_workspace(root)
    if not status["freshness"]["candidate"] or not status["freshness"]["active"]:
        raise ValueError("workspace is stale and cannot be checkpointed")
    checkpoint_id = checkpoint_id or f"snapshot-{uuid.uuid4()}"
    relative_root = Path("checkpoints") / checkpoint_id
    review_vector_status, checkpoint_vector = _checkpoint_review_vector(root, candidate, review_vector)
    snapshot = {
        "schema_version": "board_snapshot.v1", "snapshot_id": checkpoint_id,
        "parent_snapshot_id": ((manifest.get("checkpoints") or [{}])[-1].get("snapshot_id")),
        "board": {"artifact_id": f"{checkpoint_id}.board",
                  "path": str(relative_root / "candidate.kicad_pcb"),
                  "sha256": file_sha256(candidate), "schema_version": None},
        "pcb_graph": {"artifact_id": f"{checkpoint_id}.pcb_graph",
                      "path": str(relative_root / "pcb_graph.json"),
                      "sha256": "0" * 64, "schema_version": "pcb_graph.v1"},
        "applied_patch": None,
        "review_vector_status": review_vector_status,
        "review_vector": checkpoint_vector,
        "versions": {"kicad": "runtime", "adapter": "kicad-auto-mcp", "provider": None},
        "publication_state": "staging",
    }
    if dry_run:
        return {"success": True, "dry_run": True, "workspace": str(root),
                "snapshot": snapshot}
    target_root = root / relative_root
    if target_root.exists():
        raise ValueError(f"checkpoint {checkpoint_id} already exists")
    graph_bytes = json_text(read_pcb_graph(candidate)).encode("utf-8")
    snapshot["pcb_graph"]["sha256"] = sha256_ref(graph_bytes)
    snapshot_bytes = json_text(snapshot).encode("utf-8")
    snapshot_path = target_root / "board_snapshot.json"
    manifest.setdefault("checkpoints", []).append({
        "snapshot_id": checkpoint_id, "path": str(relative_root / "board_snapshot.json"),
        "sha256": sha256_ref(snapshot_bytes), "candidate_sha256": file_sha256(candidate),
    })
    commit_files(root, operation_id,
                 [(target_root / "candidate.kicad_pcb", candidate.read_bytes()),
                  (target_root / "pcb_graph.json", graph_bytes), (snapshot_path, snapshot_bytes)],
                 (manifest_path, json_text(manifest).encode("utf-8")))
    return {"success": True, "dry_run": False, "workspace": str(root),
            "snapshot": snapshot, "snapshot_path": str(snapshot_path), "manifest": manifest}


class ReviewStaleError(KicadAutoError, ValueError):
    """The review's dependency fingerprint no longer matches the candidate it would publish."""

    def __init__(self, drift: list[str]) -> None:
        super().__init__(
            "review_stale",
            "pcb review was compiled over different inputs or a different check policy than the "
            f"candidate now has (changed: {', '.join(drift)}); nothing was published. Re-run "
            "pcb-review on the candidate and publish with that review.")
        self.drift = drift


def _release_gate(review: dict[str, Any], candidate_sha256: str,
                  candidate: Path) -> tuple[bool, str, str]:
    """Decide release from a pcb_review.v1 manifest bound to this exact candidate board.

    The review is bound by ``gate_result.dependencies``: the hashes of every input it read
    (board, design rules, semantic handoff, signal paths, stackup) and the check policy.  The
    candidate's fingerprint is recomputed here, so a rule write, a changed ``signal_paths`` or a
    policy upgrade stales a review whose board hash still matches.
    """
    if review.get("schema_version") != REVIEW_SCHEMA:
        raise ValueError(f"unsupported pcb review schema_version: {review.get('schema_version')}")
    gate = review.get("gate_result") if isinstance(review.get("gate_result"), dict) else {}
    status = gate.get("status")
    allowed = gate.get("release_allowed")
    hashes = gate.get("input_hashes") if isinstance(gate.get("input_hashes"), dict) else {}
    reviewed_board = hashes.get("board")
    if not reviewed_board:
        raise ValueError("pcb review manifest does not record the reviewed board hash")
    if reviewed_board != candidate_sha256:
        raise ValueError("pcb review manifest reviewed a different board than this candidate")
    recorded = gate.get("dependencies")
    if not isinstance(recorded, dict):
        raise ValueError("pcb review manifest does not record its dependency fingerprint")
    drift = dependency_drift(recorded, review_dependencies(candidate))
    if drift:
        raise ReviewStaleError(drift)
    return status == "pass" and allowed is True, status, reviewed_board


def _verified_board_sha256(manifest: dict[str, Any], expected: str | None, key: str) -> str:
    """The candidate/active board hash, self-verified against the workspace manifest.

    When the caller supplies ``expected`` it is treated as an attestation token and the
    manifest must agree; when it is ``None`` the manifest's recorded hash is authoritative
    and the caller's on-disk re-hash (done by the caller) is checked against it.  Either
    way the manifest -- not a caller-relayed token -- is the binding record, so publish no
    longer requires the model to relay a sha256 back to it.
    """
    recorded = manifest[key]["sha256"]
    if expected is not None and recorded != expected:
        raise ValueError(f"{key} manifest hash does not match the supplied expected hash")
    return expected if expected is not None else recorded


def _board_outline_verdict(manifest: dict[str, Any], candidate: Path) -> dict[str, Any]:
    """The candidate outline judged against the decision recorded beside the active board."""
    active = Path(manifest["active_board"]["path"]).expanduser().resolve()
    return outline_verdict(load_intent(active), read_pcb_graph(candidate)["board"].get("outline_bbox"))


def _read_review(review_manifest: Path) -> tuple[Path, dict[str, Any]]:
    review_path = review_manifest.expanduser().resolve()
    if not review_path.is_file():
        raise ValueError(f"review not found: {review_path}; pass the pcb_review.json that "
                         "pcb-review publish wrote under .kicad-auto/pcb-reviews/<review_id>/")
    return review_path, json.loads(review_path.read_text(encoding="utf-8"))


def publish_generation_bundle(workspace: Path, review_manifest: Path,
                              expected_candidate_sha256: str | None = None,
                              dry_run: bool = True, *, operation_id: str) -> dict[str, Any]:
    """Publish the reviewed candidate as a generation bundle.  The caller holds the writer lock.

    ``release`` is the release verdict: allowed only when the review granted release for this
    exact candidate and the board outline holds."""
    root, manifest_path, manifest, candidate, _ = _workspace(workspace)
    review_path, review = _read_review(review_manifest)
    candidate_sha256 = _verified_board_sha256(manifest, expected_candidate_sha256, "candidate_board")
    if file_sha256(candidate) != candidate_sha256:
        raise ValueError("candidate hash does not match publication precondition")
    release_ready, review_status, reviewed_board = _release_gate(review, candidate_sha256,
                                                                 candidate)
    outline = _board_outline_verdict(manifest, candidate)
    reasons = [] if release_ready else ["pcb review did not grant release"]
    if not outline["passed"]:
        reasons.append(outline["message"])
    release_ready = release_ready and outline["passed"]
    publication_id = f"bundle-{uuid.uuid4()}"
    relative_root = Path("published") / publication_id
    release = {"verdict": "allowed" if release_ready else "blocked", "gate": "pcb_review.release",
               "bound_to": {"candidate_sha256": candidate_sha256,
                            "review_sha256": file_sha256(review_path)},
               "reasons": [{"message": reason} for reason in reasons]}
    plan = {"publication_id": publication_id, "candidate_sha256": candidate_sha256,
            "review_sha256": file_sha256(review_path), "release_ready": release_ready,
            "review_status": review_status, "reviewed_board_sha256": reviewed_board,
            "board_outline": outline, "path": str(root / relative_root)}
    if dry_run:
        return {"success": True, "dry_run": True, "plan": plan, "release": release}
    target = root / relative_root
    target.mkdir(parents=True, exist_ok=False)
    shutil.copy2(candidate, target / "candidate.kicad_pcb")
    bundled_rules = []
    for suffix in (".kicad_pro", ".kicad_dru"):
        sidecar = candidate.with_suffix(suffix)
        if sidecar.is_file():
            shutil.copy2(sidecar, target / f"candidate{suffix}")
            bundled_rules.append({"path": f"candidate{suffix}",
                                  "sha256": file_sha256(target / f"candidate{suffix}")})
    shutil.copy2(review_path, target / "pcb_review.json")
    write_json_atomic(target / "input.json", manifest.get("input_closure") or manifest)
    graph_path = target / "pcb_graph.json"
    write_json_atomic(graph_path, read_pcb_graph(candidate))
    checkpoint = checkpoint_workspace(root, f"{publication_id}-snapshot", dry_run=False,
                                      operation_id=f"{operation_id}-snapshot")
    snapshot = checkpoint["snapshot"]
    snapshot["board"] = {"artifact_id": f"{publication_id}.board",
                         "path": "candidate.kicad_pcb", "sha256": file_sha256(target / "candidate.kicad_pcb"),
                         "schema_version": None}
    snapshot["pcb_graph"] = {"artifact_id": f"{publication_id}.pcb_graph",
                             "path": "pcb_graph.json", "sha256": file_sha256(graph_path),
                             "schema_version": "pcb_graph.v1"}
    snapshot["publication_state"] = "published" if release_ready else "rejected"
    write_json_atomic(target / "board_snapshot.json", snapshot)
    bundle = {
        "schema_version": "pcb_generation_bundle.v2",
        "generation_id": manifest["generation_id"], "milestone": "pcb_generation_mvp",
        "input": {"artifact_id": f"{publication_id}.input", "path": "input.json",
                  "sha256": file_sha256(target / "input.json"), "schema_version": None},
        "best_snapshot": {"artifact_id": snapshot["snapshot_id"],
                          "path": "board_snapshot.json",
                          "sha256": file_sha256(target / "board_snapshot.json"),
                          "schema_version": "board_snapshot.v1"},
        "review_manifest": {"artifact_id": f"{publication_id}.review",
                            "path": "pcb_review.json", "sha256": file_sha256(target / "pcb_review.json"),
                            "schema_version": review.get("schema_version")},
        "gate_result": {"status": "pass" if release_ready else "fail",
                        "candidate_ready": True, "iteration_allowed": not release_ready,
                        "release_ready": release_ready,
                        "reasons": reasons},
        "publication_state": "published" if release_ready else "blocked",
        "design_rules": bundled_rules,
        "release": release,
    }
    write_json_atomic(target / "pcb_generation_bundle.json", bundle)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["publication"] = {**plan, "bundle_sha256": file_sha256(target / "pcb_generation_bundle.json")}
    manifest["state"] = "published" if release_ready else "blocked"
    write_json_atomic(manifest_path, manifest)
    return {"success": True, "dry_run": False, "publication": plan, "release": release,
            "bundle": bundle, "manifest": manifest}


class PostPublicationDrcError(KicadAutoError):
    """The published active board has DRC errors or unconnected items; publication rolled back."""

    def __init__(self, drc_summary: dict[str, Any]) -> None:
        self.drc_summary = drc_summary
        super().__init__(
            "post_publication_drc_failed",
            "published active board failed post-publication DRC "
            f"({drc_summary['error_count']} error-severity violations, "
            f"{drc_summary['unconnected_count']} unconnected); active board and project "
            "rules were rolled back", drc_summary=drc_summary)


_POST_PUBLISH_SAMPLE = 5


def _post_publication_drc_summary(board: Path, graph: dict[str, Any],
                                  severity: dict[str, Any]) -> dict[str, Any]:
    """A compact, alias-named summary of the blocking DRC findings for the error payload."""
    try:
        uuid_alias = build_uuid_alias_map(graph, build_pcb_object_alias_registry(graph))
    except Exception:  # The summary must never mask the DRC failure itself.
        uuid_alias = {}
    summary = {key: severity[key] for key in
               ("error_count", "footprint_intrinsic_count", "warning_count", "unconnected_count",
                "zone_fragment_unconnected_count", "by_type")}
    summary["board"] = board.name
    # Errors are, by the severity split, never inside one footprint: no ownership to consult.
    summary["errors"] = [drc_violation_digest(item, uuid_alias, {})
                         for item in severity["error_items"][:_POST_PUBLISH_SAMPLE]]
    summary["unconnected_items"] = [
        drc_unconnected_digest(item, uuid_alias)
        for item in severity["unconnected_items"][:_POST_PUBLISH_SAMPLE]]
    return summary


def _native_board_bytes(candidate: Path) -> tuple[bytes, dict[str, Any]]:
    """The reviewed candidate in KiCad's own file format, or its reviewed bytes and why not.

    kicad-auto serializes boards on one line, which KiCad reads but which turns every commit
    into a whole-file diff.  KiCad's re-save is used only when the parsed tree is the reviewed
    one, so publication never ships content the review did not see.
    """
    raw = candidate.read_bytes()
    try:
        native = resave_pcb_native(candidate)
    except Exception as exc:
        return raw, {"status": "skipped", "reason": f"KiCad re-save failed: {exc}"[:300]}
    if native == raw:
        return raw, {"status": "already_native"}
    try:
        difference = _board_tree_difference(_board_tree(raw), _board_tree(native))
    except Exception as exc:
        return raw, {"status": "skipped", "reason": f"re-saved board did not parse: {exc}"[:300]}
    if difference is not None:
        return raw, {"status": "skipped",
                     "reason": f"KiCad's re-save changed content at {difference}"[:300]}
    return native, {"status": "written", "tolerance_mm": NATIVE_FORMAT_TOLERANCE_MM}


def _publication_preconditions(workspace: Path, review_manifest: Path,
                               expected_candidate_sha256: str | None,
                               expected_active_sha256: str | None) -> dict[str, Any]:
    """Hash preconditions and the release gate shared by confirmation and publication."""
    root, manifest_path, manifest, candidate, active = _workspace(workspace)
    review_path, review = _read_review(review_manifest)
    candidate_sha256 = _verified_board_sha256(manifest, expected_candidate_sha256, "candidate_board")
    _verified_board_sha256(manifest, expected_active_sha256, "active_board")
    if file_sha256(candidate) != candidate_sha256:
        raise ValueError("candidate hash does not match publication precondition")
    if not active_board_status(root, manifest)["fresh"]:
        raise ValueError("active board content changed since the workspace bound it; "
                         "resume the workspace to rebase the change, or create a new workspace")
    # A re-saved active board holds the bound content in other bytes; the confirmation and the
    # backup bind the bytes actually being replaced.
    active_sha256 = file_sha256(active)
    release_ready, _, reviewed_board = _release_gate(review, candidate_sha256, candidate)
    if not release_ready:
        raise ValueError("pcb review has not granted release")
    require_outline_intent(active, candidate)
    return {"root": root, "manifest_path": manifest_path, "manifest": manifest,
            "candidate": candidate, "active": active,
            "candidate_sha256": candidate_sha256, "active_sha256": active_sha256,
            "review_sha256": file_sha256(review_path), "reviewed_board": reviewed_board}


def _confirmation_binding(state: dict[str, Any], include_project_rules: bool) -> dict[str, Any]:
    return {"workspace": str(state["root"]), "candidate_sha256": state["candidate_sha256"],
            "active_before_sha256": state["active_sha256"],
            "review_sha256": state["review_sha256"],
            "include_project_rules": bool(include_project_rules)}


def confirm_active_publication(workspace: Path, review_manifest: Path, reason: str,
                               include_project_rules: bool = False) -> dict[str, Any]:
    """Record the user's confirmation of one active publication (this candidate, review and
    active board, and the ``include_project_rules`` choice) in the project's confirmation store.
    """
    state = _publication_preconditions(workspace, review_manifest, None, None)
    binding = _confirmation_binding(state, include_project_rules)
    record = record_publication_confirmation(state["active"], binding, reason)
    return {"success": True, "status": "confirmation_recorded", **record, "binding": binding}


def publish_candidate_to_active(workspace: Path, review_manifest: Path,
                                expected_candidate_sha256: str | None = None,
                                expected_active_sha256: str | None = None,
                                confirmation_id: str | None = None,
                                dry_run: bool = True,
                                include_project_rules: bool = False) -> dict[str, Any]:
    """Publish the reviewed candidate board; optionally its project rules too.

    A real publication needs ``confirmation_id`` from ``confirm_active_publication`` for this
    exact workspace, candidate, review, active board and ``include_project_rules``; each one is
    accepted once.  A dry run needs none (it is what the user confirms) and checks one if given.

    ``project_rules_diff`` is always reported: the path-level three-way merge (base = the
    workspace's entry sidecars, theirs = candidate, ours = active) of ``.kicad_pro`` and the
    whole-file check of ``.kicad_dru`` (see ``pcb_project_rules``).  ``include_project_rules``
    also writes the merged sidecars into the active project, failing closed with
    ``project_rules_conflict`` when both sides changed a path differently, with backups and the
    same rollback as the board copy.  When the active board already equals the candidate (an
    earlier publication), the board copy is skipped and only the rules are merged
    (``board_already_published``).  ``board_changed`` and ``project_rules_changed`` say which
    target the publication writes (plan) or wrote (audit).
    """
    state = _publication_preconditions(workspace, review_manifest, expected_candidate_sha256,
                                       expected_active_sha256)
    root, manifest_path, manifest = state["root"], state["manifest_path"], state["manifest"]
    candidate, active = state["candidate"], state["active"]
    candidate_sha256, active_sha256 = state["candidate_sha256"], state["active_sha256"]
    confirmation = None
    if confirmation_id is not None or not dry_run:
        confirmation = verify_publication_confirmation(
            active, confirmation_id, _confirmation_binding(state, include_project_rules))
    # A native-format publication of this candidate leaves different bytes on the active
    # board, so the audit it recorded identifies it.
    previous = manifest.get("active_publication") or {}
    native_published = (previous.get("candidate_sha256") == candidate_sha256
                        and previous.get("active_after_sha256") == active_sha256)
    board_already_published = active_sha256 == candidate_sha256 or native_published
    plan = {"candidate": str(candidate), "active": str(active),
            "candidate_sha256": candidate_sha256,
            "active_before_sha256": active_sha256,
            "review_sha256": state["review_sha256"],
            "reviewed_board_sha256": state["reviewed_board"],
            "confirmation_id": confirmation_id, "confirmation": confirmation,
            "board_already_published": board_already_published}
    rules = plan_project_rules(root, manifest, candidate, active)
    plan["project_rules_diff"] = rules["report"]
    plan["include_project_rules"] = bool(include_project_rules)
    if include_project_rules and rules["conflict_details"]:
        raise ProjectRulesConflictError(rules["report"]["conflicts"], rules["conflict_details"])
    # What the publication would write, per target; the audit reports what it did write.
    plan["board_changed"] = not board_already_published
    plan["project_rules_changed"] = bool(include_project_rules and rules["writes"])
    # KiCad writes its in-memory project back on its next save: publishing under an open
    # project is silently reverted (the sc035hgs v1.0 project file lost 35 published paths).
    locks = kicad_open_locks(active)
    plan["kicad_open_lock_files"] = [Path(lock).name for lock in locks]
    if dry_run:
        return {"success": True, "dry_run": True, "plan": plan}
    if locks:
        raise KiCadProjectOpenError(locks)
    backup = root / "published" / f"active-before-{uuid.uuid4()}.kicad_pcb"
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(active, backup)
    rules_written: list[dict[str, Any]] = []
    try:
        if include_project_rules:
            rules_written = write_project_rules(rules["writes"], backup.parent)
        native_format: dict[str, Any] = {"status": "unchanged"}
        if not native_published:
            # Also rewrites an earlier one-line publication of the same candidate in place.
            data, native_format = _native_board_bytes(candidate)
            if data != active.read_bytes():
                write_bytes_atomic(active, data)
        graph = read_pcb_graph(active)
        drc = run_pcb_drc(active)
        # The shared DRC gate rule (drc_normalization.is_blocking_violation), which the
        # pcb-review release gate also uses.
        severity = drc_severity_summary(drc)
        if severity["blocking"]:
            raise PostPublicationDrcError(
                _post_publication_drc_summary(active, graph, severity))
    except Exception:
        shutil.copy2(backup, active)
        restore_project_rules(rules_written)
        raise
    after_hash = file_sha256(active)
    audit = {**plan, "active_after_sha256": after_hash, "backup": str(backup),
             "roundtrip": True, "native_format": native_format,
             "drc": drc, "graph_counts": graph["board"]["counts"],
             "drc_summary": {key: severity[key] for key in
                             ("error_count", "footprint_intrinsic_count", "warning_count",
                              "unconnected_count", "by_type")},
             "project_rules_written": rules_written,
             "board_changed": after_hash != active_sha256,
             "project_rules_changed": bool(rules_written)}
    if rules_written:
        # Re-bind the workspace to the rules it just published, so it is not stale on them,
        # and re-take the entry copy of each written sidecar: it is the content reference of
        # design-rule freshness and the base of the next publication's merge.
        files = (manifest.setdefault("design_rules", {})).setdefault("files", [])
        entry_board = root / str(manifest["entry_board"]["path"])
        for record in rules_written:
            copy_design_rule_sidecar(Path(record["path"]),
                                     entry_board.with_suffix(record["suffix"]))
            entry = next((item for item in files if item.get("suffix") == record["suffix"]), None)
            if entry is None:
                files.append({"suffix": record["suffix"], "source_path": record["path"],
                              "sha256": record["after_sha256"],
                              "candidate_path": candidate.with_suffix(record["suffix"]).name})
            else:
                entry["sha256"] = record["after_sha256"]
    written_changes = [change for item in rules["writes"] if item["suffix"] == ".kicad_pro"
                       for change in item.get("changes") or []] if rules_written else []
    # The bundle this workspace published for exactly this candidate, so the next workspace's
    # predecessor names it (``pcb_publication_ledger.predecessor``).
    bundle = manifest.get("publication") or {}
    bundle_ref = ({"publication_id": bundle["publication_id"],
                   "path": str(Path(bundle["path"]) / "pcb_generation_bundle.json"),
                   "sha256": bundle["bundle_sha256"]}
                  if bundle.get("candidate_sha256") == candidate_sha256
                  and bundle.get("release_ready") else None)
    audit["publication_ledger"] = str(record_publication(active, {
        "generation_id": manifest.get("generation_id"), "workspace": str(root),
        "candidate_sha256": candidate_sha256, "active_after_sha256": after_hash,
        "bundle": bundle_ref,
        "confirmation_id": confirmation_id, "review_sha256": plan["review_sha256"],
        "project_rules": {".kicad_pro": ledger_changes(written_changes)},
    }))
    audit_path = root / "published" / "active-publication-audit.json"
    write_json_atomic(audit_path, audit)
    manifest["state"] = "published_to_active"
    manifest["active_board"]["sha256"] = after_hash
    manifest["active_publication"] = audit
    write_json_atomic(manifest_path, manifest)
    return {"success": True, "dry_run": False, "audit": audit,
            "audit_artifact": {"path": str(audit_path), "sha256": file_sha256(audit_path)},
            "manifest": manifest}
