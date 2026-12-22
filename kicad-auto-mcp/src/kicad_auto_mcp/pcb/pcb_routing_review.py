"""The review methods of ``routing-review``: pad connectivity, route quality, differential pairs and
one candidate's review vector.  Transport and binary checks are :mod:`pcb_review_binary`'s; what
copper is legal is :mod:`pcb_copper_legality`'s.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .pcb_board import load_board, read_pcb_graph
from ..core.errors import ProviderUnavailable
from ..core.sexpr_lite import (atom as _atom, child as _child, children as _children,
                               number as _number)
from .pcb_style import compile_style_profile
from .pcb_design_rules import project_sibling, read_netclasses
from .pcb_review_binary import require_review, review_call
from .pcb_timing_budget import board_delays, pair_review_budget

# The review vector's schemas and constants, next to the bridge that computes it.
ROUTE_QUALITY_SCHEMA = "pcb_route_quality.v1"
DIFF_PAIR_SCHEMA = "pcb_diff_pair_quality.v1"
DIFF_PAIR_TIERS = ("declared", "netclass", "name_convention")
PARALLEL_CRITERIA = ("fixed", "stackup_relative")


# ---------------------------------------------------------------------------
# Scoring surface.  Each call reads the board graph once and hands it to the review binary;
# there is no Python implementation.
# ---------------------------------------------------------------------------


def _stackup_entries(board: Path) -> tuple[str, list[dict[str, Any]] | None]:
    """Extract the board's raw stackup ``(name, kind, thickness)`` entries.

    Returns ``(status, entries)`` where status is ``absent`` (no stackup
    section), ``unreadable`` (file parse failure) or ``read``.  This is pure
    file parsing (the review binary does not read ``.kicad_pcb`` files); the
    stackup-relative *window derivation* happens in the review binary.
    """
    try:
        root = load_board(board)
    except (OSError, ValueError):
        return "unreadable", None
    setup = _child(root, "setup")
    stackup = _child(setup, "stackup") if setup else None
    if stackup is None:
        return "absent", None
    entries: list[dict[str, Any]] = []
    for layer in _children(stackup, "layer"):
        name = str(layer[1]) if len(layer) > 1 else ""
        kind = str(_atom(layer, "type")).lower()
        thickness = _number(_atom(layer, "thickness")) \
            if _child(layer, "thickness") is not None else None
        entries.append({"name": name, "kind": kind, "thickness_mm": thickness})
    return "read", entries


def board_style_gate(graph: dict[str, Any]) -> dict[str, Any]:
    """All failing segments and junctions under the hard board-wide angle contract."""
    return review_call("board_style_gate", {"board_graph": graph})


def evaluate_route_quality(
    board: Path, style_profile: dict[str, Any] | None = None,
    nets: list[int] | None = None,
    fragment_threshold_mm: float = 0.5,
    parallel_min_overlap_mm: float = 2.0,
    length_ratio_threshold: float = 1.6,
    exempt_differential_pairs: bool = True,
    differential_pairs: list[list[int]] | None = None,
    parallel_criterion: str = "fixed",
    parallel_height_multiplier: float = 2.0,
) -> dict[str, Any]:
    """Score one routed board and explain the score through registered factors."""
    require_review("route quality evaluation")
    compiled = compile_style_profile(style_profile) if style_profile is not None \
        else compile_style_profile()
    stackup_status = "not_requested"
    stackup_entries = None
    if parallel_criterion == "stackup_relative":
        stackup_status, stackup_entries = _stackup_entries(board)
    request = {
        "board_graph": read_pcb_graph(Path(board)), "style_profile": compiled,
        "nets": nets, "fragment_threshold_mm": fragment_threshold_mm,
        "parallel_min_overlap_mm": parallel_min_overlap_mm,
        "length_ratio_threshold": length_ratio_threshold,
        "exempt_differential_pairs": exempt_differential_pairs,
        "differential_pairs": differential_pairs,
        "parallel_criterion": parallel_criterion,
        "parallel_height_multiplier": parallel_height_multiplier,
        "stackup_entries": stackup_entries,
        "stackup_status": stackup_status,
        "profile_applied": style_profile is not None,
    }
    return review_call("evaluate_route_quality", request)


def check_pad_connectivity(board: Path, start_pad_id: str, end_pad_id: str,
                           layer: str | None = None,
                           operations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Verify same-net target pads are joined by tracks, arc tracks and via spans."""
    require_review("pad connectivity check")
    request = {
        "board_graph": read_pcb_graph(Path(board)),
        "start_pad_id": start_pad_id, "end_pad_id": end_pad_id,
        "layer": layer,
        "operations": operations or [],
    }
    return review_call("check_connectivity", request)


def check_pad_connectivity_many(board: Path, pairs: list[tuple[str, str]],
                                layer: str | None = None,
                                operations: list[dict[str, Any]] | None = None,
                                board_graph: dict[str, Any] | None = None,
                                ) -> list[dict[str, Any]]:
    """:func:`check_pad_connectivity` for N pad pairs over one board state.

    One request projects the copper once and shares its components across pairs on each net.
    Results follow the input order, including reversed and repeated pairs.
    """
    pairs = [(str(start), str(end)) for start, end in pairs]
    if not pairs:
        return []
    require_review("pad connectivity check")
    graph = board_graph if board_graph is not None else read_pcb_graph(Path(board))
    checks = review_call("check_pad_pairs", {
        "board_graph": graph, "operations": operations or [], "pairs": pairs, "layer": layer,
    })["checks"]
    if len(checks) != len(pairs):
        raise ProviderUnavailable("routing-review", "incomplete batch connectivity response")
    return checks


def evaluate_differential_pairs(
    board: Path, declared_pairs: list[dict[str, Any]] | None = None,
    project_path: Path | None = None, design_rules_path: Path | None = None,
    nets: list[int] | None = None, sample_step_mm: float = 0.1,
    coupling_window_mm: float | None = None,
    assumed_max_skew_mm: float = 1.0,
    assumed_uncoupled_span_mm: float = 5.0,
) -> dict[str, Any]:
    """Identify the board's differential pairs and review each one's geometry.

    A declared pair's skew is judged in time against its profile's ``skew.timing``
    (``pcb_timing_budget``); ``assumed_max_skew_mm`` only observes an undeclared pair."""
    require_review("differential-pair evaluation")
    board = Path(board)
    if declared_pairs:
        delays = board_delays(board)
        declared_pairs = [{**entry, "skew_budget": pair_review_budget(entry["profile"], delays)}
                          for entry in declared_pairs]
    project = Path(project_path).expanduser().resolve() if project_path is not None \
        else project_sibling(board, ".kicad_pro")
    dru_path = Path(design_rules_path).expanduser().resolve() if design_rules_path is not None \
        else project_sibling(board, ".kicad_dru")
    netclasses = read_netclasses(project)
    dru_text = None
    if dru_path is not None:
        try:
            dru_text = dru_path.read_text(encoding="utf-8")
        except OSError:
            dru_text = None
    request = {
        "board_graph": read_pcb_graph(board),
        "declared_pairs": declared_pairs or [],
        "netclasses": netclasses,
        "dru_text": dru_text,
        "dru_path": str(dru_path) if dru_path is not None else None,
        "nets": nets,
        "sample_step_mm": sample_step_mm,
        "coupling_window_mm": coupling_window_mm,
        "assumed_max_skew_mm": assumed_max_skew_mm,
        "assumed_uncoupled_span_mm": assumed_uncoupled_span_mm,
    }
    return review_call("evaluate_differential_pairs", request)
