"""Cheap, fail-closed checks that must precede schematic source work."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from ..core.cli import kicad_version, schematic_format_version
from ..core.library_tables import kicad_config_version
from ..sch.library_index import library_index_status
from ..pcb.project_init import validate_kicad_project
from ..sch.confirmation_projection import CONFIRMATION_QUEUE
from ..sch.confirmation_rules import supersession_index, unverified_transcriptions


SUPPORTED_KICAD_MAJORS = {11}
BLOCKING_CONFIRMATION_LEVELS = {"blocks_generation", "blocks_sch2pcb", "blocks_release"}
MODEL_ROUNDTRIP_PLAN = {
    "schema_version": "schematic_generation_model_roundtrip_plan.v3",
    "target": 7,
    "allowed_range": {"minimum": 7, "maximum": 9},
    "repair_reserve": 2,
    "counting_unit": "model_visible_batch",
    "stages": [
        "requirements_sources_libraries_workflow",
        "topology_transaction_and_verification",
        "semantic_analysis_and_source_binding",
        "presentation_transaction_and_lint",
        "final_semantic_rebind_and_object_binding",
        "evidence_closure_and_final_verification",
        "immutable_publish_and_independent_review",
    ],
    "overflow_action": "stop_and_publish_resumable_state",
}


def _check(name: str, passed: bool, **evidence: Any) -> dict[str, Any]:
    return {"name": name, "passed": passed, **evidence}


def _project_format(project_path: Path) -> dict[str, Any]:
    validation = validate_kicad_project(project_path)
    return _check("project_format", validation.pop("valid"), format="kicad_pro_json", **validation)


def _confirmation_state(project_root: Path) -> dict[str, Any]:
    path = project_root / CONFIRMATION_QUEUE
    if not path.exists():
        return _check("blocking_confirmations", True, path=str(path),
                      queue_present=False, blocking_ids=[])
    try:
        queue = json.loads(path.read_text(encoding="utf-8"))
        items = queue["items"]
        if not isinstance(items, list):
            raise ValueError("items must be an array")
        superseded = supersession_index(items)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        return _check("blocking_confirmations", False, path=str(path),
                      reason="invalid_confirmation_queue", detail=str(exc))
    active = [item for item in items if isinstance(item, dict)
              and str(item.get("confirmation_id")) not in superseded]
    blocking_ids = [
        str(item.get("confirmation_id", "<missing-id>"))
        for item in active
        if item.get("status") in {"open", "stale"}
        and item.get("blocking_level") in BLOCKING_CONFIRMATION_LEVELS
    ]
    # Informational: decisions bind their cited source, so these tables must be read from the
    # source rather than copied from the confirmation evidence.
    unverified = {str(item.get("confirmation_id")): unverified_transcriptions(item)
                  for item in active if unverified_transcriptions(item)}
    return _check("blocking_confirmations", not blocking_ids, path=str(path),
                  queue_present=True, blocking_ids=blocking_ids,
                  superseded_confirmation_ids=dict(sorted(superseded.items())),
                  unverified_transcriptions=unverified)


def run_schematic_generation_preflight(
    project_path: str | Path,
    schematic_path: str | Path,
    *,
    version_provider: Callable[[], str] = kicad_version,
    format_provider: Callable[[], int] = schematic_format_version,
    footprint_index_provider: Callable[..., dict[str, Any]] = library_index_status,
    symbol_index_provider: Callable[..., dict[str, Any]] = library_index_status,
) -> dict[str, Any]:
    """Return the complete go/no-go result before downloads or component parsing."""
    project = Path(project_path).expanduser().resolve()
    schematic = Path(schematic_path).expanduser().resolve()
    project_root = project.parent
    checks = []
    try:
        version = version_provider()
        major = int(version.split(".", 1)[0])
        config_version = kicad_config_version(version)
        native_format = format_provider()
        supported = major in SUPPORTED_KICAD_MAJORS or version.startswith("10.99.")
        checks.append(_check("kicad_version", supported,
                             kicad_version=version, kicad_major=major,
                             native_schematic_format=native_format,
                             supported_majors=sorted(SUPPORTED_KICAD_MAJORS)))
    except Exception as exc:
        major = None
        config_version = None
        checks.append(_check("kicad_version", False,
                             reason="kicad_version_unavailable_or_unsupported", detail=str(exc),
                             supported_majors=sorted(SUPPORTED_KICAD_MAJORS)))
    checks.append(_project_format(project))
    checks.append(_check("schematic_target", schematic.suffix == ".kicad_sch", path=str(schematic),
                         reason=None if schematic.suffix == ".kicad_sch"
                         else "schematic_path_must_end_in_kicad_sch"))
    if major is None:
        checks.append(_check("footprint_index", False, reason="kicad_major_unavailable"))
    else:
        try:
            index = footprint_index_provider("footprint", project, version)
            index_ok = (index.get("kind") == "footprint" and index.get("kicad_major") == major
                        and index.get("config_version") == config_version
                        and isinstance(index.get("library_index_hash"), str)
                        and bool(index["library_index_hash"]) and int(index.get("count", 0)) > 0)
            checks.append(_check("footprint_index", index_ok, count=index.get("count", 0),
                                 library_index_hash=index.get("library_index_hash"),
                                 kicad_major=index.get("kicad_major"), config_version=index.get("config_version"),
                                 reason=None if index_ok else "empty_stale_or_invalid_footprint_index"))
        except Exception as exc:
            checks.append(_check("footprint_index", False, reason="footprint_index_unavailable",
                                 detail=str(exc)))
    checks.append(_confirmation_state(project_root))
    blocking_reasons = [check["name"] for check in checks if not check["passed"]]
    footprint_check = next(
        (check for check in checks if check.get("name") == "footprint_index"),
        {"passed": False},
    )
    symbol_index: dict[str, Any]
    if major is None:
        symbol_index = {"kind": "symbol", "count": 0, "library_index_hash": None,
                        "kicad_major": None, "status": "blocked"}
    else:
        try:
            symbol_index = symbol_index_provider("symbol", project, version)
            symbol_index = {
                **symbol_index,
                "status": "ready" if symbol_index.get("library_index_hash") else "blocked",
            }
        except Exception as exc:
            # The footprint index remains the preflight gate for backwards compatibility.  A
            # missing symbol index is recorded so later refresh calls can make an explicit
            # decision, but it does not silently invalidate an otherwise valid preflight.
            symbol_index = {
                "kind": "symbol", "count": 0, "library_index_hash": None,
                "kicad_major": major, "status": "unavailable", "detail": str(exc),
            }
    library_index_receipt = {
        "schema_version": "library_index_preflight_receipt.v1",
        "project_path": str(project),
        "kicad_major": major,
        "indexes": {
            "footprint": {
                "library_index_hash": footprint_check.get("library_index_hash"),
                "count": footprint_check.get("count", 0),
                "status": "ready" if footprint_check.get("passed") else "blocked",
            },
            "symbol": {
                "library_index_hash": symbol_index.get("library_index_hash"),
                "count": symbol_index.get("count", 0),
                "status": symbol_index.get("status", "blocked"),
            },
        },
        "reuse_rule": (
            "pass the matching expected_library_index_hash to refresh_symbol_index or "
            "refresh_footprint_index; reindex only on a hash mismatch"
        ),
    }
    return {
        "success": not blocking_reasons,
        "schema_version": "schematic_generation_preflight.v1",
        "stage": "pre_source_preflight",
        "project_path": str(project),
        "schematic_path": str(schematic),
        "checks": checks,
        "blocking_reasons": blocking_reasons,
        "may_download_sources": not blocking_reasons,
        "may_parse_components": not blocking_reasons,
        "next_action": "resolve_parts_and_sources" if not blocking_reasons else "stop",
        "model_roundtrip_plan": MODEL_ROUNDTRIP_PLAN,
        "library_index_receipt": library_index_receipt,
    }
