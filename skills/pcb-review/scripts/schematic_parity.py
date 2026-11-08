#!/usr/bin/env python3
"""Board/schematic parity: KiCad's `--schematic-parity` DRC against the project's bound schematic.

kicad-cli only finds a schematic named like the board in the board's own directory, and a
workspace candidate (`candidate.kicad_pcb`) has none. The review therefore binds the project's
real schematic at init and stages a copy of it, and of every hierarchical sub-sheet, beside a
scratch copy of the board under the board's basename.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    is_blocking_violation, is_within, read_json_object, resolve_within, canonical_json_sha256,
    file_sha256, sha256_hex, load_schematic, schematic_input_status, schematic_projection,
)

CHECK_ID = "pcb.schematic.parity"
REVIEW_PREFIX = "pcb.schematic.parity."
ARTIFACT_SCHEMA = "pcb_review_schematic_parity.v1"
# The board and schematic disagree about what gets built: a part missing or extra, a pad on the
# wrong net, or the footprint, value, DNP or BOM flag differs. KiCad grades all of these
# `warning` by default, so they block whatever severity the project gives them. Any parity type
# not listed in NON_BLOCKING_TYPES blocks too, including types a newer KiCad adds.
BLOCKING_TYPES = frozenset({"missing_footprint", "extra_footprint", "duplicate_footprints",
                            "net_conflict", "footprint_symbol_mismatch"})
# Other field text (Description, Datasheet, user fields) and footprint-filter hints. Value and
# Footprint differences arrive as footprint_symbol_mismatch, not here.
NON_BLOCKING_TYPES = frozenset({"footprint_symbol_field_mismatch", "footprint_filters_mismatch"})
SHEET_FILE_PROPERTIES = ("Sheetfile", "Sheet file")
# kicad-cli reports parity only on its console. The JSON always carries `schematic_parity`, even
# when the flag is absent or the schematic could not be loaded, so an empty list proves nothing.
CONSOLE_COUNT = re.compile(r"Found (\d+) schematic parity issue")
LIMITATIONS = [
    "KiCad parity does not compare exclude_from_pos_files; position-file membership is unchecked.",
    "Footprints are matched to symbols by reference designator, as KiCad does.",
]
WORKSPACE_MANIFEST = "workspace.json"
WORKSPACE_SOURCE = "workspace_input_closure"


def _relative(path: Path, root: Path) -> str:
    return str(path.resolve().relative_to(root.resolve()))


def _sheet_references(schematic: Path) -> list[str]:
    references = []
    for item in load_schematic(schematic)[1:]:
        if not isinstance(item, list) or not item or str(item[0]) != "sheet":
            continue
        for field in item[1:]:
            if (isinstance(field, list) and len(field) >= 3 and str(field[0]) == "property"
                    and field[1] in SHEET_FILE_PROPERTIES and isinstance(field[2], str)):
                references.append(field[2])
    return references


def sheet_files(schematic: Path) -> tuple[list[Path], list[str]]:
    """The root schematic and every sub-sheet it loads, resolved as eeschema does.

    A sheet file path is relative to the sheet that references it. A file reused by several
    sheet symbols is loaded once. Missing files are returned as problems, not skipped: without
    them KiCad loads an empty sheet and reports its parts as extra footprints.
    """
    files: list[Path] = []
    problems: list[str] = []
    queue = [schematic.resolve()]
    while queue:
        current = queue.pop(0)
        if current in files:
            continue
        files.append(current)
        for reference in _sheet_references(current):
            target = Path(reference)
            target = (target if target.is_absolute() else current.parent / target).resolve()
            if not target.is_file():
                problems.append(f"sub-sheet {reference} referenced by {current.name} does not exist")
                continue
            queue.append(target)
    return files, problems


def _owning_workspace(root: Path, board: Path) -> tuple[Path, dict[str, Any]] | None:
    """The nearest PCB generation workspace at or above the board's directory, inside root."""
    for directory in (board.parent, *board.parent.parents):
        if not is_within(directory, root):
            return None
        manifest = directory / WORKSPACE_MANIFEST
        if manifest.is_file():
            document = read_json_object(manifest)
            if str(document.get("schema_version", "")).startswith("pcb_generation_workspace."):
                return directory, document
    return None


