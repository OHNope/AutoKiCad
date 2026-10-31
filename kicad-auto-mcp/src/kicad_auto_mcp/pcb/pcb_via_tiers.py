"""Via tiers: the profile's standard and pre-approved fine via, and the nets the fine one serves.

The fabrication profile declares both tiers (``kicad_project_settings.via_tiers``);
``apply_pcb_fabrication_profile`` writes them into the project as ``kicad_auto.via_tiers`` and
makes the standard tier the Default netclass via.  The placement gate decides which nets cannot
escape with the standard via but can with the fine one (``pcb_placement_fanout``).  The
``assign_fine_vias`` patch op writes that decision into the candidate ``.kicad_dru`` as one KiCad
custom rule scoped to exactly those nets::

    # kicad_auto_fine_via {"via": {...}, "nets": [{"net_name", "pads", "reasons"}]}
    (rule "kicad_auto_fine_via"
      (condition "A.Type == 'Via' && (A.NetName == '/S4' || ...)")
      (constraint via_diameter (min 0.45mm) (opt 0.45mm))
      (constraint hole_size (min 0.3mm) (opt 0.3mm))
      (constraint annular_width (min 0.075mm)))

KiCad 10 lets that rule override the Board Setup via floors for those nets only, so DRC admits the
fine via there and still rejects it (and anything smaller than the fine tier) everywhere else; the
``opt`` values are what KiCad's interactive router uses as the default via for nets matching the
rule (KiCad's Custom Rules syntax help).  The rule itself is the record every router reads back
through :func:`net_vias_mm`: its condition names the nets and its ``opt`` (else ``min``) values
the via, which is what KiCad enforces even after a user edits the rule in Board Setup.  The
comment line only adds each net's pads and reasons; a rule whose comment is missing, unreadable
or stale still reads, with no pads/reasons for the nets the comment does not cover.  The rule
travels with the candidate rules to publication and review DRC as one file.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from ..core.drc_custom_rules import form_end
from .pcb_board import read_pcb_graph
from ..core.fileio import load_project_document

#: Top-level ``.kicad_pro`` key kicad-auto owns.  KiCad keeps unknown top-level keys when it
#: re-saves the project (verified with KiCad 10.0.5 ``pcbnew.SaveBoard`` and
#: ``SETTINGS_MANAGER.SaveProject``; ``test_via_tiers`` re-checks it against the installed pcbnew).
PROJECT_KEY = "kicad_auto"
FINE_VIA_RULE = "kicad_auto_fine_via"
_RECORD_PREFIX = f"# {FINE_VIA_RULE} "


def _via(value: Any, field: str) -> dict[str, float]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object with diameter_mm and drill_mm")
    numbers: dict[str, float] = {}
    for key in ("diameter_mm", "drill_mm"):
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or \
                not math.isfinite(float(number)) or number <= 0:
            raise ValueError(f"{field}.{key} must be a positive number")
        numbers[key] = round(float(number), 6)
    if numbers["drill_mm"] >= numbers["diameter_mm"]:
        raise ValueError(f"{field}: drill_mm must be smaller than diameter_mm")
    return numbers


def parse_via_tiers(value: Any, field: str = "via_tiers") -> dict[str, Any]:
    """``{"standard": via, "fine": via | None}`` from a profile/project value, validated.

    The fine tier must be strictly smaller than the standard one (diameter below, drill not
    above): it exists to fit where the standard via does not.
    """
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    standard = _via(value.get("standard"), f"{field}.standard")
    fine = None if value.get("fine") is None else _via(value["fine"], f"{field}.fine")
    if fine is not None and (fine["diameter_mm"] >= standard["diameter_mm"] or
                             fine["drill_mm"] > standard["drill_mm"]):
        raise ValueError(f"{field}.fine must be smaller than {field}.standard "
                         "(diameter below, drill not above)")
    return {"standard": standard, "fine": fine}


def project_via_tiers(project: Path | None) -> dict[str, Any] | None:
    """The tiers a project declares (``None`` when it declares none or is unreadable)."""
    if project is None or not Path(project).is_file():
        return None
    try:
        owned = load_project_document(Path(project)).get(PROJECT_KEY)
        value = owned.get("via_tiers") if isinstance(owned, dict) else None
        return parse_via_tiers(value) if value is not None else None
    except ValueError:
        return None


def annular_mm(via: dict[str, float]) -> float:
    return round((via["diameter_mm"] - via["drill_mm"]) / 2, 6)


# --- the candidate .kicad_dru rule ---------------------------------------------------------


def _rule_span(text: str) -> tuple[int, int] | None:
    match = re.search(r'\(rule\s+"' + re.escape(FINE_VIA_RULE) + '"', text)
    if not match:
        return None
    try:
        return match.start(), form_end(text, match.start())
    except ValueError:
        raise ValueError(f"the .kicad_dru rule {FINE_VIA_RULE} has unbalanced parentheses") from None


_CONDITION = re.compile(r'\(condition\s+"((?:[^"\\]|\\.)*)"\s*\)')
_NET_TERM = re.compile(r"A\.NetName\s*==\s*'([^']*)'")
_VALUE = re.compile(r'\((min|opt|max)\s+"?([0-9]*\.?[0-9]+)mm"?\s*\)')


def _rule_via(body: str) -> dict[str, float]:
    """The via a rule body gives its nets: each constraint's ``opt``, else its ``min``."""
    numbers: dict[str, float] = {}
    for key, name in (("diameter_mm", "via_diameter"), ("drill_mm", "hole_size")):
        match = re.search(r"\(constraint\s+" + name + r"((?:\s*\([^()]*\))*)\s*\)", body)
        values = dict(_VALUE.findall(match.group(1))) if match else {}
        number = values.get("opt") or values.get("min")
        if number is None:
            raise ValueError(f"the .kicad_dru rule {FINE_VIA_RULE} has no {name} min/opt in mm")
        numbers[key] = float(number)
    return _via(numbers, f"rule {FINE_VIA_RULE}")


