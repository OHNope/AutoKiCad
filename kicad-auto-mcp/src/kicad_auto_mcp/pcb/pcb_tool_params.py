"""Structured arguments shared by the PCB plan tools.

A plan tool keeps the arguments a caller normally sets flat and moves rarely tuned solver knobs
into one nested argument per concern, so FastMCP emits a nested object schema with per-field
descriptions instead of a forty-parameter flat list.  Every model is closed: a misspelled knob
fails validation instead of silently taking its default.  Leaf names match the solver keyword
they feed, so error messages that name a knob still name a real field.

MCP calls arrive as validated model instances; in-process callers may pass a plain dict.
:func:`model_arg` normalizes both (and ``None``) to a model instance.
"""

from __future__ import annotations

from typing import TypeVar

from pydantic import ConfigDict, Field

from ..core.models import ContractModel
from .pcb_displacement import (
    DEFAULT_CONGESTION_GRID_MM,
    DEFAULT_CONGESTION_RADIUS_MM,
    DEFAULT_GRID_MM,
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MAX_ROUNDS,
    DEFAULT_MIN_IMPROVEMENT_MM,
    DEFAULT_TRUST_REGION_MM,
)

_Model = TypeVar("_Model", bound=ContractModel)


def _drop_titles(schema: dict, _model: type) -> None:
    """Drop pydantic's generated titles ("Grid Mm"): pure per-session context weight."""
    schema.pop("title", None)
    for field in schema.get("properties", {}).values():
        field.pop("title", None)


class _Params(ContractModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=_drop_titles)


def model_arg(model_type: type[_Model], value: _Model | dict | None) -> _Model:
    """``value`` as a validated ``model_type`` instance; ``None`` means all defaults."""
    if value is None:
        return model_type()
    if isinstance(value, model_type):
        return value
    return model_type.model_validate(value)


class PadDistanceSearch(_Params):
    """Candidate search and stop rule of the pad-distance pass; omit for defaults."""

    grid_mm: float = DEFAULT_GRID_MM
    trust_region_mm: float = DEFAULT_TRUST_REGION_MM
    max_candidates_per_footprint: int = DEFAULT_MAX_CANDIDATES
    max_rounds: int = DEFAULT_MAX_ROUNDS
    min_improvement_mm: float = DEFAULT_MIN_IMPROVEMENT_MM
    congestion_grid_mm: float = Field(
        DEFAULT_CONGESTION_GRID_MM, description="Tie-break occupancy grid.")
    congestion_radius_mm: float = DEFAULT_CONGESTION_RADIUS_MM


class StitchPattern(_Params):
    """Priority passes and keepout sources of the stitching scatter; omit for defaults."""

    edge_ring_enabled: bool = True
    edge_ring_margin_mm: float = 1.0
    include_board_keepout_objects: bool = Field(
        True, description="Honour forbid.vias/copperpour keepout objects.")


class LayoutSearch(_Params):
    """Deterministic layout search knobs; omit for defaults."""

    grid_mm: float = 0.5
    seed: int = 0
    force_iterations: int = 30
    anneal_iterations: int | None = Field(None, description="null = solver default (300).")


__all__ = [
    "LayoutSearch",
    "PadDistanceSearch",
    "StitchPattern",
    "model_arg",
]
