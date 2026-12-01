"""Schematic-side inputs of a PCB workspace: the semantic analysis handoff and its bound artifacts,
the placement constraints they compile to, and the schematic/board correspondence check."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError, SemanticBindingInvalid
from ..core.cli import generate_netlist
from ..core.dataset_store import RESTORED_CASE_FILE
from ..sch.confirmation_projection import confirmation_projection_sha256
from ..sch.component_roles import schematic_components
from ..core.fileio import is_within, load_project_document, write_json_atomic
from ..sch.generation_artifact_schemas import (SEMANTIC_ARTIFACT_REGISTRY,
                                               SEMANTIC_HANDOFF_ARTIFACTS, read_semantic_artifact,
                                               read_semantic_document, semantic_artifact_schema)
from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import file_sha256
from ..sch.object_binding import (normalize_binding_document, object_binding_receipt,
                                  snapshot_object_refs)
from .pcb_board import load_board as _load_board, read_pcb_graph
from .pcb_board_outline_intent import load_intent
from .pcb_board_constraints import _persist_board_routing_constraints, _read_bound_json
from .pcb_semantic_constraints import compile_semantic_placement_constraints
from .pcb_workspace_manifest import workspace_of
from ..sch.schematic_projection import (
    ELECTRICAL_LAYERS, PROJECTION_FILE, PROJECTION_SCHEMA, diff_schematic_projections,
    schematic_projection,
)
from .semantic_placement import validate_pcb_guidance, validate_placement_coverage
from ..sch.signal_paths import power_tree_nets, projection_pin_nets
from ..sch.semantic_presentation import compile_semantic_presentation_contract
from ..core.sexpr_lite import child as _child, children as _children


SEMANTIC_HANDOFF_SCHEMA = "sch_semantic_analysis_handoff.v1"


def _workspace_semantic_documents(root: Path, manifest: dict[str, Any]) -> tuple[
        dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Every artifact of the semantic handoff bound in the workspace input closure, read through
    :func:`read_semantic_artifact`.

    ``({}, {})`` only when the closure binds no handoff (a board-only entry).  A bound handoff
    whose record is malformed, or any of whose artifacts is missing, stale, of an unsupported
    version or invalid, raises ``SemanticBindingInvalid``.
    """
    closure_ref = manifest.get("input_closure")
    if not isinstance(closure_ref, dict):
        return {}, {}
    closure_path = (root / str(closure_ref.get("path", "input_closure.json"))).resolve()
    if not is_within(closure_path, root):
        raise ValueError("workspace input_closure artifact path escapes workspace")
    if not closure_path.is_file():
        raise ValueError("workspace input_closure artifact is missing")
    closure = json.loads(closure_path.read_text(encoding="utf-8"))
    if not isinstance(closure, dict):
        raise ValueError("workspace input_closure artifact must be an object")
    handoff = closure.get("semantic_analysis_handoff")
    if handoff is None:
        return {}, {}
    artifact_map = handoff.get("artifacts") if isinstance(handoff, dict) else None
    if not isinstance(artifact_map, dict):
        raise SemanticBindingInvalid("the workspace binds a semantic handoff without artifacts")
    return _read_handoff_artifacts(root, artifact_map)


