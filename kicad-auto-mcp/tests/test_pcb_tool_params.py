"""Search knobs the routing engine cannot run on are refused by the tool schema."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from kicad_auto_mcp.pcb.pcb_tool_params import (GlobalSearch, NegotiatedSearch, RouteSearch,
                                                SpecialSearch)


@pytest.mark.parametrize("model, knobs", [
    (SpecialSearch, {"grid_mm": 0}),
    (RouteSearch, {"grid_mm": 0}),
    (NegotiatedSearch, {"max_expansions_per_connection": 0}),
    (GlobalSearch, {"coarse_grid_mm": -1}),
])
def test_a_zero_grid_or_budget_is_refused(model: type, knobs: dict) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(knobs)


def test_a_zero_coarse_grid_still_asks_for_the_derived_pitch() -> None:
    assert GlobalSearch.model_validate({"coarse_grid_mm": 0}).coarse_grid_mm == 0
