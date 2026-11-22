"""Resolve PCB workspace boards and build compact, cached workspace receipts."""

from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_pad_aliases import (
    PadAliasError,
    build_pcb_object_alias_registry,
    pcb_object_alias_for_object_id,
    resolve_pcb_object_ref,
)
from .response_profiles import _candidate_project_receipt, slim_artifact_ref
from ..core.fileio import write_bytes_atomic
from ..core.hash_utils import canonical_json_bytes



_TEMPLATE_MANIFEST_CACHE_ENV = "KICAD_AUTO_TEMPLATE_MANIFEST"
_TEMPLATE_MANIFEST_CACHE_SCHEMA = "pcb_generation_capabilities_cache.v1"
_TEMPLATE_MANIFEST_FILE = "template-manifest.json"
_TEMPLATE_MANIFEST_MEMO: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}


def workspace_candidate_board(workspace_path: str) -> Path:
    """The candidate board a workspace tool resolves net names against."""
    root = Path(workspace_path).expanduser().resolve()
    manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    return root / manifest["candidate_board"]["path"]


def candidate_workspace(board: Path) -> tuple[Path, dict[str, Any]] | None:
    """``(root, manifest)`` of the generation workspace whose candidate ``board`` is, else ``None``.

    A workspace keeps its candidate at its root next to ``workspace.json``; any other board
    (the active board, a projection or scratch copy beside the candidate) is not the candidate.
    """
    root = Path(board).expanduser().resolve().parent
    try:
        manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
        candidate = (root / manifest["candidate_board"]["path"]).resolve()
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return (root, manifest) if candidate == Path(board).expanduser().resolve() else None


def workspace_entry_receipt(result: dict[str, Any], response_profile: str) -> dict[str, Any]:
    """Project a workspace-entry result to a compact receipt.

    Workspace creation returns the full manifest (with every patch/checkpoint
    record, the DRC baseline and the generation inputs) that is already persisted
    in ``workspace.json``; echoing it back to the model restates backend state it
    can re-read by path and hash.  The compact receipt keeps the identity (paths,
    hashes, counts, artifact refs) and drops the manifest body.  Blocked entries
    always return full detail -- that is the one case where the detail *is* the
    answer.  ``full`` opts back into the raw result.
    """
    if response_profile == "full" or not result.get("success"):
        return {**result, "response_profile": response_profile}
    manifest = result.get("manifest") if isinstance(result.get("manifest"), dict) else {}
    closure = result.get("input_closure") if isinstance(result.get("input_closure"), dict) else {}
    design_rules = manifest.get("design_rules") if isinstance(manifest.get("design_rules"), dict) else {}
    binding = manifest.get("workspace_binding") if isinstance(manifest.get("workspace_binding"), dict) else {}
    binding_receipt = {
        key: binding.get(key) for key in ("schema_version", "scope_type", "closure_status",
                                          "template_status", "semantic_status", "binding_sha256")
        if binding.get(key) is not None
    }
    for key in ("entry_board", "template_manifest", "semantic_handoff"):
        value = binding.get(key)
        if isinstance(value, dict):
            binding_receipt[key] = {field: value[field] for field in ("role", "path", "sha256")
                                    if field in value}
    # Board identity keeps its workspace-relative path but drops the sha256 binding token;
    # the artifact refs keep identity+location and drop the hash + absolute path.
    boards = {
        key: {field: manifest[key][field] for field in ("path",)
              if field in manifest[key]}
        for key in ("candidate_board", "active_board") if key in manifest
    }
    return {
        "success": True,
        "workspace": result.get("workspace"),
        "state": manifest.get("state") or result.get("state"),
        "generation_id": manifest.get("generation_id"),
        "milestone": manifest.get("milestone"),
        "entry_kind": closure.get("entry_kind"),
        "entry_board": manifest.get("entry_board"),
        "workspace_binding": binding_receipt,
        "semantic_status": closure.get("semantic_status"),
        **({"resolved_by_board": [entry["item"] for entry in closure["resolved_by_board"]]}
           if closure.get("resolved_by_board") else {}),
        "response_profile": response_profile,
        "boards": boards,
        "candidate_project": _candidate_project_receipt(manifest),
        "design_rules": {"source": design_rules.get("source"),
                         "file_count": len(design_rules.get("files") or [])},
        **({"published_project_rules": {
            key: (manifest["published_project_rules"].get(key) if key == "status" else
                  [item["path"] if isinstance(item, dict) else item
                   for item in manifest["published_project_rules"].get(key) or []])
            for key in ("status", "restored", "changed")}}
           if isinstance(manifest.get("published_project_rules"), dict)
           and manifest["published_project_rules"].get("status") not in {None, "no_publications"}
           else {}),
        "counts": {"placement_constraints": (manifest.get("placement_constraints") or {}).get("constraint_count", 0),
                   "patches": len(manifest.get("patches") or []),
                   "checkpoints": len(manifest.get("checkpoints") or [])},
        "artifacts": {
            key: slim_artifact_ref(manifest.get(key))
            for key in ("pcb_graph", "generation_input", "input_closure",
                        "placement_constraints")
        },
    }


