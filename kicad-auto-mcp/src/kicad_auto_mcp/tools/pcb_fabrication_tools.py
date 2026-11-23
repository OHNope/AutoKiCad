"""MCP import/export for the KiCad-native part of a fabrication profile.

The portable fabrication profile can contain manufacturer/order data which KiCad
cannot store. These tools export/import the KiCad-native projection: PCB stackup,
finish/impedance flags, project DRC manufacturing floors, and selectable track-width
presets derived from electrically required widths and existing netclasses. PCB
geometry and netclass definitions are preserved.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Literal

from ..pcb.pcb_board_outline_intent import check_workspace_outline_intent, record_intent
from ..pcb.pcb_publication_ledger import KiCadProjectOpenError, kicad_open_locks
from ..pcb.pcb_board import board_copper_layers, load_board
from ..core.errors import KicadAutoError
from ..core.sexpr_lite import (atom as _atom, child as _child, children as _children,
                               find_form_span, loads, tag as _tag)
from ..pcb.pcb_layer_roles import (DEFAULT_FOUR_LAYER_COPPER, DEFAULT_FOUR_LAYER_ROLES,
                                   render_stackup)
from ..pcb.pcb_design_rules import (default_netclass_of, project_design_settings, project_sibling,
                                    read_netclasses)
from ..pcb.pcb_contracts import FabricationProfileV1, dump_fabrication_profile
from ..pcb.pcb_netclass_rules import (field_float, merged_diff_pair_dimension_presets,
                                      merged_track_width_presets, merged_via_dimension_presets)
from ..pcb.pcb_via_tiers import PROJECT_KEY, annular_mm, parse_via_tiers, project_via_tiers
from ..app.context import new_context
from ..app.pcb_project_edits import commit_project_files
from ..runtime.projection import apply_response
from ..runtime.server_core import error_response, mcp, resolve_board_path
from ..core.snapshot_refs import make_snapshot_ref, snapshot_matches
from ..core.hash_utils import file_sha256, sha256_ref
from ..core.fileio import load_project_document


PROFILE_FORMAT = "pcb-fabrication-profile"
PROFILE_SCHEMA_ID = "urn:kicad-auto:pcb-fabrication-profile:v1"
EXPORT_SCHEMA = "pcb_fabrication_profile_export.v1"
#: Export placeholder for a material KiCad does not store; apply refuses to write it.
MATERIAL_PLACEHOLDER = "Not stored in KiCad; verify material."

_PROFILE_RULE_TO_KICAD: dict[str, tuple[str, bool]] = {
    "min_track_width_mm": ("min_track_width", True),
    "min_clearance_mm": ("min_clearance", False),
    "min_copper_edge_clearance_mm": ("min_copper_edge_clearance", False),
    "min_via_diameter_mm": ("min_via_diameter", True),
    "min_via_annular_width_mm": ("min_via_annular_width", True),
    "min_hole_clearance_mm": ("min_hole_clearance", False),
    "min_hole_to_hole_mm": ("min_hole_to_hole", False),
    "min_through_hole_diameter_mm": ("min_through_hole_diameter", True),
    "min_text_height_mm": ("min_text_height", True),
    "min_text_thickness_mm": ("min_text_thickness", True),
}


def _stackup_node(root: list[Any]) -> list[Any] | None:
    setup = _child(root, "setup")
    return _child(setup, "stackup") if setup else None


def _enabled_layer_names(root: list[Any]) -> set[str]:
    table = _child(root, "layers") or []
    return {str(row[1]) for row in table[1:] if isinstance(row, list) and len(row) > 2}


def _read_stackup(board: Path) -> tuple[list[dict[str, Any]], str | None, bool | None, float | None]:
    root = load_board(board)
    setup = _child(root, "setup")
    stackup = _stackup_node(root)
    if stackup is None:
        raise ValueError("board has no setup.stackup; apply_pcb_fabrication_profile seeds one "
                         "from the profile's stackup.layers")
    layers: list[dict[str, Any]] = []
    for layer in _children(stackup, "layer"):
        name = str(layer[1]) if len(layer) > 1 else ""
        row: dict[str, Any] = {
            "name": name,
            "type": str(_atom(layer, "type") or ""),
            "thickness_mm": None,
            "material": _atom(layer, "material") or None,
            "epsilon_r": None,
            "loss_tangent": None,
        }
        for key, field in (("thickness", "thickness_mm"), ("epsilon_r", "epsilon_r"),
                           ("loss_tangent", "loss_tangent")):
            node = _child(layer, key)
            if node is not None and len(node) > 1:
                try:
                    row[field] = float(node[1])
                except (TypeError, ValueError):
                    row[field] = None
        layers.append(row)
    finish_node = (_child(stackup, "copper_finish") if stackup else None) \
        or (_child(setup, "copper_finish") if setup else None)
    finish = str(finish_node[1]) if finish_node and len(finish_node) > 1 else None
    impedance_node = (_child(stackup, "dielectric_constraints") if stackup else None) \
        or (_child(setup, "dielectric_constraints") if setup else None)
    impedance = None
    if impedance_node is not None and len(impedance_node) > 1:
        impedance = _tag(impedance_node[1]).lower() in {"yes", "true", "1"}
    general = _child(root, "general")
    thickness_node = _child(general, "thickness") if general else None
    thickness = None
    if thickness_node is not None and len(thickness_node) > 1:
        try:
            thickness = float(thickness_node[1])
        except (TypeError, ValueError):
            pass
    return layers, finish, impedance, thickness


def _native_rules(project: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    document = load_project_document(project)
    rules = project_design_settings(document).get("rules", {})
    if not isinstance(rules, dict):
        raise ValueError("project board.design_settings.rules must be an object")
    return document, rules


def _profile_floor(rules: dict[str, Any]) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    for profile_key, (kicad_key, _) in _PROFILE_RULE_TO_KICAD.items():
        value = rules.get(kicad_key)
        result[profile_key] = float(value) if isinstance(value, (int, float)) \
            and not isinstance(value, bool) and math.isfinite(float(value)) else None
    return result


def _profile_electrical_pairs(profile: dict[str, Any]) -> list[tuple[float, float]]:
    """Return width/gap pairs required by the fabrication profile."""
    electrical = profile.get("electrical_requirements")
    if electrical is None:
        return []
    if not isinstance(electrical, dict):
        raise ValueError("profile.electrical_requirements must be an object")
    pairs = electrical.get("pairs", [])
    if not isinstance(pairs, list):
        raise ValueError("profile.electrical_requirements.pairs must be an array")
    dimensions: list[tuple[float, float]] = []
    for index, pair in enumerate(pairs):
        if not isinstance(pair, dict):
            raise ValueError(f"profile.electrical_requirements.pairs[{index}] must be an object")
        width = pair.get("width_mm")
        gap = pair.get("gap_mm")
        if width is None and gap is None:
            continue
        if width is None or gap is None:
            raise ValueError(
                f"profile.electrical_requirements.pairs[{index}] must provide width_mm and gap_mm together")
        dimensions.append((
            field_float(width, f"profile.electrical_requirements.pairs[{index}].width_mm"),
            field_float(gap, f"profile.electrical_requirements.pairs[{index}].gap_mm"),
        ))
    return dimensions


def _map_kicad_type_to_kind(layer_type: str) -> str:
    normalized = layer_type.lower()
    if "silk screen" in normalized:
        return "silkscreen"
    if "solder mask" in normalized:
        return "soldermask"
    if normalized in {"copper", "prepreg", "core"}:
        return normalized
    return "other"


def _existing_default_netclass(project: Path) -> dict[str, Any] | None:
    default = default_netclass_of(read_netclasses(project))
    if not isinstance(default, dict):
        return None
    data = default
    result: dict[str, Any] = {
        "track_width_mm": data.get("track_width"),
        "clearance_mm": data.get("clearance"),
        "diff_pair_width_mm": data.get("diff_pair_width"),
        "diff_pair_gap_mm": data.get("diff_pair_gap"),
        "via_diameter_mm": data.get("via_diameter"),
        "via_drill_mm": data.get("via_drill"),
        # A netclass does not prove controlled-impedance geometry was calculated.
        "mipi_dimensions_verified": False,
    }
    for key in tuple(result):
        if key != "mipi_dimensions_verified" and result[key] is not None:
            result[key] = float(result[key])
    return result


def _line_indent(text: str, position: int) -> str:
    prefix = text[text.rfind("\n", 0, position) + 1:position]
    return prefix[:len(prefix) - len(prefix.lstrip(" \t"))]


def _replace_or_insert_form(text: str, parent: tuple[int, int], name: str,
                            replacement: str) -> str:
    found = find_form_span(text, name, parent)
    if found:
        return text[:found[0]] + replacement + text[found[1]:]
    parent_start, parent_end = parent
    indent = _line_indent(text, parent_start)
    insertion = f"\n{indent}\t{replacement}\n{indent}"
    return text[:parent_end - 1] + insertion + text[parent_end - 1:]


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _profile_layers(profile: dict[str, Any]) -> list[dict[str, Any]]:
    stackup = profile.get("stackup")
    layers = stackup.get("layers") if isinstance(stackup, dict) else None
    if not isinstance(layers, list) or not layers:
        raise ValueError("profile.stackup.layers must be a non-empty array")
    normalized: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, item in enumerate(layers):
        if not isinstance(item, dict):
            raise ValueError(f"profile.stackup.layers[{index}] must be an object")
        name = item.get("name")
        kind = item.get("kind")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError(f"profile.stackup.layers[{index}].name must be unique and non-empty")
        if kind not in {"copper", "prepreg", "core", "soldermask", "silkscreen"}:
            raise ValueError(f"profile.stackup.layers[{index}].kind is unsupported")
        names.add(name)
        thickness = item.get("thickness_mm")
        if kind in {"copper", "prepreg", "core"}:
            thickness = field_float(thickness, f"profile.stackup.layers[{index}].thickness_mm")
        elif thickness is not None:
            thickness = field_float(thickness, f"profile.stackup.layers[{index}].thickness_mm")
        material = item.get("material")
        if not isinstance(material, str):
            raise ValueError(f"profile.stackup.layers[{index}].material must be a string")
        plane_role = item.get("plane_role")
        if plane_role is not None and (kind != "copper" or plane_role not in _PLANE_ROLES):
            raise ValueError(
                f"profile.stackup.layers[{index}].plane_role must be one of "
                f"{sorted(_PLANE_ROLES)} on a copper layer"
            )
        normalized.append({**item, "name": name, "kind": kind, "thickness_mm": thickness})
    placeholders = [layer["name"] for layer in normalized if layer.get("material") == MATERIAL_PLACEHOLDER]
    if placeholders:
        raise ValueError("profile.stackup.layers still carry the export material placeholder; "
                         "set the real material (or \"\" to leave it unset) on: " + ", ".join(placeholders))
    copper = [layer for layer in normalized if layer["kind"] == "copper"]
    for outer in (copper[:1] + copper[-1:]) if copper else []:
        if outer.get("plane_role") not in {None, "signal"}:
            raise ValueError(f"{outer['name']} is outer copper; only an inner layer can be a plane")
    return normalized


#: ``stackup.layers[].plane_role`` values.  A plane role becomes KiCad layer type ``power``,
#: which is what reserves the layer from ordinary signal routing; the ground/power split is
#: carried by the plane's zones.
_PLANE_ROLES = {"ground_plane", "power_plane", "plane", "signal"}


def _copper_layer_types(layers: list[dict[str, Any]]) -> dict[str, str]:
    """``{copper layer: KiCad layer type}`` for every layer whose profile declares a plane role."""
    return {layer["name"]: ("signal" if layer["plane_role"] == "signal" else "power")
            for layer in layers
            if layer["kind"] == "copper" and layer.get("plane_role") is not None}


def _patch_layer_types(text: str, layer_types: dict[str, str]) -> str:
    """Retype copper rows of the board ``(layers ...)`` table, keeping ids and user names."""
    if not layer_types:
        return text
    root_span = find_form_span(text, "kicad_pcb")
    layers_span = find_form_span(text, "layers", root_span) if root_span else None
    if layers_span is None:
        raise ValueError("board has no layers table to retype")
    table = text[layers_span[0]:layers_span[1]]
    for name, layer_type in layer_types.items():
        pattern = re.compile(r'(\(\s*\d+\s+"' + re.escape(name) + r'"\s+)(\w+)')
        table, count = pattern.subn(lambda match: match.group(1) + layer_type, table, count=1)
        if count != 1:
            raise ValueError(f"board layers table has no row for {name}")
    return text[:layers_span[0]] + table + text[layers_span[1]:]


def _format_layer(layer: dict[str, Any]) -> str:
    name, kind = layer["name"], layer["kind"]
    if kind == "silkscreen":
        layer_type = "Top Silk Screen" if name == "F.SilkS" else "Bottom Silk Screen" if name == "B.SilkS" else None
    elif kind == "soldermask":
        layer_type = "Top Solder Mask" if name == "F.Mask" else "Bottom Solder Mask" if name == "B.Mask" else None
    else:
        layer_type = kind
    if layer_type is None:
        raise ValueError(f"unsupported KiCad stackup layer name/kind combination: {name}/{kind}")
    lines = [f"(layer {_quoted(name)}", f"\t(type {_quoted(layer_type)})"]
    if layer.get("thickness_mm") is not None:
        lines.append(f"\t(thickness {layer['thickness_mm']:g})")
    if layer.get("material"):
        lines.append(f"\t(material {_quoted(layer['material'])})")
    for key in ("epsilon_r", "loss_tangent"):
        value = layer.get(key)
        if value is not None:
            value = field_float(value, f"profile.stackup.layers.{key}", allow_zero=(key == "loss_tangent"))
            lines.append(f"\t({key} {value:g})")
    return "\n".join(lines) + ")"


def _render_stackup(layers: list[dict[str, Any]], existing_layers: list[dict[str, Any]]) -> str:
    names = {layer["name"] for layer in layers}
    # KiCad's paste layers are native process layers but intentionally absent from
    # the portable fabrication-profile schema. Preserve them when already present.
    additions: list[dict[str, Any]] = []
    for name, layer_type in (("F.Paste", "Top Solder Paste"), ("B.Paste", "Bottom Solder Paste")):
        if name not in names and any(row.get("name") == name for row in existing_layers):
            additions.append({"name": name, "kind": "paste", "layer_type": layer_type})
    ordered: list[dict[str, Any]] = []
    for layer in layers:
        ordered.append(layer)
        if layer["name"] == "F.SilkS":
            ordered.extend(item for item in additions if item["name"] == "F.Paste")
    if not any(layer["name"] == "F.SilkS" for layer in layers):
        ordered[0:0] = [item for item in additions if item["name"] == "F.Paste"]
    bottom_paste = [item for item in additions if item["name"] == "B.Paste"]
    if bottom_paste:
        bottom_mask = next((i for i, layer in enumerate(ordered) if layer["name"] == "B.Mask"), None)
        bottom_silk = next((i for i, layer in enumerate(ordered) if layer["name"] == "B.SilkS"), len(ordered))
        index = bottom_mask + 1 if bottom_mask is not None else bottom_silk
        ordered[index:index] = bottom_paste
    rendered = []
    for layer in ordered:
        if layer["kind"] == "paste":
            rendered.append(f"(layer {_quoted(layer['name'])}\n\t(type {_quoted(layer['layer_type'])}))")
        else:
            rendered.append(_format_layer(layer))
    return "(stackup\n\t" + "\n\t".join(rendered) + "\n)"


def _validate_profile(profile: dict[str, Any], board: Path) -> tuple[list[dict[str, Any]], dict[str, float], float, str, bool, bool]:
    header = {"format": PROFILE_FORMAT, "format_version": 1, "schema_id": PROFILE_SCHEMA_ID}
    wrong = {key: profile.get(key) for key, value in header.items() if profile.get(key) != value}
    if wrong:
        raise ValueError(
            "profile must use pcb-fabrication-profile format version 1: set "
            + ", ".join(f"{key}={value!r}" for key, value in header.items())
            + f" (got {wrong}); get_tool_input_schema('apply_pcb_fabrication_profile') "
            "publishes the whole profile shape")
    order = profile.get("order_form")
    stackup = profile.get("stackup")
    settings = profile.get("kicad_project_settings")
    if not isinstance(order, dict) or not isinstance(stackup, dict) or not isinstance(settings, dict):
        raise ValueError("profile requires order_form, stackup, and kicad_project_settings objects")
    layers = _profile_layers(profile)
    root = load_board(board)
    enabled = _enabled_layer_names(root)
    copper_order = [item["name"] for item in layers if item["kind"] == "copper"]
    copper_names = set(copper_order)
    board_copper = {name for name in enabled if name.endswith(".Cu")}
    if not copper_names or copper_names != board_copper:
        raise ValueError(
            "profile copper layers must exactly match the board's enabled copper layers; "
            "enable/disable copper layers in KiCad before importing a different layer count"
        )
    if copper_order != board_copper_layers(root):
        raise ValueError("profile stackup.layers must list the copper layers in the board's stack order")
    layer_count = order.get("layer_count")
    if isinstance(layer_count, bool) or not isinstance(layer_count, int) or layer_count != len(copper_names):
        raise ValueError("order_form.layer_count must match the copper layers in stackup.layers")
    thickness = field_float(stackup.get("nominal_thickness_mm"), "stackup.nominal_thickness_mm")
    order_thickness = field_float(order.get("finished_thickness_mm"), "order_form.finished_thickness_mm")
    if not math.isclose(thickness, order_thickness, rel_tol=0, abs_tol=0.001):
        raise ValueError("order_form.finished_thickness_mm conflicts with stackup.nominal_thickness_mm")
    finish = order.get("surface_finish")
    if not isinstance(finish, str) or not finish.strip():
        raise ValueError("order_form.surface_finish must be a non-empty string")
    impedance = order.get("impedance_control")
    if not isinstance(impedance, dict) or not isinstance(impedance.get("enabled"), bool):
        raise ValueError("order_form.impedance_control.enabled must be a boolean")
    floor = settings.get("drc_manufacturing_floor")
    if not isinstance(floor, dict):
        raise ValueError("kicad_project_settings.drc_manufacturing_floor must be an object")
    rules: dict[str, float] = {}
    missing = sorted(set(_PROFILE_RULE_TO_KICAD) - set(floor))
    if missing:
        raise ValueError("drc_manufacturing_floor missing required keys: " + ", ".join(missing))
    for profile_key, (kicad_key, allow_zero) in _PROFILE_RULE_TO_KICAD.items():
        rules[kicad_key] = field_float(floor[profile_key], f"drc_manufacturing_floor.{profile_key}",
                                       allow_zero=allow_zero)
    seeded = _stackup_node(root) is None
    if seeded:
        # The profile becomes the whole stackup. KiCad rewrites a stackup row whose
        # layer is not enabled into a dielectric, so refuse rather than corrupt it.
        disabled = [layer["name"] for layer in layers
                    if layer["kind"] in {"soldermask", "silkscreen"} and layer["name"] not in enabled]
        if disabled:
            raise ValueError("board has no setup.stackup to seed and these profile stackup layers "
                             "are not enabled on it: " + ", ".join(disabled))
        existing_layers: list[dict[str, Any]] = []
    else:
        existing_layers = _read_stackup(board)[0]
    # Null in the portable profile means "not supplied"; retain an existing
    # KiCad dielectric parameter instead of deleting it during import.
    existing_by_name = {row["name"]: row for row in existing_layers}
    for layer in layers:
        existing = existing_by_name.get(layer["name"], {})
        for key in ("thickness_mm", "epsilon_r", "loss_tangent"):
            if layer.get(key) is None and existing.get(key) is not None:
                layer[key] = existing[key]
    return layers, rules, thickness, finish.strip(), impedance["enabled"], seeded


def _patch_board(board: Path, layers: list[dict[str, Any]], thickness: float,
                 finish: str, impedance: bool) -> bytes:
    text = _patch_layer_types(board.read_text(encoding="utf-8"), _copper_layer_types(layers))
    root_span = find_form_span(text, "kicad_pcb")
    if root_span is None:
        raise ValueError("board has no kicad_pcb root form")
    setup_span = find_form_span(text, "setup", root_span)
    parsed = load_board(board)
    old_stackup_node = _stackup_node(parsed)
    if old_stackup_node is not None:
        existing_layers = [{"name": str(row[1]) if len(row) > 1 else ""}
                           for row in _children(old_stackup_node, "layer")]
    else:
        # A seeded stackup lists the enabled paste layers, as KiCad's own does.
        existing_layers = [{"name": name} for name in _enabled_layer_names(parsed)]
    stackup_text = _render_stackup(layers, existing_layers)
    if setup_span is None:
        setup_text = "(setup\n\t" + stackup_text.replace("\n", "\n\t") + "\n)"
        text = text[:root_span[1] - 1] + "\n\t" + setup_text + "\n" + text[root_span[1] - 1:]
        root_span = find_form_span(text, "kicad_pcb")
        assert root_span is not None
        setup_span = find_form_span(text, "setup", root_span)
        assert setup_span is not None
    text = _replace_or_insert_form(text, setup_span, "stackup", stackup_text)
    # Re-find parent spans after the stackup replacement changes string offsets.
    root_span = find_form_span(text, "kicad_pcb")
    assert root_span is not None
    setup_span = find_form_span(text, "setup", root_span)
    assert setup_span is not None
    stackup_span = find_form_span(text, "stackup", setup_span)
    assert stackup_span is not None
    text = _replace_or_insert_form(text, stackup_span, "copper_finish",
                                   f"(copper_finish {_quoted(finish)})")
    root_span = find_form_span(text, "kicad_pcb")
    assert root_span is not None
    setup_span = find_form_span(text, "setup", root_span)
    assert setup_span is not None
    stackup_span = find_form_span(text, "stackup", setup_span)
    assert stackup_span is not None
    flag = "yes" if impedance else "no"
    text = _replace_or_insert_form(text, stackup_span, "dielectric_constraints",
                                   f"(dielectric_constraints {flag})")
    root_span = find_form_span(text, "kicad_pcb")
    assert root_span is not None
    general_span = find_form_span(text, "general", root_span)
    if general_span is None:
        general_text = f"(general\n\t(thickness {thickness:g})\n)"
        text = text[:root_span[1] - 1] + "\n\t" + general_text + "\n" + text[root_span[1] - 1:]
    else:
        text = _replace_or_insert_form(text, general_span, "thickness", f"(thickness {thickness:g})")
    # Fail closed if our targeted splice produced malformed KiCad S-expression.
    loads(text)
    return text.encode("utf-8")


def _profile_via_tiers(profile: dict[str, Any], rules: dict[str, float]) -> dict[str, Any] | None:
    """The profile's via tiers checked against its own DRC floors (``None`` when undeclared).

    The standard via meets every floor.  The fine via meets the diameter and drill floors; its
    ring may sit under ``min_via_annular_width``, which the fine-via rule relaxes for its nets
    only (``pcb_via_tiers``).
    """
    value = (profile.get("kicad_project_settings") or {}).get("via_tiers")
    if value is None:
        return None
    tiers = parse_via_tiers(value, "kicad_project_settings.via_tiers")
    for name, via in (("standard", tiers["standard"]), ("fine", tiers["fine"])):
        if via is None:
            continue
        low = [f"diameter {via['diameter_mm']:g} < min_via_diameter {rules['min_via_diameter']:g}"
               ] if via["diameter_mm"] < rules["min_via_diameter"] - 1e-9 else []
        if via["drill_mm"] < rules["min_through_hole_diameter"] - 1e-9:
            low.append(f"drill {via['drill_mm']:g} < min_through_hole_diameter "
                       f"{rules['min_through_hole_diameter']:g}")
        if name == "standard" and annular_mm(via) < rules["min_via_annular_width"] - 1e-9:
            low.append(f"annular {annular_mm(via):g} < min_via_annular_width "
                       f"{rules['min_via_annular_width']:g}")
        if low:
            raise ValueError(f"kicad_project_settings.via_tiers.{name} is below the profile's "
                             "drc_manufacturing_floor: " + "; ".join(low))
    return tiers


def _apply_via_tiers(document: dict[str, Any], tiers: dict[str, Any]) -> None:
    """Record the tiers and make the standard via the Default netclass via."""
    owned = document.get(PROJECT_KEY)
    if not isinstance(owned, dict):
        owned = document[PROJECT_KEY] = {}
    owned["via_tiers"] = tiers
    classes = (document.get("net_settings") or {}).get("classes") or []
    default = next((item for item in classes
                    if isinstance(item, dict) and item.get("name") == "Default"), None)
    if default is None:
        raise ValueError("the project has no Default netclass to carry the standard via tier")
    default["via_diameter"] = tiers["standard"]["diameter_mm"]
    default["via_drill"] = tiers["standard"]["drill_mm"]


def _tier_presets(tiers: dict[str, Any] | None) -> list[dict[str, float]]:
    return [{"diameter": via["diameter_mm"], "drill": via["drill_mm"]}
            for via in ((tiers or {}).get("standard"), (tiers or {}).get("fine")) if via]


def _patch_project(project: Path, rules: dict[str, float],
                   profile_pairs: list[tuple[float, float]],
                   tiers: dict[str, Any] | None,
                   layers: list[dict[str, Any]]) -> tuple[bytes, dict[str, Any]]:
    document = load_project_document(project)
    roles = {layer["name"]: layer["plane_role"] for layer in layers
             if layer["kind"] == "copper" and layer.get("plane_role") is not None}
    if roles:
        # KiCad keeps only "power" for a plane layer; which plane is ground and which is power
        # is the profile's, kept here so the export (and the next apply) round-trips it.
        document.setdefault("kicad_auto", {})["plane_roles"] = roles
    try:
        board = document.setdefault("board", {})
        design_settings = board.setdefault("design_settings", {})
        target = design_settings.setdefault("rules", {})
    except AttributeError as exc:
        raise ValueError("project board.design_settings must be an object") from exc
    if not isinstance(target, dict):
        raise ValueError("project board.design_settings.rules must be an object")
    target.update(rules)
    if tiers is not None:
        _apply_via_tiers(document, tiers)
    design_settings["track_widths"] = merged_track_width_presets(document, profile_pairs)
    design_settings["via_dimensions"] = merged_via_dimension_presets(document,
                                                                     _tier_presets(tiers))
    design_settings["diff_pair_dimensions"] = merged_diff_pair_dimension_presets(document, profile_pairs)
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), document


@mcp.tool()
def export_pcb_fabrication_profile(board_path: str) -> dict[str, Any]:
    """Export the KiCad-native projection of a fabrication profile from a board/project.

    The returned ``profile_patch`` is a version-1 profile (``format``, ``format_version``,
    ``schema_id``, ``order_form.layer_count`` and ``finished_thickness_mm`` included) that
    ``apply_pcb_fabrication_profile`` accepts as-is once every material is real: the layer
    ``material`` and ``role`` placeholders, manufacturer order-form fields and source URLs
    that KiCad cannot represent are not inferred. Edit it, then apply it with the returned
    hashes as guards.
    """
    try:
        board = resolve_board_path(board_path)
        project = project_sibling(board, ".kicad_pro")
        if project is None or not project.is_file():
            raise ValueError("a sibling .kicad_pro project file is required")
        layers, finish, impedance, thickness = _read_stackup(board)
        _, rules = _native_rules(project)
        floor = _profile_floor(rules)
        applied = ["board_stackup"]
        if finish is not None:
            applied.append("copper_finish")
        if impedance is not None:
            applied.append("impedance_flag")
        if not any(value is None for value in floor.values()):
            applied.append("drc_manufacturing_floor")
        table = _child(load_board(board), "layers") or []
        power_typed = {str(row[1]) for row in table[1:]
                       if isinstance(row, list) and len(row) > 2 and _tag(row[2]) == "power"}
        owned = load_project_document(project).get("kicad_auto") if project and project.is_file() else None
        plane_roles = (owned or {}).get("plane_roles") or {} if isinstance(owned, dict) else {}
        profile_layers = [
            {"name": row["name"], "kind": _map_kicad_type_to_kind(row["type"]),
             "thickness_mm": row["thickness_mm"],
             "material": row["material"] or MATERIAL_PLACEHOLDER,
             "epsilon_r": row["epsilon_r"], "loss_tangent": row["loss_tangent"],
             "role": "Not stored in KiCad; add the design-intent role.",
             **({"plane_role": plane_roles.get(row["name"], "plane")}
                if row["name"] in power_typed else {})}
            for row in layers
            if row["name"] not in {"F.Paste", "B.Paste"}
            and _map_kicad_type_to_kind(row["type"]) != "other"
        ]
        default_netclass = _existing_default_netclass(project)
        tiers = project_via_tiers(project)
        return {
            "success": True,
            "schema_version": EXPORT_SCHEMA,
            "profile_schema_id": PROFILE_SCHEMA_ID,
            "board_path": str(board),
            "project_path": str(project),
            "board_sha256": file_sha256(board),
            "project_sha256": file_sha256(project),
            # Names align to the stable profile schema, but this is a partial
            # patch: manufacturer/order-only fields are intentionally omitted.
            "profile_patch": {
                "format": PROFILE_FORMAT,
                "format_version": 1,
                "schema_id": PROFILE_SCHEMA_ID,
                "stackup": {"nominal_thickness_mm": thickness, "layers": profile_layers},
                "order_form": {
                    "layer_count": sum(1 for row in profile_layers if row["kind"] == "copper"),
                    "finished_thickness_mm": thickness,
                    "surface_finish": finish,
                    "impedance_control": {"enabled": impedance},
                },
                "kicad_project_settings": {
                    "applied": applied,
                    "drc_manufacturing_floor": floor,
                    "existing_default_netclass": default_netclass,
                    **({"via_tiers": tiers} if tiers is not None else {}),
                },
            },
            "diagnostics": {
                "drc_missing_keys": sorted(key for key, value in floor.items() if value is None),
                "default_netclass_missing": default_netclass is None,
                "fields_not_exported": ["manufacturer", "order_form.quantity/dimensions/delivery",
                                        "stackup.code",
                                        "stackup.source_url", "layer.role", "copper_oz",
                                        "impedance_control.test_option", "impedance_control.status"],
            },
            "import_scope": ["board_stackup", "copper_finish", "impedance_flag",
                             "drc_manufacturing_floor", "electrical_size_presets", "via_tiers"],
            "preserved_on_import": ["pcb_geometry", "footprints", "tracks", "zones", "netclasses",
                                    "manufacturer_order_fields", "other_project_settings_except_selectable_sizes"],
        }
    except Exception as exc:
        return error_response(exc)


def _sch_reviews_binding(project: Path, project_hash: str) -> list[str]:
    """The sch-reviews (staged or published) whose config binds ``project`` at ``project_hash``."""
    control = project.parent / ".kicad-auto"
    found = []
    for config in sorted([*control.glob("review-staging/*/review_config.json"),
                          *control.glob("reviews/*/review_config.json")]):
        try:
            document = json.loads(config.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        bound = str(document.get("project_path") or "")
        target = (project.parent / bound).resolve() if bound and not Path(bound).is_absolute() \
            else Path(bound).resolve() if bound else None
        if target == project.resolve() and document.get("project_sha256") == project_hash:
            found.append(config.parent.name)
    return found


@mcp.tool()
def apply_pcb_fabrication_profile(
    board_path: str,
    profile: FabricationProfileV1,
    expected_board_ref: str | None = None,
    expected_project_ref: str | None = None,
    dry_run: bool = True,
    restart_sch_review: bool = False,
) -> dict[str, Any]:
    """Import the KiCad-native subset of a version-1 fabrication profile.

    ``profile`` is the published ``FabricationProfileV1`` shape (the project's
    ``pcb-fabrication-profile.json``); ``export_pcb_fabrication_profile`` returns a filled-in
    starting point as ``profile_patch``. Keys outside the named ones are kept and ignored here.

    dry_run defaults to true: preview only; check ``applied``.

    Dry-run is the default. A real write requires both guards the dry run returns in
    ``write_guards`` (``expected_board_ref``, ``expected_project_ref``).  An sch-review binds the
    project file, so a write that would make one stale is refused (``sch_review_would_go_stale``):
    apply the profile before the review starts, or pass ``restart_sch_review=true`` and re-run it.
    Only board stackup/thickness/finish/impedance and the ten DRC manufacturing
    floors are changed. Electrically required pair dimensions plus existing netclass
    values are merged into KiCad's selectable track, via, and differential-pair presets.
    ``kicad_project_settings.via_tiers`` (optional) records the standard and fine via in the
    project, sets the Default netclass via to the standard one and adds both to the presets;
    the fine via reaches nets only through the placement gate (``assign_fine_vias``).
    Profile copper must equal the board's enabled copper layers in stack order;
    mismatches fail closed rather than silently enabling/disabling layers or touching
    board geometry. A two-layer board reaches the default four-layer stack only
    through ``migrate_pcb_to_default_four_layer``. A board with matching copper but
    no ``setup.stackup`` gets one seeded from ``stackup.layers`` (``stackup_seeded``).
    """
    try:
        if not isinstance(profile, (dict, FabricationProfileV1)):
            raise ValueError("profile must be an object")
        profile = dump_fabrication_profile(profile)
        board = resolve_board_path(board_path)
        if not board.is_file():
            raise ValueError("board_path does not exist")
        project = project_sibling(board, ".kicad_pro")
        if project is None or not project.is_file():
            raise ValueError("a sibling .kicad_pro project file is required")
        if not dry_run and not (expected_board_ref and expected_project_ref):
            raise ValueError("a real write requires expected_board_ref and expected_project_ref "
                             "(the dry run's write_guards)")
        board_before = board.read_bytes()
        project_before = project.read_bytes()
        actual_board_hash = sha256_ref(board_before)
        actual_project_hash = sha256_ref(project_before)
        if expected_board_ref and not snapshot_matches(actual_board_hash, expected_board_ref):
            raise KicadAutoError("stale_snapshot", "the board changed since expected_board_ref",
                                 file="board", expected=expected_board_ref,
                                 current=actual_board_hash)
        if expected_project_ref and not snapshot_matches(actual_project_hash, expected_project_ref):
            raise KicadAutoError("stale_snapshot", "the project changed since expected_project_ref",
                                 file="project", expected=expected_project_ref,
                                 current=actual_project_hash)
        layers, rules, thickness, finish, impedance, seeded = _validate_profile(profile, board)
        profile_pairs = _profile_electrical_pairs(profile)
        tiers = _profile_via_tiers(profile, rules)
        board_candidate = _patch_board(board, layers, thickness, finish, impedance)
        project_candidate, project_document = _patch_project(project, rules, profile_pairs, tiers,
                                                             layers)
        presets = project_design_settings(project_document)
        board_after_hash = sha256_ref(board_candidate)
        project_after_hash = sha256_ref(project_candidate)
        changed = board_candidate != board_before or project_candidate != project_before
        reviews = _sch_reviews_binding(project, actual_project_hash)
        if reviews and project_candidate != project_before and not dry_run and not restart_sch_review:
            raise KicadAutoError(
                "sch_review_would_go_stale",
                f"sch-review {', '.join(reviews)} binds {project.name} at its current bytes; this "
                "write would make it stale. Apply the fabrication profile before starting "
                "sch-review, or pass restart_sch_review=true and run the review again.",
                reviews=reviews)
        response: dict[str, Any] = {
            "success": True,
            "schema_version": "pcb_fabrication_profile_apply.v1",
            "dry_run": dry_run,
            "changed": changed,
            "board_path": str(board),
            "project_path": str(project),
            "before": {"board_sha256": actual_board_hash, "project_sha256": actual_project_hash},
            "after": {"board_sha256": board_after_hash, "project_sha256": project_after_hash},
            "applied_fields": ["board_stackup", "board_thickness", "copper_finish", "impedance_flag",
                               "drc_manufacturing_floor"]
            + [field for field, rows in (("electrical_trace_width_presets", presets["track_widths"]),
                                         ("electrical_via_presets", presets["via_dimensions"]),
                                         ("electrical_diff_pair_presets", presets["diff_pair_dimensions"]))
               if rows[1:]]
            + (["copper_layer_types", "plane_roles"] if _copper_layer_types(layers) else [])
            + (["via_tiers", "default_netclass_via"] if tiers is not None else []),
            "copper_layer_types": _copper_layer_types(layers),
            "stackup_seeded": seeded,
            "write_guards": {"expected_board_ref": make_snapshot_ref(actual_board_hash),
                             "expected_project_ref": make_snapshot_ref(actual_project_hash)},
            "sch_reviews_made_stale": reviews if project_candidate != project_before else [],
            # KiCad's first row of each list is the "use the netclass" placeholder (0 everywhere);
            # reporting it made an empty preset list look like a broken one in rec9 and rec10.
            "track_width_presets_mm": presets["track_widths"][1:],
            "via_dimension_presets_mm": presets["via_dimensions"][1:],
            "diff_pair_dimension_presets_mm": presets["diff_pair_dimensions"][1:],
            # The fine tier is never a netclass via: the placement gate assigns it per net.
            "via_tiers": tiers,
            "preserved_fields": ["pcb_geometry", "footprints", "tracks", "zones",
                                 "netclasses" if tiers is None
                                 else "netclasses_except_default_via",
                                 "manufacturer_order_fields", "other_project_settings_except_selectable_sizes"],
        }
        locks = kicad_open_locks(board)
        response["kicad_open_lock_files"] = [Path(lock).name for lock in locks]
        if locks and changed and not dry_run:
            raise KiCadProjectOpenError(locks)
        detail = {key: value for key, value in response.items()
                  if key not in {"success", "dry_run", "changed", "before", "after"}}
        return apply_response(commit_project_files(
            new_context(), "apply_pcb_fabrication_profile", board,
            {"board": (board, board_before, board_candidate),
             "project_rules": (project, project_before, project_candidate)},
            dry_run=dry_run, detail=detail), artifact_root=board.parent)
    except Exception as exc:
        return error_response(exc)


def _migrate_board_text_to_four_layer(text: str) -> str:
    """Splice In1.Cu/In2.Cu plane layers and the default stackup into a 2-layer board."""
    root = loads(text)
    copper = board_copper_layers(root)
    if copper != ["F.Cu", "B.Cu"]:
        raise ValueError(f"only a two-layer F.Cu/B.Cu board can be migrated; board has {copper}")
    table = _child(root, "layers") or []
    rows = [item for item in table[1:] if isinstance(item, list) and len(item) > 2]
    ordinals = {str(item[1]): item[0] for item in rows}
    # KiCad <= 8 numbers B.Cu 31 and inner layers 1..30; KiCad 9+ uses even ids from 4.
    inner = (1, 2) if ordinals.get("B.Cu") == 31 else (4, 6)
    root_span = find_form_span(text, "kicad_pcb")
    layers_span = find_form_span(text, "layers", root_span) if root_span else None
    if layers_span is None:
        raise ValueError("board has no layers table")
    front = text.find('"F.Cu"', *layers_span)
    entry_start = text.rfind("(", layers_span[0] + 1, front)
    entry_end = text.index(")", front) + 1
    indent = _line_indent(text, entry_start)
    insertion = "".join(f'\n{indent}({ordinal} "{name}" power)'
                        for ordinal, name in zip(inner, ("In1.Cu", "In2.Cu")))
    text = text[:entry_end] + insertion + text[entry_end:]

    present = {str(item[1]) for item in rows}
    finish_node = None
    setup = _child(root, "setup")
    old_stackup = _child(setup, "stackup") if setup else None
    if old_stackup is not None:
        finish_node = _child(old_stackup, "copper_finish")
    root_span = find_form_span(text, "kicad_pcb")
    assert root_span is not None
    setup_span = find_form_span(text, "setup", root_span)
    if setup_span is None:
        text = text[:root_span[1] - 1] + "\n\t(setup\n\t)\n" + text[root_span[1] - 1:]
        root_span = find_form_span(text, "kicad_pcb")
        assert root_span is not None
        setup_span = find_form_span(text, "setup", root_span)
        assert setup_span is not None
    existing_span = find_form_span(text, "stackup", setup_span)
    anchor = existing_span[0] if existing_span else setup_span[0]
    indent = _line_indent(text, anchor)
    stackup_text = render_stackup(present, indent=indent if existing_span else indent + "\t")
    if finish_node is not None and len(finish_node) > 1:
        stackup_text = stackup_text.replace('(copper_finish "NONE")',
                                            f"(copper_finish {_quoted(str(finish_node[1]))})")
    text = _replace_or_insert_form(text, setup_span, "stackup", stackup_text)
    root_span = find_form_span(text, "kicad_pcb")
    assert root_span is not None
    general_span = find_form_span(text, "general", root_span)
    if general_span is not None:
        text = _replace_or_insert_form(text, general_span, "thickness", "(thickness 1.6)")
    migrated = board_copper_layers(loads(text))
    if tuple(migrated) != DEFAULT_FOUR_LAYER_COPPER:
        raise ValueError(f"migration produced unexpected copper layers {migrated}")
    return text


@mcp.tool()
def migrate_pcb_to_default_four_layer(
    board_path: str,
    expected_board_ref: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Explicitly migrate a two-layer F.Cu/B.Cu board to the default four-layer stack.

    dry_run defaults to true: preview only; check ``applied``.

    Adds ``In1.Cu`` (ground plane) and ``In2.Cu`` (power plane) as KiCad ``power``
    layers and writes the provisional 1.6 mm stackup; footprints, tracks, vias and
    zones are untouched. Dry-run by default; a write needs ``expected_board_ref``.
    Run it on the active board before opening a generation workspace, then apply a
    fabrication profile before ordering. A board that already has four copper layers
    is never rewritten (``already_four_layer``); ``stackup_declared: false`` there means
    ``apply_pcb_fabrication_profile`` must seed the missing stackup.
    """
    try:
        board = resolve_board_path(board_path)
        if not board.is_file():
            raise ValueError("board_path does not exist")
        if not dry_run and not expected_board_ref:
            raise ValueError("a real write requires expected_board_ref")
        before = board.read_bytes()
        before_hash = sha256_ref(before)
        if expected_board_ref and not snapshot_matches(before_hash, expected_board_ref):
            raise KicadAutoError("stale_snapshot", "the board changed since expected_board_ref",
                                 file="board", expected=expected_board_ref, current=before_hash)
        root = load_board(board)
        if tuple(board_copper_layers(root)) == DEFAULT_FOUR_LAYER_COPPER:
            return apply_response(commit_project_files(
                new_context(), "migrate_pcb_to_default_four_layer", board,
                {"board": (board, before, before)}, dry_run=dry_run,
                detail={"reason": "already_four_layer",
                        "stackup_declared": _stackup_node(root) is not None}), artifact_root=board.parent)
        candidate = _migrate_board_text_to_four_layer(before.decode("utf-8")).encode("utf-8")
        response: dict[str, Any] = {
            "success": True, "schema_version": "pcb_four_layer_migration.v1",
            "dry_run": dry_run, "changed": True, "board_path": str(board),
            "before": {"board_sha256": before_hash, "copper_layers": ["F.Cu", "B.Cu"]},
            "after": {"board_sha256": sha256_ref(candidate),
                      "copper_layers": list(DEFAULT_FOUR_LAYER_COPPER)},
            "layer_roles": DEFAULT_FOUR_LAYER_ROLES,
            "stackup": {"kind": "prototype_4layer",
                        "manufacturer_profile_required_before_fabrication": True},
        }
        detail = {key: value for key, value in response.items()
                  if key not in {"success", "dry_run", "changed", "before", "after"}}
        return apply_response(commit_project_files(
            new_context(), "migrate_pcb_to_default_four_layer", board,
            {"board": (board, before, candidate)}, dry_run=dry_run, detail=detail), artifact_root=board.parent)
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def record_pcb_board_outline_intent(
    board_path: str,
    mode: Literal["fixed", "max_envelope"],
    width_mm: float,
    height_mm: float,
    decided_by: Literal["user_specified", "user_confirmed_recommendation"],
    allow_rotation: bool = True,
    tolerance_mm: float = 0.1,
    note: str | None = None,
    mounting_holes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record the user's board-size decision as ``pcb-board-outline.json`` beside the project.

    Record only what the user said; never choose a size yourself. ``fixed``: the outline's
    bounding box must equal width x height (± ``tolerance_mm``); draw it before placement.
    ``max_envelope``: place and route without an outline, then draw one whose bounding box fits
    width x height. An undecided user is asked with a recommendation from
    ``check_pcb_board_outline_intent`` and the answer recorded with
    ``decided_by="user_confirmed_recommendation"``. ``allow_rotation`` accepts width/height
    swapped. ``mounting_holes``: ``{"reference": "H1", "corner": "top_left"|"top_right"|
    "bottom_left"|"bottom_right", "inset_mm": [x, y]}`` (inset inward from that outline corner)
    or ``{"reference", "position_mm": [x, y]}`` (absolute board mm), plus the expected
    ``drill_mm`` and/or ``pad_mm``; ``draw_pcb_workspace_board_outline`` places and locks them,
    and the verdict fails ``mounting_hole_mismatch`` for a hole that is moved, missing or of
    another size. A recorded decision also closes the semantic ``pcb.mechanical.board_outline``
    blocker at workspace entry. Publication fails closed without a decision
    (``board_outline_intent_missing``) or with an outline that breaks it
    (``outline_exceeds_max_envelope`` / ``outline_dimensions_mismatch``).
    """
    try:
        board = resolve_board_path(board_path)
        if not board.is_file():
            raise ValueError("board_path does not exist")
        return {"success": True, **record_intent(board, mode, width_mm, height_mm, decided_by,
                                                 allow_rotation, tolerance_mm, note,
                                                 mounting_holes)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def check_pcb_board_outline_intent(workspace_path: str,
                                   edge_margin_mm: float = 1.0) -> dict[str, Any]:
    """Read-only: the board-outline decision, the candidate outline's verdict, and a suggestion.

    ``workspace_path`` is the generation workspace: the candidate is judged, unlike
    ``record_pcb_board_outline_intent``, which writes beside the project and takes ``board_path``.

    ``verdict.status`` is the publication gate's answer. ``suggestion`` is the smallest
    rectangle (snapped outward to 0.5 mm) holding every footprint, pad and copper item plus
    ``edge_margin_mm``: its ``outline`` can be passed to ``draw_pcb_workspace_board_outline``
    in ``max_envelope`` mode, and its ``size_mm`` is the size to recommend to an undecided
    user. ``suggestion.verdict`` says whether it would pass; ``outline_exceeds_max_envelope``
    there means placement must get more compact before any outline can fit.
    """
    try:
        if not (math.isfinite(edge_margin_mm) and edge_margin_mm >= 0):
            raise ValueError("edge_margin_mm must be a non-negative number")
        return check_workspace_outline_intent(Path(workspace_path), edge_margin_mm)
    except Exception as exc:
        return error_response(exc)