def _read_handoff_artifacts(root: Path, artifact_map: dict[str, Any]) -> tuple[
        dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Every handoff artifact of ``artifact_map`` (``{kind: {path, sha256}}``, paths relative to
    ``root`` or absolute), read through :func:`read_semantic_artifact`; fail closed."""
    missing = sorted(SEMANTIC_HANDOFF_ARTIFACTS - set(artifact_map))
    if missing:
        raise SemanticBindingInvalid("the bound semantic handoff lacks artifacts: "
                                     + ", ".join(missing), missing=missing)
    documents: dict[str, dict[str, Any]] = {}
    artifacts: dict[str, dict[str, Any]] = {}
    for kind in sorted(SEMANTIC_HANDOFF_ARTIFACTS):
        entry = artifact_map[kind]
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise SemanticBindingInvalid(f"the bound semantic artifact {kind} has no path",
                                         kind=kind)
        raw_path = Path(entry["path"]).expanduser()
        path = (raw_path if raw_path.is_absolute() else root / raw_path).resolve()
        if not raw_path.is_absolute() and not is_within(path, root):
            raise SemanticBindingInvalid(f"the bound semantic artifact {kind} escapes the workspace",
                                         kind=kind)
        documents[kind] = read_semantic_artifact(kind, path, entry.get("sha256"))
        artifacts[kind] = {"path": str(path), "sha256": entry["sha256"],
                           "schema_version": documents[kind]["schema_version"]}
    return documents, artifacts


def _restored_case_binding(board: Path) -> tuple[dict[str, dict[str, Any]],
                                                dict[str, dict[str, Any]]] | None:
    """The handoff a restored dataset case declares: its ``semantic`` dependencies, each kind
    named by the file's own ``schema_version``.  ``None`` when ``board`` is not in a restored
    case; ``({}, {})`` for a case without a handoff."""
    root = next((parent for parent in Path(board).resolve().parents
                 if (parent / RESTORED_CASE_FILE).is_file()), None)
    if root is None:
        return None
    case = json.loads((root / RESTORED_CASE_FILE).read_text(encoding="utf-8"))
    kinds = {version: kind for kind, version in SEMANTIC_ARTIFACT_REGISTRY.items()}
    artifact_map: dict[str, Any] = {}
    for item in case.get("dependencies") or []:
        if item.get("role") != "semantic":
            continue
        document = json.loads((root / item["layout_path"]).read_text(encoding="utf-8"))
        if document.get("schema_version") in {SEMANTIC_HANDOFF_SCHEMA, PROJECTION_SCHEMA}:
            continue  # the handoff's index and projection; the case binds the artifacts
        kind = kinds.get(str(document.get("schema_version")))
        if kind is None:
            raise SemanticBindingInvalid(f"case dependency {item['layout_path']} is not a "
                                         "semantic handoff artifact", path=item["layout_path"])
        artifact_map[kind] = {"path": item["layout_path"], "sha256": item["sha256"]}
    return _read_handoff_artifacts(root, artifact_map) if artifact_map else ({}, {})


def board_semantic_documents(board: Path) -> dict[str, dict[str, Any]]:
    """The semantic documents bound to the generation workspace that owns ``board``.

    ``{}`` only when no handoff is bound: ``board`` is outside a generation workspace (and outside
    a restored dataset case that declares one), or the workspace was entered from the board
    alone.  A bound handoff that is stale, missing, of an
    old version or invalid raises ``SemanticBindingInvalid``; callers never read that as "no
    semantics".
    """
    return _board_semantic_binding(board)[0]


def _board_semantic_binding(board: Path) -> tuple[dict[str, dict[str, Any]],
                                                  dict[str, dict[str, Any]]]:
    manifest_path = Path(board).parent / "workspace.json"
    if not manifest_path.is_file():
        return _restored_case_binding(board) or ({}, {})
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return _workspace_semantic_documents(Path(board).parent, manifest)


#: Differential pairs declared to the placement gate, kept next to the semantic handoff so the
#: automatic planners reserve the same pair corridors the gate checks.
DECLARED_PAIRS_FILE = "declared-pairs.json"
DECLARED_PAIRS_SCHEMA = "pcb_declared_pairs.v1"


def _declared_pairs_binding(board: Path) -> str | None:
    """What a declaration is valid against: the bound ``pcb_guidance`` artifact hash."""
    return (_board_semantic_binding(board)[1].get("pcb_guidance") or {}).get("sha256")


def record_declared_pairs(board: Path, pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """Make ``pairs`` the workspace's declared pairs (the complete set; ``[]`` clears it).

    Lives in ``declared-pairs.json`` beside ``workspace.json`` of the generation workspace that
    owns ``board`` (a preview projection resolves through its project board).  Outside a workspace
    nothing is written and the pairs apply to the calling gate only.
    """
    root = Path(board).parent
    if not (root / "workspace.json").is_file():
        return {"status": "not_persisted_outside_workspace", "pair_count": len(pairs)}
    path = root / DECLARED_PAIRS_FILE
    if not pairs:
        path.unlink(missing_ok=True)
        return {"status": "cleared", "path": path.name, "pair_count": 0}
    write_json_atomic(path, {"schema_version": DECLARED_PAIRS_SCHEMA,
                             "pcb_guidance_sha256": _declared_pairs_binding(board),
                             "pairs": pairs})
    return {"status": "recorded", "path": path.name, "pair_count": len(pairs)}


def workspace_declared_pairs(board: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The declared pairs persisted for ``board``'s workspace and whether they still apply.

    A declaration made against one semantic handoff is stale once the workspace binds another
    ``pcb_guidance`` (it may name the pairs differently): it is ignored, and says so, until the
    gate is given ``declared_pairs`` again.
    """
    path = Path(board).parent / DECLARED_PAIRS_FILE
    if not path.is_file():
        return [], {"status": "none"}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        pairs = document["pairs"]
        if document.get("schema_version") != DECLARED_PAIRS_SCHEMA or not isinstance(pairs, list):
            raise ValueError("unsupported declared pairs document")
    except (OSError, ValueError, TypeError, KeyError):
        return [], {"status": "unreadable", "path": path.name}
    if document.get("pcb_guidance_sha256") != _declared_pairs_binding(board):
        return [], {"status": "stale_semantic_handoff", "path": path.name,
                    "pair_count": len(pairs)}
    return pairs, {"status": "workspace", "path": path.name, "pair_count": len(pairs)}


def semantic_power_tree(documents: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The ``power_tree`` of the semantic manifest, else of the PCB guidance."""
    return next((document["power_tree"] for document in
                 (documents.get("semantic_manifest"), documents.get("pcb_guidance"))
                 if isinstance(document, dict) and isinstance(document.get("power_tree"), dict)),
                None)


def _constraint_key(constraint: dict[str, Any], index: int) -> str:
    identifier = constraint.get("constraint_id")
    if isinstance(identifier, str) and identifier:
        return identifier
    return json.dumps(constraint, sort_keys=True, separators=(",", ":")) + f"#{index}"


def _constraint_artifact_path(root: Path, reference: Any) -> Path:
    """Resolve a workspace-scoped constraint artifact reference without accepting host paths."""
    if isinstance(reference, str):
        artifact_id = reference
        path_text = None
    elif isinstance(reference, dict):
        artifact_id = reference.get("artifact_id")
        path_text = reference.get("workspace_relative_path") or reference.get("path")
    else:
        raise ValueError("constraints_artifact_ref must be an artifact_id or artifact reference object")

    if not isinstance(artifact_id, str) or not artifact_id.startswith("artifact:"):
        raise ValueError("constraints_artifact_ref must contain an artifact_id returned by the artifact API")
    if path_text is None:
        path_text = artifact_id.removeprefix("artifact:")
    if not isinstance(path_text, str):
        raise ValueError("constraints_artifact_ref path must be workspace-relative")
    relative = Path(path_text)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("constraints_artifact_ref path must stay inside the workspace")
    path = (root / relative).resolve()
    if root not in path.parents or path.suffix != ".json":
        raise ValueError("constraints_artifact_ref must point to a workspace JSON artifact")
    return path


def _read_constraint_artifact(root: Path, reference: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    path = _constraint_artifact_path(root, reference)
    if not path.is_file():
        raise ValueError("placement constraints artifact is missing")
    actual_hash = file_sha256(path)
    expected_hash = reference.get("sha256") if isinstance(reference, dict) else None
    if expected_hash is not None and str(expected_hash) != actual_hash:
        raise KicadAutoError("stale_snapshot", "placement constraints artifact hash is stale")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("placement constraints artifact is not valid JSON") from exc
    if not isinstance(document, dict) or document.get("schema_version") != "placement_constraints.v1":
        raise ValueError("constraints_artifact_ref must point to placement_constraints.v1")
    relative = path.relative_to(root).as_posix()
    metadata = {
        "artifact_id": reference.get("artifact_id", f"artifact:{relative}")
        if isinstance(reference, dict) else f"artifact:{relative}",
        "path": relative,
        "workspace_relative_path": relative,
        "sha256": actual_hash,
        "schema_version": document["schema_version"],
    }
    return document, metadata


def _resolve_workspace_placement_constraints(
    root: Path, manifest: dict[str, Any], graph: dict[str, Any],
    explicit: list[dict[str, Any]] | None,
    explicit_artifact_ref: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Resolve explicit constraints plus the fresh semantic closure bound to this workspace."""
    documents, source_artifacts = _workspace_semantic_documents(root, manifest)
    placement_artifact = manifest.get("placement_constraints")
    persisted: dict[str, Any] | None = None
    if explicit_artifact_ref is not None:
        if explicit:
            raise ValueError("supply either placement_constraints or constraints_artifact_ref, not both")
        persisted, placement_artifact = _read_constraint_artifact(root, explicit_artifact_ref)
    elif isinstance(placement_artifact, dict):
        persisted, _ = _read_bound_json(placement_artifact, "placement_constraints", root)
    elif explicit is None and (root / "placement-constraints.json").is_file():
        placement_artifact = {"artifact_id": "placement-constraints", "path": "placement-constraints.json",
                              "sha256": file_sha256(root / "placement-constraints.json"),
                              "schema_version": "placement_constraints.v1"}
        persisted, _ = _read_bound_json(placement_artifact, "placement_constraints", root)
    if documents:
        compiled = compile_semantic_placement_constraints(
            graph, documents.get("semantic_manifest"), documents.get("pcb_guidance"),
            documents.get("object_refs"), documents.get("footprint_assignment"),
            documents.get("component_roles"),
        )
    elif persisted is not None:
        compiled = persisted
    else:
        # A workspace may legitimately have no semantic handoff.  Still compile a deterministic,
        # low-confidence graph fallback so ordinary net/pad topology contributes a proximity
        # objective instead of silently producing an unconstrained placement.
        compiled = compile_semantic_placement_constraints(graph)
    constraints_by_key: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(compiled.get("constraints", [])):
        if isinstance(item, dict):
            constraints_by_key[_constraint_key(item, index)] = item
    for index, item in enumerate(explicit or []):
        if not isinstance(item, dict):
            raise ValueError("placement_constraints entries must be objects")
        constraints_by_key[_constraint_key(item, index)] = item
    guidance_items = int(compiled.get("guidance_item_count", 0))
    manifest_items = int(compiled.get(
        "manifest_item_count", int(compiled.get("semantic_item_count", 0)) - guidance_items
    ))
    semantic_items = manifest_items + guidance_items
    diagnostics = list(compiled.get("diagnostics", []))
    if explicit is not None or explicit_artifact_ref is not None:
        constraints_source = "explicit"
    elif documents or persisted is not None:
        constraints_source = "workspace_bound"
    elif int(compiled.get("inferred_constraint_count", 0) or 0) > 0:
        constraints_source = "graph_inferred"
    else:
        constraints_source = "none"
    persisted_ref = None
    if isinstance(placement_artifact, dict):
        persisted_ref = {key: placement_artifact[key] for key in
                         ("artifact_id", "path", "workspace_relative_path", "sha256", "schema_version")
                         if key in placement_artifact}
    return {
        "schema_version": "placement_constraints.v1",
        "constraints": list(constraints_by_key.values()),
        "diagnostics": diagnostics,
        "critical_diagnostics": [item for item in diagnostics
                                  if not isinstance(item, dict) or
                                  item.get("severity", "error") != "warning"],
        "semantic_item_count": semantic_items,
        "manifest_item_count": manifest_items,
        "guidance_item_count": guidance_items,
        "inferred_constraint_count": int(compiled.get("inferred_constraint_count", 0) or 0),
        "source_artifacts": source_artifacts,
        "semantic_required": bool(documents) and semantic_items > 0,
        "explicit_constraint_count": len(explicit or []),
        "constraints_source": constraints_source,
        "constraints_artifact_ref": persisted_ref,
        "constraints_sha256": (placement_artifact or {}).get("sha256")
                              if isinstance(placement_artifact, dict) else None,
    }


def workspace_placement_constraints(board: Path, graph: dict[str, Any]
                                    ) -> list[dict[str, Any]] | None:
    """The constraints ``board``'s workspace compiles for ``graph``; ``None`` off a workspace.

    ``graph`` is the board being judged, which may be a staged or projected copy of the candidate,
    so poses-dependent constraints (a ``nearest`` connector edge) follow the judged poses.
    """
    owner = workspace_of(Path(board).resolve())
    if owner is None:
        return None
    root, manifest = owner
    return _resolve_workspace_placement_constraints(root, manifest, graph, None)["constraints"]


def _persist_workspace_placement_constraints(root: Path, manifest: dict[str, Any],
                                             resolved: dict[str, Any]) -> dict[str, Any]:
    path = root / "placement-constraints.json"
    write_json_atomic(path, resolved)
    artifact_ref = {
        "artifact_id": "artifact:placement-constraints.json",
        "path": path.name, "workspace_relative_path": path.name, "sha256": file_sha256(path),
        "schema_version": resolved["schema_version"],
        "semantic_item_count": resolved["semantic_item_count"],
        "constraint_count": len(resolved["constraints"]),
    }
    manifest["placement_constraints"] = artifact_ref
    resolved["constraints_artifact_ref"] = {
        key: artifact_ref[key] for key in
        ("artifact_id", "path", "workspace_relative_path", "sha256", "schema_version")
    }
    resolved["constraints_sha256"] = artifact_ref["sha256"]
    write_json_atomic(root / "workspace.json", manifest)
    # The antenna edge/keepout constraints are part of the mechanical routing
    # binding as soon as placement publishes them.  Refresh the routing-side
    # fingerprint now, so a later route cannot consume an outline-only binding.
    candidate_ref = manifest.get("candidate_board")
    candidate = (root / str(candidate_ref.get("path"))).resolve() \
        if isinstance(candidate_ref, dict) and candidate_ref.get("path") else None
    if candidate is not None and candidate.is_file() and candidate.parent == root:
        manifest = _persist_board_routing_constraints(root, manifest, read_pcb_graph(candidate))
        write_json_atomic(root / "workspace.json", manifest)
    return manifest


def _placement_resolution_failure(root: Path, manifest: dict[str, Any], resolved: dict[str, Any],
                                  reason: str) -> dict[str, Any]:
    _persist_workspace_placement_constraints(root, manifest, resolved)
    return {"success": False, "status": "blocked", "reason": reason,
            "placement_constraints": resolved, "workspace": str(root)}


def _semantic_object_ids(documents: dict[str, dict[str, Any]]) -> set[str]:
    result: set[str] = set()

    def collect(value: Any, key: str | None = None) -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                collect(child, child_key)
        elif isinstance(value, list):
            for child in value:
                collect(child, key)
        elif (isinstance(value, str) and value.startswith("object.")
              and key in {"object_ref_id", "component_ref", "object_refs",
                          "member_object_refs", "objects"}):
            result.add(value)

    for kind in ("semantic_manifest", "constraint_set", "footprint_assignment", "pcb_guidance",
                 "component_roles"):
        collect(documents[kind])
    return result


def _semantic_readiness(coverage: dict[str, Any]) -> dict[str, Any]:
    readiness = coverage.get("readiness")
    if not isinstance(readiness, dict):
        raise ValueError("semantic_analysis_handoff coverage.readiness must be an object")
    for key in ("schematic_ready", "pcb_ready"):
        if not isinstance(readiness.get(key), bool):
            raise ValueError(
                f"semantic_analysis_handoff coverage.readiness.{key} must be boolean"
            )
    for key in ("schematic_blockers", "pcb_blockers"):
        value = readiness.get(key)
        if (not isinstance(value, list)
                or any(not isinstance(item, str) or not item for item in value)):
            raise ValueError(
                f"semantic_analysis_handoff coverage.readiness.{key} must be a string array"
            )
    return readiness


def handoff_circuit_status(schematic: Path, handoff: Path, project: dict[str, Any]) -> dict[str, Any]:
    """Compare the circuit a semantic handoff analysed with the schematic on disk.

    The handoff's projection is diffed layer by layer, so a changed part field such as MPN counts.
    A handoff without a projection binds no circuit and is never current: re-run semantic analysis.
    """
    recorded = project.get("schematic_projection_sha256")
    if not recorded:
        return {"equivalent": False,
                "reason": ("the handoff binds no schematic projection (it predates projections); "
                           "re-run semantic analysis to derive a current handoff")}
    artifact = handoff.parent / PROJECTION_FILE
    if not artifact.is_file() or file_sha256(artifact) != recorded:
        raise ValueError("semantic_analysis_handoff schematic projection is missing or hash-mismatched")
    before = json.loads(artifact.read_text(encoding="utf-8"))
    if not isinstance(before, dict) or before.get("schema_version") != PROJECTION_SCHEMA:
        raise ValueError(f"semantic_analysis_handoff projection must use {PROJECTION_SCHEMA}")
    current = schematic_projection(schematic)
    diff = diff_schematic_projections(before, current, "semantic_handoff")
    fields = sorted({name for changes in diff["read_changes"].values() for name in changes})
    revisions = diff.get("mechanical_revisions")
    return {"equivalent": diff["fresh"], "unread_changes": diff["unread_changes"],
            "reason": ("mechanical revisions require rebind_semantic_handoff" if revisions else
                       "changed fields: " + ", ".join(fields) if fields else None),
            "diff": diff, "projection": current,
            "basis": ("schematic_snapshot" if project.get("schematic_sha256") == schematic_snapshot_sha256(schematic)
                      else "field_projection"),
            "mechanical_additions": diff.get("mechanical_additions"),
            **({"classification": "rebind_needed", "mechanical_revisions": revisions} if revisions else {}),
            "electrical_fingerprint": current["fingerprints"]["electrical"]}


def _analysed_projection(schematic: Path, handoff: Path, project: dict[str, Any]
                         ) -> dict[str, Any]:
    """The circuit the handoff analysed: its bound projection, else the schematic's own (a staging
    handoff is validated before publication binds a projection)."""
    recorded = project.get("schematic_projection_sha256")
    artifact = handoff.parent / PROJECTION_FILE
    if not recorded:
        return schematic_projection(schematic)
    if not artifact.is_file() or file_sha256(artifact) != recorded:
        raise SemanticBindingInvalid("semantic_analysis_handoff schematic projection is missing "
                                     "or hash-mismatched")
    projection = json.loads(artifact.read_text(encoding="utf-8"))
    if projection.get("schema_version") != PROJECTION_SCHEMA:
        raise SemanticBindingInvalid(f"unsupported schematic projection schema: {projection.get('schema_version')}")
    return projection


def _snapshot_object_bindings(schematic: Path, documents: dict[str, dict[str, Any]]
                              ) -> list[dict[str, Any]]:
    """Bind every object the semantic artifacts name to the current schematic, as bind-final does.

    Only called once the projection proved the circuit unchanged; its parts layer is keyed by
    symbol UUID, so each object must still resolve to the UUID its object_refs row recorded.
    """
    rows = {row["object_ref_id"]: row for row in snapshot_object_refs(schematic)}
    recorded = {str(item["object_ref_id"]): item
                for item in documents["object_refs"].get("items") or []
                if isinstance(item, dict) and item.get("object_ref_id")}
    required = _semantic_object_ids(documents) | set(recorded)
    unbound = sorted(object_id for object_id in required
                     if (rows.get(object_id) or {}).get("binding_status") != "unique"
                     or (recorded.get(object_id, {}).get("uuid") not in (None, rows[object_id]["uuid"])))
    if unbound:
        raise ValueError("semantic objects no longer bind uniquely to the current schematic: "
                         + ", ".join(unbound) + "; publish a final object binding receipt")
    return [rows[object_id] for object_id in sorted(required)]


def _only_adds_symbols(diff: dict[str, Any], references: list[str]) -> bool:
    """True when the presentation change is exactly the added symbols and nothing else moved."""
    presentation = diff.get("presentation") or {}
    if not presentation:
        return False
    if set(presentation) != {"symbols"} or set(presentation["symbols"]) != {"added"}:
        return False
    added = presentation["symbols"]["added"]
    return added["count"] == len(references) and sorted(added["items"]) == sorted(references)


def _closed_outline_evidence(board: Path) -> dict[str, Any] | None:
    """A closed Edge.Cuts outline, or the user's recorded board-outline decision.

    The decision is enough to enter: the outline is drawn in the workspace (up front for
    ``fixed``, after routing for ``max_envelope``) and publication checks it against the record.
    """
    geometry = read_pcb_graph(board)["board"]
    outline = geometry.get("outline_geometry") or {}
    if outline.get("status") in {"exact", "sampled"} and outline.get("outer"):
        return {"edge_cuts": outline["status"], "outline_bbox": geometry.get("outline_bbox")}
    intent = load_intent(board)
    if intent is None:
        return None
    return {"board_outline_intent": intent["mode"],
            "size_mm": [intent["width_mm"], intent["height_mm"]]}


def _number(node: list[Any] | None) -> float | None:
    try:
        return float(node[1]) if node is not None and len(node) > 1 else None
    except (TypeError, ValueError):
        return None


def _pair_geometry_evidence(board: Path) -> dict[str, Any] | None:
    """A stackup with sized dielectrics plus a sized differential-pair preset in the project."""
    setup = _child(_load_board(board), "setup")
    stackup = _child(setup, "stackup") if setup else None
    dielectrics = [layer for layer in (_children(stackup, "layer") if stackup else [])
                   if str((_child(layer, "type") or [None, ""])[1]) in {"core", "prepreg"}
                   and (_number(_child(layer, "thickness")) or 0) > 0
                   and (_number(_child(layer, "epsilon_r")) or 0) > 0]
    project = board.with_suffix(".kicad_pro")
    if not dielectrics or not project.is_file():
        return None
    settings = (load_project_document(project).get("board") or {}).get("design_settings") or {}
    presets = [item for item in settings.get("diff_pair_dimensions") or []
               if isinstance(item, dict) and all(
                   isinstance(item.get(key), (int, float)) and item[key] > 0
                   for key in ("width", "gap"))]
    if not presets:
        return None
    return {"stackup_dielectric_layers": len(dielectrics),
            "diff_pair_presets": [{"width": item["width"], "gap": item["gap"]}
                                  for item in presets]}


#: PCB-only blockers a board can close by itself, and the evidence that closes each.  Only
#: these are ever lifted; every other blocker still needs a new semantic analysis.
BOARD_RESOLVABLE_BLOCKERS = {
    "pcb.mechanical.board_outline": _closed_outline_evidence,
    "pcb.stackup.differential_pair_geometry": _pair_geometry_evidence,
}


def _board_resolved_readiness(board: Path, readiness: dict[str, Any], coverage: dict[str, Any],
                              placement: dict[str, Any] | None) -> dict[str, Any]:
    """``readiness`` with ``pcb_ready`` granted when the board itself closes every blocker.

    Granted only when every PCB blocker and every unresolved item is a board-resolvable one
    whose evidence is present, nothing is schematic-blocked or scope-blocked, and the placement
    guidance passes the ready-handoff coverage rules.  Otherwise returned unchanged.
    """
    blockers = readiness["pcb_blockers"]
    if (readiness["pcb_ready"] or not blockers or readiness["schematic_blockers"]
            or coverage["blocked_scopes"]
            or not set(blockers) | set(coverage["unresolved_items"]) <= set(BOARD_RESOLVABLE_BLOCKERS)):
        return readiness
    if placement is None or validate_placement_coverage(placement, coverage, ready=True):
        return readiness
    resolved = []
    for item in dict.fromkeys([*blockers, *coverage["unresolved_items"]]):
        evidence = BOARD_RESOLVABLE_BLOCKERS[item](board)
        if evidence is None:
            return readiness
        resolved.append({"item": item, "evidence": evidence})
    return {**readiness, "pcb_ready": True, "pcb_blockers": [],
            "handoff_pcb_blockers": blockers, "resolved_by_board": resolved}


def inspect_semantic_analysis_handoff(schematic: Path, handoff: Path,
                                      final_object_binding_receipt: Path | None = None,
                                      verify_current_circuit: bool = True,
                                      require_confirmation_state: bool = True,
                                      *, manifest_override: dict[str, Any] | None = None,
                                      board: Path | None = None,
                                      ) -> dict[str, Any]:
    """Validate semantic-analysis freshness and immutable artifact closure.

    ``require_confirmation_state`` is the fail-closed default: a full-pipeline handoff must
    bind ``confirmation_state_sha256``.  An imported board with no generation pipeline has no
    confirmation gate to bind, so a caller that knows the handoff is imported passes
    ``require_confirmation_state=False`` and the empty confirmation state is allowed -- the
    returned ``confirmation_state.status`` then reads ``absent`` instead of ``bound``, so no
    downstream reader can mistake it for a reviewed confirmation.

    With ``board``, a handoff that is not ``pcb_ready`` only because of PCB-only facts the board
    now carries (``BOARD_RESOLVABLE_BLOCKERS``) is reported ``pcb_ready`` with
    ``readiness.resolved_by_board`` naming each lifted item and its board evidence.
    """
    schematic_path = schematic.expanduser().resolve()
    handoff_path = handoff.expanduser().resolve()
    if not schematic_path.is_file() or schematic_path.suffix != ".kicad_sch":
        raise ValueError("schematic must be an existing .kicad_sch")
    if not handoff_path.is_file():
        raise ValueError("semantic_analysis_handoff must be an existing file")
    if manifest_override is None:
        try:
            manifest = json.loads(handoff_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("semantic_analysis_handoff must contain valid JSON") from exc
    else:
        # Rebind validation sometimes needs to test an in-memory manifest against the previous
        # immutable artifact bundle.  Do not materialize a temporary mapping file merely to
        # exercise the normal inspector; the handoff path remains the authoritative parent for
        # relative artifact resolution and hashing.
        manifest = manifest_override
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SEMANTIC_HANDOFF_SCHEMA:
        raise ValueError(f"semantic_analysis_handoff must use {SEMANTIC_HANDOFF_SCHEMA}")
    if not isinstance(manifest.get("analysis_id"), str) or not manifest["analysis_id"]:
        raise ValueError("semantic_analysis_handoff analysis_id is missing")
    if manifest.get("state") not in {"ready", "partial", "blocked", "failed"}:
        raise ValueError("semantic_analysis_handoff state is invalid")
    project = manifest.get("project")
    if not isinstance(project, dict) or not isinstance(project.get("schematic_sha256"), str):
        raise ValueError("semantic_analysis_handoff does not bind schematic_sha256")
    if not isinstance(manifest.get("input_hashes"), dict):
        raise ValueError("semantic_analysis_handoff input_hashes must be an object")
    bound_inputs = manifest.get("bound_inputs", {})
    for kind in manifest.get("recover_input_kinds", []):
        if kind not in bound_inputs:
            raise ValueError(f"unbound recover input: {kind}")
    for kind, relative in bound_inputs.items():
        bound = (handoff_path.parent / relative).resolve()
        if (not is_within(bound, handoff_path.parent) or not bound.is_file() or
                file_sha256(bound) != manifest["input_hashes"].get(kind)):
            raise ValueError(f"bound input missing or hash-mismatched: {kind}")
    has_confirmation_state = (isinstance(manifest.get("confirmation_state_sha256"), str)
                              and bool(manifest["confirmation_state_sha256"]))
    if not has_confirmation_state and require_confirmation_state:
        raise ValueError("semantic_analysis_handoff does not bind confirmation state")
    confirmation_projection = manifest.get("confirmation_state_projection")
    if has_confirmation_state and confirmation_projection is not None:
        if (not isinstance(confirmation_projection, dict)
                or not isinstance(confirmation_projection.get("items"), list)):
            raise ValueError("semantic_analysis_handoff confirmation projection is invalid")
        projection_hash = confirmation_projection_sha256(confirmation_projection)
        if projection_hash != manifest["confirmation_state_sha256"]:
            raise ValueError("semantic_analysis_handoff confirmation projection hash mismatch")
    current_schematic_hash = schematic_snapshot_sha256(schematic_path)

    root = handoff_path.parent
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("semantic_analysis_handoff artifacts must be an array")
    resolved: dict[str, dict[str, str]] = {}
    documents: dict[str, dict[str, Any]] = {}
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ValueError("semantic_analysis_handoff artifact must be an object")
        kind, relative = artifact.get("kind"), artifact.get("path")
        if not isinstance(kind, str) or not kind or kind in resolved:
            raise ValueError(f"invalid or duplicate semantic artifact kind: {kind!r}")
        if not isinstance(relative, str) or not relative:
            raise ValueError(f"semantic artifact {kind} path is missing")
        path = (root / relative).resolve()
        if not is_within(path, root):
            raise SemanticBindingInvalid(f"semantic artifact {kind} path escapes the handoff",
                                         kind=kind)
        if kind not in SEMANTIC_HANDOFF_ARTIFACTS:
            raise SemanticBindingInvalid(f"{kind!r} is not a semantic handoff artifact kind",
                                         kind=kind)
        schema_version = semantic_artifact_schema(kind)
        if artifact.get("schema_version") != schema_version:
            raise SemanticBindingInvalid(
                f"semantic artifact {kind} is bound as {artifact.get('schema_version')!r}, "
                f"not {schema_version}; regenerate the handoff", kind=kind)
        document = read_semantic_artifact(kind, path, artifact.get("sha256"))
        documents[kind] = document
        resolved[kind] = {"path": str(path), "sha256": artifact["sha256"],
                          "schema_version": schema_version}
    missing = sorted(SEMANTIC_HANDOFF_ARTIFACTS - set(resolved))
    if missing:
        raise SemanticBindingInvalid(
            f"semantic_analysis_handoff missing required artifacts: {', '.join(missing)}",
            missing=missing)
    presentation_contract = compile_semantic_presentation_contract(
        documents["semantic_manifest"]
    )
    if not presentation_contract["valid"]:
        raise ValueError(
            "semantic presentation contract invalid: "
            + "; ".join(presentation_contract["errors"])
        )
    circuit = (handoff_circuit_status(schematic_path, handoff_path, project)
               if verify_current_circuit else {})
    mechanical = circuit.get("mechanical_additions")
    if circuit.get("mechanical_revisions"):
        raise KicadAutoError("stale_snapshot", "mechanical parts changed; rebind_semantic_handoff "
                             "must refresh the object references and footprint assignments")
    if circuit.get("equivalent") is False and mechanical is None:
        raise KicadAutoError("stale_snapshot", "semantic_analysis_handoff is stale: " + (
            circuit.get("reason") or "the circuit changed since analysis (" + ", ".join(
                layer for layer in circuit["diff"]["changed_layers"]
                if layer in ELECTRICAL_LAYERS) + ")"))
    binding_receipt: dict[str, Any] | None = None
    binding_receipt_path: Path | None = None
    derived_bindings: list[dict[str, Any]] | None = None
    # Parts that join no net (pinless mounting holes) were added after the analysis. The core
    # analysed the final schematic itself, and adding those symbols is the only change, so every
    # bound object is still where the core recorded it; no receipt can add anything.
    carried_forward = (mechanical is not None and final_object_binding_receipt is None
                       and _only_adds_symbols(circuit["diff"], mechanical["references"]))
    if (project["schematic_sha256"] != current_schematic_hash and not carried_forward
            and final_object_binding_receipt is None
            and circuit.get("basis") == "field_projection"):
        # The projection proved the analysed circuit is the one on disk, so the edit was
        # presentation only (plus any parts that join no net): bind the objects here instead of
        # asking for a receipt.
        derived_bindings = _snapshot_object_bindings(schematic_path, documents)
    elif project["schematic_sha256"] != current_schematic_hash and not carried_forward:
        if final_object_binding_receipt is None:
            raise ValueError(
                "semantic core predates final presentation; final_object_binding_receipt is required"
            )
        binding_receipt_path = final_object_binding_receipt.expanduser().resolve()
        if not binding_receipt_path.is_file():
            raise ValueError("final_object_binding_receipt must be an existing file")
        binding_receipt = read_semantic_document("object_binding_receipt", binding_receipt_path)
        expected_receipt = {
            "analysis_id": manifest["analysis_id"],
            "semantic_handoff_sha256": file_sha256(handoff_path),
            "schematic_sha256": current_schematic_hash,
        }
        for key, expected in expected_receipt.items():
            if str(binding_receipt.get(key, "")) != expected:
                raise ValueError(f"final_object_binding_receipt {key} mismatch")
        try:
            bindings = normalize_binding_document(
                binding_receipt, label="final_object_binding_receipt",
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        binding_ids = [item["object_ref_id"] for item in bindings]
        if len(set(binding_ids)) != len(binding_ids):
            raise ValueError("final_object_binding_receipt contains duplicate object bindings")
        missing_bindings = sorted(_semantic_object_ids(documents) - set(binding_ids))
        if missing_bindings:
            raise ValueError(
                "final_object_binding_receipt is missing semantic objects: "
                + ", ".join(missing_bindings)
            )

    coverage = manifest.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("status") not in {"complete", "partial", "blocked"}:
        raise KicadAutoError("semantic_handoff_coverage_mismatch", "semantic_analysis_handoff coverage status is invalid")
    for key in ("covered_scopes", "degraded_scopes", "blocked_scopes", "unresolved_items"):
        value = coverage.get(key)
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise KicadAutoError("semantic_handoff_coverage_mismatch", f"semantic_analysis_handoff coverage.{key} must be a string array")
        if len(set(value)) != len(value):
            raise KicadAutoError("semantic_handoff_coverage_mismatch", f"semantic_analysis_handoff coverage.{key} repeats an entry")
    readiness = _semantic_readiness(coverage)
    if manifest["state"] == "ready" and coverage["status"] != "complete":
        raise KicadAutoError("semantic_handoff_coverage_mismatch", "ready semantic_analysis_handoff requires complete coverage")
    if manifest["state"] == "ready" and not readiness["pcb_ready"]:
        raise ValueError("ready semantic_analysis_handoff requires pcb_ready")
    guidance = documents["pcb_guidance"]
    coverage_artifact = documents["coverage"]
    for key in (
        "status", "covered_scopes", "degraded_scopes",
        "blocked_scopes", "unresolved_items", "readiness",
    ):
        if coverage_artifact.get(key) != coverage.get(key):
            raise KicadAutoError("semantic_handoff_coverage_mismatch", f"coverage artifact does not match handoff coverage: {key}")
    if coverage_artifact.get("placement_scopes") != guidance.get("placement_scopes"):
        raise KicadAutoError("semantic_handoff_coverage_mismatch", "coverage artifact placement_scopes do not match pcb_guidance")
    placement = validate_pcb_guidance(
        guidance, documents["object_refs"], documents["source_refs"],
        documents["footprint_assignment"], schematic_components(schematic_path),
        documents["component_roles"], signal_intent=documents["signal_intent"],
        nets=projection_pin_nets(circuit.get("projection")
                                 or _analysed_projection(schematic_path, handoff_path, project)),
        power_nets=power_tree_nets(semantic_power_tree(documents)),
    )
    if placement["errors"]:
        raise ValueError("invalid authoritative PCB placement guidance: " + "; ".join(placement["errors"]))
    coverage_errors = validate_placement_coverage(
        placement, coverage, ready=readiness["pcb_ready"],
    )
    if coverage_errors:
        raise KicadAutoError("semantic_handoff_coverage_mismatch", "invalid PCB placement coverage: " + "; ".join(coverage_errors))
    if board is not None:
        readiness = _board_resolved_readiness(board, readiness, coverage, placement)
    return {
        "schema_version": SEMANTIC_HANDOFF_SCHEMA,
        "analysis_id": manifest["analysis_id"],
        "state": manifest["state"],
        "path": str(handoff_path),
        "sha256": file_sha256(handoff_path),
        "schematic_sha256": current_schematic_hash,
        "unread_changes": circuit.get("unread_changes", {}),
        "electrical_fingerprint": circuit.get("electrical_fingerprint"),
        "freshness_basis": (
            "semantic_core_plus_final_object_binding_receipt" if binding_receipt is not None
            else "field_projection" if derived_bindings is not None
            else "semantic_core_plus_mechanical_additions" if mechanical is not None
            else "semantic_core_snapshot"),
        "derived_object_binding_count": (len(derived_bindings) if derived_bindings is not None
                                         else None),
        "mechanical_additions": mechanical["references"] if mechanical is not None else [],
        "final_object_binding_receipt": (
            {"path": str(binding_receipt_path), "sha256": file_sha256(binding_receipt_path)}
            if binding_receipt_path else None
        ),
        "confirmation_state": {
            "status": "bound" if has_confirmation_state else "absent",
            "reason": (None if has_confirmation_state
                       else "confirmation_state_sha256 not supplied by imported/partial handoff"),
        },
        "coverage": coverage,
        "readiness": readiness,
        "placement_scope_status": placement["scope_status"],
        "signal_path_closure": placement["signal_paths"],
        "artifacts": resolved,
    }


def derive_object_binding_receipt(schematic: Path, handoff: Path) -> dict[str, Any]:
    """An ``object_binding_receipt.v1`` binding ``handoff`` to the schematic bytes on disk.

    A presentation edit after the analysis leaves the handoff fresh by its projection, but a
    published generation bundle records which objects of the final bytes the semantic objects are.
    The inspector refuses a changed circuit, so every object binds from the snapshot itself.
    """
    validated = inspect_semantic_analysis_handoff(schematic, handoff)
    documents = {kind: read_semantic_artifact(kind, Path(item["path"]), item["sha256"])
                 for kind, item in validated["artifacts"].items()}
    return object_binding_receipt(
        analysis_id=validated["analysis_id"], handoff_path=handoff, schematic=schematic,
        rows=_snapshot_object_bindings(schematic, documents), required_ids=set())


def inspect_manual_update_correspondence(schematic: Path, board: Path) -> dict[str, Any]:
    schematic_path = schematic.expanduser().resolve()
    board_path = board.expanduser().resolve()
    if not schematic_path.is_file() or schematic_path.suffix != ".kicad_sch":
        raise ValueError("schematic must be an existing .kicad_sch")
    if not board_path.is_file() or board_path.suffix != ".kicad_pcb":
        raise ValueError("board must be an existing .kicad_pcb")
    topology = generate_netlist(schematic_path)["topology"]
    graph = read_pcb_graph(board_path)
    footprints: dict[str, list[dict[str, Any]]] = {}
    pads: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for footprint in graph["objects"]["footprints"]:
        footprints.setdefault(footprint["reference"], []).append(footprint)
    for pad in graph["objects"]["pads"]:
        pads.setdefault((pad["reference"], pad["number"]), []).append(pad)

    missing_footprints: list[str] = []
    ambiguous_footprints: list[str] = []
    footprint_mismatches: list[dict[str, str]] = []
    schematic_refs: set[str] = set()
    for component in topology.get("components", []):
        reference = str(component.get("reference", ""))
        if not reference or reference.startswith("#"):
            continue
        schematic_refs.add(reference)
        matched = footprints.get(reference, [])
        if not matched:
            missing_footprints.append(reference)
        elif len(matched) > 1:
            ambiguous_footprints.append(reference)
        elif component.get("footprint") and matched[0].get("library_id") != component["footprint"]:
            footprint_mismatches.append({"reference": reference,
                                         "schematic": component["footprint"],
                                         "board": matched[0].get("library_id", "")})

    missing_pads: list[dict[str, str]] = []
    ambiguous_pads: list[dict[str, str]] = []
    net_mismatches: list[dict[str, str]] = []
    checked_nodes = 0
    for net in topology.get("nets", []):
        expected_net = str(net.get("name", ""))
        for node in net.get("nodes", []):
            reference, pin = str(node.get("reference", "")), str(node.get("pin", ""))
            if reference.startswith("#"):
                continue
            checked_nodes += 1
            matched = pads.get((reference, pin), [])
            target = {"reference": reference, "pin": pin, "schematic_net": expected_net}
            if not matched:
                missing_pads.append(target)
            else:
                board_nets = {str(pad.get("net_name", "")) for pad in matched}
                if len(board_nets) > 1:
                    ambiguous_pads.append({**target, "board_nets": sorted(board_nets)})
                elif board_nets != {expected_net}:
                    net_mismatches.append({**target, "board_net": next(iter(board_nets))})

    blockers = []
    for code, items in (("missing_footprints", missing_footprints),
                        ("ambiguous_footprints", ambiguous_footprints),
                        ("footprint_mismatches", footprint_mismatches),
                        ("missing_pads", missing_pads), ("ambiguous_pads", ambiguous_pads),
                        ("net_mismatches", net_mismatches)):
        if items:
            blockers.append(code)
    board_only = sorted(reference for reference in footprints if reference not in schematic_refs)
    return {
        "success": True,
        "schema_version": "schematic_board_correspondence.v1",
        "schematic": {"path": str(schematic_path), "sha256": schematic_snapshot_sha256(schematic_path)},
        "board": {"path": str(board_path), "sha256": file_sha256(board_path)},
        "correspondence_ok": not blockers,
        "blockers": blockers,
        "counts": {"schematic_components": len(schematic_refs), "checked_nodes": checked_nodes,
                   "board_footprints": len(graph["objects"]["footprints"]),
                   "board_pads": len(graph["objects"]["pads"])},
        "details": {"missing_footprints": missing_footprints,
                    "ambiguous_footprints": ambiguous_footprints,
                    "footprint_mismatches": footprint_mismatches,
                    "missing_pads": missing_pads, "ambiguous_pads": ambiguous_pads,
                    "net_mismatches": net_mismatches,
                    "board_only_references": board_only},
    }
