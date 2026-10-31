"""Candidate-side netclass edits: the ``set_netclass_fields`` workspace patch op.

A generation workspace's netclasses live in its candidate ``.kicad_pro``.  The only other writer is
``apply_pcb_power_distribution_rules`` (power rails only), so a reference design's netclass whose
via sits below the board's annular-ring floor, or a differential-pair class without the stackup's
impedance geometry, could otherwise only be fixed by hand-editing JSON.

``NetclassEdit`` applies the ops of one patch to an in-memory copy of the candidate project: the
KiCad field values (mm) each op states, optionally a new class copied from a template, and
optionally ``netclass_patterns`` assigning nets to the class.  Every stated value is checked
against its Board Setup floor (``board.design_settings.rules``); all violations of the patch are
refused together (``netclass_below_fab_floor``), and a floor the project does not state is
``netclass_floor_unknown``.  Values a call does not state are never refused; ``below_floor`` in
the summary lists the ones still under a floor.  Selectable track/via/diff-pair presets gain the
new sizes, as ``apply_pcb_power_distribution_rules`` does.
"""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any

from ..core.fileio import is_within
from ..core.hash_utils import sha256_ref
from .pcb_design_rules import project_design_settings, project_net_settings, rules_fingerprint

#: Netclass field -> the Board Setup rule that floors it.
FIELD_FLOORS: dict[str, str] = {
    "track_width": "min_track_width",
    "diff_pair_width": "min_track_width",
    "clearance": "min_clearance",
    "diff_pair_gap": "min_clearance",
    "diff_pair_via_gap": "min_clearance",
    "via_diameter": "min_via_diameter",
    "via_drill": "min_through_hole_diameter",
}
ANNULAR_FLOOR = "min_via_annular_width"
_VIA_FIELDS = frozenset({"via_diameter", "via_drill"})
_PRESET_KEYS = ("track_widths", "via_dimensions", "diff_pair_dimensions")
_LIST_LIMIT = 40
_EPS = 1e-9