def _record_rows(text: str) -> dict[str, dict[str, Any]]:
    """The comment record's rows by net name; a missing or unreadable comment gives none."""
    for line in text.splitlines():
        if line.startswith(_RECORD_PREFIX):
            try:
                record = json.loads(line[len(_RECORD_PREFIX):])
            except json.JSONDecodeError:
                return {}
            rows = record.get("nets") if isinstance(record, dict) else None
            return {row["net_name"]: row for row in rows or []
                    if isinstance(row, dict) and isinstance(row.get("net_name"), str)}
    return {}


def assignment_from_text(text: str) -> dict[str, Any] | None:
    """The fine-via assignment of a ``.kicad_dru`` text, or ``None`` without the rule.

    Nets and via come from the rule (what KiCad enforces); the comment record only adds each
    net's pads and reasons.  Raises ``ValueError`` for a rule whose nets or via cannot be read.
    """
    span = _rule_span(text)
    if span is None:
        return None
    body = text[span[0]:span[1]]
    condition = _CONDITION.search(body)
    names = list(dict.fromkeys(_NET_TERM.findall(condition.group(1)))) if condition else []
    if not names:
        raise ValueError(f"the .kicad_dru rule {FINE_VIA_RULE} names no net "
                         "(A.NetName == '...') in its condition")
    rows = _record_rows(text)
    return {"via": _rule_via(body),
            "nets": [rows.get(name) or {"net_name": name, "pads": [], "reasons": []}
                     for name in names]}


def fine_via_assignment(board: Path) -> dict[str, Any] | None:
    """The fine-via assignment of ``board``'s sibling ``.kicad_dru`` (``None`` when absent)."""
    dru = Path(board).with_suffix(".kicad_dru")
    return assignment_from_text(dru.read_text(encoding="utf-8")) if dru.is_file() else None


def assignment_status(fine_via_nets: list[dict[str, Any]], fine_via: dict[str, Any] | None,
                      board: Path) -> dict[str, Any]:
    """The gate's fine-via nets against the rule ``board``'s candidate rules already carry.

    ``pending`` means routing would still drop the standard via on a net the gate gave the fine
    one (``pending_nets``), the fine via on a net it no longer needs (``nets_to_remove``), or a
    fine via the profile no longer declares: ``assign_fine_vias`` settles all three.  An
    unreadable rule counts as no rule.
    """
    try:
        current = fine_via_assignment(board)
    except ValueError:
        current = None
    wanted = {row["net_name"] for row in fine_via_nets}
    written = sorted(row["net_name"] for row in (current or {}).get("nets") or [])
    same_via = current is not None and current.get("via") == fine_via
    status = ("none" if not wanted and not written else
              "applied" if wanted == set(written) and same_via else "pending")
    result: dict[str, Any] = {"status": status, "fine_via_nets": fine_via_nets,
                              "written_nets": written}
    if status == "pending":
        result["pending_nets"] = [row for row in fine_via_nets
                                  if not same_via or row["net_name"] not in written]
        result["nets_to_remove"] = sorted(set(written) - wanted)
    return result


def _quoted_net(name: str) -> str:
    if "'" in name or '"' in name:
        raise ValueError(f"net {name!r} cannot be named in a KiCad rule condition")
    return f"A.NetName == '{name}'"


