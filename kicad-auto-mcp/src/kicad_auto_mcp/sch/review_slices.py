"""Bounded review queries over hierarchical schematic evidence."""

from __future__ import annotations

from typing import Any, get_args

from ..core.errors import KicadAutoError
from ..core.geometry import point_on_segment
from ..core.models import SliceSection
from ..core.snapshot_refs import snapshot_matches
from .schematic import GRAPH_COLLECTIONS, partition_drawing, point_key


def _reference_of(item: dict[str, Any]) -> str:
    return str(item.get("reference") or item.get("locator", {}).get("reference")
               or item.get("mcp_ref", {}).get("locator", {}).get("reference") or "")


_SCOPE_EXAMPLES = [
    {"kind": "reference", "value": "U1"},
    {"kind": "sheet", "value": "/Power"},
    {"kind": "net", "value": "VCC"},
    {"kind": "block", "value": "block.power"},
    {"kind": "violation", "value": "pin_not_connected"},
]


def _scope_error(snapshot: dict[str, Any]) -> KicadAutoError:
    """Explain the bounded-read selector instead of returning a bare sentinel."""
    return KicadAutoError(
        "scope_required", "a scoped read needs one explicit scope",
        field_path="scope",
        expected={"kind": "reference | net | block | violation | sheet", "value": "non-empty string"},
        examples=list(_SCOPE_EXAMPLES), current_snapshot=snapshot.get("sha256"),
        response_profiles={
            "summary": "metadata/counts only; no scope is required",
            "scoped": "one explicit scope is required",
            "full": "complete artifact/read result; use only when necessary",
        })


def _canonical_scope(
    *, references: list[str] | None, nets: list[str] | None,
    kinds: list[str] | None, violations: list[str] | None,
    scope: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, list[str] | None, list[str] | None,
           list[str] | None, list[str] | None]:
    if scope is not None:
        if not isinstance(scope, dict):
            raise ValueError("scope must be an object with kind and value")
        kind, value = scope.get("kind"), scope.get("value")
        if kind not in {"reference", "net", "block", "violation", "sheet"}:
            raise ValueError("scope.kind must be reference, net, block, violation or sheet")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("scope.value must be a non-empty string")
        if any((references, nets, kinds, violations)):
            raise ValueError("supply scope or selector arrays, not both")
        if kind == "reference":
            references = [value]
        elif kind == "net":
            nets = [value]
        elif kind == "block":
            # Blocks are materialized as native groups; ``kinds`` is not needed for selection.
            kinds = ["functional_block"]
        elif kind == "violation":
            violations = [value]
    elif not any((references, nets, kinds, violations)):
        return None, references, nets, kinds, violations
    if scope is None:
        if references:
            scope = {"kind": "reference", "value": str(references[0])}
        elif nets:
            scope = {"kind": "net", "value": str(nets[0]).lstrip("/")}
        elif violations:
            scope = {"kind": "violation", "value": str(violations[0])}
        elif kinds:
            scope = {"kind": "block" if "functional_block" in kinds else "reference",
                     "value": str(kinds[0])}
    return scope, references, nets, kinds, violations


def _bounded_sections(sections: dict[str, list[Any]], max_items: int) -> tuple[dict[str, list[Any]], bool]:
    remaining = max_items
    bounded: dict[str, list[Any]] = {}
    total = sum(len(items) for items in sections.values())
    for name, items in sections.items():
        bounded[name] = items[:remaining]
        remaining -= len(bounded[name])
    return bounded, total > max_items


SLICE_SECTIONS = get_args(SliceSection)


def _attached_sheet_geometry(graph: dict[str, Any], pins: list[dict[str, Any]],
                      references: set[str]) -> dict[str, list[Any]]:
    """The drawn objects electrically attached to ``references``' pins on this sheet.

    Wires are followed from each pin through shared endpoints (and wire ends landing on a wire)
    to the whole drawn wire network; labels, junctions, no-connect markers and power symbols
    (``#PWR``/``#FLG``) on that network are returned with it.  Same-name label and power-net
    joins are not followed: they are netlist membership, not geometry.
    """
    frontier = [point_key(pin["position"]) for pin in pins
                if str(pin.get("reference")) in references and pin.get("position")]
    reached = set(frontier)
    remaining = {index: (wire, point_key(wire["start"]), point_key(wire["end"]))
                 for index, wire in enumerate(graph.get("wires", []))}
    wires: list[tuple[dict[str, Any], tuple[float, float], tuple[float, float]]] = []
    while frontier:
        point = frontier.pop()
        for index, entry in list(remaining.items()):
            _, start, end = entry
            if not point_on_segment(point, start, end):
                continue
            wires.append(remaining.pop(index))
            # This wire's own ends, and any other wire end landing on it (a T joint).
            landed = [candidate for _, *ends in remaining.values() for candidate in ends
                      if point_on_segment(candidate, start, end)]
            for end_point in (start, end, *landed):
                if end_point not in reached:
                    reached.add(end_point)
                    frontier.append(end_point)

    def attached(point: Any) -> bool:
        key = point_key(point)
        return key in reached or any(point_on_segment(key, start, end) for _, start, end in wires)

    power_pins = {str(pin.get("reference")) for pin in pins
                  if str(pin.get("reference") or "").startswith("#") and pin.get("position")
                  and attached(pin["position"])}
    return {
        "power_symbols": [item for item in graph.get("symbols", [])
                          if item.get("virtual_symbol") and _reference_of(item) in power_pins],
        "wires": [wire for wire, _, _ in wires],
        "labels": [item for item in graph.get("labels", [])
                   if "bus_members" not in item and attached(item["position"])],
        "sheet_pins": [pin for pin in graph.get("sheet_pins", [])
                       if "bus_members" not in pin and attached(pin["position"])],
        "bus_entries": [entry for entry in graph.get("bus_entries", [])
                        if any(attached(p) for p in (entry["start"], entry["end"])
                               if p not in entry["bus_ends"])],
        "junctions": [item for item in graph.get("junctions", []) if attached(item["position"])],
        "no_connects": [item for item in graph.get("no_connects", [])
                        if attached(item["position"])],
    }