#: The case document a dataset ``restore`` writes at the restore root.
RESTORED_CASE_FILE = "dataset-case.json"


def _restored_case_schematic(root: Path, board: Path) -> Path | None:
    """The schematic dependency of the restored dataset case the board belongs to."""
    for directory in (board.parent, *board.parent.parents):
        if not is_within(directory, root):
            return None
        case = directory / RESTORED_CASE_FILE
        if case.is_file():
            rows = [item for item in read_json_object(case).get("dependencies") or []
                    if item.get("role") == "schematic"
                    and str(item.get("layout_path", "")).endswith(".kicad_sch")]
            # The root sheet: the shallowest layout path (sub-sheets restore beside or below it).
            paths = sorted((directory / item["layout_path"] for item in rows), key=lambda p: len(p.parts))
            return paths[0].resolve() if paths else None
    return None


def discover(root: Path, board: Path, explicit: str | None = None) -> dict[str, Any]:
    """Bind the schematic a board must match, for `review_config.json`.

    A generation workspace's input closure is authoritative: a schematic whose circuit changed
    since workspace entry makes the review stale, a presentation-only edit does not. A board-only
    workspace binds nothing. Outside a workspace, the schematic beside the board (KiCad's own
    project pairing) is bound at its current hash; a board restored from a dataset case binds the
    case's schematic dependency. `explicit` names one for any other layout and must agree with a
    workspace binding.
    """
    workspace = _owning_workspace(root, board)
    path: Path | None = None
    bound_hash, source, reason = "", "none", ""
    if workspace is not None:
        directory, manifest = workspace
        closure = manifest.get("input_closure")
        closure = closure if isinstance(closure, dict) else {}
        if closure.get("schematic_path"):
            path = resolve_within(root, closure["schematic_path"], "workspace schematic")
            source = WORKSPACE_SOURCE
            # The workspace's own freshness verdict: its entry bytes, or the same circuit.
            bound_hash = (file_sha256(path) if path.is_file()
                          and schematic_input_status(closure)["fresh"]
                          else str(closure.get("schematic_sha256") or ""))
        else:
            reason = (f"board-only generation workspace {directory.name}: its input closure binds "
                      "no schematic, so board/schematic parity cannot be checked")
    if explicit:
        chosen = resolve_within(root, explicit, "schematic")
        if path is not None and chosen != path:
            raise ValueError(f"--schematic {chosen} conflicts with the schematic the generation "
                             f"workspace bound: {path}")
        if path is None:
            path, source = chosen, "explicit"
    if path is None and workspace is None:
        sibling = board.with_suffix(".kicad_sch")
        restored = _restored_case_schematic(root, board)
        if restored is not None:
            path, source = restored, "dataset_case"
        elif sibling.is_file():
            path, source = sibling.resolve(), "board_sibling"
        else:
            reason = (f"no {sibling.name} beside the board and no generation workspace binds a "
                      "schematic, so board/schematic parity cannot be checked")
    if path is None:
        return {"schematic_path": "", "schematic_sha256": "", "schematic_source": "none",
                "schematic_sheets": [], "schematic_sheet_problems": [],
                "schematic_unavailable_reason": reason}
    if not path.is_file() and source != WORKSPACE_SOURCE:
        raise ValueError(f"schematic does not exist: {path}")
    sheets, problems = sheet_files(path) if path.is_file() else ([path], [])
    return {
        "schematic_path": _relative(path, root),
        "schematic_sha256": bound_hash or file_sha256(path),
        # Only the bytes on disk have a circuit to bind; a stale workspace binding stays stale.
        "schematic_electrical_fingerprint": (
            electrical_fingerprint(path)
            if path.is_file() and (bound_hash or file_sha256(path)) == file_sha256(path) else None),
        "schematic_source": source,
        "schematic_sheets": [{"path": _relative(sheet, root), "sha256": file_sha256(sheet)}
                             for sheet in sheets[1:]],
        "schematic_sheet_problems": problems,
        "schematic_unavailable_reason": "",
    }


