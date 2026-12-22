"""PCB MCP tools that explain, render and judge routed copper."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from ..core.hash_utils import sha256_ref
from ..core.read_artifacts import validate_large_response_options
from ..runtime.mcp_runtime import mcp
from ..pcb.pcb_acid_angle import detect_acid_angles, resolve_dimensions
from ..pcb.pcb_connector_underbody import board_connector_underbody
from ..pcb.pcb_footprint_wrap import detect_footprint_wraps
from ..pcb.pcb_render import render_pcb_region as render_pcb_region_core
from ..pcb.pcb_review_helpers import (
    DEFAULT_ACID_GEOMETRY_HALF_SIZE_MM, DEFAULT_ACID_GEOMETRY_WIDTH_PX,
    attach_local_geometry_screenshots,
)
from ..pcb.pcb_route_responses import evaluator_response
from ..pcb.pcb_routing_review import evaluate_differential_pairs, evaluate_route_quality
from ..pcb.pcb_routing_policy import (
    preflight_differential_pair_declarations, resolve_region,
)
from ..pcb.pcb_routing_rules import routing_design_rules
from ..pcb.pcb_spatial_diagnostics import (
    connection_spatial_context_shaped, obstacle_shaped, with_seal_lever_analysis,
)
from ..pcb.pcb_style import compile_style_profile, registry_manifest
from ..pcb.pcb_tool_contracts import DifferentialPairDeclaration, ParallelCriterion
from ..pcb.response_profiles import LargeResponseProfile
from ..app.policies import PCB_DIFFERENTIAL_PAIRS, ROUTE_QUALITY, advisory_unavailable, found
from ..core.outcome import CheckEvidence
from ..runtime.projection import validation_summary
from ..runtime.server_core import error_response, resolve_board_path


@mcp.tool()
def explain_pcb_obstacle(board_path: str, object_id: str, net: int = -1,
                         track_width_mm: float | None = None, clearance_mm: float | None = None,
                         layers: list[str] | None = None,
                         edge_clearance_mm: float | None = None,
                         zones_block: bool = False) -> dict[str, Any]:
    """Report the keep-out around one board object.

    A DRC report names a violation's uuid and position but not the object's size or its
    orientation in world space, and a refused write names what it hit without the region to
    stay out of.  This answers it from the legality check every copper write runs: for every copper item the object owns (a footprint owns its
    pads, their reserved thermal spokes and its keep-outs), every layer and every rule
    (``clearance`` incl. courtyard rules, ``thermal_spoke``, ``hole_clearance``, ``keepout``), a
    row with ``required_mm`` and the region a track *centre* of net ``net`` may not enter: the
    true shape (``circle`` / ``segment`` / ``polygon``) grown by ``inflate_mm`` or ``radius_mm``,
    plus its box ``blocked_rect_mm``.

    ``object_id`` may be a ``reference.number`` pad alias (``U1.3``), a ``reference`` footprint
    (``U1``), a compact ``track:/via:`` id, a canonical ``kind:<uuid>`` object id, or a bare
    KiCad uuid; the response names objects by human aliases only.  ``net`` is the routed net's
    code: its own copper is no obstacle (``modelled: false``).  The rules resolve like a copper write's
    (project netclasses and rules; explicit ``track_width_mm`` / ``clearance_mm`` /
    ``edge_clearance_mm`` / ``zones_block`` win).
    """
    try:
        board = resolve_board_path(board_path)
        shaped = obstacle_shaped(
            board, object_id, track_width_mm=track_width_mm, clearance_mm=clearance_mm,
            net=net, layers=layers, edge_clearance_mm=edge_clearance_mm, zones_block=zones_block)
        return {"success": True, **shaped}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def explain_pcb_connection_spatial_context(
    board_path: str,
    start_pad_id: str,
    end_pad_id: str,
    track_width_mm: float | None = None,
    clearance_mm: float | None = None,
    margin_mm: float = 0.5,
    max_objects: int = 40,
) -> dict[str, Any]:
    """Return bounded corridor-rect spatial context for one two-pad connection.

    Where the two pads are, what lies in the corridor between them, and whether a trace, foreign
    pad or keepout seals it, from the legality check every copper write runs: the corridor rectangle, the other-net keep-outs in it
    (as ``explain_pcb_obstacle`` reports them), and the verdict.

    The rules resolve like a copper write's: the net's netclass width and clearance, explicit
    ``track_width_mm`` / ``clearance_mm`` winning.  ``margin_mm`` inflates the corridor rect
    beyond ``track_width/2 + clearance`` (default 0.5).  ``max_objects`` caps the returned
    intersecting objects; the nearest the centreline (``distance_from_centerline_mm``, copper
    edge to centreline) are kept and ``truncated: true`` is set when any are dropped.

    The ``analysis`` block does the reasoning so the AI does not need to enumerate everything:
    ``required_width_mm`` (track + 2*clearance), ``available_window_mm`` (the free gap across the
    corridor's middle, copper edge to copper edge, best layer), ``verdict`` -- ``pass`` when the
    straight track is legal on some layer; when it is refused on every layer, ``sealed`` if the
    middle gap is narrower than required, else ``tight`` (the blocker is off the middle, a jog
    usually routes) -- ``min_clearance_mm``, the top 3 ``primary_blockers``, and
    ``placement_variable_hint``: true when a blocker's owner footprint differs from both
    connection pads' footprints (a foreign pad or footprint keepout; a courtyard never blocks).

    For a ``sealed`` verdict, ``analysis.lever_analysis`` additionally names the repair lever
    that closes the seal, so the AI stops guessing which of neckdown / rip-up / displacement /
    "no lever" applies.  The classifier is deterministic and priority-ordered:

    * ``{"recommended_lever": "neckdown", ...}`` -- the window is narrower than the full-width
      band but a legal neck fits; ``evidence`` carries ``window_mm``, ``required_full_width_mm``,
      ``recommended_neck_mm`` (the widest legal neck), ``layer`` and the pad-pair ``connection``.
    * ``{"recommended_lever": "rip_up", ...}`` -- a foreign copper trunk (track/via/zone) or a
      foreign pad on a trunk-carrying net holds the channel; ``evidence`` carries the
      ``blocking_nets``, compact ``blocker_ids`` and, when a blocking net's copper also lives on
      another layer, ``layer_handoff`` (the layer to re-route it on).
    * ``{"recommended_lever": "displacement", ...}`` -- ``placement_variable_hint`` is true;
      ``evidence`` names the ``blocking_footprint`` to move.
    * ``{"recommended_lever": "none", ...}`` -- a genuine seal with no legal lever (e.g. a
      same-footprint fine-pitch bridge where even a 0.05 mm neck cannot fit the window);
      ``evidence.reason`` says why.

    ``pass``/``tight`` verdicts carry ``lever_analysis: null`` -- no lever applies.  Every
    object is named by its human alias -- pads as ``reference.number`` (``J1.1``), footprints as
    ``reference`` (``U1``), and copper as compact ``track:/via:`` ids -- never by a raw
    ``pad:<uuid>``/``footprint:<uuid>``.  Pads are input as ``reference.number`` too.
    """
    try:
        board = resolve_board_path(board_path)
        values = routing_design_rules(board, track_width_mm=track_width_mm,
                                      clearance_mm=clearance_mm)["values"]
        shaped, _raw = connection_spatial_context_shaped(
            board, start_pad_id, end_pad_id,
            track_width_mm, clearance_mm, margin_mm, max_objects,
        )
        shaped = with_seal_lever_analysis(shaped, board,
                                           values["track_width_mm"], values["clearance_mm"])
        return {"success": True, **shaped}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def pcb_routing_style_registry() -> dict[str, Any]:
    """Return the bounded routing factor registry, its review-reason map and the default profile."""
    try:
        return registry_manifest()
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def compile_pcb_style_profile(style_profile: dict[str, Any]) -> dict[str, Any]:
    """Validate a style_profile.v1 against the registry and return its compiled tiers."""
    try:
        return {"success": True, **compile_style_profile(style_profile)}
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def evaluate_pcb_acid_angles(
    board_path: str, track_width_mm: float | None = None,
    clearance_mm: float | None = None,
    angle_window_deg: list = [[5.0, 43.0]],
    probe_length_mm: float = 2.0,
    render_local_geometry: bool = True,
    local_geometry_half_size_mm: float = DEFAULT_ACID_GEOMETRY_HALF_SIZE_MM,
    width_px: Annotated[int, Field(gt=0)] = DEFAULT_ACID_GEOMETRY_WIDTH_PX,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Detect pads where two incident tracks meet at a bad angle (acid angles).

    The user's junction rule: the angle between two tracks leaving the same pad
    must be 45 degrees (or 135), never 90, and never an acute V.  A pad whose
    directly-attached tracks contain an acute pair is a default violation,
    distinct from a run bend.  The optional right-angle house-rule window
    ``[75, 105]`` can be added explicitly to ``angle_window_deg``.  Mid-run
    45/135-degree branches are never examined -- detection is strictly per-pad,
    per copper layer.  Read-only
    and deterministic; the board is never modified.

    Each violation is classified by repair lever:

    ``routing`` -- a 45-degree re-escape is geometrically possible at the current
    placement: a bisector corridor from the pad is clear of the pin field and
    foreign pads.  The fix is a search-level re-escape or a stub-then-branch:
    pull one track out as a short single stub and branch 45/135 degrees off-pad.

    ``displacement`` -- only a 90-degree exit fits: the 45-degree corridor is
    sealed by the pad's own footprint envelope or neighboring geometry (a
    fine-pitch pin field, an adjacent pad, a crowded neighbourhood).  The fix is
    to move/rotate the component, or to re-topologize the net so the pad is not
    the branch point (leave from another pad of the same net label).

    Each ``violating_pairs[]`` entry names the two tracks that make the junction
    (``track_a`` / ``track_b`` with compact ``track:<net>:<layer>:<x1>,<y1>->
    <x2>,<y2>`` aliases, layer, net, width and endpoints), the junction angle,
    whether it is ``acute``, and a ``severity`` (``high`` for an acute V, the
    fabrication acid angle; ``medium`` for the right-angle house rule) -- so a
    caller can rip exactly one of the two tracks and re-route it to a legal
    45/135 exit.

    ``track_width_mm`` / ``clearance_mm`` default to the sibling ``.kicad_pro``
    Default netclass (falling back to 0.25/0.2) and only size the corridor probe;
    detection itself is purely geometric on the board's own track directions.
    ``angle_window_deg`` is one ``[lo, hi]`` window or a list of windows; the
    default ``[[5, 43]]`` catches acute V's (severity high).  Pass
    ``[[5, 43], [75, 105]]`` to include the right-angle house rule (severity
    medium), leaving the legal octilinear junctions 45/135/180 in the gaps.

    Each ``violations[]`` entry carries a ``local_geometry_screenshot``: one
    cropped region per violation, centred on the violating pad, labelled with
    the component references, the pad alias and the net name -- and deliberately
    no track text (the copper is drawn by the SVG export).  Three violations
    therefore return three screenshots.  ``render_local_geometry`` turns this
    off; ``local_geometry_half_size_mm`` / ``width_px`` size the crop.  A missing
    render prerequisite (inkscape / kicad-cli) degrades to a
    recorded error on the violation, never a failed detection.
    """
    try:
        board = resolve_board_path(board_path)
        width, clearance = resolve_dimensions(board, track_width_mm, clearance_mm)
        result = detect_acid_angles(
            board, track_width_mm=width, clearance_mm=clearance,
            angle_window_deg=angle_window_deg, probe_length_mm=probe_length_mm,
        )
        if render_local_geometry:
            attach_local_geometry_screenshots(
                board, result, half_size_mm=local_geometry_half_size_mm,
                width_px=width_px,
            )
        return evaluator_response(board, result, response_profile, artifact_backed,
                                   kind="pcb-acid-angle-evaluation")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def render_pcb_region(
    board_path: str,
    region_mm: list[float] | None = None,
    center_mm: list[float] | None = None,
    half_size_mm: float | None = None,
    layers: list[str] | None = None,
    annotate: dict[str, Any] | None = None,
    output_dir: str | None = None,
    output_format: Literal["png", "svg"] = "png",
    width_px: Annotated[int, Field(gt=0)] = 800,
    theme: str | None = None,
    background: Annotated[str, Field(pattern=r"^(dark|light|none|#[0-9A-Fa-f]{6})$")] = "dark",
    black_and_white: bool = False,
    layer_opacity: Annotated[float, Field(gt=0, le=1)] = 0.85,
    legend: bool = True,
    zones: bool = False,
    courtyard: bool = True,
) -> dict[str, Any]:
    """Render a cropped board region to an SVG/PNG with model-facing labels.

    The visual complement to the structured diagnostics: where
    ``explain_pcb_connection_spatial_context`` / ``report_pcb_congestion_region``
    return numbers, this returns a picture of the region, labelled so a decision
    loop (congestion, rip-up, displacement, acid angle) can decide from the
    image alone.  Read-only; the board is never modified.

    ``region_mm`` is ``[min_x, min_y, max_x, max_y]`` in board millimetres, or
    give ``center_mm`` plus ``half_size_mm`` for a square centred on a pad.
    ``layers`` names the copper layers to show (default ``["F.Cu", "B.Cu"]``),
    drawn in the given order with the last one on top.

    The plot keeps the KiCad theme's layer colours (F.Cu red, B.Cu blue, ...)
    over a ``background`` (``"dark"`` like the PCB editor, ``"light"``,
    ``"none"``, or an explicit ``#RRGGBB``), each layer at ``layer_opacity`` so
    copper underneath stays visible, with a layer-colour ``legend`` in the
    corner.  ``theme`` names a KiCad colour theme; ``black_and_white=True``
    restores the flat monochrome plot.  Filled copper zones are omitted unless
    ``zones=True`` -- a ground pour otherwise floods the region in one colour
    and hides the tracks and gaps being inspected.  No silkscreen, board edge or
    fab layer is plotted either -- only the copper layers you name, plus the
    courtyard overlay.

    ``annotate`` selects the labels baked into the image:
    ``{"footprints": true | [refs], "pads": true | [aliases],
    "nets": [net names], "tracks": true | [aliases],
    "pad_clearance": true | [aliases] | false, "font_size_mm": float}``.

    Pad and track text is lettered INSIDE the copper it names -- centred in the
    pad, rotated along the track, sized to fit -- the way the PCB editor letters
    them.  So it occupies no space of its own, never overprints a neighbour and
    never has to be thinned away; a pad or track too small to letter is left
    unlettered rather than shouted over its neighbours.  ``pads: true`` letters
    every pad with its ``ref.number`` alias; naming ``nets`` adds the net name
    as a second line on the matching pads and letters it along the copper that
    carries it (``tracks: false`` keeps only the pad labels).  Only footprint
    reference designators float free, so a component whose envelope intrudes but
    whose origin sits outside is still labelled on the region edge.

    Two different boundaries, deliberately distinct: ``courtyard`` (default on)
    plots the real F.CrtYd/B.CrtYd polygons as the COMPONENT boundary, and
    ``pad_clearance`` (default on) traces each PAD's clearance ring at its local clearance when specified.  A footprint's bounding box is never drawn -- it is not
    the component's envelope, since a T-shaped courtyard's bbox claims free area
    as occupied.  Labels use ``reference.number`` aliases and net names, never
    raw uuids.

    Returns a compact receipt with the produced ``output.svg`` /
    ``output.png`` paths (``output_format`` ``"png"`` default, ``"svg"``
    without rasterizing), the label counts and any region warnings.  PNG
    rasterization needs ``inkscape``.
    """
    try:
        board = resolve_board_path(board_path)
        region = resolve_region(region_mm, center_mm, half_size_mm)
        return render_pcb_region_core(
            board, region_mm=region, layers=layers, annotate=annotate,
            output_dir=output_dir, output_format=output_format, width_px=width_px,
            theme=theme, background=background, black_and_white=black_and_white,
            layer_opacity=layer_opacity, legend=legend, zones=zones,
            courtyard=courtyard,
        )
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def evaluate_pcb_route_quality(
    board_path: str, style_profile: dict[str, Any] | None = None,
    nets: list[int] | None = None, fragment_threshold_mm: float = 0.5,
    parallel_min_overlap_mm: float = 2.0, length_ratio_threshold: float = 1.6,
    exempt_differential_pairs: bool = True,
    differential_pairs: list[list[int]] | None = None,
    parallel_criterion: ParallelCriterion = "fixed",
    parallel_height_multiplier: float = 2.0,
    include_acid_angles: bool = False,
    include_footprint_wraps: bool = True,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Score routed copper into board-level metrics and factor-mapped review reasons.

    Identified differential pairs are exempted from the parallel-run proxy by
    default, because their two polarities are foreign nets running deliberately
    close; pass ``differential_pairs`` to state the net-code pairs explicitly.
    ``parallel_criterion="stackup_relative"`` replaces the fixed window with one
    scaled by the board's own dielectric heights where the stackup supplies them,
    and reports which layers it could not cover.

    ``include_acid_angles=True`` appends an informative ``acid_angles`` block to
    the response (pads whose incident tracks form a fabrication acid angle -- an
    acute V -- with the routing/displacement lever classification, per-pair
    severity, and the two tracks that make each junction).  The separate
    right-angle house rule can be requested by calling the dedicated evaluator
    with its ``[75, 105]`` window explicitly.  It is non-blocking and off by
    default: the route-quality gate itself is unchanged, and the block is a
    separate review surface.

    ``connector_underbody`` (always, non-blocking, ``should``) reports copper under a connector
    body worth a second look: component-side track (another net's, or the connector's own beyond
    its pad field), untented vias, and pairs that do not end there.  Connectors come from the
    bound component roles; without them it is ``unchecked``.

    ``include_footprint_wraps`` (default on) appends a non-blocking ``footprint_wraps``
    block: a net's track that hugs a footprint at clearance over >= 1/3 of its pad hull
    and turns a corner.  Each wrap names the hugging tracks, a ``region_mm`` for
    ``render_pcb_region``, 2-pad rotation evidence and ``suggested_levers``; it sets
    ``requires_agent_decision`` and never changes the gate.
    """
    try:
        result = evaluate_route_quality(
            resolve_board_path(board_path), style_profile, nets,
            fragment_threshold_mm=fragment_threshold_mm,
            parallel_min_overlap_mm=parallel_min_overlap_mm,
            length_ratio_threshold=length_ratio_threshold,
            exempt_differential_pairs=exempt_differential_pairs,
            differential_pairs=differential_pairs,
            parallel_criterion=parallel_criterion,
            parallel_height_multiplier=parallel_height_multiplier,
        )
        if include_acid_angles:
            board = resolve_board_path(board_path)
            width, clearance = resolve_dimensions(board, None, None)
            result["acid_angles"] = detect_acid_angles(
                board, track_width_mm=width, clearance_mm=clearance,
            )
        board = resolve_board_path(board_path)
        evidence: dict[str, CheckEvidence] = {}
        if include_footprint_wraps:
            try:
                result["footprint_wraps"] = detect_footprint_wraps(board, nets=nets)
                evidence["footprint_wraps"] = CheckEvidence(
                    check="footprint_wraps",
                    status="rejected" if result["footprint_wraps"].get("wraps") else "verified",
                    counts={"wraps": len(result["footprint_wraps"].get("wraps") or [])})
            except Exception as exc:  # advisory: an unavailable block never fails the evaluation
                evidence["footprint_wraps"] = advisory_unavailable("footprint_wraps", exc)
        try:
            result["connector_underbody"] = board_connector_underbody(board, differential_pairs)
            evidence["connector_underbody"] = result["connector_underbody"].pop("evidence")
        except Exception as exc:  # advisory: an unavailable block never fails the evaluation
            evidence["connector_underbody"] = advisory_unavailable("connector_underbody", exc)
        result["validation"] = validation_summary(ROUTE_QUALITY.report(
            evidence, {"board": sha256_ref(board.read_bytes())}, None, not_requested=set() if include_footprint_wraps
            else {"footprint_wraps"}))
        return evaluator_response(resolve_board_path(board_path), result, response_profile,
                                   artifact_backed, kind="pcb-route-quality-evaluation")
    except Exception as exc:
        return error_response(exc)

@mcp.tool()
def evaluate_pcb_differential_pairs(
    board_path: str, declared_pairs: list[DifferentialPairDeclaration] | None = None,
    project_path: str | None = None, design_rules_path: str | None = None,
    nets: list[int] | None = None, sample_step_mm: float = 0.1,
    coupling_window_mm: float | None = None,
    assumed_max_skew_mm: float = 1.0, assumed_uncoupled_span_mm: float = 5.0,
    response_profile: LargeResponseProfile = "compact",
    artifact_backed: bool = True,
) -> dict[str, Any]:
    """Review pair length/skew/vias/coupling; full findings stay in an artifact.

    Declare non-KiCad suffix pairs with ``{"nets": [positive, negative],
    "profile": special_routing_profile}``; its skew is judged in time against
    ``skew.timing`` (``assumed_max_skew_mm`` only observes undeclared pairs).
    Malformed declarations fail preflight.
    Compact is the default; use full only for explicit debugging.
    """
    try:
        validate_large_response_options(response_profile, True)
        preflight_differential_pair_declarations(declared_pairs)
        result = evaluate_differential_pairs(
            resolve_board_path(board_path), declared_pairs,
            Path(project_path).expanduser().resolve() if project_path else None,
            Path(design_rules_path).expanduser().resolve() if design_rules_path else None,
            nets, sample_step_mm=sample_step_mm,
            coupling_window_mm=coupling_window_mm,
            assumed_max_skew_mm=assumed_max_skew_mm,
            assumed_uncoupled_span_mm=assumed_uncoupled_span_mm,
        )
        metrics = result["metrics"]
        subject = {"board": str(result.get("board_hash") or "")}
        evidence = (CheckEvidence(check="differential_pairs", status="unavailable",
                                  reason_code="input_missing", subject=subject,
                                  counts={"unknown_pairs": metrics["unknown_pair_count"]})
                    if metrics["unknown_pair_count"] and not metrics["violation_pair_count"] else
                    found("differential_pairs", metrics["violation_pair_count"] > 0, subject,
                          violation_pairs=metrics["violation_pair_count"]))
        response = evaluator_response(resolve_board_path(board_path), result, response_profile,
                                      artifact_backed, kind="pcb-differential-pair-evaluation")
        response["validation"] = validation_summary(PCB_DIFFERENTIAL_PAIRS.report(
            {"differential_pairs": evidence}, subject, None))
        return response
    except Exception as exc:
        return error_response(exc)

__all__ = [
    "compile_pcb_style_profile",
    "evaluate_pcb_acid_angles",
    "evaluate_pcb_differential_pairs",
    "evaluate_pcb_route_quality",
    "explain_pcb_connection_spatial_context",
    "explain_pcb_obstacle",
    "pcb_routing_style_registry",
    "render_pcb_region",
]
