"""A match group's skew budget, in time, from how fast its bus actually runs.

A match group exists to align edges at the receiver, so it is judged in picoseconds: copper per
layer at that layer's propagation delay plus via barrels, against the budget its declared
``timing`` gives.  ``Δ`` is a member's delay minus the reference path's.

``timing.basis`` is what is known, best first:

- ``setup_hold``: the driver's launch window and the receiver's setup and hold, all from a
  datasheet or standard.  ``hold - launch_min <= Δ <= T - launch_max - setup``.  Can be ``must``.
- ``limit``: a datasheet or standard states a hard skew limit at this speed (``skew_ps`` or
  ``window_mm``).  Can be ``must``.
- ``clock``: only the frequency is known.  ``|Δ| <= fraction * T``, an estimate: ``should``.
- ``guide_window``: only a design guide's number is known (``window_mm``): ``should``.

The budget covers the difference between two paths on the same launch, as on a write.  A read
across a card's output delay spends the *sum* of clock and data flight, which a length match
cannot help.

A verdict is a range, not a number.  ``uncertainty`` is what the board cannot tell: the copper
delay's own error (checked against a 2D field solve of a JLC 7628 stackup, 0.35 % before mask), the
via barrels, and ``timing.internal_skew`` (delay inside a module or package that this board's
copper does not show).  ``pass`` holds at both ends of the range, ``fail`` at neither, and anything
else is ``undetermined``: a window narrower than what can be measured is not a measurement.

A differential pair's intra-pair skew (``special_routing_profile``'s ``skew.timing``) is judged the
same way, ``Δ`` being one polarity's delay minus the other's along the pair's trunk, ``|Δ|``
against a symmetric budget.  Its basis ladder, best first:

- ``limit``: a standard or datasheet states the intra-pair skew limit (``skew_ps`` or
  ``window_mm``).  Can be ``must``.
- ``edge_rate``: the driver's rise/fall time ``t_r`` (``rise_time_ns``, 10-90 %, the faster edge)
  is known.  Budget ``EDGE_RATE_SKEW_FRACTION * t_r``: ``should``.  First-order linear-edge model:
  while one polarity has started its edge and the other has not, the common mode moves by half
  of what that leg has swung, a pulse of height ``V_swing * skew / (2 t_r)`` (proportional to
  ``V_diff * skew / t_r``), and the differential edge stretches by the skew.  At ``0.1 * t_r``
  that pulse is 5 % of a leg's swing and lasts one edge, about what a pair's own imbalance
  already converts, and the receiver sees the edge at most 10 % slower: neither EMI nor the
  eye notices.
- ``bit_rate``: only the data rate is known (``bit_rate_mbps``).  Budget
  ``BIT_RATE_SKEW_FRACTION * UI``: ``should``.  A driver's edges take at least about a fifth of
  the UI (slew-limited for EMI and ISI; a slow bus such as CAN takes far longer than that at its
  edge but far less than its UI), so the ``edge_rate`` rule at ``t_r = 0.2 UI`` gives ``0.02 UI``;
  the horizontal eye closure it allows is 2 % of the UI, small against any link's jitter budget.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .pcb_board import read_pcb_graph
from .pcb_layer_roles import board_stackup

_C_MM_PER_PS = 0.299792458
#: Solder mask over a microstrip: +2.6 % at 10 um, +4.1 % at 20 um in the field solve.
_MASK_FACTOR = 1.03
#: Delay error when the stackup is declared (Er 4.0-4.6 and mask 10-20 um span about this).
_STACKUP_UNCERTAINTY = 0.04
_ASSUMED_UNCERTAINTY = 0.15
#: With no declared stackup: FR-4 microstrip and stripline.
_ASSUMED_OUTER_PS_PER_MM = 6.0
_ASSUMED_INNER_PS_PER_MM = 7.0
_ASSUMED_BOARD_MM = 1.6
#: A via barrel at the stripline rate; a rough figure, hence its own wide uncertainty.
_VIA_PS_PER_MM = 7.0
VIA_UNCERTAINTY = 0.5
_DEFAULT_WIDTH_MM = 0.2
_DIELECTRICS = {"core", "prepreg"}
#: A pair's skew budget per unit of driver rise time, and per unit interval (see the module doc).
EDGE_RATE_SKEW_FRACTION = 0.1
BIT_RATE_SKEW_FRACTION = 0.02
PAIR_SKEW_BASES = ("limit", "edge_rate", "bit_rate")


def _weighted_er(rows: list[dict[str, Any]]) -> float:
    total = sum(float(row["thickness_mm"]) for row in rows)
    return sum(float(row["thickness_mm"]) * float(row["epsilon_r"]) for row in rows) / total


def _known(rows: list[dict[str, Any]]) -> bool:
    return bool(rows) and all(row.get("thickness_mm") and row.get("epsilon_r") for row in rows)


def _microstrip_er_eff(width: float, height: float, er: float, thickness: float) -> float:
    """Hammerstad-Jensen effective permittivity with their thickness correction."""
    u = width / height
    coth = 1.0 / math.tanh(math.sqrt(6.517 * u))
    du1 = (thickness / (math.pi * height)) * math.log(1.0 + 4.0 * math.e * height / (thickness * coth ** 2))
    dur = 0.5 * (1.0 + 1.0 / math.cosh(math.sqrt(er - 1.0))) * du1

    def bare(v: float) -> float:
        a = (1.0 + math.log((v ** 4 + (v / 52.0) ** 2) / (v ** 4 + 0.432)) / 49.0
             + math.log(1.0 + (v / 18.1) ** 3) / 18.7)
        b = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
        return (er + 1.0) / 2.0 + (er - 1.0) / 2.0 * (1.0 + 10.0 / v) ** (-a * b)

    def impedance(v: float) -> float:
        f = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / v) ** 0.7528))
        return 60.0 * math.log(f / v + math.sqrt(1.0 + (2.0 / v) ** 2))

    u1, ur = u + du1, u + dur
    return bare(ur) * (impedance(u1) / impedance(ur)) ** 2


class LayerDelays:
    """Propagation delay per copper layer and width, from the board's declared stackup
    (``board_stackup``).  A layer whose dielectric is not declared uses FR-4 figures, and the
    whole model then carries the wider uncertainty."""

    def __init__(self, stackup: dict[str, Any], copper_layers: Iterable[str]) -> None:
        self.copper = [str(layer) for layer in copper_layers]
        self.rows = list(stackup.get("layers") or [])
        self.board_mm = float(stackup.get("board_thickness_mm") or _ASSUMED_BOARD_MM)
        self._index = {row["name"]: index for index, row in enumerate(self.rows)
                       if row["kind"] == "copper"}
        self.declared = bool(self.copper) and all(self._layer_known(name) for name in self.copper)
        self.copper_uncertainty = _STACKUP_UNCERTAINTY if self.declared else _ASSUMED_UNCERTAINTY

    def _dielectrics(self, layer: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The dielectric rows between ``layer`` and the copper above it, and below it."""
        index, sides = self._index[layer], ([], [])
        for side, walk in ((sides[0], self.rows[index - 1::-1] if index else []),
                           (sides[1], self.rows[index + 1:])):
            for row in walk:
                if row["kind"] == "copper":
                    break
                if row["kind"] in _DIELECTRICS:
                    side.append(row)
        return sides

    def _layer_known(self, layer: str) -> bool:
        if layer not in self._index:
            return False
        above, below = self._dielectrics(layer)
        return _known(above) or _known(below)

    def _outer(self, layer: str | None) -> bool:
        return layer is None or not self.copper or layer in (self.copper[0], self.copper[-1])

    def per_mm(self, layer: str | None, width_mm: float | None = None) -> float:
        """ps per mm of track on ``layer`` (``None``: the top layer, for a part's own body)."""
        name = self.copper[0] if layer is None and self.copper else layer
        if not name or not self._layer_known(name):
            return _ASSUMED_OUTER_PS_PER_MM if self._outer(name) else _ASSUMED_INNER_PS_PER_MM
        above, below = self._dielectrics(name)
        if self._outer(name):
            rows = below if _known(below) else above
            copper = self.rows[self._index[name]]
            er_eff = _microstrip_er_eff(float(width_mm or _DEFAULT_WIDTH_MM),
                                        sum(float(row["thickness_mm"]) for row in rows),
                                        _weighted_er(rows),
                                        float(copper.get("thickness_mm") or 0.035))
            masked = any("mask" in row["kind"] and row.get("thickness_mm") for row in self.rows)
            return math.sqrt(er_eff) / _C_MM_PER_PS * (_MASK_FACTOR if masked else 1.0)
        return math.sqrt(_weighted_er([row for row in above + below if row.get("epsilon_r")])) / _C_MM_PER_PS

    @property
    def nominal_per_mm(self) -> float:
        return self.per_mm(None)

    def via_ps(self, a: str, b: str) -> float:
        """A via barrel between two copper layers."""
        if a in self._index and b in self._index:
            low, high = sorted((self._index[a], self._index[b]))
            span = sum(float(row.get("thickness_mm") or 0.0) for row in self.rows[low:high + 1])
        else:
            span = self.board_mm
        return span * _VIA_PS_PER_MM