GATE_OVERRIDE_DIR = Path(".kicad-auto") / "confirmations" / "sch-review-gate-overrides"
GATE_OVERRIDE_SCHEMA_PREFIX = "sch_review_gate_override."


def sch_review_gate_overrides(root: Path, board: Path, config: dict[str, Any]) -> list[dict[str, Any]]:
    """The sch-review gate overrides that let the bound schematic into PCB generation.

    A generation workspace's input closure names its override. Outside a workspace (a published
    active board) any override recorded beside the bound schematic for its exact hash counts.
    Each one means the schematic reached the board without a completed semantic design-intent
    review, which the review must report as a residual risk rather than pass silently.
    """
    paths: list[Path] = []
    workspace = _owning_workspace(root, board)
    if workspace is not None:
        closure = workspace[1].get("input_closure")
        if isinstance(closure, dict) and closure.get("sch_review_gate_override_path"):
            paths.append(Path(str(closure["sch_review_gate_override_path"])))
    elif is_bound(config):
        directory = (resolve_within(root, config["schematic_path"], "schematic").parent
                     / GATE_OVERRIDE_DIR)
        if directory.is_dir():
            paths.extend(sorted(directory.glob("*.json")))
    found = []
    for path in paths:
        if not path.is_file():
            found.append({"path": str(path), "missing": True})
            continue
        document = read_json_object(path)
        inputs = document.get("inputs") if isinstance(document.get("inputs"), dict) else {}
        scope = document.get("scope") if isinstance(document.get("scope"), dict) else {}
        if not str(document.get("schema_version", "")).startswith(GATE_OVERRIDE_SCHEMA_PREFIX):
            continue
        if workspace is None and inputs.get("schematic_sha256") != config.get("schematic_sha256"):
            continue
        found.append({"override_id": document.get("override_id"), "path": str(path),
                      "sha256": file_sha256(path), "check_id": scope.get("check_id"),
                      "reason_code": scope.get("reason_code"),
                      "user_statement": document.get("reason")})
    return found


def gate_override_risk(override: dict[str, Any]) -> str:
    if override.get("missing"):
        return (f"The bound sch-review gate override is missing ({override['path']}); the "
                "schematic entered PCB generation without a completed semantic design-intent review.")
    return (f"The schematic entered PCB generation through sch-review gate override "
            f"{override.get('override_id')} ({override.get('reason_code')}): "
            f"{override.get('check_id')} was not completed, so reset/boot straps, power and "
            "decoupling intent, interface protocol roles and datasheet-required support are "
            f"unreviewed. User instruction: \"{override.get('user_statement')}\".")


def is_bound(config: dict[str, Any]) -> bool:
    return bool(config.get("schematic_path"))


def electrical_fingerprint(schematic: Path) -> str | None:
    """The bound circuit's identity (projection ``fingerprints.electrical``), None if unexportable."""
    try:
        return schematic_projection(schematic)["fingerprints"]["electrical"]
    except Exception:  # noqa: BLE001 - no fingerprint binds the review to the exact bytes
        return None


def _same_bytes(root: Path, config: dict[str, Any]) -> bool:
    files = [(config["schematic_path"], config.get("schematic_sha256")),
             *((sheet["path"], sheet.get("sha256")) for sheet in config.get("schematic_sheets", []))]
    for relative, expected in files:
        path = resolve_within(root, relative, "schematic")
        if not path.is_file() or file_sha256(path) != expected:
            return False
    return True