def review_evidence_slice(
    evidence: dict[str, Any], *, references: list[str] | None = None,
    nets: list[str] | None = None, kinds: list[str] | None = None,
    violations: list[str] | None = None, expected_snapshot_ref: str | None = None,
    max_items: int = 100, scope: dict[str, Any] | None = None,
    object_kinds: list[str] | None = None,
) -> dict[str, Any]:
    """Return a bounded ref/net/kind/violation slice without exposing the complete graph.

    Selected references also return their attached drawn geometry (wires, labels, junctions,
    no-connects, power symbols).  ``object_kinds`` limits the returned sections, so the
    ``max_items`` budget is spent only on them.
    """
    snapshot = evidence.get("snapshot", {})
    try:
        canonical, references, nets, kinds, violations = _canonical_scope(
            references=references, nets=nets, kinds=kinds, violations=violations, scope=scope,
        )
    except ValueError as exc:
        raise KicadAutoError(
            "invalid_scope", str(exc), field_path="scope",
            expected={"kind": "reference | net | block | violation | sheet", "value": "non-empty string"},
            examples=list(_SCOPE_EXAMPLES), current_snapshot=snapshot.get("sha256")) from exc
    if canonical is None:
        raise _scope_error(snapshot)
    if max_items < 1 or max_items > 500:
        raise KicadAutoError("invalid_request", "max_items must be between 1 and 500",
                             field_path="max_items", expected=[1, 500], received=max_items)
    unknown_sections = sorted(set(object_kinds or []) - set(SLICE_SECTIONS))
    if unknown_sections:
        raise KicadAutoError("invalid_object_kinds", "unknown object kinds",
                             field_path="object_kinds", received=unknown_sections,
                             expected=list(SLICE_SECTIONS))
    actual_sha256 = snapshot.get("sha256")
    try:
        snapshot_is_current = (
            not expected_snapshot_ref
            or snapshot_matches(actual_sha256, expected_snapshot_ref)
        )
    except ValueError:
        snapshot_is_current = False
    if not snapshot_is_current:
        raise KicadAutoError("stale_snapshot", "the schematic changed since the expected snapshot",
                             expected=expected_snapshot_ref, current=actual_sha256)

    wanted_refs = {str(item) for item in references or []}
    wanted_nets = {str(item).lstrip("/") for item in nets or []}
    wanted_kinds = {str(item) for item in kinds or []}
    wanted_violations = {str(item) for item in violations or []}
    block_name = str(canonical.get("value")) if canonical.get("kind") == "block" else None
    graph = evidence.get("graph", {})
    groups = graph.get("groups", [])
    selected_groups = [item for item in groups if str(item.get("name") or "") == block_name]
    block_members = {
        (group.get("sheet_path", "/"), str(member)) for group in selected_groups for member in group.get("members", [])
    }
    block_refs: set[str] = set()
    if block_name:
        block_refs = {
            str(symbol.get("reference")) for symbol in graph.get("symbols", [])
            if (symbol.get("sheet_path", "/"), str(symbol.get("uuid"))) in block_members
        }
    topology = evidence.get("netlist", {}).get("topology", {})
    scope_refs = wanted_refs | block_refs
    topology_nets = [item for item in topology.get("nets", [])
                     if str(item.get("name", "")).lstrip("/") in wanted_nets
                     or any(str(node.get("reference")) in scope_refs for node in item.get("nodes", []))]
    related_refs = wanted_refs | block_refs | {
        str(node.get("reference")) for net in topology_nets for node in net.get("nodes", [])
    }

    graph_sections = {key: graph.get(key, []) for key in GRAPH_COLLECTIONS}
    if block_name:
        graph_sections["groups"] = selected_groups
    selected_graph: dict[str, list[Any]] = {}
    for name, items in graph_sections.items():
        selected_graph[name] = [item for item in items if
                                (related_refs and _reference_of(item) in related_refs)
                                or (wanted_kinds and str(item.get("kind")) in wanted_kinds)]
    all_pins = evidence.get("pins", {}).get("pins", [])
    attached: dict[str, list] = {}
    if wanted_refs:
        for _, page, pins in partition_drawing(graph, all_pins):
            if any(_reference_of(pin) in wanted_refs for pin in pins):
                for name, rows in _attached_sheet_geometry(page, pins, wanted_refs).items():
                    attached.setdefault(name, []).extend(rows)
    for name, items in attached.items():
        seen = {id(item) for item in selected_graph.get(name, [])}
        selected_graph[name] = [*selected_graph.get(name, []),
                                *(item for item in items if id(item) not in seen)]
    selected_graph.setdefault("power_symbols", [])
    selected_pins = [item for item in all_pins if str(item.get("reference")) in related_refs]
    selected_violations = [item for item in evidence.get("mapped_erc", {}).get("violations", [])
                           if str(item.get("erc_code")) in wanted_violations
                           or str(item.get("rule_id")) in wanted_violations
                           or any(_reference_of(ref) in related_refs for ref in item.get("object_refs", []))]
    sections = {**selected_graph, "pins": selected_pins, "nets": topology_nets,
                "violations": selected_violations}
    if canonical["kind"] == "sheet":
        value = canonical["value"].rstrip("/") or "/"
        matching = [sheet["sheet_path"] for sheet in graph["sheet_instances"]
                    if value in (sheet["sheet_path"], sheet["name_path"])]
        if len(matching) != 1:
            raise KicadAutoError("invalid_scope", "sheet scope must name one placed sheet", received=value)
        sheet_path = matching[0]
        sections = {key: [item for item in rows if item["sheet_path"] == sheet_path]
                    for key, rows in graph_sections.items()}
        sections["power_symbols"] = [symbol for symbol in sections["symbols"] if symbol["virtual_symbol"]]
        sections["pins"] = [pin for pin in all_pins if pin["sheet_path"] == sheet_path]
        page_pins = {(pin["reference"], str(pin["number"])) for pin in sections["pins"]}
        sections["nets"] = [net for net in topology.get("nets", [])
                            if any((node["reference"], str(node["pin"])) in page_pins for node in net["nodes"])]
        sections["violations"] = [v for v in evidence["mapped_erc"]["violations"]
                                  if v.get("sheet_instance_path") == sheet_path
                                  or any(ref.get("sheet_path") == sheet_path for ref in v.get("object_refs", []))]
    if object_kinds:
        sections = {name: items for name, items in sections.items() if name in object_kinds}
    bounded, truncated = _bounded_sections(sections, max_items)
    return {
        "success": True,
        "schema_version": "kicad_auto_review_slice.v1",
        "snapshot": snapshot,
        "snapshot_ref": snapshot.get("sha256"),
        "scope_selector": canonical,
        "scope": {"references": sorted(wanted_refs), "nets": sorted(wanted_nets),
                  "kinds": sorted(wanted_kinds), "violations": sorted(wanted_violations),
                  "object_kinds": sorted(object_kinds or [])},
        "items": bounded,
        "returned_count": sum(len(items) for items in bounded.values()),
        "truncated": truncated,
        "max_items": max_items,
    }


