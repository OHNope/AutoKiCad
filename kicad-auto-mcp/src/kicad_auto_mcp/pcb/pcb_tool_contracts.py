"""Shared Python types that define PCB MCP tool input and projection schemas."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field
from typing_extensions import NotRequired, TypedDict


ClearanceSource = Literal["explicit", "project_netclass", "kicad_default"]
ParallelCriterion = Literal["fixed", "stackup_relative"]
GraphSliceProjection = Literal[
    "object_ref", "pad_pose_compact", "footprint_pose_compact",
    "placement_envelope_compact", "zone_ref_compact", "full",
]
ArtifactReadProjection = Literal["value", "field_names"]
#: Whether a differential pair stays coupled end to end, or may fall back to two independent
#: lanes (low-speed CAN/RS-485/LIN-class pairs, user decision 2026-10-14).
PairCoupling = Literal["continuous", "independent_fallback_allowed"]


class InternalSkew(TypedDict):
    ps: Annotated[float, Field(ge=0)]
    note: Annotated[str, Field(min_length=1)]


class SkewTiming(TypedDict):
    """Intra-pair skew budget in time: limit (skew_ps|window_mm, may be must) > edge_rate
    (driver rise_time_ns) > bit_rate (bit_rate_mbps)."""

    basis: Literal["limit", "edge_rate", "bit_rate"]
    skew_ps: NotRequired[Annotated[float, Field(gt=0)]]
    window_mm: NotRequired[Annotated[float, Field(gt=0)]]
    rise_time_ns: NotRequired[Annotated[float, Field(gt=0)]]
    bit_rate_mbps: NotRequired[Annotated[float, Field(gt=0)]]
    internal_skew: InternalSkew
    note: NotRequired[str]


class PairSkew(TypedDict):
    timing: SkewTiming


class SpecialRoutingProfile(TypedDict):
    schema_version: Literal["special_routing_profile.v1", "special_routing_profile.v2"]
    profile_id: str
    kind: Literal["differential_pair", "length_matched", "impedance_controlled",
                  "high_current", "rf", "clock", "sensitive_analog", "reference_board_bundle"]
    evidence_refs: list[dict[str, Any]]
    coupling: NotRequired[Annotated[PairCoupling, Field(
        description="Required for differential_pair: may it fall back to two independent lanes.")]]
    skew: NotRequired[Annotated[PairSkew, Field(
        description="Required for differential_pair and length_matched.")]]
    target_spacing_mm: NotRequired[Annotated[float, Field(
        description="Centre-to-centre pitch (trace width + gap), not the gap.")]]
    spacing_tolerance_mm: NotRequired[float]
    impedance_ohms: NotRequired[float]
    trace_width_mm: NotRequired[Annotated[float, Field(description="Routed trace width.")]]
    minimum_track_width_mm: NotRequired[Annotated[float, Field(
        description="Narrowest allowed width (neckdown floor in escape regions).")]]
    maximum_length_mm: NotRequired[float]
    maximum_vias: NotRequired[int]
    #: Differential-pair escape region: polarity pads may have a pitch different
    #: from the coupled target. ``minimum_track_width_mm`` may equal the normal
    #: width for spacing-only fan-in/fan-out, or be smaller for neckdown.
    escape_radius_mm: NotRequired[float]
    coupled_regions: NotRequired[list[dict[str, Any]]]
    escape_regions: NotRequired[list[dict[str, Any]]]
    pair_nodes: NotRequired[list[dict[str, str] | list[str]]]
    pair_legs: NotRequired[list[list[int]]]
    pair_ends: NotRequired[list[int]]
    topology: NotRequired[dict[str, Any]]
    reference_board: NotRequired[dict[str, Any]]


class DifferentialPairDeclaration(TypedDict):
    """Schema-visible declared-pair payload used by the quality evaluator."""

    nets: Annotated[
        list[str],
        Field(min_length=2, max_length=2,
              description="[positive_net, negative_net] net names"),
    ]
    profile: SpecialRoutingProfile