class NetclassRuleError(ValueError):
    def __init__(self, message: str, error_code: str, *, expected: Any = None,
                 received: Any = None, next_action: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.expected = expected
        self.received = received
        self.next_action = next_action


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def board_floors(document: dict[str, Any]) -> dict[str, float | None]:
    """The Board Setup floors a netclass field is checked against; ``None`` = not stated."""
    rules = project_design_settings(document).get("rules")
    rules = rules if isinstance(rules, dict) else {}
    floors: dict[str, float | None] = {}
    for key in sorted({*FIELD_FLOORS.values(), ANNULAR_FLOOR}):
        value = _number(rules.get(key))
        # A zero floor is KiCad's "no constraint" default, not a fabrication floor.
        floors[key] = value if value is not None and value > 0 else None
    return floors


def class_floor_findings(netclass: dict[str, Any], floors: dict[str, float | None],
                         fields: Any = None) -> list[dict[str, Any]]:
    """Values of one class below a stated floor; ``fields`` limits the check (None = all)."""
    findings: list[dict[str, Any]] = []
    name = netclass.get("name")
    for field, floor_key in FIELD_FLOORS.items():
        if fields is not None and field not in fields:
            continue
        value, floor = _number(netclass.get(field)), floors.get(floor_key)
        if value is not None and floor is not None and value + _EPS < floor:
            findings.append({"netclass": name, "field": field, "value_mm": value,
                             "floor": floor_key, "floor_mm": floor})
    if fields is None or _VIA_FIELDS & set(fields):
        diameter = _number(netclass.get("via_diameter"))
        drill = _number(netclass.get("via_drill"))
        floor = floors.get(ANNULAR_FLOOR)
        if diameter is not None and drill is not None and floor is not None:
            annular = round((diameter - drill) / 2.0, 6)
            if annular + _EPS < floor:
                findings.append({"netclass": name, "field": "via_annular_width",
                                 "value_mm": annular, "floor": ANNULAR_FLOOR, "floor_mm": floor,
                                 "via_diameter_mm": diameter, "via_drill_mm": drill})
    return findings


def _finding_text(item: dict[str, Any]) -> str:
    if item["field"] == "via_annular_width":
        return (f"{item['netclass']} via {item['via_diameter_mm']:g}/{item['via_drill_mm']:g} "
                f"annular {item['value_mm']:g} mm < {item['floor']} {item['floor_mm']:g} mm")
    return (f"{item['netclass']}.{item['field']}={item['value_mm']:g} mm < "
            f"{item['floor']} {item['floor_mm']:g} mm")


def _wildcard(pattern: str) -> re.Pattern[str]:
    """A KiCad netclass wildcard (``*``, ``?``), case-insensitive, for the no-match warning."""
    body = "".join(".*" if char == "*" else "." if char == "?" else re.escape(char)
                   for char in pattern)
    return re.compile(f"^{body}$", re.IGNORECASE)


def _matching_nets(pattern: str, net_names: list[str]) -> list[str]:
    exact = [name for name in net_names if name == pattern]
    if exact:
        return exact
    matcher = _wildcard(pattern)
    return [name for name in net_names if matcher.match(name)]


def load_candidate_project(root: Path, manifest: dict[str, Any], candidate: Path
                           ) -> tuple[Path, bytes, dict[str, Any]]:
    """The workspace candidate's ``.kicad_pro`` -- never the active project -- and its document."""
    project = candidate.with_suffix(".kicad_pro")
    if not project.is_file():
        raise NetclassRuleError(
            "candidate_project_missing: the workspace candidate has no .kicad_pro, so it has no "
            "netclasses to edit; create the workspace from a board that has a project",
            "candidate_project_missing")
    active = Path(str((manifest.get("active_board") or {}).get("path") or ""))
    active_project = active.expanduser().resolve().with_suffix(".kicad_pro")
    if not is_within(project, root) or project.resolve() == active_project:
        raise NetclassRuleError(
            "set_netclass_fields edits only the workspace candidate's .kicad_pro, never the "
            "active project", "not_a_candidate_project")
    raw = project.read_bytes()
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NetclassRuleError(f"candidate .kicad_pro is not valid JSON: {exc}",
                                "invalid_request") from exc
    if not isinstance(document, dict):
        raise NetclassRuleError("candidate .kicad_pro is not a JSON object", "invalid_request")
    return project, raw, document


# --- selectable size presets ------------------------------------------------------------------
# KiCad's Pre-defined Sizes tables, derived from the project presets, its netclasses and (for a
# fabrication profile) the profile's pair geometry.  Written by the fabrication profile, the
# power-distribution rules and ``set_netclass_fields``.


def field_float(value: Any, field: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number) or (number < 0 if allow_zero else number <= 0):
        relation = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{field} must be finite and {relation}")
    return number


def _project_design_and_netclasses(document: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    board = document.get("board", {})
    if not isinstance(board, dict):
        raise ValueError("project.board must be an object")
    design_settings = board.get("design_settings", {})
    if not isinstance(design_settings, dict):
        raise ValueError("project.board.design_settings must be an object")
    raw_classes = project_net_settings(document).get("classes", [])
    if not isinstance(raw_classes, list) or any(not isinstance(item, dict) for item in raw_classes):
        raise ValueError("project.net_settings.classes must be an array of objects")
    return design_settings, raw_classes


def _append_unique_dimension(records: list[dict[str, float]], candidate: dict[str, float]) -> None:
    if not any(all(math.isclose(candidate[key], item[key], rel_tol=0.0, abs_tol=1e-9)
                   for key in candidate) for item in records):
        records.append(candidate)


def merged_track_width_presets(document: dict[str, Any],
                               profile_pairs: list[tuple[float, float]]) -> list[float]:
    """Write KiCad's mandatory zero sentinel plus selectable track widths."""
    design_settings, classes = _project_design_and_netclasses(document)
    presets = design_settings.get("track_widths", [])
    if not isinstance(presets, list):
        raise ValueError("project.board.design_settings.track_widths must be an array")

    # A leading zero is KiCad's "use netclass default" row.  Omitting it can make
    # the entire Pre-defined Sizes table appear empty, even if positive values exist.
    widths: list[float] = [0.0]
    for index, value in enumerate(presets):
        # KiCad uses 0.0 as a special preset sentinel in some projects. Preserve it
        # as-is, but never derive zero-width presets from profile or netclass data.
        widths.append(field_float(value, f"project.board.design_settings.track_widths[{index}]",
                                   allow_zero=True))
    widths.extend(width for width, _ in profile_pairs)
    for index, netclass in enumerate(classes):
        if not isinstance(netclass, dict):
            raise ValueError(f"project.net_settings.classes[{index}] must be an object")
        value = netclass.get("track_width")
        if value is not None:
            try:
                widths.append(field_float(value, f"project.net_settings.classes[{index}].track_width"))
            except ValueError:
                # Invalid widths in an existing class are not usable presets; leave the
                # class itself untouched and do not let it poison otherwise valid imports.
                continue

    unique: list[float] = []
    for width in widths:
        if not any(math.isclose(width, seen, rel_tol=0.0, abs_tol=1e-9) for seen in unique):
            unique.append(width)
    return unique


def merged_via_dimension_presets(document: dict[str, Any],
                                 extra: list[dict[str, float]] | None = None
                                 ) -> list[dict[str, float]]:
    """Merge project via presets, netclass vias and ``extra`` (``{diameter, drill}``) behind
    KiCad's zero sentinel."""
    design_settings, classes = _project_design_and_netclasses(document)
    existing = design_settings.get("via_dimensions", [])
    if not isinstance(existing, list):
        raise ValueError("project.board.design_settings.via_dimensions must be an array")
    dimensions: list[dict[str, float]] = [{"diameter": 0.0, "drill": 0.0}]
    for index, item in enumerate(existing):
        if not isinstance(item, dict):
            raise ValueError(f"project.board.design_settings.via_dimensions[{index}] must be an object")
        diameter = field_float(item.get("diameter"),
                                f"project.board.design_settings.via_dimensions[{index}].diameter",
                                allow_zero=True)
        drill = field_float(item.get("drill"),
                             f"project.board.design_settings.via_dimensions[{index}].drill",
                             allow_zero=True)
        if (diameter == 0.0) != (drill == 0.0):
            raise ValueError(f"project.board.design_settings.via_dimensions[{index}] has an incomplete zero sentinel")
        _append_unique_dimension(dimensions, {"diameter": diameter, "drill": drill})
    for netclass in classes:
        diameter = netclass.get("via_diameter")
        drill = netclass.get("via_drill")
        if diameter is None or drill is None:
            continue
        try:
            _append_unique_dimension(dimensions, {
                "diameter": field_float(diameter, "project.net_settings.classes[].via_diameter"),
                "drill": field_float(drill, "project.net_settings.classes[].via_drill"),
            })
        except ValueError:
            continue
    for item in extra or []:
        _append_unique_dimension(dimensions, {"diameter": float(item["diameter"]),
                                              "drill": float(item["drill"])})
    return dimensions


def merged_diff_pair_dimension_presets(document: dict[str, Any],
                                       profile_pairs: list[tuple[float, float]]) -> list[dict[str, float]]:
    """Merge differential-pair presets and ensure the KiCad zero sentinel is present."""
    design_settings, classes = _project_design_and_netclasses(document)
    existing = design_settings.get("diff_pair_dimensions", [])
    if not isinstance(existing, list):
        raise ValueError("project.board.design_settings.diff_pair_dimensions must be an array")
    dimensions: list[dict[str, float]] = [{"width": 0.0, "gap": 0.0, "via_gap": 0.0}]
    for index, item in enumerate(existing):
        if not isinstance(item, dict):
            raise ValueError(f"project.board.design_settings.diff_pair_dimensions[{index}] must be an object")
        candidate = {
            key: field_float(item.get(key),
                              f"project.board.design_settings.diff_pair_dimensions[{index}].{key}",
                              allow_zero=True)
            for key in ("width", "gap", "via_gap")
        }
        if any(value == 0.0 for value in candidate.values()) and any(value != 0.0 for value in candidate.values()):
            raise ValueError(f"project.board.design_settings.diff_pair_dimensions[{index}] has an incomplete zero sentinel")
        _append_unique_dimension(dimensions, candidate)
    for netclass in classes:
        values = (netclass.get("diff_pair_width"), netclass.get("diff_pair_gap"),
                  netclass.get("diff_pair_via_gap"))
        if any(value is None for value in values):
            continue
        try:
            _append_unique_dimension(dimensions, {
                "width": field_float(values[0], "project.net_settings.classes[].diff_pair_width"),
                "gap": field_float(values[1], "project.net_settings.classes[].diff_pair_gap"),
                "via_gap": field_float(values[2], "project.net_settings.classes[].diff_pair_via_gap"),
            })
        except ValueError:
            continue
    default_via_gap = next((item["via_gap"] for item in dimensions if item["via_gap"] > 0.0), 0.25)
    for width, gap in profile_pairs:
        _append_unique_dimension(dimensions, {"width": width, "gap": gap, "via_gap": default_via_gap})
    return dimensions


class NetclassEdit:
    """The ``set_netclass_fields`` ops of one patch over one candidate project document."""

    def __init__(self, root: Path, manifest: dict[str, Any], candidate: Path,
                 graph: dict[str, Any]) -> None:
        self.project, self.before, original = load_candidate_project(root, manifest, candidate)
        self.original = copy.deepcopy(original)
        self.document = original
        self.floors = board_floors(self.document)
        self.net_names = sorted({str(net.get("name")) for net in
                                 (graph.get("objects") or {}).get("nets", []) or []
                                 if net.get("name")})
        net_settings = self.document.get("net_settings")
        if net_settings is not None and not isinstance(net_settings, dict):
            raise NetclassRuleError("candidate project net_settings must be an object",
                                    "invalid_request")
        assignments = (net_settings or {}).get("netclass_assignments")
        self.assignments: dict[str, str] = {}
        if isinstance(assignments, dict):
            for net, value in assignments.items():
                if isinstance(value, list) and value:
                    value = value[0]
                if isinstance(value, str):
                    self.assignments[str(net)] = value
        #: Class name -> the fields an op of this patch stated (insertion-ordered by class).
        self.stated: dict[str, set[str]] = {}

    def _net_settings(self) -> dict[str, Any]:
        return self.document.setdefault("net_settings", {})

    def _classes(self) -> list[dict[str, Any]]:
        classes = self._net_settings().setdefault("classes", [])
        if not isinstance(classes, list) or any(not isinstance(item, dict) for item in classes):
            raise NetclassRuleError("candidate project net_settings.classes must be an array "
                                    "of objects", "invalid_request")
        return classes

    def apply(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Apply one op to the pending document; floor violations are kept for ``finish``."""
        name = str(arguments.get("netclass") or "").strip()
        if not name:
            raise NetclassRuleError("set_netclass_fields needs a netclass name", "invalid_request")
        fields = arguments.get("fields") or {}
        if not isinstance(fields, dict):
            raise NetclassRuleError(f"set_netclass_fields {name}: fields must be an object",
                                    "invalid_request")
        unsupported = sorted(set(fields) - set(FIELD_FLOORS))
        if unsupported:
            raise NetclassRuleError(
                f"set_netclass_fields {name}: unsupported fields {unsupported}; accepted: "
                f"{sorted(FIELD_FLOORS)}", "netclass_field_unsupported")
        values: dict[str, float] = {}
        for field, value in fields.items():
            if value is None:
                continue
            number = _number(value)
            if number is None or number <= 0:
                raise NetclassRuleError(f"{name}.{field} must be a positive number of mm",
                                        "invalid_request")
            values[field] = number
        patterns = arguments.get("patterns") or []
        if not isinstance(patterns, list) or any(
                not isinstance(item, str) or not item.strip() for item in patterns):
            raise NetclassRuleError(f"set_netclass_fields {name}: patterns must be non-empty "
                                    "strings", "invalid_request")
        patterns = list(dict.fromkeys(item.strip() for item in patterns))
        create = bool(arguments.get("create", False))
        copy_from = arguments.get("copy_from")
        if not values and not patterns and not create:
            raise NetclassRuleError(f"set_netclass_fields {name}: nothing to set; give fields, "
                                    "patterns or create=true", "invalid_request")

        classes = self._classes()
        by_name = {str(item.get("name")): item for item in classes}
        receipt: dict[str, Any] = {"op": "set_netclass_fields", "netclass": name,
                                   "created": create, "kicad_pro": self.project.name}
        if create:
            if name in by_name:
                raise NetclassRuleError(f"netclass {name!r} already exists; drop create to edit "
                                        "it", "netclass_exists")
            template_name = str(copy_from or "Default").strip()
            template = by_name.get(template_name)
            if template is None:
                raise NetclassRuleError(
                    f"copy_from netclass {template_name!r} not found; classes: "
                    f"{sorted(by_name)}", "netclass_not_found")
            # Priority as apply_pcb_power_distribution_rules gives its rail classes.
            target = {**copy.deepcopy(template), "name": name, "priority": 0}
            classes.append(target)
            receipt.update({"copied_from": template_name, "priority": 0})
        else:
            if copy_from:
                raise NetclassRuleError("copy_from applies only with create=true",
                                        "invalid_request")
            target = by_name.get(name)
            if target is None:
                raise NetclassRuleError(
                    f"netclass {name!r} not found; classes: {sorted(by_name)}; pass create=true "
                    "to add it", "netclass_not_found")

        needed = {FIELD_FLOORS[field] for field in values}
        if _VIA_FIELDS & set(values):
            needed.add(ANNULAR_FLOOR)
        unknown = sorted(key for key in needed if self.floors.get(key) is None)
        if unknown:
            raise NetclassRuleError(
                f"netclass_floor_unknown: the candidate project states no positive {unknown} in "
                "board.design_settings.rules, so the fab floor for these fields is unknown",
                "netclass_floor_unknown", expected={key: "positive mm" for key in unknown},
                next_action="set the floors in the active project's Board Setup (e.g. "
                            "apply_pcb_fabrication_profile), then create a new workspace")
        changes: dict[str, dict[str, Any]] = {}
        for field, value in values.items():
            changes[field] = {"before": target.get(field), "after": value}
            target[field] = value
        receipt["fields"] = changes
        # Checked in ``finish`` against the class's final values, so a later op of the same
        # patch can complete a via pair the first op only half set.
        self.stated.setdefault(name, set()).update(values)

        if patterns:
            receipt["patterns"] = self._assign_patterns(name, patterns, receipt)
        return receipt

    def _assign_patterns(self, name: str, patterns: list[str],
                         receipt: dict[str, Any]) -> list[dict[str, Any]]:
        table = self._net_settings().setdefault("netclass_patterns", [])
        if not isinstance(table, list):
            raise NetclassRuleError("candidate project net_settings.netclass_patterns must be "
                                    "an array", "invalid_request")
        rows: list[dict[str, Any]] = []
        warnings: list[str] = []
        for pattern in patterns:
            holders = [str(item.get("netclass")) for item in table
                       if isinstance(item, dict) and item.get("pattern") == pattern]
            row: dict[str, Any] = {"pattern": pattern}
            if holders == [name]:
                row["status"] = "already_assigned"
            else:
                table[:] = [item for item in table
                            if not (isinstance(item, dict) and item.get("pattern") == pattern)]
                table.append({"netclass": name, "pattern": pattern})
                others = sorted({holder for holder in holders if holder != name})
                row["status"] = "reassigned" if others else "assigned"
                if others:
                    row["reassigned_from"] = others
            matched = _matching_nets(pattern, self.net_names)
            row["matched_net_count"] = len(matched)
            row["matched_nets"] = matched[:8]
            if not matched:
                warnings.append(f"pattern_matches_no_net: {pattern!r} matches no net on the "
                                "candidate board (net names keep their leading '/')")
            explicit = sorted(net for net in matched
                              if self.assignments.get(net) not in (None, name))
            if explicit:
                warnings.append("explicit_netclass_assignment: " + ", ".join(explicit[:5]) +
                                " keep their net_settings.netclass_assignments class")
            rows.append(row)
        if warnings:
            receipt["warnings"] = warnings
        return rows

    def finish(self) -> tuple[bytes | None, dict[str, Any]]:
        """Refuse floor violations, refresh presets; the new project bytes (None = unchanged)."""
        by_name = {str(item.get("name")): item for item in self._classes()}
        violations = [finding for name, fields in self.stated.items()
                      for finding in class_floor_findings(by_name[name], self.floors, fields)]
        if violations:
            raise NetclassRuleError(
                "netclass_below_fab_floor: " + "; ".join(
                    _finding_text(item) for item in violations),
                "netclass_below_fab_floor", received=violations[:_LIST_LIMIT],
                expected={key: value for key, value in self.floors.items() if value is not None},
                next_action="raise each listed value to at least its Board Setup floor; a floor "
                            "itself changes only in the active project's Board Setup")
        presets_added = self._refresh_presets()
        below = [finding for item in self._classes()
                 for finding in class_floor_findings(item, self.floors)]
        changed = self.document != self.original
        after = ((json.dumps(self.document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                 if changed else None)
        summary: dict[str, Any] = {
            "path": self.project.name, "changed": changed,
            "before_sha256": sha256_ref(self.before),
            "after_sha256": sha256_ref(after) if after is not None else sha256_ref(self.before),
            "netclasses": list(self.stated),
            "floors_mm": self.floors,
            "presets_added": presets_added,
            # Values no op stated that still sit under a floor, across every class.
            "below_floor": below[:_LIST_LIMIT], "below_floor_count": len(below),
        }
        return after, summary

    def _refresh_presets(self) -> dict[str, list[Any]]:
        board = self.document.setdefault("board", {})
        design = board.setdefault("design_settings", {}) if isinstance(board, dict) else None
        if not isinstance(design, dict):
            raise NetclassRuleError("candidate project board.design_settings must be an object",
                                    "invalid_request")
        updated = {"track_widths": merged_track_width_presets(self.document, []),
                   "via_dimensions": merged_via_dimension_presets(self.document),
                   "diff_pair_dimensions": merged_diff_pair_dimension_presets(self.document, [])}
        added: dict[str, list[Any]] = {}
        for key in _PRESET_KEYS:
            old = design.get(key) if isinstance(design.get(key), list) else []
            new_items = [item for item in updated[key] if item not in old]
            if new_items:
                design[key] = updated[key]
                added[key] = new_items
        return added

    def fingerprint(self, dru_sha256: str | None) -> str:
        return rules_fingerprint(self.document, dru_sha256)