def _same_circuit(schematic: Path, config: dict[str, Any]) -> bool:
    bound = config.get("schematic_electrical_fingerprint")
    return bool(bound) and electrical_fingerprint(schematic) == bound


def freshness(root: Path, config: dict[str, Any]) -> tuple[bool, str]:
    """Whether the bound schematic is still the bound circuit: same bytes, or a presentation edit."""
    if not is_bound(config) or _same_bytes(root, config):
        return True, ""
    schematic = resolve_within(root, config["schematic_path"], "schematic")
    if schematic.is_file() and _same_circuit(schematic, config):
        return True, ""
    if config.get("schematic_source") == WORKSPACE_SOURCE:
        return False, "schematic circuit changed after the PCB generation workspace bound it"
    return False, "schematic circuit changed after review initialization"


def input_hashes(root: Path, config: dict[str, Any]) -> dict[str, str]:
    """`schematic` is the root file; `schematic_hierarchy` also covers every sub-sheet."""
    if not is_bound(config):
        return {}
    schematic = resolve_within(root, config["schematic_path"], "schematic")
    if not schematic.is_file():
        return {}
    sheets = [[config["schematic_path"], file_sha256(schematic)]] + [
        [sheet["path"], sheet.get("sha256", "")] for sheet in config.get("schematic_sheets", [])]
    return {"schematic": file_sha256(schematic),
            "schematic_hierarchy": canonical_json_sha256(sheets)}


def stage(root: Path, config: dict[str, Any], scratch: Path, stem: str
          ) -> tuple[list[dict[str, Any]], list[str]]:
    """Copy the bound schematic to `scratch/<stem>.kicad_sch` and its sub-sheets beside it.

    Sub-sheets keep their path relative to the root schematic, so the copied sheet references
    still resolve. Every copy is re-hashed against the binding, so a file edited between the
    freshness check and the copy cannot be checked under the old hash.
    """
    schematic = resolve_within(root, config["schematic_path"], "schematic")
    problems = list(config.get("schematic_sheet_problems", []))
    sheets = [(resolve_within(root, sheet["path"], "schematic sheet"), sheet.get("sha256"))
              for sheet in config.get("schematic_sheets", [])]
    root_copy = scratch / f"{stem}.kicad_sch"
    copies = [(schematic, root_copy, config.get("schematic_sha256"))]
    for sheet, expected in sheets:
        if not is_within(sheet, schematic.parent):
            problems.append(f"sub-sheet {sheet} lies outside {schematic.parent}; the review cannot "
                            "stage it beside the board copy")
            continue
        target = scratch / sheet.relative_to(schematic.parent)
        if target.resolve() == root_copy.resolve():
            problems.append(f"sub-sheet {sheet.name} has the board's basename and would replace "
                            "the root schematic copy")
            continue
        copies.append((sheet, target, expected))
    if problems:
        return [], problems
    receipts = []
    changed = False
    for source, target, expected in copies:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        staged_hash = file_sha256(target)
        receipts.append({"source": _relative(source, root),
                         "staged_as": str(target.relative_to(scratch)), "sha256": staged_hash})
        if staged_hash != expected:
            changed = True
            if staged_hash != file_sha256(source):
                problems.append(f"{_relative(source, root)} changed while it was being staged")
    # A presentation edit since binding: the staged bytes must still be the bound circuit.
    if changed and not problems and not _same_circuit(schematic, config):
        problems.append(f"{config['schematic_path']} is no longer the bound circuit")
    return receipts, problems


def ignored_blocking_types(project: Path | None) -> list[str]:
    """Blocking parity types the project's rule severities switch off; KiCad never reports them."""
    if project is None or not project.is_file():
        return []
    try:
        severities = read_json_object(project)["board"]["design_settings"]["rule_severities"]
    except (KeyError, TypeError, ValueError, OSError):
        return []
    return sorted(kind for kind in BLOCKING_TYPES
                  if isinstance(severities, dict) and severities.get(kind) == "ignore")


