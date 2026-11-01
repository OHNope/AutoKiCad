"""Evidence-bound power conductor sizing and KiCad netclass application.

This module intentionally separates the physical calculation from electrical
intent discovery.  A rail name such as ``1V8`` contains neither its current nor
its allowed voltage drop, so the public tools require those inputs explicitly.
The calculation combines IPC-2221 current/temperature guidance with a DC
voltage-drop limit and emits widths per copper layer plus a conservative via
count.  It never guesses a source, sink, or load from a net name.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from .pcb_fabrication_tools import _read_stackup, _stackup_node
from ..pcb.pcb_netclass_rules import (field_float, merged_diff_pair_dimension_presets,
                                      merged_track_width_presets, merged_via_dimension_presets)
from ..pcb.pcb_board import load_board, read_pcb_graph
from ..core.errors import KicadAutoError
from ..core.sexpr_lite import child as _child, tag as _tag
from ..pcb.pcb_contracts import PowerRailBudget
from ..pcb.pcb_design_rules import (
    ROUTING_BUILTIN_DEFAULTS, default_netclass_of, local_clearance_regions, project_design_settings,
    project_net_settings, project_sibling, read_netclasses, resolve_net_clearances,
)
from ..pcb.response_profiles import persist_json_artifact, plan_artifact_ref
from ..app.context import new_context
from ..app.pcb_project_edits import commit_project_files
from ..runtime.projection import apply_response
from ..runtime.server_core import error_response, mcp, resolve_board_path
from ..core.hash_utils import canonical_json_bytes, digest_hex, file_sha256, sha256_ref
from ..core.fileio import load_project_document


SCHEMA_VERSION = "pcb_power_distribution.v1"
_ARTIFACT_KIND = "pcb-power-distribution"
_DISTRIBUTION_ID_RE = re.compile(rf"^{_ARTIFACT_KIND}-[0-9a-f]{{20}}$")
_COPPER_RESISTIVITY_OHM_MM2_PER_M = 0.017241
_MM_PER_MIL = 0.0254
_MM2_PER_MIL2 = _MM_PER_MIL ** 2
#: Typical load as a fraction of a ``source_limit`` budget, reported so the trade-off is visible.
TYPICAL_SOURCE_LIMIT_FRACTION = 0.1
#: Pin-field conflicts listed per rail before truncation.
_PIN_FIELD_CONFLICT_LIMIT = 8


def _net_key(name: Any) -> str:
    return str(name or "").strip().lstrip("/")


def _pin_field_context(board: Path, project: Path | None) -> dict[str, Any] | None:
    """Pads grouped by footprint plus the clearance that prices a pin field, or ``None``."""
    try:
        graph = read_pcb_graph(board)
    except Exception:  # noqa: BLE001 - a pin-field warning must never fail the sizing plan
        return None
    clearance, source = float(ROUTING_BUILTIN_DEFAULTS["clearance_mm"]), "builtin_default"
    entry = default_netclass_of(read_netclasses(project)) if project is not None and project.is_file() else None
    value = (entry or {}).get("clearance")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        clearance, source = float(value), "project_netclass"
    try:
        per_net = resolve_net_clearances(board, clearance, None).get("net_clearances_mm") or {}
    except Exception:  # noqa: BLE001
        per_net = {}
    try:
        local = {str(region["footprint"]): float(region["clearance_mm"])
                 for region in local_clearance_regions(board, graph)}
    except Exception:  # noqa: BLE001
        local = {}
    by_footprint: dict[str, list[dict[str, Any]]] = {}
    for pad in graph.get("objects", {}).get("pads", []) or []:
        # Paste-only apertures and other non-copper pads are not part of the pin field.
        if any(str(layer).endswith(".Cu") for layer in pad.get("layers") or []):
            by_footprint.setdefault(str(pad.get("footprint_id")), []).append(pad)
    return {"by_footprint": by_footprint, "clearance_mm": clearance, "clearance_source": source,
            "net_clearances_mm": {str(key): float(val) for key, val in per_net.items()},
            "local_clearance_mm": local}


def _pin_field_conflicts(context: dict[str, Any], net_name: str,
                         width_mm: float) -> list[dict[str, Any]]:
    """Pads on ``net_name`` whose pin field cannot pass ``width_mm``: width > pitch - clearance.

    ``pitch`` is the centre distance to the nearest same-footprint copper pad on a different net.
    ``clearance`` is the footprint's courtyard rule (``add_local_clearance_rule``) when it has
    one -- the rule exists for exactly this pin field -- else the larger of the rail's and that
    neighbour's netclass clearance.
    """
    wanted = _net_key(net_name)
    per_net = context["net_clearances_mm"]
    conflicts: list[dict[str, Any]] = []
    for pads in context["by_footprint"].values():
        for pad in pads:
            if _net_key(pad.get("net_name")) != wanted or int(pad.get("net", 0) or 0) <= 0:
                continue
            px, py = pad["position"]["x_mm"], pad["position"]["y_mm"]
            best: tuple[float, dict[str, Any]] | None = None
            for other in pads:
                if other is pad or int(other.get("net", 0) or 0) == int(pad.get("net", 0) or 0):
                    continue
                distance = math.hypot(other["position"]["x_mm"] - px,
                                      other["position"]["y_mm"] - py)
                if distance > 0 and (best is None or distance < best[0]):
                    best = (distance, other)
            if best is None:
                continue
            pitch, neighbour = best
            clearance = context["local_clearance_mm"].get(str(pad.get("reference")))
            if clearance is None:
                clearance = max(context["clearance_mm"],
                                per_net.get(str(pad.get("net")), 0.0),
                                per_net.get(str(neighbour.get("net")), 0.0))
            limit = pitch - clearance
            if width_mm > limit + 1e-9:
                conflicts.append({
                    "pad": f"{pad.get('reference')}.{pad.get('number')}",
                    "neighbour_pad": f"{neighbour.get('reference')}.{neighbour.get('number')}",
                    "pin_pitch_mm": round(pitch, 6), "clearance_mm": round(clearance, 6),
                    "pin_field_limit_mm": round(limit, 6), "width_mm": round(width_mm, 6),
                })
    conflicts.sort(key=lambda item: (item["pin_field_limit_mm"], item["pad"]))
    return conflicts


def _number(value: Any, field: str, *, minimum: float = 0.0) -> float:
    number = field_float(value, field, allow_zero=minimum == 0.0)
    if number < minimum:
        raise ValueError(f"{field} must be at least {minimum:g}")
    return number


def _layers(board: Path, copper_thickness_mm: dict[str, float] | None
            ) -> dict[str, tuple[float, bool]]:
    """Return ``layer -> (copper thickness mm, is_outer)`` from the board stackup, or from
    ``copper_thickness_mm`` for a board without one (a stripped or hand-drawn 2-layer board)."""
    if _stackup_node(load_board(board)) is None:
        if not copper_thickness_mm:
            raise ValueError("board has no setup.stackup: pass copper_thickness_mm "
                             "{layer: mm} for its copper layers (1 oz = 0.035 mm)")
        table = _child(load_board(board), "layers") or []
        names = [str(row[1]) for row in table[1:]
                 if isinstance(row, list) and len(row) > 1 and str(row[1]).endswith(".Cu")]
        missing = [name for name in names if name not in copper_thickness_mm]
        if missing or set(copper_thickness_mm) - set(names):
            raise ValueError(f"copper_thickness_mm must name exactly the copper layers {names}")
        return {name: (_number(copper_thickness_mm[name], f"copper_thickness_mm.{name}",
                               minimum=1e-6), name in {"F.Cu", "B.Cu"}) for name in names}
    if copper_thickness_mm:
        raise ValueError("the board stackup states its copper thickness; copper_thickness_mm is "
                         "only for a board without setup.stackup")
    rows, _, _, _ = _read_stackup(board)
    copper = [row for row in rows if str(row.get("type", "")).lower() == "copper"]
    result: dict[str, tuple[float, bool]] = {}
    for index, row in enumerate(copper):
        name = str(row.get("name") or "")
        thickness = row.get("thickness_mm")
        if not name or not isinstance(thickness, (int, float)) or thickness <= 0:
            continue
        result[name] = (float(thickness), index in {0, len(copper) - 1})
    if not result:
        raise ValueError("board stackup has no copper thickness data")
    return result


def _round_up(value: float, step: float) -> float:
    return round(math.ceil((value - 1e-12) / step) * step, 6)


def _ipc_width_mm(current_a: float, temperature_rise_c: float,
                  thickness_mm: float, *, outer: bool) -> float:
    """Solve IPC-2221's I=k*ΔT^.44*A^.725 relation for trace width."""
    k = 0.048 if outer else 0.024
    area_mil2 = (current_a / (k * temperature_rise_c ** 0.44)) ** (1.0 / 0.725)
    thickness_mil = thickness_mm / _MM_PER_MIL
    return area_mil2 / thickness_mil * _MM_PER_MIL


