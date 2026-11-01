"""MCP tools that turn a reviewed board into a reviewable JLCPCB PCB + PCBA order package.

The flow is plan -> decide -> fit -> build:

``plan_jlcpcb_order``
    which footprints get placed, the LCSC part each one resolves to (order file, board
    ``LCSC`` field, component preference tables for plain passives, exact MPN match), stock,
    price, library type, and assembly DFM checks.  Read-only, except that it writes the global
    preference table's organization-default seed (JLCPCB basic-library passives) once.
``record_jlcpcb_order_decisions``
    the only writer of ``pcb-assembly-order.json``: assignments, user-confirmed
    substitutions, exclusions, quantities, profile overrides, placement overrides.
``fit_jlcpcb_placement``
    fits the EasyEDA footprint JLCPCB places for each LCSC part onto the board pads and
    returns the rotation/origin corrections; corrections are kept in the global library.
``build_jlcpcb_order_package``
    writes BOM, CPL, gerber zip (exported from the same board bytes), order spec, review notes and
    a hash manifest as one package; refuses while anything is unresolved.

Nothing here places an order: the web form, cart and checkout stay with the user.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from ..pcb import jlcpcb_vendor as vendor
from ..sch.component_preferences import (load_tiers, normalize_package, passive_need,
                                         vendor_preference)
from ..core.fileio import json_text, read_json_object, write_bytes_atomic
from ..core.hash_utils import file_sha256, sha256_ref
from ..pcb.pcb_assembly import (assembly_exclusion_reasons, bbox_dimensions, corner_copper,
                                edge_overhang, fit_footprint, footprint_mpn, footprint_vendor_part,
                                pad_fingerprint, placed_vendor_body, placement_pose,
                                read_assembly_board, reconcile_correction, vendor_body_overhang)
from ..pcb.pcb_assembly_order import (apply_decisions, index_by_ref, load_order, order_path,
                                      write_order)
from ..pcb.pcb_body_spacing import (DEFAULT_MIN_BODY_GAP_MM, board_bodies, body_spacing,
                                    describe_pair)
from ..app import plan_store
from ..app.plan_store import OperationsBody, PlanKind
from ..core.errors import KicadAutoError
from ..core.outcome import PlanResult, SolverRef, SubjectRef
from ..runtime.server_core import error_response, mcp, resolve_board_path
from ..core.cli import run_kicad_cli


VENDOR = "jlcpcb"
FAB_PROFILE = "pcb-fabrication-profile.json"
#: Economic PCBA adds two 1.152 mm tooling holes on opposite corners.  JLCPCB picks the spot;
#: copper within this radius of a corner is what such a hole could hit.
TOOLING_HOLE_RADIUS_MM = 3.0
TOOLING_HOLE_DIAMETER_MM = 1.152

_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0,
       "R": 1.0, "r": 1.0, "k": 1e3, "K": 1e3, "M": 1e6}


# --- small helpers --------------------------------------------------------------------------

def _natural(ref: str) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", ref))


def _prefix(ref: str) -> str:
    return re.match(r"[A-Za-z_#]*", ref).group(0)


def _norm_mpn(value: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", value.upper())


def parse_passive(ref: str, value: str, footprint: str) -> dict[str, Any] | None:
    """Parse a plain R/C value such as ``0.1uF/50V(10%)`` or ``4K7(1%)``; None when not plain."""
    prefix = _prefix(ref).upper()
    kind = {"C": "capacitor", "R": "resistor"}.get(prefix)
    package = normalize_package(footprint)
    if kind is None or package is None:
        return None
    text = value.strip()
    if kind == "capacitor":
        match = re.match(r"^(\d+(?:\.\d+)?)\s*([pnuµμm]?)F?(?![A-Za-z])", text)
        if not match:
            return None
        number = float(match.group(1)) * _SI[match.group(2)]
    else:
        match = re.match(r"^(\d+(?:\.\d+)?)\s*([RrkKM]?)(\d*)(?:\s*(?:Ω|ohm))?(?![A-Za-z])", text)
        if not match or (match.group(3) and "." in match.group(1)):
            return None
        digits = match.group(1) + (("." + match.group(3)) if match.group(3) else "")
        number = float(digits) * _SI[match.group(2)]
    voltage = re.search(r"(\d+(?:\.\d+)?)\s*V\b", text)
    tolerance = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    return {"kind": kind, "value": number, "package": package,
            "voltage_v": float(voltage.group(1)) if voltage else None,
            "tolerance_pct": float(tolerance.group(1)) if tolerance else None}


def passive_preference(ref: str, value: str, footprint: str,
                       tiers: list[tuple[str, dict[str, Any]]]) -> dict[str, Any] | None:
    """Resolve a plain passive through the component preference tables (project, then global).

    None when the footprint is not a plain passive or no preference hits; otherwise
    ``{status: hit|conflict, tier, vendor_part, mpn, preference_id, conflicts}``.
    """
    parsed = parse_passive(ref, value, footprint)
    if parsed is None or parsed["value"] <= 0:
        return None
    need = passive_need(parsed["kind"], parsed["value"], parsed["package"], parsed["voltage_v"],
                        parsed["tolerance_pct"])
    result = vendor_preference(need, tiers, VENDOR)
    return result if result["status"] in {"hit", "conflict"} else None


def _project(project_dir: str, board_path: str | None) -> tuple[Path, Path]:
    project = Path(project_dir).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"project_dir is not a directory: {project}")
    if board_path:
        board = resolve_board_path(board_path)
    else:
        boards = sorted(project.glob("*.kicad_pcb"))
        if len(boards) != 1:
            raise ValueError(f"expected exactly one .kicad_pcb in {project}, found {len(boards)}; "
                             "pass board_path")
        board = boards[0]
    if not board.is_file():
        raise ValueError(f"board not found: {board}")
    return project, board


def _load_profile(project: Path) -> tuple[dict[str, Any] | None, str | None]:
    path = project / FAB_PROFILE
    if not path.is_file():
        return None, None
    return json.loads(path.read_text(encoding="utf-8")), file_sha256(path)


def _compact_part(part: dict[str, Any] | None, quantity: int = 1) -> dict[str, Any] | None:
    if part is None:
        return None
    return {"code": part["code"], "mpn": part.get("mpn"), "manufacturer": part.get("manufacturer"),
            "package": part.get("package"), "library_type": part.get("library_type"),
            "preferred": part.get("preferred", False), "stock": part.get("stock"),
            "unit_price_usd": vendor.unit_price(part, quantity),
            "description": (part.get("description") or "")[:120],
            "datasheet_url": part.get("datasheet_url"), "fetched_at": part.get("fetched_at")}


# --- plan -------------------------------------------------------------------------------------

def _resolve_mpn(mpn: str, offline: bool) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    result = vendor.search_parts(mpn, page_size=10, offline=offline)
    exact = [part for part in result["parts"] if _norm_mpn(part.get("mpn") or "") == _norm_mpn(mpn)]
    exact.sort(key=lambda part: (part.get("library_type") != "basic", not part.get("preferred"),
                                 -(part.get("stock") or 0)))
    return (exact[0] if exact else None), result["parts"][:5]


def _plan(project: Path, board: Path, offline: bool) -> dict[str, Any]:
    # Hashed before anything reads the board: the package build exports gerbers only while the
    # board still has these bytes.
    board_sha = file_sha256(board)
    order, order_sha = load_order(project, VENDOR)
    profile, profile_sha = _load_profile(project)
    view = read_assembly_board(board)
    assignments = index_by_ref(order["assignments"])
    exclusions = index_by_ref(order["exclusions"])
    board_refs = {footprint["reference"] for footprint in view["footprints"]}
    issues: list[dict[str, Any]] = []
    for name, rows in (("assignments", order["assignments"]), ("exclusions", order["exclusions"]),
                       ("placement_overrides", order["placement_overrides"])):
        unknown = sorted({ref for row in rows for ref in row["refs"]} - board_refs, key=_natural)
        if unknown:
            issues.append({"check": "order_file_unknown_refs", "severity": "warning",
                           "message": f"{name} names references not on the board", "refs": unknown})
    tiers, _, preference_warnings = load_tiers(project, "effective")
    issues += [{"check": "component_preferences", "severity": "warning", "message": message}
               for message in preference_warnings]
    preference_conflicts: dict[tuple[str, ...], list[str]] = {}
    placed, excluded = [], []
    for footprint in sorted(view["footprints"], key=lambda item: _natural(item["reference"])):
        reasons = assembly_exclusion_reasons(footprint)
        if footprint["reference"] in exclusions:
            reasons.append(f"order:{exclusions[footprint['reference']]['reason']}")
        if reasons:
            excluded.append({"ref": footprint["reference"], "reasons": reasons,
                             "value": footprint["value"], "footprint": footprint["footprint"],
                             "mpn": footprint_mpn(footprint) or None})
        else:
            placed.append(footprint)
    quantity = order["order"].get("assembly_quantity") or 1
    lines: dict[tuple[str, str], dict[str, Any]] = {}
    mpn_cache: dict[str, tuple[dict[str, Any] | None, list[dict[str, Any]]]] = {}
    for footprint in placed:
        ref, mpn = footprint["reference"], footprint_mpn(footprint)
        assignment = assignments.get(ref)
        code, source, candidates, lookup_error, preference_id = None, None, [], None, None
        field = None if assignment else footprint_vendor_part(footprint, VENDOR)
        preference = (None if assignment or field or mpn else
                      passive_preference(ref, footprint["value"], footprint["footprint"], tiers))
        exact_mpn, exact_source = mpn, "mpn_exact"
        if preference and preference["status"] == "conflict":
            preference_conflicts.setdefault(tuple(preference["conflicts"]), []).append(ref)
        elif preference:
            preference_id = preference["preference_id"]
            # A preferred part named only by MPN still resolves by exact MPN lookup.
            exact_mpn, exact_source = preference.get("mpn"), f"preference:{preference['tier']}"
        if assignment:
            code, source = assignment["vendor_part"], assignment["kind"]
        elif field:
            code, source = field, "board_field"
        elif preference and preference.get("vendor_part"):
            code, source = preference["vendor_part"], f"preference:{preference['tier']}"
        elif exact_mpn:
            try:
                if exact_mpn not in mpn_cache:
                    mpn_cache[exact_mpn] = _resolve_mpn(exact_mpn, offline)
                match, candidates = mpn_cache[exact_mpn]
                if match:
                    code, source = match["code"], exact_source
            except vendor.VendorError as exc:
                lookup_error = {"error_code": exc.error_code, "message": str(exc)}
        comment = (assignment or {}).get("comment") or mpn or footprint["value"]
        key = (code or f"?{mpn or footprint['value']}", footprint["footprint"])
        line = lines.setdefault(key, {"refs": [], "comment": comment, "footprint": footprint["footprint"],
                                      "value": footprint["value"], "mpn": mpn or None,
                                      "vendor_part": code, "source": source,
                                      "candidates": [_compact_part(c, quantity) for c in candidates],
                                      "lookup_error": lookup_error,
                                      "preference_id": preference_id,
                                      "substitution": (assignment or {}).get("substitution")})
        line["refs"].append(ref)
    rows = sorted(lines.values(), key=lambda line: (_prefix(line["refs"][0]), line["comment"],
                                                    _natural(line["refs"][0])))
    blockers = []
    for line in rows:
        line["refs"].sort(key=_natural)
        needed = len(line["refs"]) * quantity
        line["quantity_needed"] = needed
        status = "ok"
        if not line["vendor_part"]:
            status = "lookup_failed" if line["lookup_error"] else "unresolved"
        else:
            try:
                part = vendor.lookup_part(line["vendor_part"], offline=offline)
            except vendor.VendorError as exc:
                part, line["lookup_error"] = None, {"error_code": exc.error_code, "message": str(exc)}
            line["part"] = _compact_part(part, needed)
            if line["lookup_error"] and part is None:
                status = "lookup_failed"
            elif part is None:
                status = "not_listed"
            elif (part.get("stock") or 0) < needed:
                status = "out_of_stock" if not part.get("stock") else "low_stock"
            elif (line["mpn"] and line["source"] != "substitution" and part.get("mpn") and
                  not (_norm_mpn(part["mpn"]).startswith(_norm_mpn(line["mpn"])) or
                       _norm_mpn(line["mpn"]).startswith(_norm_mpn(part["mpn"])))):
                status = "mpn_mismatch"
        line["status"] = status
        if not line["candidates"]:
            line.pop("candidates")
        for name in ("lookup_error", "preference_id", "substitution"):
            if not line[name]:
                line.pop(name)
        if status != "ok":
            blockers.append({"check": f"part_{status}", "refs": line["refs"],
                             "message": f"{line['comment']} ({line['footprint']}): {status}"})
    for conflict, refs in preference_conflicts.items():
        issues.append({"check": "component_preference_conflict", "severity": "warning",
                       "refs": sorted(refs, key=_natural), "preference_ids": list(conflict),
                       "message": "equally specific preferences name different parts; retire or "
                                  "supersede one with record_component_preferences"})
    dfm = _dfm(view, placed, excluded, order, profile)
    if order["order"].get("pcb_quantity") is None or order["order"].get("assembly_quantity") is None:
        blockers.append({"check": "order_quantities_missing",
                         "message": "set pcb_quantity and assembly_quantity with set_order"})
    blockers += [item for item in dfm + issues if item.get("severity") == "blocker"]
    return {"order": order, "order_sha256": order_sha, "profile": profile, "profile_sha256": profile_sha,
            "view": view, "placed": placed, "excluded": excluded, "lines": rows, "dfm": dfm + issues,
            "blockers": blockers, "board_sha256": board_sha, "board_path": str(board)}


def _dfm(view: dict[str, Any], placed: list[dict[str, Any]], excluded: list[dict[str, Any]],
         order: dict[str, Any], profile: dict[str, Any] | None) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    outline = view["board"].get("outline_bbox")
    if not outline:
        checks.append({"check": "board_outline_missing", "severity": "blocker",
                       "message": "no Edge.Cuts outline; dimensions and edge checks are impossible"})
    side = order["order"].get("assembly_side") or "top"
    for wrong in ("top", "bottom"):
        refs = [fp["reference"] for fp in placed if fp["side"] == wrong]
        if refs and side not in {wrong, "both"}:
            checks.append({"check": "parts_on_unassembled_side", "severity": "blocker", "refs": refs,
                           "message": f"{len(refs)} placed parts are on the {wrong} side but "
                                      f"assembly_side is {side}; exclude them or change the side"})
    bottom = [fp["reference"] for fp in placed if fp["side"] == "bottom"]
    if bottom:
        checks.append({"check": "bottom_side_unverified", "severity": "warning", "refs": bottom,
                       "message": "bottom-side rotation convention is not yet verified on a real "
                                  "order; confirm these in the JLCPCB viewer (confirm_placement)"})
    overhang = edge_overhang(placed, outline)
    if overhang:
        checks.append({"check": "parts_overhang_board_edge", "severity": "warning",
                       "refs": [row["ref"] for row in overhang], "details": overhang,
                       "message": "part envelopes extend past the board edge; check JLCPCB's 3D "
                                  "preview and the panel/rail choice"})
    excluded_refs = {row["ref"] for row in excluded}
    paste = sorted({fp["reference"] for fp in view["footprints"]
                    if fp["reference"] in excluded_refs and "dnp" in fp["flags"]
                    and any(layer in {"F.Paste", "B.Paste"} for pad in fp["pads"] for layer in pad["layers"])},
                   key=_natural)
    if paste:
        checks.append({"check": "dnp_pads_have_paste", "severity": "warning", "refs": paste,
                       "message": "DNP footprints still have paste apertures; the stencil will print "
                                  "solder on their pads"})
    if (order["order"].get("assembly_type") or "economic") == "economic" and outline:
        corners = corner_copper(view["graph"], outline, TOOLING_HOLE_RADIUS_MM)
        diagonals = {"top_left/bottom_right": ("top_left", "bottom_right"),
                     "top_right/bottom_left": ("top_right", "bottom_left")}
        clear = [name for name, (a, b) in diagonals.items() if not corners[a] and not corners[b]]
        checks.append({"check": "tooling_hole_corners", "severity": "info" if clear else "warning",
                       "details": {"radius_mm": TOOLING_HOLE_RADIUS_MM, "copper_near_corner": corners,
                                   "clear_diagonals": clear},
                       "message": (f"economic PCBA adds two {TOOLING_HOLE_DIAMETER_MM} mm tooling holes "
                                   "on opposite corners; " + (f"clear diagonal(s): {', '.join(clear)}"
                                   if clear else "copper lies near a corner on both diagonals; check "
                                   "where JLCPCB adds them in the viewer"))})
    form, adjustments = _effective_form(profile, order)
    for item in adjustments:
        if item["field"] == "via_covering" and item.get("automatic"):
            checks.append({"check": "via_covering_adjusted", "severity": "info",
                           "message": "the profile asks for tented vias, which JLCPCB does not offer for "
                                      "4+ layers; the order spec uses plugged (the form default)"})
    impedance = form.get("impedance_control")
    if (impedance.get("enabled") if isinstance(impedance, dict) else impedance):
        checks.append({"check": "impedance_control_selected", "severity": "info",
                       "message": "impedance control is selected and adds a fixed fee; drop it only "
                                  "with override_fabrication and a reason"})
    if profile is None:
        checks.append({"check": "fabrication_profile_missing", "severity": "warning",
                       "message": f"no {FAB_PROFILE}; the order spec will list board-derived fields only"})
    return checks


#: The stored order plan: exact against the board, bound to the decisions file and the
#: fabrication profile it was planned under.
ORDER_PLAN_KIND = plan_store.register(PlanKind(
    kind="jlcpcb-order", body_version="jlcpcb-order.v1", body_model=OperationsBody,
    planner="plan_jlcpcb_order", apply_operation="build_jlcpcb_order_package",
    required_dependencies=("order_decisions", "fabrication_profile"), freshness="exact",
    evaluator_version="exact.v1"))


def _order_dependencies(order_sha: str | None, profile_sha: str | None) -> dict[str, str]:
    return {"order_decisions": order_sha or "none", "fabrication_profile": profile_sha or "none"}


def _plan_response(plan: dict[str, Any], project: Path, board: Path) -> dict[str, Any]:
    lines = plan["lines"]
    parts = [line.get("part") or {} for line in lines]
    return {
        "success": True,
        "schema_version": "jlcpcb_order_plan.v1",
        "project_dir": str(project),
        "board_path": str(board),
        "board_sha256": plan["board_sha256"],
        "order_file": str(order_path(project)),
        "order_sha256": plan["order_sha256"],
        "summary": {
            "footprints": len(plan["view"]["footprints"]), "placed": len(plan["placed"]),
            "excluded": len(plan["excluded"]), "bom_lines": len(lines),
            "basic_lines": sum(part.get("library_type") == "basic" for part in parts),
            "extended_lines": sum(part.get("library_type") == "extended" and not part.get("preferred")
                                  for part in parts),
            "preferred_extended_lines": sum(part.get("library_type") == "extended" and bool(part.get("preferred"))
                                            for part in parts),
            "unresolved_lines": sum(line["status"] != "ok" for line in lines),
            "blockers": len(plan["blockers"]),
        },
        "order": plan["order"]["order"],
        "lines": lines,
        "excluded": plan["excluded"],
        "checks": plan["dfm"],
        "blockers": plan["blockers"],
    }


# --- fit --------------------------------------------------------------------------------------

def _fit(plan: dict[str, Any], project: Path, offline: bool,
         refs: list[str] | None = None) -> dict[str, Any]:
    order = plan["order"]
    overrides = index_by_ref(order["placement_overrides"])
    confirmed = set(index_by_ref(order["placement_confirmations"]))
    code_of = {ref: line["vendor_part"] for line in plan["lines"] for ref in line["refs"]
               if line.get("vendor_part")}
    wanted = set(refs) if refs else None
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    results: dict[str, dict[str, Any]] = {}
    for footprint in plan["placed"]:
        ref = footprint["reference"]
        if wanted is not None and ref not in wanted:
            continue
        if ref in overrides:
            row = overrides[ref]
            results[ref] = {"status": "override", "rotation_offset_deg": row["rotation_offset_deg"],
                            "offset_mm": row["offset_mm"], "reason": row["reason"]}
            continue
        if ref not in code_of:
            results[ref] = {"status": "no_vendor_part"}
            continue
        groups.setdefault((code_of[ref], pad_fingerprint(footprint)), []).append(footprint)
    corrections = []
    footprints_cache: dict[str, Any] = {}
    vendor_bodies: dict[str, list[list[dict[str, float]]]] = {}
    board_outline = plan["view"]["board"].get("outline_geometry") or {}
    outline_polygon = (board_outline.get("outer")
                       if board_outline.get("status") in {"exact", "sampled"} else None)
    for (code, _), members in sorted(groups.items(), key=lambda item: _natural(item[1][0]["reference"])):
        group_refs = [fp["reference"] for fp in members]
        head = members[0]
        try:
            if code not in footprints_cache:
                footprints_cache[code] = vendor.easyeda_footprint(code, offline=offline)
            source = footprints_cache[code]
        except vendor.VendorError as exc:
            for ref in group_refs:
                results[ref] = {"status": "vendor_footprint_unavailable", "error_code": exc.error_code,
                                "message": str(exc)}
            continue
        fit = fit_footprint(head, source["pads"])
        row: dict[str, Any] = {"refs": group_refs, "vendor_part": code, "footprint": head["footprint"],
                               "vendor_package": source["package"], "side": head["side"]}
        if fit["status"] != "ok":
            row.update(status="no_fit", fit=fit)
            corrections.append(row)
            for ref in group_refs:
                results[ref] = {"status": "no_fit"}
            continue
        reconciled = reconcile_correction(
            vendor=VENDOR, vendor_part=code, footprint=head, fit=fit,
            source={"kind": "easyeda", "package": source["package"], "sha256": source["sha256"]},
            refs=group_refs, visually_confirmed=any(ref in confirmed for ref in group_refs),
            project=str(project))
        record = reconciled["record"]
        use = record if reconciled["audit"] == "disagrees_with_confirmed" else fit
        row.update(status="ok", rotation_offset_deg=use["rotation_offset_deg"], offset_mm=use["offset_mm"],
                   fit={key: fit[key] for key in ("raw_offset_mm", "minimax_offset_mm", "max_residual_mm",
                                                   "minimax_residual_mm", "snapped_to_origin", "pads",
                                                   "same_number_pads", "renumbered_pads",
                                                   "equivalent_rotations")},
                   verification=record.get("verification"), library_audit=reconciled["audit"],
                   library_record_key=record["record_key"])
        corrections.append(row)
        outline = plan["view"]["board"].get("outline_bbox")
        body = source.get("body_polygons") or []
        for member in members:
            results[member["reference"]] = {"status": "ok", "rotation_offset_deg": use["rotation_offset_deg"],
                                            "offset_mm": use["offset_mm"]}
            pose = placement_pose(member, use["rotation_offset_deg"], use["offset_mm"])
            mirror = member["side"] == "bottom"
            overhang = vendor_body_overhang(pose, body, outline, mirror=mirror,
                                            outline_polygon=outline_polygon)
            if overhang > 0.05:
                results[member["reference"]]["vendor_body_overhang_mm"] = round(overhang, 3)
            if body:
                vendor_bodies[member["reference"]] = placed_vendor_body(pose, body, mirror)
    for footprint in plan["placed"]:
        ref = footprint["reference"]
        if footprint["side"] == "bottom" and ref in results and ref not in confirmed:
            results[ref]["unconfirmed_bottom"] = True
    return {"corrections": corrections, "by_ref": results,
            "body_spacing": _vendor_body_spacing(plan, vendor_bodies, wanted)}


def _vendor_body_spacing(plan: dict[str, Any], vendor_bodies: dict[str, list[list[dict[str, float]]]],
                         wanted: set[str] | None) -> dict[str, Any]:
    """Same-side gaps between the bodies JLCPCB places: the EasyEDA layer-99 outlines at the CPL pose.

    A part without one (no fit, an override, no layer-99 region in its EasyEDA footprint) is
    measured by its KiCad body -- fab, else silk outline, else courtyard -- at its board pose and
    listed under ``fallback_bodies``.
    """
    minimum = plan["order"]["order"].get("min_body_gap_mm")
    minimum = DEFAULT_MIN_BODY_GAP_MM if minimum is None else float(minimum)
    placed = {footprint["reference"] for footprint in plan["placed"]}
    sides = {footprint["reference"]: footprint["side"] for footprint in plan["placed"]}
    bodies, fallback = [], {}
    for ref, polygons in vendor_bodies.items():
        bodies.append({"reference": ref, "side": sides[ref], "body_source": "vendor",
                       "polygons": [[(point["x_mm"], point["y_mm"]) for point in polygon]
                                    for polygon in polygons]})
    for body in board_bodies(plan["view"], Path(plan["board_path"])):
        if body["reference"] in placed and body["reference"] not in vendor_bodies:
            bodies.append(body)
            fallback[body["reference"]] = body["body_source"]
    bodies.sort(key=lambda body: _natural(body["reference"]))
    result = body_spacing(bodies, minimum, wanted)
    if wanted is not None:
        # A refs-limited fit measures its parts against unfitted neighbours; name only those.
        shown = wanted | {ref for row in [*result["violations"], *result["closest_pairs"]]
                          for ref in row["refs"]}
        fallback = {ref: source for ref, source in fallback.items() if ref in shown}
    result["fallback_bodies"] = dict(sorted(fallback.items(), key=lambda item: _natural(item[0])))
    return result


def _body_spacing_message(spacing: dict[str, Any]) -> str:
    fallback = spacing["fallback_bodies"]
    note = (f"; {len(fallback)} part(s) have no EasyEDA body and were measured by their KiCad "
            f"outline: " + ", ".join(f"{ref} ({source})" for ref, source in fallback.items())
            if fallback else "")
    if spacing["violations"]:
        pairs = ", ".join(describe_pair(row) for row in spacing["violations"])
        return (f"{len(spacing['violations'])} same-side part pair(s) have component bodies closer "
                f"than {spacing['min_gap_mm']:g} mm; JLCPCB rejects such a PCBA order, so this "
                f"blocks ordering until the parts move apart: {pairs}{note}")
    closest = spacing["closest_pairs"][0] if spacing["closest_pairs"] else None
    return (f"all {spacing['pair_count']} same-side body pairs are at least "
            f"{spacing['min_gap_mm']:g} mm apart"
            + (f"; closest {describe_pair(closest)}" if closest else "") + note)


def _fit_checks(fit: dict[str, Any]) -> list[dict[str, Any]]:
    checks = []
    spacing = fit.get("body_spacing")
    if spacing:
        refs = sorted({ref for row in spacing["violations"] for ref in row["refs"]}, key=_natural)
        checks.append({"check": "vendor_body_spacing",
                       "severity": "error" if spacing["violations"] else "info",
                       **({"refs": refs} if refs else {}),
                       "details": {"min_gap_mm": spacing["min_gap_mm"],
                                   "pair_count": spacing["pair_count"],
                                   "violations": spacing["violations"],
                                   "closest_pairs": spacing["closest_pairs"],
                                   "fallback_bodies": spacing["fallback_bodies"]},
                       "message": _body_spacing_message(spacing)})
    overhang = {ref: row["vendor_body_overhang_mm"] for ref, row in fit["by_ref"].items()
                if row.get("vendor_body_overhang_mm")}
    if overhang:
        checks.append({"check": "vendor_body_overhangs_board_edge", "severity": "warning",
                       "refs": sorted(overhang, key=_natural), "details": overhang,
                       "message": "the EasyEDA body JLCPCB places extends past the board edge "
                                  "(mm per ref); confirm the 3D preview and that the part is meant "
                                  "to overhang"})
    return checks


def _fit_blockers(fit: dict[str, Any]) -> list[dict[str, Any]]:
    blockers = []
    for status in ("no_fit", "vendor_footprint_unavailable", "no_vendor_part"):
        refs = sorted((ref for ref, row in fit["by_ref"].items() if row["status"] == status), key=_natural)
        if refs:
            blockers.append({"check": f"placement_{status}", "refs": refs,
                             "message": f"{len(refs)} parts have no usable placement correction "
                                        f"({status}); fix the part or record override_placement"})
    bottom = sorted((ref for ref, row in fit["by_ref"].items() if row.get("unconfirmed_bottom")), key=_natural)
    if bottom:
        blockers.append({"check": "placement_bottom_unconfirmed", "refs": bottom,
                         "message": "bottom-side placements need confirm_placement after a viewer check"})
    spacing = fit.get("body_spacing")
    if spacing and spacing["violations"]:
        blockers.append({"check": "vendor_body_spacing", "severity": "error",
                         "refs": sorted({ref for row in spacing["violations"] for ref in row["refs"]},
                                        key=_natural),
                         "pairs": spacing["violations"], "message": _body_spacing_message(spacing)})
    return blockers


# --- outputs ----------------------------------------------------------------------------------

def _mm(value: float) -> str:
    return f"{value + 0.0:.4f}mm"


def _rotation(value: float) -> str:
    value = value % 360
    rounded = round(value)
    return str(int(rounded) % 360) if abs(value - rounded) < 1e-6 else f"{value:.2f}"


def _csv(rows: list[list[str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _bom(lines: list[dict[str, Any]]) -> bytes:
    rows = [["Comment", "Designator", "Footprint", "LCSC Part #"]]
    rows += [[line["comment"], ",".join(line["refs"]), line["footprint"], line["vendor_part"]]
             for line in lines]
    return _csv(rows)


def _cpl(plan: dict[str, Any], fit: dict[str, Any]) -> tuple[bytes, list[dict[str, Any]]]:
    origin = plan["order"]["order"].get("cpl_origin") or "absolute"
    outline = plan["view"]["board"].get("outline_bbox") or {}
    rows = [["Designator", "Mid X", "Mid Y", "Layer", "Rotation"]]
    poses = []
    for footprint in sorted(plan["placed"], key=lambda item: _natural(item["reference"])):
        correction = fit["by_ref"][footprint["reference"]]
        pose = placement_pose(footprint, correction["rotation_offset_deg"], correction["offset_mm"])
        x, y = pose["x_mm"], pose["y_mm"]
        if origin == "board_lower_left":
            x, y = x - outline["min_x_mm"], y + outline["max_y_mm"]
        rows.append([footprint["reference"], _mm(x), _mm(y),
                     "Top" if footprint["side"] == "top" else "Bottom", _rotation(pose["rotation_deg"])])
        poses.append({"ref": footprint["reference"], "kicad_rotation_deg": footprint["rotation_deg"],
                      "rotation_deg": pose["rotation_deg"] % 360, "x_mm": x, "y_mm": y})
    return _csv(rows), poses


def _set_path(target: dict[str, Any], dotted: str, value: Any) -> Any:
    keys = dotted.split(".")
    node = target
    for key in keys[:-1]:
        child = node.setdefault(key, {})
        if not isinstance(child, dict):
            raise ValueError(f"fabrication override {dotted!r} crosses a non-object field")
        node = child
    previous = node.get(keys[-1])
    node[keys[-1]] = value
    return previous


def _min_via(graph: dict[str, Any]) -> dict[str, Any] | None:
    vias = [via for via in graph["objects"].get("vias", []) if via.get("drill_mm")]
    if not vias:
        return None
    drill = min(via["drill_mm"] for via in vias)
    diameter = min(via["size_mm"] for via in vias)
    tiers = [(0.3, 0.4, "0.3mm/(0.4/0.45mm)"), (0.25, 0.35, "0.25mm/(0.35/0.40mm)"),
             (0.2, 0.3, "0.2mm/(0.3/0.35mm)"), (0.15, 0.25, "0.15mm/(0.25/0.3mm)")]
    tier = next((label for min_drill, min_diameter, label in tiers
                 if drill >= min_drill - 1e-6 and diameter >= min_diameter - 1e-6), None)
    return {"min_drill_mm": drill, "min_diameter_mm": diameter, "jlc_min_via_option": tier}


def _effective_form(profile: dict[str, Any] | None,
                    order: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The profile's order form with the order file's overrides and JLCPCB's option limits applied."""
    profile = json.loads(json.dumps(profile or {}))
    form = profile.get("order_form") or {}
    form.setdefault("stackup_code", (profile.get("stackup") or {}).get("code"))
    adjustments = []
    for override in order["fabrication_overrides"]:
        previous = _set_path(form, override["field"], override["value"])
        adjustments.append({"field": override["field"], "from": previous, "to": override["value"],
                            "reason": override["reason"]})
    if (form.get("layer_count") or 0) >= 4 and form.get("via_covering") == "tented":
        form["via_covering"] = "plugged"
        adjustments.append({"field": "via_covering", "from": "tented", "to": "plugged", "automatic": True,
                            "reason": "JLCPCB does not offer tented vias for 4+ layers"})
    return form, adjustments