def board_delays(board: Path) -> LayerDelays:
    """The delays of a board file's own stackup and copper layers."""
    return LayerDelays(board_stackup(board), read_pcb_graph(board)["board"]["copper_layers"])


def path_delay(delays: LayerDelays, runs: Iterable[tuple[str | None, float | None, float]],
               via_spans: Iterable[tuple[str, str]]) -> tuple[float, float]:
    """``(copper ps, via ps)`` of a measured path's ``(layer, width, length)`` runs."""
    return (sum(length * delays.per_mm(layer, width) for layer, width, length in runs),
            sum(delays.via_ps(a, b) for a, b in via_spans))


@dataclass(frozen=True)
class SkewBudget:
    basis: str
    #: The highest level this basis can carry; evidence still has to resolve for ``must``.
    level: str
    lo_ps: float
    hi_ps: float
    internal_ps: float


def skew_budget(timing: dict[str, Any], delays: LayerDelays, estimated_fraction: float) -> SkewBudget:
    """The budget of a declared ``timing`` (see the module doc)."""
    basis = str(timing["basis"])
    internal = float(timing["internal_skew"]["ps"])
    if basis == "setup_hold":
        period_ns = 1e3 / float(timing["clock_mhz"])
        return SkewBudget(basis, "must",
                          (float(timing["hold_ns"]) - float(timing["launch_min_ns"])) * 1e3,
                          (period_ns - float(timing["launch_max_ns"]) - float(timing["setup_ns"])) * 1e3,
                          internal)
    if basis == "clock":
        half = estimated_fraction * 1e6 / float(timing["clock_mhz"])
        return SkewBudget(basis, "should", -half, half, internal)
    if basis == "edge_rate":
        half = EDGE_RATE_SKEW_FRACTION * float(timing["rise_time_ns"]) * 1e3
        return SkewBudget(basis, "should", -half, half, internal)
    if basis == "bit_rate":
        half = BIT_RATE_SKEW_FRACTION * 1e6 / float(timing["bit_rate_mbps"])
        return SkewBudget(basis, "should", -half, half, internal)
    half = (float(timing["skew_ps"]) if "skew_ps" in timing
            else float(timing["window_mm"]) * delays.nominal_per_mm)
    return SkewBudget(basis, "must" if basis == "limit" else "should", -half, half, internal)