def _drop_width_mm(current_a: float, length_mm: float, thickness_mm: float,
                   max_drop_mv: float) -> float:
    # rho * L * I / (t * V), with rho in ohm*mm²/m and length converted to m.
    return (_COPPER_RESISTIVITY_OHM_MM2_PER_M * (length_mm / 1000.0) * current_a /
            (thickness_mm * (max_drop_mv / 1000.0)))


def _via_capacity_a(diameter_mm: float, drill_mm: float, plating_um: float,
                    temperature_rise_c: float) -> float:
    """Conservative barrel capacity using the IPC internal-layer coefficient."""
    mean_diameter = (diameter_mm + drill_mm) / 2.0
    barrel_area_mm2 = math.pi * mean_diameter * (plating_um / 1000.0)
    area_mil2 = barrel_area_mm2 / _MM2_PER_MIL2
    return 0.024 * temperature_rise_c ** 0.44 * area_mil2 ** 0.725


def _normalize_rail(item: Any, index: int, available_layers: set[str], outer_layers: list[str],
                    minimum_width_mm: float, default_temperature_rise_c: float) -> dict[str, Any]:
    path = f"rails[{index}]"
    if not isinstance(item, dict):
        raise ValueError(f"{path} must be an object")
    net_name = item.get("net_name")
    if not isinstance(net_name, str) or not net_name.strip():
        raise ValueError(f"{path}.net_name must be a non-empty string")
    current = _number(item.get("continuous_current_a"), f"{path}.continuous_current_a", minimum=1e-12)
    drop = _number(item.get("max_voltage_drop_mv"), f"{path}.max_voltage_drop_mv", minimum=1e-12)
    length = _number(item.get("worst_case_length_mm"), f"{path}.worst_case_length_mm", minimum=1e-12)
    basis = item.get("current_basis")
    if basis not in {"validated_load", "source_limit", "estimated", "user_confirmed"}:
        raise ValueError(f"{path}.current_basis must be validated_load, source_limit, estimated, "
                         "or user_confirmed")
    refs = item.get("evidence_refs")
    if not isinstance(refs, list) or not all(isinstance(ref, str) and ref.strip() for ref in refs) or not refs:
        raise ValueError(f"{path}.evidence_refs must be a non-empty string array")
    # Tracks run on the outer layers unless a rail says otherwise; folding the thinner, cooler
    # inner copper into the default made a 4 A outer-layer trunk 5.3 mm wide.
    raw_layers = item.get("layers") or outer_layers
    if not isinstance(raw_layers, list) or not raw_layers or any(not isinstance(layer, str) for layer in raw_layers):
        raise ValueError(f"{path}.layers must be a non-empty string array")
    if any(layer not in available_layers for layer in raw_layers):
        unknown = sorted(set(raw_layers) - available_layers)
        raise ValueError(f"{path}.layers names unknown copper layers: {', '.join(unknown)}")
    temperature = _number(item.get("temperature_rise_c", default_temperature_rise_c),
                          f"{path}.temperature_rise_c", minimum=1e-12)
    result = {
        "net_name": net_name.strip(), "continuous_current_a": current,
        "max_voltage_drop_mv": drop, "worst_case_length_mm": length,
        "temperature_rise_c": temperature, "current_basis": basis,
        "evidence_refs": [ref.strip() for ref in refs], "layers": list(dict.fromkeys(raw_layers)),
        "minimum_width_mm": _number(item.get("minimum_width_mm", minimum_width_mm),
                                    f"{path}.minimum_width_mm", minimum=minimum_width_mm),
        "implementation": item.get("implementation", "track"),
    }
    if result["implementation"] not in {"track", "plane", "mixed"}:
        raise ValueError(f"{path}.implementation must be track, plane, or mixed")
    return result