def _order_spec(plan: dict[str, Any]) -> dict[str, Any]:
    form, adjustments = _effective_form(plan["profile"], plan["order"])
    order = plan["order"]["order"]
    outline = plan["view"]["board"].get("outline_bbox")
    stackup = form.get("stackup_code")
    impedance = form.get("impedance_control")
    via_covering = form.get("via_covering")
    spec = {
        "schema_version": "jlcpcb_order_spec.v1",
        "pcb": {
            "base_material": "FR-4",
            "layers": form.get("layer_count"),
            "dimensions_mm": bbox_dimensions(outline),
            "quantity": order.get("pcb_quantity"),
            "different_designs": form.get("different_designs") or 1,
            "delivery_format": form.get("delivery_format"),
            "thickness_mm": form.get("finished_thickness_mm"),
            "outer_copper_oz": form.get("outer_copper_oz"),
            "inner_copper_oz": form.get("inner_copper_oz") if (form.get("layer_count") or 0) >= 4 else None,
            "specify_stackup": bool(stackup),
            "stackup_code": stackup,
            "surface_finish": form.get("surface_finish"),
            "soldermask_color": (form.get("soldermask") or {}).get("front"),
            "silkscreen_color": (form.get("silkscreen") or {}).get("front"),
            "via_covering": via_covering,
            "min_via": _min_via(plan["view"]["graph"]),
            "impedance_control": (impedance.get("enabled") if isinstance(impedance, dict) else impedance),
            "order_number_marking": form.get("order_number_marking"),
            "remarks": form.get("remarks") or [],
        },
        "assembly": {
            "type": order.get("assembly_type"),
            "side": order.get("assembly_side"),
            "quantity": order.get("assembly_quantity"),
            "tooling_holes": "added_by_jlcpcb" if order.get("assembly_type") == "economic" else None,
            "confirm_parts_placement": True,
        },
        "product_description": order.get("product_description"),
        "adjustments": adjustments,
    }
    return spec