def _mm(value: float) -> str:
    """``value`` in mm exactly as recorded (6 decimals), so the rule reads back unchanged."""
    return f"{value:.6f}".rstrip("0").rstrip(".") + "mm"


def render_rule(assignment: dict[str, Any]) -> str:
    via = assignment["via"]
    names = [row["net_name"] for row in assignment["nets"]]
    condition = "A.Type == 'Via' && (" + " || ".join(_quoted_net(name) for name in names) + ")"
    diameter, drill = _mm(via["diameter_mm"]), _mm(via["drill_mm"])
    return (_RECORD_PREFIX + json.dumps(assignment, sort_keys=True, separators=(",", ":")) + "\n"
            f'(rule "{FINE_VIA_RULE}"\n'
            f'  (condition "{condition}")\n'
            f"  (constraint via_diameter (min {diameter}) (opt {diameter}))\n"
            f"  (constraint hole_size (min {drill}) (opt {drill}))\n"
            f"  (constraint annular_width (min {_mm(annular_mm(via))})))\n")


def with_fine_via_rule(text: str, assignment: dict[str, Any] | None) -> str:
    """``text`` with the fine-via rule (and its record) replaced, or removed for ``None``."""
    span = _rule_span(text)
    if span is not None:
        text = text[:span[0]] + text[span[1]:].lstrip("\n")
    text = "\n".join(line for line in text.splitlines()
                     if not line.startswith(_RECORD_PREFIX)).rstrip()
    if assignment and assignment.get("nets"):
        if not re.search(r"\(version\s+\d+\)", text):
            text = ("(version 1)\n" + text).rstrip()
        text = text + "\n\n" + render_rule(assignment)
    return text + ("\n" if text and not text.endswith("\n") else "")


# --- what routers read ---------------------------------------------------------------------


def net_vias_mm(board: Path, graph: dict[str, Any] | None = None
                ) -> dict[str, dict[str, float]] | None:
    """``{str(net_code): {"size_mm", "drill_mm"}}`` for the fine-via nets, or ``None``."""
    assignment = fine_via_assignment(Path(board))
    if assignment is None:
        return None
    graph = graph if graph is not None else read_pcb_graph(Path(board))
    codes: dict[str, int] = {}
    for item in graph.get("objects", {}).get("nets", []) or []:
        if item.get("name") and int(item.get("code") or 0) > 0:
            codes[str(item["name"])] = int(item["code"])
    for pad in graph.get("objects", {}).get("pads", []) or []:
        if pad.get("net_name") and int(pad.get("net") or 0) > 0:
            codes.setdefault(str(pad["net_name"]), int(pad["net"]))
    via = {"size_mm": float(assignment["via"]["diameter_mm"]),
           "drill_mm": float(assignment["via"]["drill_mm"])}
    mapped = {str(codes[row["net_name"]]): dict(via)
              for row in assignment["nets"] if row.get("net_name") in codes}
    return mapped or None


def fine_via_report(board: Path, net_codes: set[int] | None = None,
                    graph: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The receipt view of the assignment, limited to ``net_codes`` when given."""
    assignment = fine_via_assignment(Path(board))
    if assignment is None:
        return None
    rows = assignment["nets"]
    if net_codes is not None:
        graph = graph if graph is not None else read_pcb_graph(Path(board))
        names = {str(pad.get("net_name")) for pad in graph["objects"]["pads"]
                 if int(pad.get("net") or 0) in net_codes}
        rows = [row for row in rows if row["net_name"] in names]
    if not rows:
        return None
    return {"rule": FINE_VIA_RULE, "via": assignment["via"], "nets": rows}


def via_for_net(board: Path, net_name: str, size_mm: float, drill_mm: float
                ) -> tuple[float, float, dict[str, Any] | None]:
    """The via one net routes with: the fine tier when the rule names the net, else as given."""
    assignment = fine_via_assignment(Path(board))
    row = next((item for item in (assignment or {}).get("nets", [])
                if item.get("net_name") == net_name), None)
    if row is None:
        return size_mm, drill_mm, None
    via = assignment["via"]
    return float(via["diameter_mm"]), float(via["drill_mm"]), {
        "rule": FINE_VIA_RULE, "via": via, "nets": [row]}


__all__ = [
    "FINE_VIA_RULE", "PROJECT_KEY", "annular_mm", "assignment_from_text", "assignment_status",
    "fine_via_assignment",
    "fine_via_report", "net_vias_mm", "parse_via_tiers", "project_via_tiers",
    "render_rule", "via_for_net", "with_fine_via_rule",
]