def _rail_input(item: Any) -> Any:
    """Validate one rail against the public ``PowerRailBudget`` contract (model or raw dict)."""
    if isinstance(item, PowerRailBudget):
        return item.model_dump(exclude_none=True)
    if isinstance(item, dict):
        return PowerRailBudget.model_validate(item).model_dump(exclude_none=True)
    return item


def calculate_power_distribution(board_path: str, rails: list[dict[str, Any]],
                                 temperature_rise_c: float = 10.0,
                                 via_diameter_mm: float = 0.6,
                                 via_drill_mm: float = 0.3,
                                 via_plating_um: float = 25.0,
                                 via_derating: float = 0.7,
                                 preset_step_mm: float = 0.05,
                                 copper_thickness_mm: dict[str, float] | None = None,
                                 ) -> dict[str, Any]:
    """Calculate physical widths from explicit electrical budgets; never mutate files."""
    try:
        board = resolve_board_path(board_path)
        if not board.is_file():
            raise ValueError("board_path does not exist")
        if not isinstance(rails, list) or not rails:
            raise ValueError("rails must be a non-empty array; no net-name inference is performed")
        default_temp = _number(temperature_rise_c, "temperature_rise_c", minimum=1e-12)
        if not 0 < via_derating <= 1:
            raise ValueError("via_derating must be within (0, 1]")
        if preset_step_mm <= 0:
            raise ValueError("preset_step_mm must be positive")
        stackup = _layers(board, copper_thickness_mm)
        outer_layers = sorted(layer for layer, (_, outer) in stackup.items() if outer)
        # KiCad ``power``-typed inner layers are the board's planes (see pcb_layer_roles).
        table = _child(load_board(board), "layers") or []
        plane_layers = {str(row[1]) for row in table[1:]
                        if isinstance(row, list) and len(row) > 2 and _tag(row[2]) == "power"}
        project = project_sibling(board, ".kicad_pro")
        minimum_width = 0.0
        if project and project.is_file():
            rules = project_design_settings(load_project_document(project)).get("rules") or {}
            minimum_width = float(rules.get("min_track_width", 0.0) or 0.0)
        normalized = [_normalize_rail(_rail_input(item), index, set(stackup), outer_layers,
                                      minimum_width, default_temp)
                      for index, item in enumerate(rails)]
        if len({rail["net_name"] for rail in normalized}) != len(normalized):
            raise ValueError("each power rail must name a distinct KiCad net")
        via_diameter = _number(via_diameter_mm, "via_diameter_mm", minimum=1e-12)
        via_drill = _number(via_drill_mm, "via_drill_mm", minimum=1e-12)
        if via_drill >= via_diameter:
            raise ValueError("via_drill_mm must be less than via_diameter_mm")
        via_capacity = _via_capacity_a(via_diameter, via_drill,
                                       _number(via_plating_um, "via_plating_um", minimum=1e-12),
                                       default_temp)
        pin_field = _pin_field_context(board, project)
        warnings: list[str] = []
        warning_details: list[dict[str, Any]] = []
        planned: list[dict[str, Any]] = []
        for rail in normalized:
            per_layer: dict[str, dict[str, float]] = {}
            for layer in rail["layers"]:
                thickness, outer = stackup[layer]
                ipc = _ipc_width_mm(rail["continuous_current_a"], rail["temperature_rise_c"], thickness,
                                    outer=outer)
                drop = _drop_width_mm(rail["continuous_current_a"], rail["worst_case_length_mm"], thickness,
                                      rail["max_voltage_drop_mv"])
                required = max(ipc, drop, rail["minimum_width_mm"])
                per_layer[layer] = {
                    "copper_thickness_mm": thickness,
                    "ipc_2221_width_mm": round(ipc, 6),
                    "voltage_drop_width_mm": round(drop, 6),
                    "required_width_mm": _round_up(required, preset_step_mm),
                }
            # On a plane layer a mixed/plane rail is carried by its pour, so that layer's number
            # is the narrowest neck the pour may have, not a track width.  Folding it into the
            # netclass made a 1.8 A +3V3 rail a 4.05 mm "track" (0.5 oz inner copper).
            zone_layers = [layer for layer in per_layer
                           if rail["implementation"] in {"plane", "mixed"} and layer in plane_layers]
            for layer in zone_layers:
                per_layer[layer]["carrier"] = "zone"
                per_layer[layer]["minimum_zone_neck_mm"] = per_layer[layer]["required_width_mm"]
            track_layers = [layer for layer in per_layer if layer not in zone_layers] or list(per_layer)
            width = max(per_layer[layer]["required_width_mm"] for layer in track_layers)
            via_count = max(1, math.ceil(rail["continuous_current_a"] / (via_capacity * via_derating)))
            entry: dict[str, Any] = {
                **rail,
                "per_layer": per_layer,
                "zone_layers": zone_layers,
                "netclass_track_width_mm": width,
                "via_requirement": {
                    "diameter_mm": via_diameter, "drill_mm": via_drill,
                    "single_via_capacity_a": round(via_capacity, 6), "derating": via_derating,
                    "minimum_parallel_vias": via_count,
                },
            }
            if rail["current_basis"] == "source_limit":
                # A source capability bound is not load demand: show what a typical load needs,
                # so a width driven by the limit is a visible trade-off, not a silent default.
                typical = rail["continuous_current_a"] * TYPICAL_SOURCE_LIMIT_FRACTION
                typical_width = max(_round_up(max(
                    _ipc_width_mm(typical, rail["temperature_rise_c"], stackup[layer][0],
                                  outer=stackup[layer][1]),
                    _drop_width_mm(typical, rail["worst_case_length_mm"], stackup[layer][0],
                                   rail["max_voltage_drop_mv"]),
                    rail["minimum_width_mm"]), preset_step_mm) for layer in track_layers)
                entry["source_limit_tradeoff"] = {
                    "fraction_of_limit": TYPICAL_SOURCE_LIMIT_FRACTION,
                    "continuous_current_a": round(typical, 6),
                    "netclass_track_width_mm": typical_width,
                }
                warnings.append(
                    f"source_limit_width: {rail['net_name']} is {width:.3f} mm at the "
                    f"{rail['continuous_current_a']:g} A source limit; at "
                    f"{TYPICAL_SOURCE_LIMIT_FRACTION:.0%} of the limit ({typical:g} A) it "
                    f"would be {typical_width:.3f} mm")
            if pin_field is not None:
                conflicts = _pin_field_conflicts(pin_field, rail["net_name"], width)
                if conflicts:
                    worst = conflicts[0]
                    entry["pin_field_conflicts"] = conflicts[:_PIN_FIELD_CONFLICT_LIMIT]
                    entry["pin_field_conflict_count"] = len(conflicts)
                    detail = {"code": "width_exceeds_pin_field", "net_name": rail["net_name"],
                              "pad": worst["pad"], "width_mm": width,
                              "pin_field_limit_mm": worst["pin_field_limit_mm"],
                              "pads": [item["pad"] for item in conflicts[:_PIN_FIELD_CONFLICT_LIMIT]],
                              "conflict_count": len(conflicts)}
                    warning_details.append(detail)
                    warnings.append(
                        f"width_exceeds_pin_field: {worst['pad']} ({rail['net_name']} "
                        f"{width:.3f} mm > pin pitch {worst['pin_pitch_mm']:.3f} - clearance "
                        f"{worst['clearance_mm']:.3f} = {worst['pin_field_limit_mm']:.3f} mm; "
                        f"{len(conflicts)} pad(s) affected; neck down at the pin or lower the "
                        "current budget)")
            planned.append(entry)
        return {
            "success": True, "schema_version": SCHEMA_VERSION, "status": "ready",
            "board_path": str(board), "board_sha256": file_sha256(board),
            "project_sha256": file_sha256(project) if project and project.is_file() else None,
            "algorithm": {
                "current_temperature": "IPC-2221 I=k*ΔT^0.44*A^0.725; k=0.048 outer, 0.024 inner",
                "voltage_drop": "R=ρL/(wt), ρ=0.017241 Ω·mm²/m at 20°C",
                "sizing_rule": "max(IPC width, voltage-drop width, manufacturing minimum), rounded up",
                "via_rule": "IPC internal-equivalent plated-barrel capacity divided by requested derating",
            },
            "rails": planned,
            "warnings": ([
                "source_limit budgets are conservative source capability bounds, not measured load demand"
            ] if any(rail["current_basis"] == "source_limit" for rail in planned) else []) + ([
                "estimated budgets are derived loads; confirm them before release"
            ] if any(rail["current_basis"] == "estimated" for rail in planned) else []) + warnings,
            "warning_details": warning_details,
            "pin_field_check": ({"status": "checked", "clearance_mm": pin_field["clearance_mm"],
                                 "clearance_source": pin_field["clearance_source"],
                                 "local_clearance_mm": pin_field["local_clearance_mm"],
                                 "rule": "warn when width > pitch - clearance of any copper pin "
                                         "on the net; a footprint's courtyard rule overrides"}
                                if pin_field is not None else {"status": "unavailable"}),
        }
    except Exception as exc:
        return error_response(exc)