def console_count(stdout: str, stderr: str) -> int | None:
    match = CONSOLE_COUNT.search(f"{stdout}\n{stderr}")
    return int(match.group(1)) if match else None


def is_blocking(entry: dict[str, Any]) -> bool:
    """Field-text and filter hints follow their KiCad severity; every other parity type blocks."""
    if str(entry.get("type") or "") in NON_BLOCKING_TYPES:
        return is_blocking_violation(entry)
    return True


SUGGESTED_ACTIONS = {
    "footprint_symbol_mismatch":
        "Decide which side is intended, then make them agree: set_footprint_attributes on a "
        "generation workspace candidate for DNP/BOM flags, or set_schematic_symbol_attributes on "
        "the schematic; a value or footprint difference needs Update PCB from Schematic (F8). "
        "Rerun the review.",
    "footprint_symbol_field_mismatch":
        "Optional: Update PCB from Schematic (F8) to sync field text.",
    "footprint_filters_mismatch":
        "Optional: check the assigned footprint against the symbol's footprint filters.",
}
DEFAULT_ACTION = ("Update PCB from Schematic (F8) in KiCad on the active project, then start a new "
                  "generation workspace from the updated board and rerun the review.")


def review_items(entries: list[tuple[int, dict[str, Any]]], raw_ref: str
                 ) -> list[dict[str, Any]]:
    """One item per parity entry; `entries` carries each entry's 1-based raw DRC index."""
    items = []
    for index, entry in entries:
        kind = str(entry.get("type") or "schematic_parity")
        blocking = is_blocking(entry)
        digest = sha256_hex(json.dumps(entry, sort_keys=True))[:12]
        items.append({
            "review_id": f"{REVIEW_PREFIX}{kind}.{digest}", "source": "kicad_builtin",
            "level": "must" if blocking else "should", "severity": 1.0 if blocking else 0.3,
            "score_delta": 0, "object_scope": "footprint", "objects": entry.get("items", []),
            "category": "schematic_parity",
            "message": str(entry.get("description") or kind),
            "reason": ("The board and its schematic disagree about what is built."
                       if blocking else
                       "Field text differs between the footprint and its symbol."),
            "evidence": {"locations": [], "layers": [], "nets": [],
                         "raw_refs": [f"{raw_ref}#violation-{index}"], "render_refs": [],
                         "source_refs": [], "confidence": 1.0,
                         "kicad_severity": str(entry.get("severity") or "")},
            "blocking_level": "blocks_release" if blocking else "non_blocking",
            "waiver_allowed": not blocking,
            "suggested_fix_kind": "schematic_sync",
            "suggested_action": SUGGESTED_ACTIONS.get(kind, DEFAULT_ACTION),
        })
    return items


def gap_item(status: str, reason: str, artifact_ref: str, *, blocking: bool) -> dict[str, Any]:
    """The parity check could not produce evidence: unavailable, stale or not run."""
    return {
        "review_id": f"{REVIEW_PREFIX}{status}", "source": "kicad_auto",
        "level": "must" if blocking else "should", "severity": 1.0 if blocking else 0.3,
        "score_delta": 0, "object_scope": "board", "objects": [], "category": "schematic_parity",
        "message": f"Schematic parity was not checked: {reason}",
        "reason": "Without parity evidence the board may not match its schematic (missing or "
                  "extra parts, pad nets, DNP/BOM attributes).",
        "evidence": {"locations": [], "layers": [], "nets": [], "raw_refs": [artifact_ref],
                     "render_refs": [], "source_refs": [], "confidence": 1.0},
        "blocking_level": "blocks_release" if blocking else "non_blocking",
        "waiver_allowed": not blocking,
        "suggested_fix_kind": "manual_review",
        "suggested_action": ("Fix the cause and rerun the review." if blocking else
                             "Pass --schematic at review init when the board has a schematic."),
    }
