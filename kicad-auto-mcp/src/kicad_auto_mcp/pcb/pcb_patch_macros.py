"""Server-side patch macros: operations that expand before the native board transaction.

``remove_net_copper`` expands into the exact ``remove_track``/``remove_arc_track``/``remove_via``
operations for one net (optionally region-bounded, unlocked-only, or only the copper KiCad calls
dangling, pruned to a fixpoint and trimmed back to a T; ``pcb_dangling_copper``), so
a caller never enumerates UUIDs.  The rule ops edit no board object: ``add_local_clearance_rule``
writes a courtyard-scoped clearance rule into the candidate's ``.kicad_dru``, which KiCad DRC
reads, ``assign_fine_vias`` writes the placement gate's fine-via nets there (``pcb_via_tiers``),
and ``set_netclass_fields`` edits netclasses of the candidate's ``.kicad_pro``
(``pcb_netclass_rules``).  A patch that changes the rules writes a ``rules-NNNN.json`` receipt and
a ``candidate_rule_changes`` manifest record.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from . import pcb_workspace_tx
from .pcb_board import read_pcb_graph
from .pcb_drc_phase import _drc_summary
from .pcb_net_selection import resolve_net_codes
from .pcb_dangling_copper import plan_dangling_prune
from .pcb_netclass_rules import NetclassEdit
from .pcb_pad_aliases import build_pcb_object_alias_registry
from ..core.fileio import (project_rules_document, write_bytes_atomic, write_json_atomic,
                           write_text_atomic)
from ..core.geometry import segment_box_distance
from ..core.hash_utils import file_sha256, sha256_ref
from .pcb_design_rules import (LOCAL_RULE_PREFIX, courtyard_polygons, design_rules_fingerprint,
                               local_rule_name, project_min_clearance, rules_fingerprint)
from ..core.drc_custom_rules import form_end, verify_drc_custom_rules
from .pcb_via_tiers import assignment_from_text, with_fine_via_rule
from .pcb_placement_validation import validate_placement
from .pcb_workspace_manifest import open_workspace
from .pcb_workspace_tx import (apply_workspace_patch, record_drc_state, verify_workspace_inputs,
                               workspace_transaction)

MACRO_OPERATIONS = frozenset({"add_local_clearance_rule", "remove_net_copper",
                              "set_netclass_fields", "assign_fine_vias"})
#: Macros that write a candidate rule sidecar instead of the board.
RULE_OPERATIONS = frozenset({"add_local_clearance_rule", "set_netclass_fields",
                             "assign_fine_vias"})
_ALIAS_LIMIT = 40
_EPS = 1e-6


class PatchMacroError(KicadAutoError, ValueError):
    def __init__(self, message: str, error_code: str) -> None:
        super().__init__(error_code, message)


# --- geometry -------------------------------------------------------------------------------


def _xy(point: Any) -> tuple[float, float]:
    if isinstance(point, dict):
        return float(point.get("x_mm", 0.0)), float(point.get("y_mm", 0.0))
    return float(point[0]), float(point[1])


def _copper_layers(graph: dict[str, Any]) -> list[str]:
    return [str(layer) for layer in (graph.get("board") or {}).get("copper_layers") or []]


def _expand_layers(layers: list[Any], copper: list[str], *, span: bool) -> set[str]:
    names = [str(layer) for layer in layers or []]
    if any(name in {"*.Cu", "F&B.Cu"} for name in names):
        return set(copper)
    if span and len(names) == 2 and all(name in copper for name in names):
        first, second = sorted(copper.index(name) for name in names)
        return set(copper[first:second + 1])
    return {name for name in names if name in copper}


# --- remove_net_copper ----------------------------------------------------------------------


def _net_items(graph: dict[str, Any], code: int) -> list[dict[str, Any]]:
    """The net's tracks, arcs and vias as ``{kind, object, points, layers, radius}``."""
    copper = _copper_layers(graph)
    objects = graph.get("objects", {})
    items: list[dict[str, Any]] = []
    for kind, op in (("tracks", "remove_track"), ("arcs", "remove_arc_track")):
        for item in objects.get(kind, []) or []:
            if int(item.get("net") or 0) != code:
                continue
            points = [_xy(item["start"])]
            if item.get("mid") is not None:
                points.append(_xy(item["mid"]))
            points.append(_xy(item["end"]))
            items.append({"op": op, "object": item, "points": points,
                          "layers": {str(item.get("layer"))},
                          "radius": float(item.get("width_mm") or 0.0) / 2.0})
    for item in objects.get("vias", []) or []:
        if int(item.get("net") or 0) != code:
            continue
        items.append({"op": "remove_via", "object": item, "points": [_xy(item["position"])],
                      "layers": _expand_layers(item.get("layers") or [], copper, span=True),
                      "radius": float(item.get("size_mm") or 0.0) / 2.0})
    return items