def _class_name(net_name: str) -> str:
    token = re.sub(r"[^A-Za-z0-9]+", "_", net_name.strip().lstrip("/")).strip("_").upper()
    return f"PWR_{token or 'RAIL'}"


def _base_class(document: dict[str, Any]) -> dict[str, Any]:
    classes = project_net_settings(document).get("classes")
    if not isinstance(classes, list):
        raise ValueError("project.net_settings.classes must be an array")
    default = next((item for item in classes if isinstance(item, dict) and item.get("name") == "Default"), None)
    if default is None:
        raise ValueError("project has no Default netclass")
    return dict(default)


def _apply_distribution_document(document: dict[str, Any], distribution: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    if distribution.get("schema_version") != SCHEMA_VERSION or distribution.get("status") != "ready":
        raise ValueError("distribution must be a ready pcb_power_distribution.v1 plan")
    classes = document.setdefault("net_settings", {}).setdefault("classes", [])
    patterns = document["net_settings"].setdefault("netclass_patterns", [])
    if not isinstance(classes, list) or not isinstance(patterns, list):
        raise ValueError("project netclass settings must be arrays")
    base = _base_class(document)
    class_names: list[str] = []
    for rail in distribution.get("rails", []):
        if not isinstance(rail, dict):
            raise ValueError("distribution rails must be objects")
        name, net = _class_name(str(rail.get("net_name") or "")), str(rail.get("net_name") or "")
        width = _number(rail.get("netclass_track_width_mm"), f"distribution[{net}].netclass_track_width_mm", minimum=1e-12)
        candidate = dict(base)
        candidate.update({"name": name, "priority": 0, "track_width": width,
                          "via_diameter": rail["via_requirement"]["diameter_mm"],
                          "via_drill": rail["via_requirement"]["drill_mm"]})
        classes[:] = [item for item in classes if not (isinstance(item, dict) and item.get("name") == name)]
        classes.append(candidate)
        patterns[:] = [item for item in patterns if not (isinstance(item, dict) and item.get("pattern") == net)]
        patterns.append({"netclass": name, "pattern": net})
        class_names.append(name)
    design = document.setdefault("board", {}).setdefault("design_settings", {})
    if not isinstance(design, dict):
        raise ValueError("project.board.design_settings must be an object")
    design["track_widths"] = merged_track_width_presets(document, [])
    design["via_dimensions"] = merged_via_dimension_presets(document)
    design["diff_pair_dimensions"] = merged_diff_pair_dimension_presets(document, [])
    return document, class_names


def persist_power_distribution(plan: dict[str, Any]) -> dict[str, Any]:
    """Persist a ready plan beside its board and return its ``plan_artifact`` reference."""
    board = Path(plan["board_path"])
    ref = persist_json_artifact(board.parent, _ARTIFACT_KIND, plan)
    return {"plan_artifact": plan_artifact_ref(ref)}


def _load_distribution(board: Path, plan_id: str,
                       expected_plan_sha256: str | None) -> dict[str, Any]:
    """Resolve a ``plan_artifact.artifact_id`` beside ``board`` and verify its content digest."""
    token = Path(str(plan_id).removeprefix("artifact:")).stem
    if not str(plan_id).startswith("artifact:") or not _DISTRIBUTION_ID_RE.match(token):
        raise ValueError("plan_id must be the plan_artifact.artifact_id returned by "
                         "plan_pcb_power_distribution")
    path = board.parent / ".kicad-auto" / "response-artifacts" / f"{token}.json"
    if not path.is_file():
        raise ValueError(f"distribution {token} not found beside this board; re-plan")
    plan = json.loads(path.read_text(encoding="utf-8"))
    actual = sha256_ref(canonical_json_bytes(plan))
    if not digest_hex(actual).startswith(token.rsplit("-", 1)[-1]):
        raise ValueError(f"distribution {token} content does not match its id")
    if expected_plan_sha256 is not None and actual != expected_plan_sha256:
        # Compact responses strip digests from text, so the field names must carry the meaning.
        raise ValueError(
            f"plan artifact hash mismatch: expected_plan_sha256 {expected_plan_sha256} is not "
            f"this plan's plan_artifact.sha256 {actual} (the canonical plan digest, not the plan "
            "file's hash); pass plan_artifact.sha256 from the plan response or replan")
    return plan


def _apply_width_overrides(distribution: dict[str, Any],
                           overrides: dict[str, float] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Raise netclass widths above the calculated minimum; below-minimum is refused."""
    if not overrides:
        return distribution, []
    rails = {str(rail.get("net_name")): rail for rail in distribution.get("rails", [])
             if isinstance(rail, dict)}
    unknown = sorted(set(overrides) - set(rails))
    if unknown:
        raise ValueError(f"width_overrides_mm names nets not in the plan: {', '.join(unknown)}")
    margins: list[dict[str, Any]] = []
    updated = []
    for rail in distribution.get("rails", []):
        net = str(rail.get("net_name"))
        if net not in overrides:
            updated.append(rail)
            continue
        calculated = float(rail["netclass_track_width_mm"])
        width = _number(overrides[net], f"width_overrides_mm[{net}]", minimum=1e-12)
        if width + 1e-9 < calculated:
            raise ValueError(f"width_overrides_mm[{net}]={width:g} is below the calculated "
                             f"minimum {calculated:g} mm")
        margins.append({"net_name": net, "calculated_width_mm": calculated,
                        "applied_width_mm": width, "design_margin_mm": round(width - calculated, 6)})
        updated.append({**rail, "netclass_track_width_mm": width})
    return {**distribution, "rails": updated}, margins


@mcp.tool()
def plan_pcb_power_distribution(board_path: str, rails: list[PowerRailBudget],
                                width_overrides_mm: dict[str, float] | None = None,
                                temperature_rise_c: float = 10.0,
                                via_diameter_mm: float = 0.6,
                                via_drill_mm: float = 0.3,
                                via_plating_um: float = 25.0,
                                via_derating: Annotated[float, Field(gt=0, le=1)] = 0.7,
                                preset_step_mm: Annotated[float, Field(gt=0)] = 0.05,
                                copper_thickness_mm: dict[str, float] | None = None,
                                ) -> dict[str, Any]:
    """Calculate evidence-bound per-rail track widths and via counts without writing.

    Each rail is an explicit budget (see ``PowerRailBudget``); missing inputs fail
    closed: net names never imply a current or power-domain role.  ``width_overrides_mm
    {net: width}`` raises a rail's netclass width above the calculated minimum (never below);
    the excess is reported as ``design_margin``.  The plan is persisted; pass
    ``plan_artifact.artifact_id`` as ``plan_id`` to ``apply_pcb_power_distribution_rules``.
    Copper thickness comes from ``setup.stackup``; a board without one takes
    ``copper_thickness_mm {layer: mm}`` for every copper layer instead.  A rail without
    ``layers`` is sized on the outer layers.

    Warns ``width_exceeds_pin_field: <pad alias>`` when a rail's width exceeds
    pitch - clearance at any pin on the net (``warning_details``), and for
    ``current_basis=source_limit`` reports the width at 10 % of the limit
    (``rails[].source_limit_tradeoff``).
    """
    try:
        result = calculate_power_distribution(board_path, rails, temperature_rise_c,
                                              via_diameter_mm, via_drill_mm, via_plating_um,
                                              via_derating, preset_step_mm, copper_thickness_mm)
        if result.get("success") and result.get("status") == "ready":
            result, margins = _apply_width_overrides(result, width_overrides_mm)
            if margins:
                result["design_margin"] = margins
            try:
                result.update(persist_power_distribution(result))
            except OSError as exc:
                result["warnings"] = [*result.get("warnings", []), f"plan_not_persisted: {exc}"]
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def apply_pcb_power_distribution_rules(board_path: str, plan_id: str, *,
                                       expected_plan_sha256: str | None = None,
                                       dry_run: bool = True) -> dict[str, Any]:
    """Write a ``plan_pcb_power_distribution`` plan's power netclasses and KiCad sizes atomically.

    dry_run defaults to true: preview only; check ``applied``.  The board and ``.kicad_pro`` must
    be unchanged since the plan (``stale_distribution`` -> re-plan).  Only the sibling
    ``.kicad_pro`` changes; existing copper is not resized (use the ``update_track_width`` patch
    operation).
    """
    try:
        board = resolve_board_path(board_path)
        project = project_sibling(board, ".kicad_pro")
        if not board.is_file() or project is None or not project.is_file():
            raise ValueError("board_path needs an existing sibling .kicad_pro")
        distribution = _load_distribution(board, plan_id, expected_plan_sha256)
        board_hash, project_before = file_sha256(board), project.read_bytes()
        project_hash = sha256_ref(project_before)
        planned_project = distribution.get("project_sha256")
        stale = ("board" if distribution.get("board_sha256") != board_hash else
                 "project" if planned_project and planned_project != project_hash else None)
        if stale:
            raise KicadAutoError("plan_stale",
                                 f"the {stale} changed since plan_pcb_power_distribution; re-plan",
                                 planner="plan_pcb_power_distribution", changed=[stale],
                                 expected=distribution.get("board_sha256"), current=board_hash)
        document = json.loads(project_before.decode("utf-8"))
        document, class_names = _apply_distribution_document(document, distribution)
        project_after = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        response = {
            "success": True, "schema_version": "pcb_power_distribution_apply.v1", "dry_run": dry_run,
            "changed": project_after != project_before, "board_path": str(board), "project_path": str(project),
            "plan_id": plan_id,
            "before": {"board_sha256": board_hash, "project_sha256": project_hash},
            "after": {"board_sha256": board_hash, "project_sha256": sha256_ref(project_after)},
            "netclasses": class_names,
            "netclass_track_widths_mm": {str(rail.get("net_name")): rail["netclass_track_width_mm"]
                                         for rail in distribution.get("rails", [])},
            "track_width_presets_mm": document["board"]["design_settings"]["track_widths"],
            "via_dimension_presets_mm": document["board"]["design_settings"]["via_dimensions"],
            "applied_fields": ["power_netclasses", "exact_netclass_patterns", "track_width_presets", "via_presets"],
        }
        if distribution.get("design_margin"):
            response["design_margin"] = distribution["design_margin"]
        detail = {key: value for key, value in response.items()
                  if key not in {"success", "dry_run", "changed", "before", "after"}}
        return apply_response(commit_project_files(
            new_context(), "apply_pcb_power_distribution_rules", board,
            {"project_rules": (project, project_before, project_after)}, dry_run=dry_run,
            detail=detail))
    except Exception as exc:
        return error_response(exc)


__all__ = ["calculate_power_distribution", "persist_power_distribution",
           "plan_pcb_power_distribution", "apply_pcb_power_distribution_rules"]
