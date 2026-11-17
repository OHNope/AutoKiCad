"""Resolve PCB routing scope, rules and quality declarations."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from .pcb_board import read_pcb_graph
from .pcb_layer_roles import classify_pcb_net_rows, plane_net_role
from .pcb_net_selection import (
    resolve_bus_groups,
    resolve_net_pad_groups,
    resolve_net_references,
    resolve_route_order,
)
from .pcb_pad_aliases import resolve_pad_refs
from .pcb_design_rules import _netclass_name_for_net, read_netclasses
from .pcb_routing_gates import default_route_order
from .pcb_routing_roles import resolve_routing_roles
from .pcb_semantic_inputs import board_semantic_documents, semantic_power_tree
from ..sch.power_tree import SOURCE_ROLES as POWER_SOURCE_ROLES
from .pcb_tool_contracts import DifferentialPairDeclaration
from .pcb_pair_routing import require_pair_coupling
from .pcb_timing_budget import pair_skew_timing
from .pcb_routing_engine import TIMEOUT_ENV, TIME_BUDGET_TRANSPORT_MARGIN_MS, max_time_budget_ms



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
        require_pair_coupling(profile, f"declared_pairs[{index}].profile")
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


def resolve_groups(board: Path, net_pad_groups: list[list[str]] | None,
                    nets: list[str] | None) -> list[list[str]]:
    """Take routed nets as pad groups or as net names, never as both and never as neither.

    The server already has the board loaded, so making the caller read it, group pads by net and
    emit uuids is work it can do itself -- and work a caller doing it by hand can get wrong.  A
    group entry may be a ``pad:<uuid>`` object id or a ``reference.number`` alias such as
    ``U1.3``; aliases are resolved in one graph read against the same board.
    """
    if (net_pad_groups is None or not net_pad_groups) and not nets:
        raise ValueError("give either net_pad_groups (pad ids or U1.3 aliases) or nets (net names)")
    if net_pad_groups and nets:
        raise ValueError("give either net_pad_groups or nets, not both")
    if nets:
        return resolve_net_pad_groups(board, list(nets))
    # Every pad id is validated against the board, even canonical ``pad:<uuid>``
    # values: a stale id must fail closed here as ``no_such_pad`` (distinct from
    # a geometry seal) instead of reaching the router as an opaque "unknown pad"
    # provider error.
    graph = read_pcb_graph(board)
    return [resolve_pad_refs(graph, list(group)) for group in (net_pad_groups or [])]


class TimeBudgetExceedsTransportTimeout(KicadAutoError, ValueError):
    """A ``time_budget_ms`` the transport would kill before the solve could finish."""

    def __init__(self, message: str) -> None:
        super().__init__("time_budget_exceeds_transport_timeout", message)


def require_time_budget_within_transport(time_budget_ms: int | None) -> None:
    """Refuse a budget the transport would time out on, naming the env var that raises it."""
    ceiling = max_time_budget_ms()
    if time_budget_ms is not None and int(time_budget_ms) > ceiling:
        raise TimeBudgetExceedsTransportTimeout(
            f"time_budget_ms={time_budget_ms} exceeds the transport ceiling {ceiling} ms "
            f"(transport timeout minus {TIME_BUDGET_TRANSPORT_MARGIN_MS} ms); lower it or raise "
            f"{TIMEOUT_ENV} (seconds) on the MCP server")


def group_net_codes(graph: dict[str, Any], groups: list[list[str]]) -> list[int]:
    """The net code each pad group belongs to, in group order.

    A group is a list of pad object ids that share a net, so the first resolvable pad
    decides the group's code.  A group whose pads carry no net (or none the graph knows)
    contributes nothing -- it cannot be ordered against the others.
    """
    net_by_pad = {str(pad.get("object_id") or ""): int(pad.get("net") or 0)
                  for pad in graph.get("objects", {}).get("pads", []) or []}
    codes: list[int] = []
    for group in groups:
        code = next((net_by_pad.get(str(pad_id), 0) for pad_id in group
                     if net_by_pad.get(str(pad_id), 0) > 0), 0)
        if code > 0 and code not in codes:
            codes.append(code)
    return codes


def routing_scope_audit(graph: dict[str, Any], selected_codes: set[int]) -> dict[str, Any]:
    """Make a plan's selected/deferred routing scope explicit.

    The ordinary router intentionally accepts caller-selected pad groups only.  That is a
    useful safety boundary, but before this audit the response did not say which board nets
    were consequently left for the plane/power or special-routing stages.  A caller could
    therefore mistake a successful partial solve for a complete board route.  Classification
    is shared with :func:`classify_pcb_nets`; this helper only adds the stage contract and never
    guesses how a power tree or a differential-pair profile should be implemented.
    """
    rows, _ = classify_pcb_net_rows(graph)
    # A one-pad or net-0 entry is not a routable connection.  Keeping it out of the scope
    # receipt prevents ordinary board metadata (unconnected pins and the empty net) from
    # drowning the actionable plane/special/signal handoff list.
    pad_counts: dict[int, int] = {}
    for pad in graph.get("objects", {}).get("pads", []) or []:
        code = int(pad.get("net", 0) or 0)
        if code > 0:
            pad_counts[code] = pad_counts.get(code, 0) + 1
    rows = [row for row in rows if int(row["code"]) > 0 and pad_counts.get(int(row["code"]), 0) >= 2]
    selected = set(selected_codes)
    selected_rows = [row for row in rows if int(row["code"]) in selected]
    deferred_rows: list[dict[str, Any]] = []
    selected_non_ordinary: list[dict[str, Any]] = []
    deferred_reason = {
        "plane": "requires_plane_or_power_implementation",
        "differential_pair": "requires_declared_special_route",
        "signal": "not_selected",
    }
    for row in rows:
        classification = str(row["classification"])
        if int(row["code"]) in selected:
            if classification != "signal":
                selected_non_ordinary.append({
                    "code": row["code"],
                    "net_name": row["net_name"],
                    "classification": classification,
                    "reason": deferred_reason[classification],
                    **({"plane_mode": row["plane_mode"]} if "plane_mode" in row else {}),
                })
            continue
        deferred_rows.append({
            "code": row["code"],
            "net_name": row["net_name"],
            "classification": classification,
            "reason": deferred_reason[classification],
            **({"plane_mode": row["plane_mode"]} if "plane_mode" in row else {}),
        })

    def _counts(items: list[dict[str, Any]]) -> dict[str, int]:
        counts = {"plane": 0, "differential_pair": 0, "signal": 0}
        for item in items:
            classification = str(item.get("classification") or "signal")
            if classification in counts:
                counts[classification] += 1
        return counts

    return {
        "schema_version": "pcb_routing_scope.v1",
        "board_net_count": len(rows),
        "selected_net_count": len(selected_rows),
        "deferred_net_count": len(deferred_rows),
        "selected_class_counts": _counts(selected_rows),
        "deferred_class_counts": _counts(deferred_rows),
        "selected_non_ordinary_nets": selected_non_ordinary,
        "deferred_nets": deferred_rows,
        "completion_note": (
            "ordinary route success covers selected nets only; deferred plane and special nets "
            "require their corresponding implementation stage and a final connectivity gate"
        ),
    }


def _with_contiguous_buses(order: list[int], selected: list[int],
                           blocks: list[list[int]]) -> list[int]:
    """The full order the engine routes in, with each bus block pulled together.

    The engine routes the named nets first and the rest in request order, so that is the
    base.  Each block then moves up to where its first member falls, its members keeping
    their relative order; every other net keeps its place.
    """
    base = order + [code for code in selected if code not in order]
    block_of = {code: block for block in blocks for code in block}
    out: list[int] = []
    for code in base:
        if code in out:
            continue
        block = block_of.get(code)
        out.extend([member for member in base if member in block] if block else [code])
    return out


def resolve_negotiated_route_order(board: Path, graph: dict[str, Any],
                                    groups: list[list[str]],
                                    route_order: list[str] | None,
                                    policy: str,
                                    bus_groups: list[list[str]] | None = None,
                                    pairs: list[list[int]] | None = None) -> dict[str, Any]:
    """Decide the net order a negotiated solve starts from, and say how it was decided.

    An explicit ``route_order`` always wins.  Otherwise ``policy="auto"`` derives one from
    the board (:func:`default_route_order`) so the caller does not have to hand-apply
    "long multi-footprint nets first" and "the channel-critical net claims the contested
    layer first" from memory; ``policy="planner"`` passes nothing and the engine routes in
    request order.  ``bus_groups`` then makes each declared bus contiguous in whichever
    order was chosen (:func:`_with_contiguous_buses`).  ``pairs`` (each pair's two net
    codes) are ordered with the nets as units; ``role_findings`` carries any conflict between
    the user's netclass role map and a signal_path class.
    """
    selected = group_net_codes(graph, groups)
    resolved_bus_groups = (resolve_bus_groups(board, bus_groups, set(selected))
                           if bus_groups is not None else [])
    if route_order:
        resolved_order = resolve_route_order(board, route_order)
        # A caller may leave an unrelated net out of route_order, but may not partially
        # mention or interleave a declared bus: that would make the block promise ambiguous.
        for block in resolved_bus_groups:
            positions = [resolved_order.index(code) for code in block if code in resolved_order]
            if positions and len(positions) != len(block):
                raise ValueError("route_order must include every member of a declared bus group")
            if positions and positions != list(range(min(positions), max(positions) + 1)):
                raise ValueError("route_order must keep each declared bus group contiguous")
        result = {"route_order": resolved_order, "source": "explicit"}
    elif policy == "planner":
        result = {"route_order": [], "source": "planner",
                  "note": "the routing engine routes in request order"}
    elif policy == "auto":
        roles = resolve_routing_roles(board, graph)
        result = default_route_order(graph, selected, roles, pairs)
        if roles["findings"]:
            result["role_findings"] = roles["findings"]
    else:
        raise ValueError('route_order_policy must be "auto" or "planner"')
    if bus_groups is not None:
        result["route_order"] = _with_contiguous_buses(
            result["route_order"], selected, resolved_bus_groups)
        result["route_order_groups"] = resolved_bus_groups
    return result


def pilot_verdict(plan: dict[str, Any]) -> str:
    """``viable``/``rejected`` for a pilot solve, read from the solve, never asserted.

    A pilot is viable when it converged: it succeeded and did not stop on the time budget.
    Anything else -- a failure, or a success that only stopped because the clock ran out --
    is a rejected parameter set, which is the most reusable thing a pilot produces.
    """
    if not isinstance(plan, dict):
        return "rejected"
    stop = str((plan.get("metrics") or {}).get("negotiation_stop_reason") or "")
    return "viable" if plan.get("success") and stop != "time_budget_exhausted" else "rejected"


def require_sized_power_rails(graph: dict[str, Any], groups: list[list[str]],
                               rules: dict[str, Any],
                               caller_widths: dict[str, float] | None) -> None:
    """Refuse to route a power rail at the ordinary signal width.

    A selected non-ground rail (a ``power_out`` pin or a rail name) must resolve to a
    netclass other than the project Default -- the one ``apply_pcb_power_distribution_rules``
    writes from a current budget -- or carry an explicit ``net_track_widths_mm`` entry.
    Without this, an unbudgeted ``/1V8_DOVDD`` routed at 0.2 mm like any signal.
    """
    codes = set(group_net_codes(graph, groups))
    if not codes:
        return
    rows, _ = classify_pcb_net_rows(graph, codes)
    project = Path(rules["project_path"]) if rules.get("project_path") else None
    netclasses = read_netclasses(project)
    if netclasses.get("status") != "read":
        # No project rules at all: the response already reports KiCad-default provenance.
        return
    # Caller keys are codes, names or globs, as the router resolves them.
    explicit = {str(code) for found in resolve_net_references(graph, list(caller_widths or {})).values()
                for code in found}
    unsized = sorted(
        str(row["net_name"]) for row in rows
        if row["classification"] == "plane"
        and plane_net_role(str(row["net_name"])) != "ground_plane"
        and str(row["code"]) not in explicit
        and _netclass_name_for_net(str(row["net_name"]), netclasses) in {None, "Default"}
    )
    if unsized:
        raise ValueError(
            "needs_power_budget: power rails " + ", ".join(unsized) + " have no calculated "
            "power netclass; run plan_pcb_power_distribution + apply_pcb_power_distribution_rules "
            "from a current budget, or pass their widths in net_track_widths_mm"
        )


def resolve_high_speed_keepout(graph: dict[str, Any], nets: list[str] | None,
                               distance_mm: float | None,
                               exempt_nets: list[str] | None = None,
                               ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """``(sidecar request, response report)`` for a high-speed via keepout, or ``(None, None)``.

    ``nets`` / ``exempt_nets`` take names, codes or globs (``/CSI_*``); an unmatched protected
    net fails closed.  The default distance is 3x the widest existing track of those nets
    (0.2 mm when unrouted), as ``fanout_pcb_workspace_plane_vias`` uses.  ``exempt_nets``
    defaults to ``["GND"]`` (ignored when the board has no such net).
    """
    if not nets:
        return None, None
    if distance_mm is not None and not (float(distance_mm) > 0 and math.isfinite(float(distance_mm))):
        raise ValueError("high_speed_keepout_mm must be a positive number")

    codes = sorted({code for found in resolve_net_references(graph, nets).values()
                    for code in found})
    if exempt_nets is None:
        board_names = {pad.get("net_name") for pad in (graph.get("objects") or {}).get("pads") or []}
        exempt_nets = [name for name in ["GND"] if name in board_names]
    exempt = sorted({code for found in (resolve_net_references(graph, exempt_nets).values()
                                        if exempt_nets else []) for code in found} - set(codes))
    objects = graph.get("objects") or {}
    widths = [float(item.get("width_mm") or 0.0)
              for item in (objects.get("tracks") or []) + (objects.get("arcs") or [])
              if item.get("net") in codes]
    distance = float(distance_mm) if distance_mm is not None else 3.0 * (max(widths) if widths else 0.2)
    names = {pad.get("net"): pad.get("net_name") for pad in objects.get("pads") or []}
    request = {"net_codes": codes, "distance_mm": distance, "exempt_net_codes": exempt}
    report = {"nets": [names.get(code, str(code)) for code in codes],
              "distance_mm": round(distance, 4),
              "distance_source": "explicit" if distance_mm is not None else "3x_widest_track",
              "exempt_nets": [names.get(code, str(code)) for code in exempt],
              "scope": "vias of other nets placed by this call"}
    return request, report


def with_design_rules(response: dict[str, Any], rules: dict[str, Any]) -> dict[str, Any]:
    """Attach the resolved-dimension provenance to a routing response.

    Every profile carries it, including ``compact``: it is four numbers and four source
    labels, and it is the only thing in the response that says the router did not use the
    parameters the caller thinks it passed.  When the call resolved per-net widths (auto
    netclass or caller-explicit), the ``net_track_widths`` audit rides alongside.
    """
    if not isinstance(response, dict):
        return response
    design_rules = {
        "values": rules["values"], "sources": rules["sources"],
        "netclass": rules["netclass_name"], "project_path": rules["project_path"],
        "netclass_status": rules["netclass_status"],
    }
    per_net = rules.get("net_track_widths")
    if isinstance(per_net, dict):
        design_rules["net_track_widths"] = {
            "source": per_net.get("source"),
            "resolved_net_count": per_net.get("resolved_net_count", 0),
            "cache": per_net.get("cache"),
            "sample": per_net.get("sample") or {},
        }
    clearances = rules.get("net_clearances")
    if isinstance(clearances, dict):
        design_rules["net_clearances"] = {
            key: clearances.get(key) for key in
            ("source", "resolved_net_count", "caller_tightened_count", "sample")
        }
    if rules.get("local_clearance_rules"):
        design_rules["local_clearance_rules"] = rules["local_clearance_rules"]
    if rules.get("fine_via"):
        design_rules["fine_via"] = rules["fine_via"]
    response["design_rules"] = design_rules
    return response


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


def with_guidance_usable(plan: dict[str, Any]) -> dict[str, Any]:
    """State whether a coarse plan's corridors are consumable, separately from ``success``.

    The coarse planner sets ``success`` from "did negotiation reach zero overflow", so a
    ``congested`` plan reports failure while still returning complete corridors, a route order
    and overflow feedback -- exactly what placement scoring reads.  Without an
    explicit signal a caller has to know that convention to avoid discarding a usable plan.
    """
    if not isinstance(plan, dict) or plan.get("success") is None:
        return plan
    usable = bool(plan.get("success")) or (
        bool(plan.get("nets")) and bool(plan.get("detailed_route_order")))
    return {**plan, "guidance_usable": usable}


#: KiCad pin electrical types that draw logic-level current from a rail they sit on.
_LOGIC_PIN_TYPES = frozenset({"input", "output", "bidirectional", "tri_state",
                              "open_collector", "open_emitter"})


def _power_tree_topology_options(graph: dict[str, Any], groups: list[list[str]],
                                 strategy: str, source_pad_ids: list[str] | None,
                                 net_track_widths_mm: dict[str, float] | None,
                                 signal_width_mm: float) -> dict[str, Any] | None:
    """``topology_options`` for a source-rooted power tree: known low-current sinks branch thin.

    A rail pad on a logic pin is a ``logic`` sink; a two-pad resistor whose other pad is on a
    signal net is a ``pull_up``.  Every other pad stays unknown, so its subtree keeps the
    trunk (the net's own netclass width).  Branches use the ordinary signal width.  ``None``
    when the strategy is not ``source_rooted_tree``, no rail is wider than a signal, or no
    sink is known.
    """
    if strategy != "source_rooted_tree":
        return None
    pads = graph.get("objects", {}).get("pads", []) or []
    by_id = {str(pad.get("object_id") or ""): pad for pad in pads}
    by_footprint: dict[str, list[dict[str, Any]]] = {}
    for pad in pads:
        by_footprint.setdefault(str(pad.get("footprint_id") or ""), []).append(pad)
    codes = group_net_codes(graph, groups)
    if not any(float((net_track_widths_mm or {}).get(str(code)) or 0.0) > signal_width_mm + 1e-9
               for code in codes):
        return None
    signal_nets = {int(row["code"]) for row in classify_pcb_net_rows(graph)[0]
                   if row["classification"] != "plane"}
    roots = set(source_pad_ids or [])
    sinks: dict[str, dict[str, str]] = {}
    for pad_id in (pad for group in groups if roots.intersection(group) for pad in group):
        pad = by_id.get(pad_id)
        if pad is None or pad_id in roots:
            continue
        if pad.get("pin_type") in _LOGIC_PIN_TYPES:
            sinks[pad_id] = {"sink_class": "logic"}
            continue
        siblings = by_footprint.get(str(pad.get("footprint_id") or ""), [])
        if str(pad.get("reference") or "").startswith("R") and len(siblings) == 2:
            other = next(item for item in siblings if item is not pad)
            if int(other.get("net") or 0) in signal_nets:
                sinks[pad_id] = {"sink_class": "pull_up"}
    if not sinks:
        return None
    return {"branch_width_mm": signal_width_mm, "sinks": sinks}


def settle_topology_resolution(resolution: dict[str, Any], plan: Any,
                                options: dict[str, Any] | None,
                                graph: dict[str, Any] | None = None) -> dict[str, Any]:
    """Report what the router ran, not only what was requested."""
    settled = dict(resolution)
    if not isinstance(plan, dict):
        return settled
    ran = plan.get("topology_kind")
    if isinstance(ran, str):
        settled["ran"] = ran
    names = {int(pad.get("net") or 0): str(pad.get("net_name") or "")
             for pad in (graph or {}).get("objects", {}).get("pads", []) or []}
    per_net = {names.get(int(route.get("net") or 0)) or str(route.get("net")): route["topology_kind"]
               for route in plan.get("routes") or []
               if isinstance(route, dict) and isinstance(route.get("topology_kind"), str)}
    if per_net:
        settled["ran_by_net"] = per_net
    metrics = plan.get("metrics") if isinstance(plan.get("metrics"), dict) else {}
    if metrics.get("copper_mode"):
        settled["copper_mode"] = metrics["copper_mode"]
    if int(metrics.get("preserved_connection_count") or 0) > 0:
        settled["note"] = ("nets with existing copper routed only their missing connections "
                           "(incremental); their trees attach to that copper")
    if options:
        settled["branch_width_mm"] = options.get("branch_width_mm")
        settled["known_sink_count"] = len(options.get("sinks") or {})
    for key in ("tree_attach_count", "branch_edge_count"):
        if metrics.get(key) is not None:
            settled[key] = metrics[key]
    return settled


class PlaneNetUseFanout(KicadAutoError, ValueError):
    """A plane-connected net handed to a pad-to-pad router."""

    def __init__(self, message: str) -> None:
        super().__init__("plane_net_use_fanout", message)


def refuse_plane_connected_nets(graph: dict[str, Any], groups: list[list[str]]) -> None:
    """Refuse pad-to-pad routing of a net that owns a pour on a plane-role layer.

    Such a net is connected by the plane: its pads need one short via each
    (``fanout_pcb_workspace_plane_vias``), and pad-to-pad tracks only weave the rail between
    other pads and take the escape room signals need.
    """
    codes = set(group_net_codes(graph, groups))
    if not codes:
        return
    rows, _ = classify_pcb_net_rows(graph, codes)
    offenders = [row for row in rows if row.get("plane_mode") == "plane_connected"]
    if offenders:
        named = ", ".join(f"{row['net_name']} ({'/'.join(row['plane_layers'])})"
                          for row in offenders)
        raise PlaneNetUseFanout(
            f"plane_net_use_fanout: {named} is poured on a plane layer; connect its pads with "
            "fanout_pcb_workspace_plane_vias instead of pad-to-pad routing")


class TopologySourceError(KicadAutoError, ValueError):
    """A ``source_pad_ids`` / ``source_rooted_tree`` request that names no usable root."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(error_code, message)


def _pad_alias(pad: dict[str, Any] | None) -> str:
    pad = pad or {}
    return f"{pad.get('reference') or '?'}.{pad.get('number') or '?'}"


def _power_tree_source_pads(board: Path, graph: dict[str, Any]) -> dict[str, str]:
    """``{rail net name: pad id}`` from the workspace's semantic ``power_tree``.

    A rail whose ``source_pins`` name exactly one driver (``power_out``, ``external_supply`` or
    ``user_confirmed_source``) is rooted at that pad -- the only way a connector-fed rail, which
    has no ``power_out`` pin, gets a known source.  Outside a generation workspace, or without a
    readable power tree, there are none: this is routing intent, never a precondition.
    """
    tree = semantic_power_tree(board_semantic_documents(board))
    if tree is None:
        return {}
    pad_ids = {(str(pad.get("reference") or ""), str(pad.get("number") or "")):
               str(pad.get("object_id") or "")
               for pad in graph.get("objects", {}).get("pads", []) or []}
    sources: dict[str, str] = {}
    for rail in tree.get("rails") or []:
        if not isinstance(rail, dict):
            continue
        drivers = [pin for pin in rail.get("source_pins") or []
                   if isinstance(pin, dict) and pin.get("role") in POWER_SOURCE_ROLES]
        pad_id = (pad_ids.get((str(drivers[0].get("reference")), str(drivers[0].get("pin"))))
                  if len(drivers) == 1 else None)
        if pad_id:
            sources[str(rail.get("net") or "").lstrip("/")] = pad_id
    return sources


def _resolve_topology_strategy(graph: dict[str, Any], groups: list[list[str]],
                               topology_strategy: str | None,
                               source_pad_ids: list[str] | None,
                               rail_sources: dict[str, str] | None = None,
                               ) -> tuple[str, list[str] | None, dict[str, Any]]:
    """Pick the spanning topology; source pads apply per net.

    A net is rooted when its pads include a caller ``source_pad_ids`` entry or, for a
    power-track rail, a known source: the semantic power tree's single source pin
    (``rail_sources``), else its single ``power_out`` pad.  Under ``source_rooted_tree`` (explicit,
    or chosen when ``topology_strategy`` is omitted and any net is rooted) the rooted nets grow
    from their root and every other net in the batch keeps ``euclidean_mst``.  A source pad on no
    selected net, two source pads on one net, or an explicit ``source_rooted_tree`` with no
    rooted net is refused here, naming the pad or net.  Returns ``(strategy, source_pad_ids,
    resolution)``; another explicit strategy is returned unchanged.
    """
    pads = {str(pad.get("object_id") or ""): pad
            for pad in graph.get("objects", {}).get("pads", []) or []}
    group_of = {pad_id: index for index, group in enumerate(groups) for pad_id in group}
    caller = list(dict.fromkeys(source_pad_ids or []))
    stray = [pad_id for pad_id in caller if pad_id not in group_of]
    if stray:
        raise TopologySourceError(
            "source_pad_not_in_selected_nets",
            ", ".join(_pad_alias(pads.get(pad_id)) for pad_id in stray)
            + " is not a pad of any selected net")
    if topology_strategy not in {None, "source_rooted_tree"}:
        return topology_strategy, source_pad_ids, {"strategy": topology_strategy,
                                                   "source": "explicit"}
    rows = {int(row["code"]): row
            for row in classify_pcb_net_rows(graph, set(group_net_codes(graph, groups)))[0]}
    roots: dict[str, str] = {}
    origins: dict[str, str] = {}
    unrooted: list[str] = []
    for index, group in enumerate(groups):
        net = next((int(pads[pad_id].get("net") or 0) for pad_id in group
                    if int((pads.get(pad_id) or {}).get("net") or 0) > 0), 0)
        row = rows.get(net) or {}
        name = str(row.get("net_name") or next(
            (pads[pad_id].get("net_name") for pad_id in group if pad_id in pads), net))
        named = [pad_id for pad_id in caller if group_of[pad_id] == index]
        if len(named) > 1:
            raise TopologySourceError(
                "source_pad_ambiguous",
                f"net {name} names " + ", ".join(_pad_alias(pads.get(pad_id)) for pad_id in named)
                + "; give one source pad per net")
        root, origin = (named[0], "caller") if named else (None, None)
        if root is None and row.get("plane_mode") == "power_track":
            tree_pad = (rail_sources or {}).get(name.lstrip("/"))
            outputs = [pad_id for pad_id in group
                       if (pads.get(pad_id) or {}).get("pin_type") == "power_out"]
            if tree_pad in group:
                root, origin = tree_pad, "power_tree"
            elif len(outputs) == 1:
                root, origin = outputs[0], "power_out"
        if root is None:
            unrooted.append(name)
        else:
            roots[name], origins[name] = root, origin
    if not roots:
        if topology_strategy == "source_rooted_tree":
            raise TopologySourceError(
                "source_rooted_tree_without_source",
                "none of " + ", ".join(unrooted) + " has a known source pad; name one per rail "
                "with source_pad_ids")
        return "euclidean_mst", source_pad_ids, {"strategy": "euclidean_mst", "source": "default"}
    resolution: dict[str, Any] = {
        "strategy": "source_rooted_tree",
        "source": "explicit" if topology_strategy else "power_rail_default",
        "roots": {name: _pad_alias(pads.get(pad_id)) for name, pad_id in roots.items()},
        "root_sources": origins,
    }
    if unrooted:
        resolution["euclidean_mst_nets"] = unrooted
    return "source_rooted_tree", list(roots.values()), resolution


def resolve_route_topology(board: Path, graph: dict[str, Any], groups: list[list[str]],
                           topology_strategy: str | None, source_pad_ids: list[str] | None,
                           net_track_widths_mm: dict[str, float] | None,
                           signal_width_mm: float,
                           ) -> tuple[str, list[str] | None, dict[str, Any] | None, dict[str, Any]]:
    """``(strategy, source_pad_ids, topology_options, resolution)`` for a pad-to-pad planner."""
    strategy, sources, resolution = _resolve_topology_strategy(
        graph, groups, topology_strategy, source_pad_ids, _power_tree_source_pads(board, graph))
    options = _power_tree_topology_options(graph, groups, strategy, sources,
                                           net_track_widths_mm, signal_width_mm)
    return strategy, sources, options, resolution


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