def _review(plan: dict[str, Any], fit: dict[str, Any], spec: dict[str, Any], files: dict[str, str],
            cpl_origin: str, board: Path) -> str:
    out = ["# JLCPCB order review", "",
           f"- Board: `{board.name}` ({plan['board_sha256']})",
           f"- Generated: {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}",
           f"- PCB quantity {spec['pcb']['quantity']}, assembly {spec['assembly']['type']} "
           f"{spec['assembly']['side']} x {spec['assembly']['quantity']}", "",
           "## Parts", "", "| Refs | Comment | LCSC | Type | Stock | Unit $ | Source |", "|---|---|---|---|---|---|---|"]
    total = 0.0
    for line in plan["lines"]:
        part = line.get("part") or {}
        kind = part.get("library_type") or "?"
        if kind == "extended" and part.get("preferred"):
            kind = "preferred ext."
        price = part.get("unit_price_usd")
        if price is not None:
            total += price * line["quantity_needed"]
        out.append(f"| {','.join(line['refs'])} | {line['comment']} | {line['vendor_part']} | {kind} | "
                   f"{part.get('stock')} | {price if price is not None else '?'} | {line['source']} |")
    extended = sum((line.get("part") or {}).get("library_type") == "extended" and
                   not (line.get("part") or {}).get("preferred") for line in plan["lines"])
    out += ["", f"Component cost estimate: ${total:.2f} for the assembly quantity, before attrition. "
            f"Extended (non-preferred) lines: {extended}; each carries JLCPCB's extended-part fee.", ""]
    subs = [line for line in plan["lines"] if line.get("substitution")]
    if subs:
        out += ["## Substitutions (user-confirmed)", ""]
        for line in subs:
            sub = line["substitution"]
            out.append(f"- {','.join(line['refs'])}: {sub['original_mpn']} -> {sub['replacement_mpn']} "
                       f"({line['vendor_part']})")
            out += [f"  - {item.get('source', '')}: {item['finding']}" for item in sub["evidence"]]
        out.append("")
    out += ["## Not assembled", ""]
    out += [f"- {row['ref']} {row['value']} ({row['footprint']}): {', '.join(row['reasons'])}"
            for row in plan["excluded"]] or ["- none"]
    out += ["", "## Placement corrections (vs KiCad pose)", ""]
    changed = [row for row in fit["corrections"] if row["status"] == "ok" and
               (row["rotation_offset_deg"] or row["offset_mm"]["x"] or row["offset_mm"]["y"])]
    for row in changed:
        out.append(f"- {','.join(row['refs'])} {row['footprint']} / {row['vendor_part']}: rotate "
                   f"{row['rotation_offset_deg']:+g} deg, offset ({row['offset_mm']['x']:+.3f}, "
                   f"{row['offset_mm']['y']:+.3f}) mm local, max pad error {row['fit']['max_residual_mm']:.3f} mm, "
                   f"{row['verification']}")
    overrides = [(ref, row) for ref, row in fit["by_ref"].items() if row["status"] == "override"]
    out += [f"- {ref}: manual override {row['rotation_offset_deg']:+g} deg ({row['reason']})"
            for ref, row in overrides]
    if not changed and not overrides:
        out.append("- none")
    out += ["", "## Checks", ""]
    out += [f"- [{item.get('severity', 'blocker')}] {item['check']}: {item['message']}"
            + (f" ({', '.join(item['refs'])})" if item.get("refs") else "") for item in plan["dfm"]] or ["- none"]
    out += ["", "## Order form", "", "```json", json.dumps(spec, indent=2, ensure_ascii=False), "```", "",
            "## What you still do", "",
            "1. Upload the gerber zip on cart.jlcpcb.com/quote and set the PCB fields above "
            "(changing PCB fields later resets stackup, auto-align and product description).",
            "2. Enable PCB Assembly, upload BOM and CPL, review part matches and the placement viewer."]
    if cpl_origin == "absolute":
        out.append("3. The CPL is in absolute KiCad coordinates: when the viewer offers to auto-align "
                   "the parts to the board, accept it (it is a pure translation); redo it after any PCB "
                   "spec change.")
    else:
        out.append("3. The CPL is relative to the board's lower-left corner (experimental): verify the "
                   "parts sit on their pads before accepting.")
    out += ["4. Fill the product description (HS code) if export requires it" +
            (f": {spec['product_description']}." if spec["product_description"] else "."),
            "5. Add to cart and check out yourself.",
            "6. Reply to the production-file and placement confirmation emails within 72 h.", "",
            "## Files", ""]
    out += [f"- `{name}` {digest}" for name, digest in files.items()]
    return "\n".join(out) + "\n"