def expand_remove_net_copper(board: Path, graph: dict[str, Any],
                             arguments: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Exact removal operations for one ``remove_net_copper`` and its receipt."""
    code = resolve_net_codes(board, [arguments["net"]])[0]
    include_locked = bool(arguments.get("include_locked", False))
    region = arguments.get("region_mm")
    rect = None
    if region is not None:
        x0, y0, x1, y1 = (float(value) for value in region)
        rect = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    items = _net_items(graph, code)
    aliases = build_pcb_object_alias_registry(graph).get("by_object_id", {})
    locked = {index for index, item in enumerate(items)
              if item["object"].get("locked") and not include_locked}
    prune = (plan_dangling_prune(graph, code, items, _copper_layers(graph), keep=locked)
             if arguments.get("dangling_only") else None)

    def in_region(item: dict[str, Any]) -> bool:
        if rect is None:
            return True
        points = item["points"]
        pairs = [(points[0], points[0])] if len(points) == 1 else list(zip(points, points[1:]))
        return any(segment_box_distance(a, b, rect) == 0.0 for a, b in pairs)

    operations: list[dict[str, Any]] = []
    removed = {"tracks": 0, "arcs": 0, "vias": 0}
    removed_aliases: list[str] = []
    trimmed_aliases: list[str] = []
    kept_locked = 0
    for index, item in enumerate(items):
        if prune is not None and index not in prune["removed"] and index not in prune["trimmed"]:
            continue
        if not in_region(item):
            continue
        obj = item["object"]
        if index in locked:
            kept_locked += 1
            continue
        alias = aliases.get(obj["object_id"], obj["object_id"])
        operations.append({"op": item["op"], "target": {"object_id": obj["object_id"]}})
        if prune is not None and index in prune["trimmed"]:
            # Dangling only beyond a T: the same track, shortened to its last attachment.
            start, end = prune["trimmed"][index]
            operations.append({"op": "add_track", "arguments": {
                "start": [round(start[0], 6), round(start[1], 6)],
                "end": [round(end[0], 6), round(end[1], 6)],
                "width_mm": float(obj.get("width_mm") or 0.0),
                "layer": str(obj.get("layer")), "net": code}})
            trimmed_aliases.append(alias)
            continue
        removed[{"remove_track": "tracks", "remove_arc_track": "arcs",
                 "remove_via": "vias"}[item["op"]]] += 1
        removed_aliases.append(alias)
    net_name = next((str(net.get("name")) for net in graph.get("objects", {}).get("nets", [])
                     if int(net.get("code") or 0) == code), str(code))
    receipt = {"op": "remove_net_copper", "net": net_name, "removed": removed,
               "removed_count": sum(removed.values()), "kept_locked": kept_locked,
               "removed_aliases": removed_aliases[:_ALIAS_LIMIT],
               "removed_aliases_truncated": len(removed_aliases) > _ALIAS_LIMIT}
    if prune is not None:
        receipt["dangling_only"] = True
        receipt["trimmed_count"] = len(trimmed_aliases)
        receipt["trimmed_aliases"] = trimmed_aliases[:_ALIAS_LIMIT]
        kept = [aliases.get(items[index]["object"]["object_id"],
                            items[index]["object"]["object_id"])
                for index in prune["kept"] if in_region(items[index])]
        if kept:
            # Still dangling by KiCad's rule but left alone: an arc, or a track carrying a T.
            receipt["kept_dangling_aliases"] = kept[:_ALIAS_LIMIT]
    if rect is not None:
        receipt["region_mm"] = list(rect)
    return operations, receipt


# --- add_local_clearance_rule ---------------------------------------------------------------


def _rule_text(reference: str, clearance_mm: float, layer: str | None) -> str:
    quoted = reference.replace("'", "")
    layer_clause = f'\n  (layer "{layer}")' if layer else ""
    return (f'(rule "{local_rule_name(reference, layer)}"{layer_clause}\n'
            f"  (constraint clearance (min {clearance_mm:g}mm))\n"
            f"  (condition \"A.intersectsCourtyard('{quoted}') && "
            f"B.intersectsCourtyard('{quoted}')\"))\n")


def _without_rules(text: str, reference: str) -> str:
    pattern = re.compile(r'\(rule\s+"' + re.escape(f"{LOCAL_RULE_PREFIX}:{reference}") + r'(?::[^"]*)?"')
    while True:
        match = pattern.search(text)
        if not match:
            return text
        try:
            end = form_end(text, match.start())
        except ValueError:
            raise PatchMacroError("existing .kicad_dru has unbalanced parentheses",
                                  "kicad_dru_unparseable") from None
        text = text[:match.start()] + text[end:].lstrip("\n")


def plan_local_clearance_rule(board: Path, graph: dict[str, Any], arguments: dict[str, Any],
                              existing: str | None = None) -> tuple[str, dict[str, Any]]:
    """The candidate ``.kicad_dru`` text with the rule applied, and its receipt.

    ``existing`` is the rules text to extend; omitted, the candidate's file on disk.
    """
    reference = str(arguments["footprint"]).strip()
    clearance = float(arguments["clearance_mm"])
    footprints = [item for item in graph.get("objects", {}).get("footprints", []) or []
                  if str(item.get("reference") or "") == reference]
    if len(footprints) != 1:
        raise PatchMacroError(f"footprint {reference!r} matched {len(footprints)} footprints",
                              "footprint_not_found" if not footprints else "ambiguous_footprint")
    if not courtyard_polygons(footprints[0]):
        raise PatchMacroError(f"{reference} has no courtyard; a courtyard-scoped rule would never "
                              "apply", "local_clearance_no_courtyard")
    floor = project_min_clearance(board)
    if floor is None:
        raise PatchMacroError(
            "local_clearance_floor_unknown: the project states no min_clearance; apply a "
            "fabrication profile first so the fab floor is known", "local_clearance_floor_unknown")
    if clearance + 1e-9 < floor:
        raise PatchMacroError(
            f"local_clearance_below_fab_floor: clearance_mm={clearance} is below the project "
            f"min_clearance {floor} mm", "local_clearance_below_fab_floor")
    copper = _copper_layers(graph)
    layers = arguments.get("layers")
    if layers:
        unknown = sorted(set(layers) - set(copper))
        if unknown:
            raise PatchMacroError(f"layers {unknown} are not board copper layers {copper}",
                                  "invalid_layer")
    dru = board.with_suffix(".kicad_dru")
    if existing is None:
        existing = dru.read_text(encoding="utf-8") if dru.is_file() else ""
    text = _without_rules(existing, reference).rstrip()
    if not re.search(r"\(version\s+\d+\)", text):
        text = "(version 1)\n" + text
    rules = [_rule_text(reference, clearance, layer) for layer in (layers or [None])]
    text = text.rstrip() + "\n\n" + "\n".join(rules)
    receipt = {"op": "add_local_clearance_rule", "footprint": reference,
               "clearance_mm": clearance, "fab_floor_mm": floor, "layers": layers or None,
               "rules": [local_rule_name(reference, layer) for layer in (layers or [None])],
               "kicad_dru": dru.name}
    return text, receipt


# --- assign_fine_vias -----------------------------------------------------------------------


def plan_fine_via_assignment(board: Path, arguments: dict[str, Any],
                             existing: str | None = None) -> tuple[str, dict[str, Any]]:
    """The candidate ``.kicad_dru`` text carrying exactly the gate's fine-via nets, and a receipt.

    The nets are not the caller's to choose: the placement gate decides them on the candidate as
    it stands, so the op can neither widen the fine tier nor go below it.
    """

    gate = validate_placement(board, clearance_mm=float(arguments["clearance_mm"]),
                              track_width_mm=arguments.get("track_width_mm"), scope="auto")
    tiers = gate["fanout_feasibility"]["via_tiers"]
    nets = tiers["fine_via_nets"]
    dru = board.with_suffix(".kicad_dru")
    if existing is None:
        existing = dru.read_text(encoding="utf-8") if dru.is_file() else ""
    try:
        written = assignment_from_text(existing)
    except ValueError:
        written = None  # an unreadable rule is replaced like any other
    previous = {row["net_name"] for row in (written or {}).get("nets", [])}
    text = with_fine_via_rule(existing, {"via": tiers["fine"], "nets": nets} if nets else None)
    undecided = [item for item in (gate["fanout_feasibility"]["findings"] +
                                   gate["fanout_feasibility"]["field_findings"])
                 if item.get("user_decision_required")]
    receipt = {"op": "assign_fine_vias", "standard_via": tiers["standard"],
               "fine_via": tiers["fine"], "nets": nets,
               "removed_nets": sorted(previous - {row["net_name"] for row in nets}),
               "kicad_dru": dru.name,
               # Closed even with the fine via: the user decides (smaller via, part, placement).
               "user_decision_required": [
                   {key: item.get(key) for key in ("kind", "reference", "pad_alias", "message")
                    if item.get(key) is not None} for item in undecided]}
    return text, receipt


# --- transaction ----------------------------------------------------------------------------


def apply_patch_with_macros(workspace: Path, operations: list[dict[str, Any]],
                            dry_run: bool = True, run_drc: bool = True,
                            apply: Any = None) -> dict[str, Any]:
    """Drop-in for ``apply_workspace_patch`` that first expands macro operations.

    ``apply(workspace, operations, dry_run, run_drc)`` is the ordinary patch transaction
    (default ``apply_workspace_patch``); a patch without macros goes straight to it.  A patch with
    rule ops is checked for workspace freshness even when it has no board op.  Its ``.kicad_dru``
    and ``.kicad_pro`` edits are written before the board apply (so its DRC sees the rules), in
    one ``workspace_transaction`` with the board patch and the manifest record.  The
    result carries ``macro_receipts`` (removed aliases/counts, written rules) and, for rule ops,
    ``candidate_rules`` and ``project_rules_changed``.
    """
    if apply is None:
        apply = apply_workspace_patch
    if not any(item.get("op") in MACRO_OPERATIONS for item in operations):
        return apply(workspace, operations, dry_run, run_drc)
    root = Path(workspace).expanduser().resolve()
    writes_rules = any(item.get("op") in RULE_OPERATIONS for item in operations)
    if writes_rules:
        # A rules-only patch never reaches the board transaction's freshness checks, and a rule
        # written into a stale workspace would be published against inputs it never saw.
        root, manifest, candidate = open_workspace(root)
        verify_workspace_inputs(root, manifest)
    else:
        manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
        candidate = root / manifest["candidate_board"]["path"]
    graph = read_pcb_graph(candidate)
    board_ops: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    dru_text: str | None = None
    netclasses: NetclassEdit | None = None
    for item in operations:
        op = item.get("op")
        arguments = item.get("arguments") or {}
        if op == "remove_net_copper":
            expanded, receipt = expand_remove_net_copper(candidate, graph, arguments)
            board_ops.extend(expanded)
            receipts.append(receipt)
        elif op == "add_local_clearance_rule":
            # Several rule ops chain over the pending text, not the file on disk.
            dru_text, receipt = plan_local_clearance_rule(candidate, graph, arguments, dru_text)
            receipts.append(receipt)
        elif op == "assign_fine_vias":
            dru_text, receipt = plan_fine_via_assignment(candidate, arguments, dru_text)
            receipts.append(receipt)
        elif op == "set_netclass_fields":
            # Likewise over one pending copy of the candidate project.
            if netclasses is None:
                netclasses = NetclassEdit(root, manifest, candidate, graph)
            receipts.append(netclasses.apply(arguments))
        else:
            board_ops.append(item)
    project_after, project_summary = netclasses.finish() if netclasses else (None, None)
    rules = (_candidate_rules_summary(candidate, dru_text, netclasses, project_summary)
             if writes_rules else None)
    if dru_text is not None:
        # kicad-cli DRC silently drops every rule of a file KiCad cannot load: never write one
        # (``DrcCustomRulesError``, nothing written), preview or apply.
        rules["kicad_dru"]["custom_rules"] = verify_drc_custom_rules(candidate, dru_text)
    for receipt in receipts:
        receipt["applied"] = not dry_run
    extra: dict[str, Any] = {"macro_receipts": receipts}
    if rules is not None:
        # Would change on a preview, changed on apply; ``changed`` stays the board's.
        extra.update({"candidate_rules": rules, "project_rules_changed": rules["changed"]})
    if dry_run or (not board_ops and not (rules and rules["changed"])):
        result = (apply(root, board_ops, True, run_drc) if board_ops
                  else {"success": True, "dry_run": dry_run, "workspace": str(root),
                        "status": "dry_run_preview" if dry_run else "nothing_to_change"})
        return {**result, **extra}
    dru = candidate.with_suffix(".kicad_dru")
    patch_count = len(manifest.get("patches") or [])
    # The rule sidecars, the board patch and the manifest record land together or not at all.
    with workspace_transaction(root):
        if dru_text is not None:
            write_text_atomic(dru, dru_text)
        if project_after is not None:
            write_bytes_atomic(candidate.with_suffix(".kicad_pro"), project_after)
        if board_ops:
            result = apply(root, board_ops, False, run_drc)
        else:
            result = {"success": True, "dry_run": False, "workspace": str(root),
                      "status": "design_rules_written"}
            if run_drc:
                drc = pcb_workspace_tx.run_pcb_drc(candidate)
                summary = {key: drc.get(key) for key in
                           ("clean", "violation_count", "unconnected_count", "custom_rules")}
                for receipt in receipts:
                    if receipt["op"] in RULE_OPERATIONS:
                        receipt["drc"] = summary
                # The next apply's DRC delta is taken against this board under these rules.
                record_drc_state(root, file_sha256(candidate), _drc_summary(drc),
                                  "candidate_rules_drc", rules["design_rules_sha256"]["after"])
        if dru_text is None and not (rules and rules["changed"]):
            return {**result, **extra}
        manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
        if dru_text is not None:
            local = [entry for entry in manifest.get("local_design_rules") or []
                     if entry.get("footprint") not in {r.get("footprint") for r in receipts}]
            local.extend({key: receipt[key] for key in
                          ("footprint", "clearance_mm", "fab_floor_mm", "layers", "rules")}
                         for receipt in receipts if receipt["op"] == "add_local_clearance_rule")
            manifest["local_design_rules"] = local
            manifest["candidate_design_rules"] = {
                "path": dru.name, "sha256": file_sha256(dru)}
        if rules is not None and rules["changed"]:
            patches = manifest.get("patches") or []
            patch_id = patches[-1].get("patch_id") if len(patches) > patch_count else None
            rules["change"] = _record_rule_change(root, manifest, operations, receipts, rules,
                                                  patch_id)
        write_json_atomic(root / "workspace.json", manifest)
    return {**result, **extra}


def _candidate_rules_summary(candidate: Path, dru_text: str | None,
                             netclasses: NetclassEdit | None,
                             project_summary: dict[str, Any] | None) -> dict[str, Any]:
    """What a rules patch does to the candidate sidecars, and to plans bound to the old rules."""
    dru = candidate.with_suffix(".kicad_dru")
    dru_before = file_sha256(dru) if dru.is_file() else None
    dru_after = sha256_ref(dru_text.encode("utf-8")) if dru_text is not None else dru_before
    before = design_rules_fingerprint(candidate)
    if netclasses is not None:
        after = netclasses.fingerprint(dru_after)
    else:
        project = candidate.with_suffix(".kicad_pro")
        document = (project_rules_document(project) if project.is_file() else None) or {}
        after = rules_fingerprint(document, dru_after)
    summary: dict[str, Any] = {
        "changed": after != before,
        "design_rules_sha256": {"before": before, "after": after},
        # Route plans bind the rules they were solved under (``design_rules_sha256``); a
        # replay after this change is refused and must be planned again.
        "invalidates_stored_route_plans": after != before,
    }
    if project_summary is not None:
        summary["kicad_pro"] = project_summary
    if dru_text is not None:
        summary["kicad_dru"] = {"path": dru.name, "before_sha256": dru_before,
                                "after_sha256": dru_after}
    return summary


def _record_rule_change(root: Path, manifest: dict[str, Any], operations: list[dict[str, Any]],
                        receipts: list[dict[str, Any]], rules: dict[str, Any],
                        patch_id: str | None) -> dict[str, Any]:
    """Write ``rules-NNNN.json`` and append its manifest record; returns the record."""
    changes = manifest.setdefault("candidate_rule_changes", [])
    change_id = f"rules-{len(changes) + 1:04d}"
    rule_receipts = [receipt for receipt in receipts if receipt.get("op") in RULE_OPERATIONS]
    document = {
        "schema_version": "pcb_candidate_rules_receipt.v1", "change_id": change_id,
        "patch_id": patch_id, "applied_at": datetime.now(timezone.utc).isoformat(),
        "operations": [item for item in operations if item.get("op") in RULE_OPERATIONS],
        "macro_receipts": rule_receipts, "candidate_rules": rules,
    }
    path = root / f"{change_id}.json"
    write_json_atomic(path, document)
    files: dict[str, Any] = {}
    for suffix in (".kicad_pro", ".kicad_dru"):
        section = rules.get(suffix.lstrip("."))
        if isinstance(section, dict):
            files[suffix] = {"path": section["path"], "before_sha256": section["before_sha256"],
                             "after_sha256": section["after_sha256"]}
    record = {
        "change_id": change_id, "patch_id": patch_id, "applied_at": document["applied_at"],
        "ops": sorted({receipt["op"] for receipt in rule_receipts}),
        "netclasses": (rules.get("kicad_pro") or {}).get("netclasses", []),
        "footprints": [receipt["footprint"] for receipt in rule_receipts
                       if receipt["op"] == "add_local_clearance_rule"],
        "design_rules_sha256": rules["design_rules_sha256"], "files": files,
        "receipt": {"artifact_id": f"artifact:{path.name}",
                    "schema_version": document["schema_version"], "path": path.name,
                    "workspace_relative_path": path.name, "sha256": file_sha256(path)},
    }
    changes.append(record)
    return record