def _template_manifest_cache_root() -> Path | None:
    """Locate the cross-run capability-manifest cache, or None when switched off."""
    configured = os.environ.get(_TEMPLATE_MANIFEST_CACHE_ENV)
    if configured is not None:
        stripped = configured.strip()
        if not stripped or stripped.casefold() in {"0", "off", "false", "none"}:
            return None
        return Path(stripped).expanduser()
    return Path.home() / ".kicad-auto" / "cache"


def _load_template_manifest_cache() -> dict[str, Any] | None:
    root = _template_manifest_cache_root()
    if root is None:
        return None
    try:
        payload = json.loads((root / _TEMPLATE_MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != _TEMPLATE_MANIFEST_CACHE_SCHEMA:
        return None
    stamp = payload.get("stamp")
    manifest = payload.get("manifest")
    if not isinstance(stamp, dict) or not isinstance(manifest, dict):
        return None
    return {"stamp": stamp, "manifest": manifest}


def _write_template_manifest_cache(stamp: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Best-effort atomic write; a read-only or full cache must never break the tool."""
    root = _template_manifest_cache_root()
    if root is None:
        return
    payload = {
        "schema_version": _TEMPLATE_MANIFEST_CACHE_SCHEMA,
        "stamp": stamp,
        "manifest": manifest,
    }
    try:
        write_bytes_atomic(root / _TEMPLATE_MANIFEST_FILE, canonical_json_bytes(payload) + b"\n")
    except OSError:
        return


@lru_cache(maxsize=1)
def capability_code_fingerprint() -> str:
    """sha256 over this package's ``.py`` sources, computed once per process (~10 ms).

    The capability manifest is hand-authored in Python and derived from the op unions and
    constants in the package, so an edit that keeps ``__version__`` must still invalidate the
    cross-run cache.  The Rust sidecar binary is not hashed: nothing in the manifest is read from it.
    """
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        try:
            content = path.read_bytes()
        except OSError:
            continue
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def _template_manifest_memo_key(stamp: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((str(key), str(value)) for key, value in stamp.items()))


def template_manifest_lookup(stamp: dict[str, Any]) -> dict[str, Any] | None:
    """Return the memoized/cached full manifest for this stamp, or None to rebuild it."""
    memo_key = _template_manifest_memo_key(stamp)
    memoized = _TEMPLATE_MANIFEST_MEMO.get(memo_key)
    if memoized is not None:
        return memoized
    cached = _load_template_manifest_cache()
    if cached is not None and cached["stamp"] == stamp:
        _TEMPLATE_MANIFEST_MEMO[memo_key] = cached["manifest"]
        return cached["manifest"]
    return None


def template_manifest_store(stamp: dict[str, Any], manifest: dict[str, Any]) -> None:
    _TEMPLATE_MANIFEST_MEMO[_template_manifest_memo_key(stamp)] = manifest
    _write_template_manifest_cache(stamp, manifest)


def envelope_offset(footprint: dict[str, Any]) -> dict[str, float] | None:
    """Return the footprint-local vector from its origin to its placement-envelope centre.

    A KiCad footprint origin is wherever the library author put it, which for a two-pad switch or
    a right-angle receptacle is routinely a pad rather than the body centre.  Without this an agent
    that positions by ``position`` and reasons about extent by ``bbox`` silently accumulates that
    offset.  It is expressed in the local frame, so it is independent of the current rotation.
    """
    envelope = footprint.get("placement_envelope")
    local = envelope.get("local_bbox") if isinstance(envelope, dict) else None
    if not isinstance(local, dict) or not all(
            isinstance(local.get(key), (int, float)) for key in
            ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")):
        return None
    return {"x": round((local["min_x_mm"] + local["max_x_mm"]) / 2, 6),
            "y": round((local["min_y_mm"] + local["max_y_mm"]) / 2, 6)}


def placement_envelope_compact(footprint: dict[str, Any],
                                alias_registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return placed occupancy geometry without the land pattern's per-pad polygons.

    ``projection="full", include_geometry=True`` is the only other way to obtain exact courtyard
    geometry, and it also emits every pad polygon twice (local and placed).  On a dense connector
    that is an order of magnitude more tokens than the occupancy question actually needs, which
    makes the exact-geometry route more expensive than guessing from the bbox.

    The footprint is named by its ``reference`` and each embedded keepout by its compact
    ``keepout:<reference>:<i>`` id; raw ``object_id``/UUIDs are never sent to the AI.

    ``placed_geometry`` is the whole enforced envelope -- the courtyard plus every protruding pad,
    fab body and silk outline -- and ``polygon_roles`` names each polygon in order, so the bare
    courtyard is the ``courtyard`` members alone.  ``diagnostics`` reports the library defect.
    """
    envelope = footprint.get("placement_envelope")
    envelope = envelope if isinstance(envelope, dict) else {}
    position = footprint.get("position") if isinstance(footprint.get("position"), dict) else {}
    keepout_entries = []
    for keepout in footprint.get("footprint_keepouts", []):
        if not isinstance(keepout, dict):
            continue
        entry = {"layers": keepout.get("layers"), "layer": keepout.get("layer"),
                 "forbid": keepout.get("forbid"),
                 "placed_outline": keepout.get("placed_outline")}
        alias = pcb_object_alias_for_object_id(alias_registry, keepout.get("object_id"))
        if alias:
            entry["alias"] = alias
        keepout_entries.append(entry)
    return {
        "reference": footprint.get("reference"),
        "layer": footprint.get("layer"),
        "position": {"x_mm": position.get("x_mm"), "y_mm": position.get("y_mm")},
        "rotation_deg": footprint.get("rotation_deg"),
        "locked": footprint.get("locked"),
        "bbox": footprint.get("bbox"),
        "envelope_offset_mm": envelope_offset(footprint),
        "placement_envelope": {
            "source": envelope.get("source"), "status": envelope.get("status"),
            "reason_codes": envelope.get("reason_codes"),
            "envelope_source": envelope.get("envelope_source"),
            "placed_geometry": envelope.get("placed_geometry"),
            "polygon_roles": envelope.get("polygon_roles"),
            "diagnostics": [{key: value for key, value in item.items() if key != "local_bbox"}
                            for item in envelope.get("diagnostics") or []],
        },
        "footprint_keepouts": keepout_entries,
    }


def resolve_zone_target(candidate: Path, target: Any) -> dict[str, Any]:
    """Resolve an ``update_zone`` target that names its zone by compact alias.

    ``read_pcb_generation_graph_slice(kinds=["zones"], projection="zone_ref_compact")``
    hands back ``zone:<net>:<layer>:<i>`` and nothing else, so that alias has to be a
    legal target here -- otherwise the only way to obtain an ``object_id`` is
    ``projection="full"``, which drags every zone's ``filled_polygons`` through the
    envelope (149 KB on the r1 test board, over the single-response limit).  This is the
    same contract as pad aliases: the model writes the alias, the backend resolves it,
    and an unknown or ambiguous alias fails closed with a typed ``error_code``
    (``unknown_object_reference`` / ``ambiguous_object_reference`` / ``no_such_object``)
    instead of reaching the native resolver as ``matched 0 objects``.
    """
    if not isinstance(target, dict):
        raise PadAliasError("unknown_object_reference",
                            "zone target must be an object with object_id, alias or kicad_uuid")
    if target.get("kicad_uuid"):
        return target
    value = target.get("object_id") or target.get("object_ref_id") or target.get("alias")
    if not isinstance(value, str) or not value.strip():
        raise PadAliasError("unknown_object_reference",
                            "zone target must carry object_id, alias or kicad_uuid")
    # No canonical-id fast path: a well-formed ``kind:<token>`` that is not a zone (or is a
    # stale zone id) has to fail here with a typed code rather than reach the native
    # resolver as an untyped "matched 0 objects".
    graph = read_pcb_graph(candidate)
    registry = build_pcb_object_alias_registry(graph)
    object_id = resolve_pcb_object_ref(graph, value, registry)
    if registry.get("kind_of", {}).get(object_id) != "zone":
        raise PadAliasError(
            "not_a_zone",
            f"{value} resolves to {object_id}, which is not a zone; "
            "use a zone:<net>:<layer>:<i> alias from projection=\"zone_ref_compact\"")
    resolved = {key: item for key, item in target.items() if key != "alias"}
    resolved["object_id"] = object_id
    return resolved