def review_evidence_slices(
    evidence: dict[str, Any], queries: list[dict[str, Any]], *,
    expected_snapshot_ref: str | None = None,
) -> dict[str, Any]:
    """Return several bounded slices over one already-frozen evidence snapshot.

    The batch is deliberately a projection operation: it never reparses the schematic and never
    reruns netlist/ERC/static providers.  Per-query limits and selector validation remain owned by
    ``review_evidence_slice`` so the single- and multi-slice contracts cannot drift.
    """
    if not 1 <= len(queries) <= 50:
        raise KicadAutoError("invalid_request", "queries must contain between 1 and 50 items",
                             field_path="queries", allowed=[1, 50])
    slices: list[dict[str, Any]] = []
    for index, query in enumerate(queries):
        if not isinstance(query, dict):
            raise KicadAutoError("invalid_batch_item", "each review query must be an object",
                                 field_path=f"queries[{index}]")
        result = review_evidence_slice(
            evidence,
            scope=query.get("scope"),
            references=query.get("references"),
            nets=query.get("nets"),
            kinds=query.get("kinds"),
            violations=query.get("violations"),
            expected_snapshot_ref=(
                query.get("expected_snapshot_ref") or expected_snapshot_ref
            ),
            max_items=int(query.get("max_items", 100)),
            object_kinds=query.get("object_kinds"),
        )
        slices.append({"query_index": index, **result})
    snapshot = evidence.get("snapshot", {})
    return {
        "success": bool(evidence.get("success")) and all(item.get("success") for item in slices),
        "schema_version": "kicad_auto_review_slices.v1",
        "snapshot": snapshot,
        "snapshot_ref": snapshot.get("sha256"),
        "slices": slices,
        "query_count": len(slices),
        "provider_passes": 1,
    }
