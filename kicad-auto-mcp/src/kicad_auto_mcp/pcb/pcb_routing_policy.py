"""Power-rail sizing, pair declarations and argument checks of the PCB copper tools."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, get_args

from ..core.errors import KicadAutoError
from .pcb_design_rules import _netclass_name_for_net, project_sibling, read_netclasses
from .pcb_layer_roles import classify_pcb_net_rows, plane_net_role
from .pcb_timing_budget import pair_skew_timing
from .pcb_tool_contracts import DifferentialPairDeclaration, PairCoupling

CAPABILITY_ENVELOPE_KEYS = ("success", "schema_version", "response_profile")


def preflight_differential_pair_declarations(
    declared_pairs: list[DifferentialPairDeclaration] | None,
) -> None:
    """Reject malformed declared-pair payloads before starting the review evaluator."""
    if declared_pairs is None:
        return
    if not isinstance(declared_pairs, list):
        raise ValueError("declared_pairs must be an array")
    for index, entry in enumerate(declared_pairs):
        if not isinstance(entry, dict):
            raise ValueError(f"declared_pairs[{index}] must be an object")
        nets = entry.get("nets")
        if (not isinstance(nets, list) or len(nets) != 2
                or any(not isinstance(net, str) or not net.strip() for net in nets)):
            raise ValueError(f"declared_pairs[{index}].nets must contain exactly two non-empty net names")
        profile = entry.get("profile")
        if not isinstance(profile, dict):
            raise ValueError(f"declared_pairs[{index}].profile must be an object")
        if profile.get("schema_version") not in {
                "special_routing_profile.v1", "special_routing_profile.v2"}:
            raise ValueError(f"declared_pairs[{index}].profile requires a supported schema_version")
        if not str(profile.get("profile_id") or "").strip():
            raise ValueError(f"declared_pairs[{index}].profile requires profile_id")
        if profile.get("kind") != "differential_pair":
            raise ValueError(f"declared_pairs[{index}].profile.kind must be differential_pair")
        if not isinstance(profile.get("evidence_refs"), list) or not profile["evidence_refs"]:
            raise ValueError(f"declared_pairs[{index}].profile requires non-empty evidence_refs")
        if profile.get("coupling") not in get_args(PairCoupling):
            raise ValueError(
                f"declared_pairs[{index}].profile.coupling must be \"continuous\" (the pair stays "
                "coupled end to end) or \"independent_fallback_allowed\" (a low-speed "
                "CAN/RS-485/LIN-class pair that may run as two independent lanes)")
        try:
            pair_skew_timing(profile)
        except ValueError as exc:
            raise ValueError(f"declared_pairs[{index}].profile: {exc}") from None
        for field, lower, inclusive in (
            ("target_spacing_mm", 0.0, False),
            ("spacing_tolerance_mm", 0.0, True),
        ):
            value = profile.get(field)
            valid = isinstance(value, (int, float)) and not isinstance(value, bool) \
                and math.isfinite(float(value)) \
                and (float(value) >= lower if inclusive else float(value) > lower)
            if not valid:
                relation = ">=" if inclusive else ">"
                raise ValueError(
                    f"declared_pairs[{index}].profile.{field} must be finite and {relation} {lower}"
                )


def require_sized_power_rails(board: Path, graph: dict[str, Any], codes: set[int]) -> None:
    """Refuse track on a power rail nobody sized.

    A non-ground rail (a ``power_out`` pin or a rail name) must resolve to a netclass other than
    the project Default: the one ``apply_pcb_power_distribution_rules`` writes from a current
    budget, or one ``set_netclass_fields`` names.  Without this, an unbudgeted ``/1V8_DOVDD`` is
    drawn at the ordinary signal width.
    """
    netclasses = read_netclasses(project_sibling(board, ".kicad_pro"))
    if not codes or netclasses.get("status") != "read":
        return
    rows, _ = classify_pcb_net_rows(graph, codes)
    unsized = sorted(
        str(row["net_name"]) for row in rows
        if row["classification"] == "plane"
        and plane_net_role(str(row["net_name"])) != "ground_plane"
        and _netclass_name_for_net(str(row["net_name"]), netclasses) in {None, "Default"})
    if unsized:
        raise KicadAutoError(
            "needs_power_budget", "power rails " + ", ".join(unsized) + " have no calculated power "
            "netclass; run plan_pcb_power_distribution + apply_pcb_power_distribution_rules from a "
            "current budget, or give them one with set_netclass_fields, before drawing track on them",
            nets=unsized)


def select_capability_sections(manifest: dict[str, Any],
                                sections: list[str] | None) -> dict[str, Any]:
    """Narrow a capability manifest to the named sections, keeping the identifying envelope.

    A skill that consults capabilities on every run pays for the whole tree each time, and a run
    normally reads one section of it.  Naming the sections turns a fixed per-session tax into the
    size of the answer actually used.
    """
    if sections is None:
        return manifest
    if not isinstance(sections, list) or not all(
            isinstance(item, str) and item for item in sections):
        raise ValueError("sections must be a list of non-empty section-name strings")
    available = [key for key in manifest if key not in CAPABILITY_ENVELOPE_KEYS]
    unknown = sorted({item for item in sections if item not in manifest})
    if unknown:
        raise ValueError(f"unknown capability section(s): {', '.join(unknown)}; "
                         f"available sections: {', '.join(available)}")
    selected = {key: manifest[key] for key in CAPABILITY_ENVELOPE_KEYS if key in manifest}
    selected["sections"] = list(sections)
    selected["available_sections"] = available
    selected.update({key: manifest[key] for key in manifest if key in set(sections)})
    return selected


def resolve_region(region_mm: list[float] | None,
                    center_mm: list[float] | None,
                    half_size_mm: float | None) -> list[float]:
    """Resolve a ``[min_x, min_y, max_x, max_y]`` region from either form."""
    if region_mm:
        if len(region_mm) != 4:
            raise ValueError("region_mm must be [min_x, min_y, max_x, max_y]")
        return [float(v) for v in region_mm]
    if center_mm is not None and half_size_mm is not None:
        if len(center_mm) != 2 or half_size_mm <= 0:
            raise ValueError("center_mm must be [x, y] and half_size_mm must be > 0")
        cx, cy = float(center_mm[0]), float(center_mm[1])
        return [cx - half_size_mm, cy - half_size_mm, cx + half_size_mm, cy + half_size_mm]
    raise ValueError("provide region_mm, or center_mm plus half_size_mm")


def validate_region(region: dict[str, float] | None) -> None:
    """Reject a ``region`` that is neither a circle nor a rectangle."""
    if region is None:
        return
    if not isinstance(region, dict):
        raise ValueError(
            "region must be a circle ({cx, cy, radius_mm}) or a rectangle "
            "({min_x, min_y, max_x, max_y})")
    keys = set(region)
    if {"cx", "cy", "radius_mm"} <= keys:
        return
    if {"min_x", "min_y", "max_x", "max_y"} <= keys:
        return
    raise ValueError(
        "region must be a circle ({cx, cy, radius_mm}) or a rectangle "
        "({min_x, min_y, max_x, max_y})")