def skew_uncertainty(delays: LayerDelays, budget: SkewBudget, copper_delta_ps: float,
                     via_delta_ps: float) -> float:
    """How far a measured skew can be from the true one."""
    return (delays.copper_uncertainty * abs(copper_delta_ps)
            + VIA_UNCERTAINTY * abs(via_delta_ps) + budget.internal_ps)


def judge(budget: SkewBudget, delta_ps: float, uncertainty_ps: float) -> str:
    """``pass`` at both ends of the range, ``fail`` at neither, else ``undetermined``."""
    low, high = delta_ps - uncertainty_ps, delta_ps + uncertainty_ps
    if budget.lo_ps > budget.hi_ps or high < budget.lo_ps or low > budget.hi_ps:
        return "fail"
    return "pass" if low >= budget.lo_ps and high <= budget.hi_ps else "undetermined"


def planning_margin(delays: LayerDelays, budget: SkewBudget, via_delta_ps: float) -> float:
    """The uncertainty a member has once it lands inside the budget."""
    return skew_uncertainty(delays, budget, max(abs(budget.lo_ps), abs(budget.hi_ps)), via_delta_ps)


def required_additions(budget: SkewBudget, reference: str,
                       members: dict[str, tuple[float, float]]) -> dict[str, float] | None:
    """The least delay to add so every member passes: ``{id: ps}`` over ``{id: (delay, margin)}``.

    Delay is only ever added: a member above the budget lifts the reference, and only by what it
    needs.  ``None`` when some member's margin leaves it no window, so no tuning can prove it.
    """
    bounds = {key: (budget.lo_ps + margin, budget.hi_ps - margin)
              for key, (_, margin) in members.items() if key != reference}
    if any(low > high for low, high in bounds.values()):
        return None
    base = members[reference][0]
    lift = max([0.0] + [members[key][0] - base - high for key, (_, high) in bounds.items()])
    added = {key: max(0.0, low - (members[key][0] - base - lift)) for key, (low, _) in bounds.items()}
    added[reference] = lift
    return added