def _gerbers(board: Path) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "gerbers"
        out.mkdir()
        run_kicad_cli("gerbers", ["pcb", "export", "gerbers", "-o", f"{out}/", str(board)], timeout_s=300)
        run_kicad_cli("drill", ["pcb", "export", "drill", "-o", f"{out}/", str(board)], timeout_s=300)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(out.iterdir()):
                archive.write(path, path.name)
        return buffer.getvalue()


def _publish_package(out: Path, outputs: dict[str, bytes]) -> None:
    """Replace ``out`` with exactly ``outputs``: readers see the previous package or this one.

    The files are written to a sibling staging directory and swapped in by rename, so a failure
    part-way leaves the previous package untouched.  ``out`` may hold only a previous package.
    """
    if out.exists():
        previous = out / "manifest.json"
        owned = {"manifest.json", *read_json_object(previous).get("outputs", {})} if previous.is_file() else set()
        foreign = sorted(path.name for path in out.iterdir() if path.name not in owned)
        if foreign:
            raise ValueError(f"output_dir holds files that are not part of an order package: "
                             f"{', '.join(foreign[:5])}; choose an empty or package-only directory")
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.", suffix=".staging", dir=out.parent))
    retired = staging.with_suffix(".retired")
    try:
        for name, data in outputs.items():
            write_bytes_atomic(staging / name, data)
        if out.exists():
            os.replace(out, retired)
        try:
            os.replace(staging, out)
        except BaseException:
            if retired.exists():
                os.replace(retired, out)
            raise
    finally:
        for path in (staging, retired):
            if path.exists():
                shutil.rmtree(path)


# --- tools ------------------------------------------------------------------------------------

@mcp.tool()
def search_jlcpcb_parts(queries: list[str], page_size: int = 8, offline: bool = False) -> dict[str, Any]:
    """Search JLCPCB's assembly parts library (LCSC codes) for MPNs, values or codes.

    Rows: code, mpn, manufacturer, package, library_type (basic/extended), preferred, stock,
    unit_price_usd (qty 1), datasheet_url, fetched_at. Results are cached for 24 h;
    offline=true reads the cache only. Use for unresolved lines and for substitution candidates;
    record choices with record_jlcpcb_order_decisions.
    """
    try:
        if not isinstance(queries, list) or not queries or len(queries) > 10:
            raise ValueError("queries must list 1-10 search strings")
        page_size = max(1, min(int(page_size), 20))
        results = []
        for query in queries:
            try:
                found = vendor.search_parts(str(query), page_size=page_size, offline=offline)
                results.append({"query": query, "total": found.get("total"), "fetched_at": found["fetched_at"],
                                "parts": [_compact_part(part) for part in found["parts"]]})
            except vendor.VendorError as exc:
                results.append({"query": query, "error_code": exc.error_code, "message": str(exc)})
        return {"success": True, "results": results}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def plan_jlcpcb_order(project_dir: str, board_path: str | None = None,
                      offline: bool = False) -> dict[str, Any]:
    """Plan a JLCPCB PCBA order for a KiCad project; read-only.

    Lists placed vs excluded footprints (DNP, THT, exclude flags, order-file exclusions), BOM
    lines with the LCSC part each resolves to (source: assignment/substitution from
    pcb-assembly-order.json, board_field, preference:project / preference:global for plain
    passives from the component preference tables, mpn_exact), stock, price,
    basic/extended type and a status (ok/unresolved/not_listed/low_stock/out_of_stock/
    mpn_mismatch/lookup_failed), DFM checks (side, edge overhang, DNP paste, tooling-hole
    corners, profile vs JLCPCB options) and blockers. Returns order_sha256 for the next decisions write, and ``plan``: the stored
    order plan (``plan_id``) that ``build_jlcpcb_order_package`` builds, with the placement
    corrections and footprint bindings it fitted frozen in it.  Writes nothing except the stored
    plan and the global preference table's one-time JLCPCB basic-passive seed.
    """
    try:
        project, board = _project(project_dir, board_path)
        plan = _plan(project, board, offline)
        fit = _fit(plan, project, offline)
        envelope = plan_store.put(
            project, ORDER_PLAN_KIND,
            subject=SubjectRef(kind="pcb_board", identity={"board": str(board)},
                               state={"board": plan["board_sha256"]}),
            dependencies=_order_dependencies(plan["order_sha256"], plan["profile_sha256"]),
            reach_mm=None, solver=SolverRef(provider="jlcpcb-vendor"),
            result=PlanResult(status="solved", applicable=not (plan["blockers"]
                                                               or _fit_blockers(fit)),
                              complete=True, open_count=len(plan["blockers"])),
            body=json.loads(json_text({"operations": [], "plan": plan, "fit": fit})))
        return {**_plan_response(plan, project, board), "plan": {
            "plan_id": envelope.plan_id, "kind": envelope.kind,
            "status": envelope.result.status,
            "applicable_when_planned": envelope.result.applicable,
            "complete": envelope.result.complete, "open_count": envelope.result.open_count,
            "freshness": envelope.freshness.policy}}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def record_jlcpcb_order_decisions(project_dir: str, decisions: list[dict[str, Any]],
                                  expected_order_sha256: str | None = None,
                                  dry_run: bool = False) -> dict[str, Any]:
    """Apply decisions to the project's pcb-assembly-order.json (vendor jlcpcb).

    ops: set_order{fields: pcb_quantity, assembly_quantity, assembly_type economic|standard,
    assembly_side top|bottom|both, product_description, cpl_origin absolute|board_lower_left,
    basename, min_body_gap_mm (null = 0.2)}; assign_part{refs, vendor_part, comment?, reason?};
    substitute_part{refs, vendor_part, original_mpn, replacement_mpn,
    evidence:[{source, finding}], user_confirmed:true,
    comment?} (only after the user agreed); clear_assignment{refs}; exclude{refs, reason
    hand_solder|no_stock|not_assembled|customer_supplied|other, note?}; include{refs};
    override_fabrication{field (dotted order_form path), value, reason};
    override_placement{refs, rotation_offset_deg, offset_mm{x,y} footprint frame, reason};
    clear_placement_override{refs}; confirm_placement{refs, method, note?}.
    expected_order_sha256 is required once the file exists (from plan or the last write).
    """
    try:
        project = Path(project_dir).expanduser().resolve()
        if not project.is_dir():
            raise ValueError(f"project_dir is not a directory: {project}")
        order, current = load_order(project, VENDOR)
        if current is not None and expected_order_sha256 != current:
            return {"success": False, "error": "stale_snapshot", "error_code": "stale_snapshot",
                    "message": "pcb-assembly-order.json changed; re-read its sha256 and retry",
                    "order_sha256": current}
        updated = apply_decisions(order, decisions)
        response = {"success": True, "order_file": str(order_path(project)), "dry_run": dry_run,
                    "previous_order_sha256": current,
                    "counts": {name: len(updated[name]) for name in
                               ("assignments", "exclusions", "fabrication_overrides",
                                "placement_overrides", "placement_confirmations")},
                    "order": updated["order"]}
        if dry_run:
            response["order_sha256"] = sha256_ref(json_text(updated).encode("utf-8"))
            response["applied"] = False
        else:
            response["order_sha256"] = write_order(project, updated)
            response["applied"] = True
        return response
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def fit_jlcpcb_placement(project_dir: str, board_path: str | None = None, refs: list[str] | None = None,
                         offline: bool = False) -> dict[str, Any]:
    """Fit the EasyEDA footprint JLCPCB places for each part onto the board pads.

    Per footprint+LCSC group: rotation_offset_deg and offset_mm (footprint-local, y up) to add to
    the KiCad pose, the fit evidence (least-squares and minimax offsets, max pad error, pads
    matched by number, renumbered pads), and the global-library record audit (new/match/
    replaced/disagrees_with_confirmed). Offsets under 0.1 mm snap to the KiCad origin.
    Corrections are stored in the global library and reused by later boards. Placement overrides
    from the order file win. EasyEDA rate-limits: on vendor_rate_limited wait and retry.
    The vendor_body_spacing check places each part's EasyEDA body (layer 99) at its CPL pose and
    lists every same-side pair closer than the order's min_body_gap_mm (default 0.2 mm, JLCPCB's
    minimum) as an error that blocks the build; parts without such a body use their KiCad
    fab/silk/courtyard outline and are named in fallback_bodies.
    """
    try:
        project, board = _project(project_dir, board_path)
        plan = _plan(project, board, offline)
        fit = _fit(plan, project, offline, refs)
        return {"success": True, "schema_version": "jlcpcb_placement_fit.v1",
                "board_sha256": plan["board_sha256"], "order_sha256": plan["order_sha256"],
                "corrections": fit["corrections"],
                "overrides": {ref: row for ref, row in fit["by_ref"].items() if row["status"] == "override"},
                "checks": _fit_checks(fit), "blockers": _fit_blockers(fit)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def build_jlcpcb_order_package(project_dir: str, plan_id: str,
                               board_path: str | None = None,
                               output_dir: str | None = None) -> dict[str, Any]:
    """Write the JLCPCB order package; refuses while any blocker (vendor_body_spacing too) remains.

    Replaces output_dir (default <project>/output/jlcpcb) as a whole with: <basename>-BOM-JLC.csv,
    <basename>-CPL-JLC.csv (rotation and origin corrected), <basename>-gerbers.zip (gerbers and
    drill exported by kicad-cli from the board the BOM/CPL were read from), order-spec.json
    (JLCPCB form fields from pcb-fabrication-profile.json + order-file overrides), review.md
    (decisions, corrections, checks, user steps) and manifest.json (sha256 of every input and
    output). ``plan_id`` is the stored order plan from ``plan_jlcpcb_order``: the build never
    re-plans, and a board, order file or fabrication profile changed since the plan refuses it
    (``plan_stale``).  The response carries ``release``.
    """
    try:
        project, board = _project(project_dir, board_path)
        envelope = plan_store.load(project, plan_id, "build_jlcpcb_order_package")
        _order, order_sha = load_order(project, VENDOR)
        _profile, profile_sha = _load_profile(project)
        plan_store.require_fresh(envelope, _order_dependencies(order_sha, profile_sha),
                                 {"board": file_sha256(board)})
        plan, fit = envelope.body["plan"], envelope.body["fit"]
        blockers = plan["blockers"] + _fit_blockers(fit)
        if blockers:
            raise KicadAutoError("order_blocked", f"{len(blockers)} blocker(s) ("
                                 + ", ".join(dict.fromkeys(item["check"] for item in blockers))
                                 + "); nothing was written; resolve them and plan again",
                                 blockers=blockers, planner="plan_jlcpcb_order")
        plan["dfm"] = plan["dfm"] + _fit_checks(fit)
        order = plan["order"]["order"]
        base = order.get("basename") or board.stem
        out = Path(output_dir).expanduser().resolve() if output_dir else project / "output" / "jlcpcb"
        bom = _bom(plan["lines"])
        cpl, poses = _cpl(plan, fit)
        gerbers = _gerbers(board)
        if file_sha256(board) != plan["board_sha256"]:
            raise KicadAutoError("stale_snapshot", "the board changed while the package was "
                                 "built; nothing was written; rebuild",
                                 board_sha256=file_sha256(board))
        spec = _order_spec(plan)
        outputs = {f"{base}-BOM-JLC.csv": bom, f"{base}-CPL-JLC.csv": cpl, f"{base}-gerbers.zip": gerbers,
                   "order-spec.json": json_text(spec).encode("utf-8")}
        digests = {name: sha256_ref(data) for name, data in outputs.items()}
        review = _review(plan, fit, spec, digests, order.get("cpl_origin") or "absolute", board).encode("utf-8")
        outputs["review.md"] = review
        digests["review.md"] = sha256_ref(review)
        manifest = {
            "schema_version": "jlcpcb_order_package.v1",
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "inputs": {
                "board": {"path": str(board), "sha256": plan["board_sha256"]},
                "order_file": {"path": str(order_path(project)), "sha256": plan["order_sha256"]},
                "fabrication_profile": ({"path": str(project / FAB_PROFILE), "sha256": plan["profile_sha256"]}
                                        if plan["profile_sha256"] else None),
                "vendor_footprints": sorted({row["vendor_part"] for row in fit["corrections"]}),
                "placement_records": sorted({row["library_record_key"] for row in fit["corrections"]
                                             if row.get("library_record_key")}),
            },
            "outputs": digests,
            "cpl_origin": order.get("cpl_origin") or "absolute",
            "poses": poses,
        }
        outputs["manifest.json"] = json_text(manifest).encode("utf-8")
        _publish_package(out, outputs)
        warnings = [item for item in plan["dfm"] if item.get("severity") == "warning"]
        return {"success": True, "schema_version": "jlcpcb_order_package.v1", "output_dir": str(out),
                "files": {name: digests.get(name) or sha256_ref(outputs[name]) for name in outputs},
                "summary": _plan_response(plan, project, board)["summary"],
                "warnings": warnings, "review": str(out / "review.md"),
                "release": {"verdict": "allowed", "gate": "jlcpcb_order.blockers",
                            "bound_to": {"plan_id": envelope.plan_id,
                                         "board_sha256": plan["board_sha256"]},
                            "reasons": []}}
    except Exception as exc:
        return error_response(exc)