def pair_skew_timing(profile: dict[str, Any]) -> dict[str, Any]:
    """A differential pair profile's ``skew.timing``, checked: the fixed ``max_skew_mm`` was
    replaced by it and is refused, as is a basis a pair cannot use."""
    if "max_skew_mm" in profile:
        raise ValueError("special_routing_profile max_skew_mm was removed: declare skew.timing "
                         "(basis limit | edge_rate | bit_rate, internal_skew) instead")
    skew = profile.get("skew")
    timing = skew.get("timing") if isinstance(skew, dict) else None
    if not isinstance(timing, dict):
        raise ValueError("a differential pair profile requires skew.timing")
    basis = timing.get("basis")
    required = {"limit": None, "edge_rate": "rise_time_ns", "bit_rate": "bit_rate_mbps"}
    if basis not in required:
        raise ValueError(f"skew.timing.basis must be one of {', '.join(PAIR_SKEW_BASES)}")
    if basis == "limit":
        if ("skew_ps" in timing) == ("window_mm" in timing):
            raise ValueError("skew.timing basis limit takes exactly one of skew_ps, window_mm")
        field = "skew_ps" if "skew_ps" in timing else "window_mm"
    else:
        field = str(required[basis])
    value = timing.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ValueError(f"skew.timing basis {basis} requires {field} > 0")
    internal = timing.get("internal_skew")
    if not isinstance(internal, dict) or not isinstance(internal.get("ps"), (int, float)) \
            or internal["ps"] < 0 or not str(internal.get("note") or "").strip():
        raise ValueError("skew.timing requires internal_skew {ps >= 0, note}")
    return timing


def pair_skew_budget(profile: dict[str, Any], delays: LayerDelays) -> SkewBudget:
    return skew_budget(pair_skew_timing(profile), delays, 0.0)


def skew_limit_mm(budget: SkewBudget, delays: LayerDelays) -> float:
    """The length mismatch a router may leave and still land inside ``budget`` once measured:
    the budget less its planning margin, on the slowest copper layer."""
    half = min(abs(budget.lo_ps), abs(budget.hi_ps))
    slowest = max([delays.per_mm(layer) for layer in delays.copper] or [delays.nominal_per_mm])
    return max(0.0, (half - planning_margin(delays, budget, 0.0)) / slowest)


def pair_review_budget(profile: dict[str, Any], delays: LayerDelays) -> dict[str, Any]:
    """What the review evaluator needs to judge a pair's measured trunk against its budget:
    the budget, ps per mm on each copper layer at the pair's width, a through via's delay and
    the model's uncertainties.  The delay model stays here; the evaluator only applies it."""
    budget = pair_skew_budget(profile, delays)
    width = profile.get("trace_width_mm")
    return {"basis": budget.basis, "level": budget.level,
            "budget_ps": [round(budget.lo_ps, 3), round(budget.hi_ps, 3)],
            "internal_skew_ps": budget.internal_ps,
            "ps_per_mm": {layer: delays.per_mm(layer, width) for layer in delays.copper},
            "via_ps": delays.via_ps(delays.copper[0], delays.copper[-1]) if delays.copper
            else delays.board_mm * _VIA_PS_PER_MM,
            "copper_uncertainty": delays.copper_uncertainty,
            "via_uncertainty": VIA_UNCERTAINTY}
