from __future__ import annotations

import tempfile
from collections import Counter
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any, Literal

from pydantic import Field

from ..core.errors import KicadAutoError
from ..core.git import git_show
from ..core.schematic_files import referenced_sheet_names, sheet_file
from ..sch.library import (create_footprint_resolution_receipt as library_create_footprint_resolution_receipt,
                           footprint_info,
                           resolve_footprint_candidates as library_resolve_footprint_candidates,
                           resolve_footprints_batch as library_resolve_footprints_batch,
                           symbol_info,
                           validate_symbol_footprint_contract as library_validate_contract)
from ..sch.library_index import (library_index_status, query_terms as library_query_terms,
                                 refresh_footprint_index as library_refresh_footprint_index,
                                 refresh_symbol_index as library_refresh_symbol_index,
                                 search_footprints as library_search_footprints,
                                 search_symbols as library_search_symbols)
from ..core.library_tables import (filter_library_tables as library_filter_tables,
                                   resolve_effective_library_tables as library_resolve_tables)
from ..sch.component_preferences import resolve as resolve_preferences
from ..core.read_artifacts import validate_large_response_options
from ..runtime.mcp_runtime import mcp
from ..core.models import (ComponentPreferenceNeed, FootprintIntent, FootprintResolutionRequest,
                           MaxFailureItems, ReadProfile, SchematicReadScope, SchematicSliceQuery,
                           SliceMaxItems, SliceSection)
from ..sch.pins import list_pin_locations
from ..sch.review import (
    bind_generation_review_hint, cached_review_evidence, review_evidence_summary, schematic_graph_summary,
)
from ..sch.review_slices import review_evidence_slice, review_evidence_slices
from ..sch.schematic import REF_COLLECTIONS, read_graph
from ..sch.schematic_projection import diff_schematic_projections, schematic_projection
from ..runtime.server_core import (
    artifact_ref, bounded_failure_preview, error_response, library_read_base,
    omit_ref_schematic_paths, resolve_schematic_path, response_artifact_fields, validate_response_profile,
)

@mcp.tool()
def read_schematic_graph(schematic_path: str, response_profile: Literal["summary", "full"] = "summary") -> dict[str, Any]:
    """Read sheet instances, components, sheet pins, wires and buses from a root schematic."""
    try:
        if response_profile not in {"summary", "full"}:
            raise ValueError("response_profile must be summary or full")
        path = resolve_schematic_path(schematic_path)
        graph = read_graph(path)
        if response_profile == "full":
            return graph
        return {**schematic_graph_summary(graph),
                **artifact_ref("schematic-graph", graph, str(path))}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def list_schematic_refs(
    schematic_path: str, kinds: list[str] | None = None,
    references: list[str] | None = None, response_profile: ReadProfile = "summary",
    max_items: SliceMaxItems = 100,
) -> dict[str, Any]:
    """Summarize refs by default; scoped/full profiles return bounded or complete refs."""
    try:
        if response_profile not in {"summary", "scoped", "full"}:
            raise ValueError("response_profile must be summary, scoped or full")
        if max_items < 1 or max_items > 500:
            raise ValueError("max_items must be between 1 and 500")
        graph = read_graph(resolve_schematic_path(schematic_path))
        objects = [item for key in REF_COLLECTIONS for item in graph[key]]
        selected = [item for item in objects if not kinds or item["kind"] in kinds]
        if references:
            wanted = set(references)
            selected = [item for item in selected if
                        str(item.get("reference") or item.get("mcp_ref", {}).get("locator", {}).get("reference")) in wanted]
        counts = dict(Counter(item["kind"] for item in selected))
        base = {"success": True, "schematic_path": graph["schematic_path"],
                "snapshot_ref": graph["snapshot_ref"],
                "count": len(selected), "counts_by_kind": counts}
        if response_profile == "summary":
            return base
        if response_profile == "scoped" and not (kinds or references):
            raise KicadAutoError("scope_required", "a scoped response requires kinds or references")
        refs = [item["mcp_ref"] for item in selected]
        returned = refs if response_profile == "full" else refs[:max_items]
        return {**base, "refs": returned, "returned_count": len(returned),
                "truncated": len(returned) < len(refs)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def read_schematic_components(
    schematic_path: str, include_virtual: bool = False,
    references: list[str] | None = None, max_items: Annotated[int, Field(ge=1, le=5000)] = 1000,
) -> dict[str, Any]:
    """Return the flat component list — one row per schematic symbol.

    Each row carries ``reference``, ``symbol_lib_id`` (the symbol's ``lib_id``),
    ``footprint_lib_id`` (the symbol's ``Footprint`` property), ``value`` and
    ``datasheet``, so a BOM / part-selection pass gets the whole component
    population in one call instead of reading symbols one at a time.  Power and
    virtual symbols (references starting ``#`` or ``power:`` lib ids) are excluded
    by default; pass ``include_virtual=True`` to keep them.  ``references`` filters
    to exact references; ``max_items`` bounds the returned rows.
    """
    try:
        if max_items < 1 or max_items > 5000:
            raise ValueError("max_items must be between 1 and 5000")
        graph = read_graph(resolve_schematic_path(schematic_path))
        rows: list[dict[str, Any]] = []
        for symbol in graph["symbols"]:
            if not include_virtual and symbol.get("virtual_symbol"):
                continue
            reference = symbol.get("reference")
            if references and reference not in references:
                continue
            rows.append({
                "reference": reference,
                **({"sheet_path": symbol["sheet_path"]} if graph["counts"]["sheets"] else {}),
                "symbol_lib_id": symbol.get("lib_id"),
                "footprint_lib_id": symbol.get("footprint"),
                "value": symbol.get("value"),
                "datasheet": symbol.get("datasheet"),
            })
        rows = sorted(rows, key=lambda row: (row["reference"] or ""))
        return {
            "success": True, "schematic_path": graph["schematic_path"],
            "snapshot_ref": graph["snapshot_ref"],
            "count": len(rows), "returned_count": min(len(rows), max_items),
            "truncated": len(rows) > max_items,
            "components": rows[:max_items],
        }
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def get_schematic_pin_locations(
    schematic_path: str, reference: str | None = None,
    response_profile: ReadProfile = "summary", max_items: SliceMaxItems = 100,
) -> dict[str, Any]:
    """Summarize pins by default; scoped requires a reference and full is explicit."""
    try:
        if response_profile not in {"summary", "scoped", "full"}:
            raise ValueError("response_profile must be summary, scoped or full")
        if max_items < 1 or max_items > 500:
            raise ValueError("max_items must be between 1 and 500")
        if response_profile == "scoped" and not reference:
            raise KicadAutoError("scope_required", "a scoped response requires reference")
        path = resolve_schematic_path(schematic_path)
        pins = list_pin_locations(path, reference)
        base = {"success": True, "count": len(pins), "reference": reference}
        if response_profile == "summary":
            return base
        if response_profile == "full":
            # One top-level path instead of a copy inside every pin's mcp_ref.
            return {**base, "schematic_path": str(path),
                    "pins": omit_ref_schematic_paths(pins, str(path)),
                    "returned_count": len(pins), "truncated": False}
        returned = pins[:max_items]
        return {**base, "pins": returned, "returned_count": len(returned),
                "truncated": len(returned) < len(pins)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def collect_schematic_review_evidence(
    schematic_path: str, include_raw_netlist: bool = False,
    include_roundtrip: bool = False,
    response_profile: Literal["compact", "summary", "full"] = "compact",
    artifact_backed: bool = True, max_failure_items: MaxFailureItems = 5,
    generation_verification_receipt_path: str | None = None,
    generation_evidence_closure_receipt_path: str | None = None,
    connectivity_contract_path: str | None = None,
) -> dict[str, Any]:
    """Collect review evidence once; large graph/label/NC/netlist data stays in an artifact.

    ``include_roundtrip`` adds a derived stage view of the same netlist/ERC/static results.  It is
    off by default because it duplicates artifact structure; it never causes those checks to run
    again.  Use ``roundtrip_schematic`` for an independent post-write round-trip verification.
    ``connectivity_contract_path`` applies that contract's ``expected_nc`` pins to the static NC
    rule as generation does; the evidence records its path and sha256.
    """
    try:
        validate_large_response_options(response_profile, artifact_backed, max_failure_items)
        evidence = cached_review_evidence(
            resolve_schematic_path(schematic_path),
            Path(connectivity_contract_path) if connectivity_contract_path else None,
        )
        if generation_verification_receipt_path or generation_evidence_closure_receipt_path:
            evidence = bind_generation_review_hint(
                evidence,
                Path(generation_verification_receipt_path).expanduser().resolve()
                if generation_verification_receipt_path else None,
                Path(generation_evidence_closure_receipt_path).expanduser().resolve()
                if generation_evidence_closure_receipt_path else None,
            )
        if not include_roundtrip and "roundtrip" in evidence:
            evidence = {key: value for key, value in evidence.items() if key != "roundtrip"}
        artifact = response_artifact_fields(
            "schematic-review-evidence", evidence, schematic_path, artifact_backed,
        )
        summary = {**review_evidence_summary(evidence), "response_profile": response_profile,
                   **artifact}
        for key in ("generation_review_hint", "connectivity_contract"):
            if key in evidence:
                summary[key] = evidence[key]
        failures = [
            *list(evidence.get("mapped_erc", {}).get("violations", [])),
            *list(evidence.get("static_checks", {}).get("findings", [])),
            *list(evidence.get("presentation_lint", {}).get("findings", [])),
        ]
        if failures:
            preview, truncated = bounded_failure_preview(failures, max_failure_items)
            summary["failures"] = preview
            summary["failures_truncated"] = truncated
        if response_profile in {"compact", "summary"}:
            return summary
        full = evidence if include_raw_netlist else {
            **evidence,
            "netlist": {key: value for key, value in evidence["netlist"].items() if key != "raw"},
        }
        return {**full, "response_profile": response_profile, **artifact}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def read_schematic_summary(schematic_path: str) -> dict[str, Any]:
    """Return counts, topology fingerprint and check summaries for one immutable snapshot."""
    try:
        evidence = cached_review_evidence(resolve_schematic_path(schematic_path))
        return {**review_evidence_summary(evidence),
                **artifact_ref("schematic-review-evidence", evidence, schematic_path)}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def read_schematic_slice(
    schematic_path: str, scope: SchematicReadScope | None = None,
    expected_snapshot_ref: str | None = None,
    max_items: SliceMaxItems = 100,
    response_profile: Literal["summary", "scoped", "full"] = "scoped",
    object_kinds: list[SliceSection] | None = None,
) -> dict[str, Any]:
    """Return a summary, one ``scope={kind, value}`` slice, or explicit full evidence.

    Summary and full reads take no scope; a scoped read requires one.  A ``reference`` scope also
    returns the drawn geometry attached to that symbol's pins: the wire network from each pin and
    the labels, junctions, no-connects and power symbols (``#PWR``/``#FLG``) on it.
    ``object_kinds`` (e.g. ``["wires", "labels", "power_symbols", "junctions", "no_connects"]``)
    returns only those sections; the net neighbours' ``symbols``/``pins`` are otherwise included
    and dominate a connector on GND.  For several selectors on one snapshot use
    ``read_schematic_slices``.
    """
    try:
        if response_profile not in {"summary", "scoped", "full"}:
            raise ValueError("response_profile must be summary, scoped or full")
        evidence = cached_review_evidence(resolve_schematic_path(schematic_path))
        scope_value = scope.model_dump(exclude_none=True) if hasattr(scope, "model_dump") else scope
        if response_profile == "summary":
            if scope_value:
                raise ValueError("summary response_profile does not accept a scope")
            return {**review_evidence_summary(evidence), "response_profile": "summary"}
        if response_profile == "full" and not scope_value \
                and not expected_snapshot_ref:
            # One top-level path instead of a copy inside every symbol/pin/label/ERC ref.
            path = str(resolve_schematic_path(schematic_path))
            return omit_ref_schematic_paths(
                {**evidence, "schematic_path": path, "response_profile": "full"}, path,
            )
        return review_evidence_slice(
            evidence, expected_snapshot_ref=expected_snapshot_ref,
            max_items=max_items, scope=scope_value, object_kinds=object_kinds,
        )
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def read_schematic_slices(
    schematic_path: str, queries: list[SchematicSliceQuery],
    expected_snapshot_ref: str | None = None,
) -> dict[str, Any]:
    """Return several bounded evidence slices from one cached schematic snapshot.

    The server collects/parses providers once and applies every selector in memory.  Use this for
    affected references/nets/kinds/violations instead of issuing one read call per slice.
    """
    try:
        evidence = cached_review_evidence(resolve_schematic_path(schematic_path))
        normalized = [
            item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
            for item in queries
        ]
        return review_evidence_slices(
            evidence, normalized,
            expected_snapshot_ref=expected_snapshot_ref,
        )
    except Exception as exc:
        return error_response(exc)


_TABLE_FILTER_HINT = ("table_kinds (symbol|footprint), scope (all|project|global), "
                      "names (exact nicknames), name_prefix")
_TABLE_NICKNAME_PREVIEW = 20


@mcp.tool()
def resolve_effective_library_tables(
    project_path: str | None = None, kicad_major: int | str | None = None,
    response_profile: Literal["summary", "scoped", "full"] = "summary",
    table_kinds: list[str] | None = None,
    scope: Literal["all", "project", "global"] = "all",
    names: list[str] | None = None, name_prefix: str | None = None,
) -> dict[str, Any]:
    """Resolve KiCad's effective global + project sym/fp library tables.

    The complete resolution can exceed 100k characters, so ``summary`` (default) returns counts,
    ``table_hash`` and an artifact holding the complete unfiltered resolution.  Filters narrow
    every profile: ``table_kinds`` (``symbol``/``footprint``), ``scope`` (``project`` = entries from
    the project's own sym-lib-table/fp-lib-table and the tables they nest, ``global`` = the
    user's global tables, ``all``), ``names`` (exact nicknames) and ``name_prefix`` (nickname
    prefix); names and prefix match case-insensitively and an entry matching either is kept.
    ``summary`` reports ``matched_counts`` and, when filtered, up to 20 matched nicknames per
    kind; ``scoped`` (needs at least one filter) and ``full`` return the matching entries, each
    with its ``table_scope``, plus the matching nickname collisions.  ``full`` without filters
    returns the complete resolution.
    """
    try:
        validate_response_profile(response_profile)
        resolved = library_resolve_tables(project_path, kicad_major)
        view = library_filter_tables(resolved, table_kinds=table_kinds, scope=scope, names=names,
                                     name_prefix=name_prefix)
        if response_profile == "scoped" and not (table_kinds or view["filtered"]):
            raise KicadAutoError("scope_required", "a scoped table read requires a filter",
                                 available_filters=_TABLE_FILTER_HINT)
        filters = {"filters": view["filters"], "counts": view["counts"],
                   "matched_counts": view["matched_counts"]}
        payload = {"success": True, **resolved}
        if response_profile == "full":
            # Entries carry their table_scope, so the nickname->scope map is not repeated.
            return {**{key: value for key, value in payload.items() if key != "entry_scopes"},
                    "tables": view["tables"], "nickname_collisions": view["nickname_collisions"],
                    **filters, "response_profile": "full"}
        # The artifact keeps the complete, unfiltered resolution as the authoritative evidence.
        base = library_read_base("library-tables", payload, project_path)
        result = {**base, "table_hash": resolved.get("table_hash"), **filters,
                  "selected": None, "response_profile": response_profile,
                  "available_filters": _TABLE_FILTER_HINT}
        if response_profile == "scoped":
            result["selected"] = view["tables"]
            result["nickname_collisions"] = view["nickname_collisions"]
        elif view["filtered"]:
            result["matched_nicknames"] = {
                kind: [entry["nickname"] for entry in entries[:_TABLE_NICKNAME_PREVIEW]]
                for kind, entries in view["tables"].items()}
            result["matched_nicknames_truncated"] = any(
                len(entries) > _TABLE_NICKNAME_PREVIEW for entries in view["tables"].values())
        return result
    except Exception as exc:
        return error_response(exc)


def _refresh_index(kind: str, refresh, project_path: str | None, kicad_major: int | str | None,
                   response_profile: str, lib_ids: list[str] | None,
                   expected_library_index_hash: str | None) -> dict[str, Any]:
    """Shared body of the symbol and footprint index refresh tools."""
    try:
        validate_response_profile(response_profile)
        if response_profile == "scoped" and not lib_ids:
            raise KicadAutoError("scope_required", "a scoped response requires lib_ids")
        started = perf_counter()
        current = (library_index_status(kind, project_path, kicad_major)
                   if expected_library_index_hash else None)
        reused = bool(current) and current.get("library_index_hash") == expected_library_index_hash
        result = current if reused else refresh(project_path, kicad_major)
        # Search-only per-symbol text (package, pin names) stays in the index cache; it would only
        # inflate the persisted read artifact.
        result = {key: value for key, value in result.items()
                  if key not in {"package_text", "pin_text"}}
        payload = {"success": True, **result, "index_reuse": {
            "requested": bool(expected_library_index_hash), "reused": reused,
            "expected_library_index_hash": expected_library_index_hash,
        }}
        if response_profile == "full":
            return payload
        wanted = set(lib_ids or [])
        selected = [item for item in result.get("items", []) if item.get("lib_id") in wanted]
        base = library_read_base(f"{kind}-index", payload, project_path)
        return {**base, "response_profile": response_profile,
                **{key: value for key, value in result.items()
                   if key in {"kind", "count", "library_index_hash", "kicad_major", "config_version"}},
                "elapsed_ms": round((perf_counter() - started) * 1000, 1),
                "index_reuse": payload["index_reuse"],
                "selected": selected if response_profile == "scoped" else None}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def refresh_symbol_index(
    project_path: str | None = None, kicad_major: int | str | None = None,
    response_profile: ReadProfile = "summary", lib_ids: list[str] | None = None,
    expected_library_index_hash: str | None = None,
) -> dict[str, Any]:
    """Refresh the symbol index, reusing a matching preflight hash when supplied."""
    return _refresh_index("symbol", library_refresh_symbol_index, project_path, kicad_major,
                          response_profile, lib_ids, expected_library_index_hash)


@mcp.tool()
def refresh_footprint_index(
    project_path: str | None = None, kicad_major: int | str | None = None,
    response_profile: ReadProfile = "summary", lib_ids: list[str] | None = None,
    expected_library_index_hash: str | None = None,
) -> dict[str, Any]:
    """Refresh the footprint index, reusing a matching preflight hash when supplied."""
    return _refresh_index("footprint", library_refresh_footprint_index, project_path, kicad_major,
                          response_profile, lib_ids, expected_library_index_hash)


def _search_library(kind: str, search, query: str, limit: int, project_path: str | None,
                    response_profile: str, **filters: Any) -> dict[str, Any]:
    """Shared body of the symbol and footprint search tools."""
    try:
        validate_response_profile(response_profile)
        matches = search(query, limit, project_path, **filters)
        terms = library_query_terms(query)
        complete = bool(matches) and not any(item["unmatched_terms"] for item in matches)
        match = {
            "mode": filters.get("match_mode", "auto"),
            # all_terms: every result matches every term; partial: at least one result matches
            # only some terms (ranked by how many); none: nothing matched.
            "result": "none" if not matches else "all_terms" if complete else "partial",
            "terms": terms,
            "terms_matched_by_no_result": [
                term for term in terms
                if not any(term in item["matched_terms"] for item in matches)],
        }
        # Read artifacts are content-addressed, so the request has to be part of the payload:
        # otherwise every search that returns no match collapses onto one artifact id.
        payload = {"success": True, "query": query, "limit": limit, **filters,
                   "matches": matches, "count": len(matches), "match": match}
        if response_profile == "full":
            return payload
        base = library_read_base(f"{kind}-search", payload, project_path)
        result = {**base, "response_profile": response_profile, "query": query,
                  "count": len(matches), "match": match,
                  "selected": [item["lib_id"] for item in matches]}
        if response_profile == "scoped":
            result["results"] = [{key: item[key] for key in (
                "lib_id", "matched_terms", "unmatched_terms", "match_fields")} for item in matches]
        return result
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def search_symbols(query: str, limit: int = 20, project_path: str | None = None,
                   response_profile: Literal["summary", "scoped", "full"] = "summary",
                   match_mode: Literal["auto", "all", "any"] = "auto",
                   package: str | None = None,
                   pin_names: list[str] | None = None) -> dict[str, Any]:
    """Search symbols by a natural multi-word query.

    Each whitespace-separated term is matched against the library nickname, symbol name,
    ki_keywords and description, the default Footprint and ki_fp_filters (package terms
    match without separators, so ``SOT23-5`` finds ``SOT-23-5``) and exact pin names.  Results
    matching every term rank first, then by match quality (name > library/description/package >
    pin).  ``match_mode``: ``auto`` (default) falls back to the best partial matches, ranked by
    how many terms they match, when nothing matches every term; ``all`` is a strict filter;
    ``any`` always appends partial matches.  ``package`` (package selector, e.g. ``SOT-23-5``)
    and ``pin_names`` (all must exist, e.g. ``["EN", "FLG"]``) are hard filters.
    ``summary`` returns lib IDs plus ``match`` (``result`` all_terms|partial|none and the terms no
    result matched); ``scoped`` adds per-result matched terms and fields; ``full`` returns the
    complete annotated matches.
    """
    return _search_library("symbol", library_search_symbols, query, limit, project_path,
                           response_profile, match_mode=match_mode, package=package,
                           pin_names=pin_names)


@mcp.tool()
def get_symbol_info(
    lib_id: str, project_path: str | None = None, response_profile: ReadProfile = "summary",
    pin_numbers: list[str] | None = None,
) -> dict[str, Any]:
    """Return compact symbol metadata; pins require scoped/full response profiles."""
    try:
        validate_response_profile(response_profile)
        if response_profile == "scoped" and not pin_numbers:
            raise KicadAutoError("scope_required", "a scoped response requires pin_numbers")
        symbol = symbol_info(lib_id, project_path)
        payload = {"success": True, "symbol": symbol}
        if response_profile == "full":
            return payload
        wanted = {str(number) for number in pin_numbers or []}
        selected_pins = [pin for pin in symbol.get("pins", [])
                         if str(pin.get("number")) in wanted]
        selected = {
            "lib_id": symbol.get("lib_id"),
            "properties": symbol.get("properties", {}),
            "pin_count": len(symbol.get("pins", [])),
            "extends": symbol.get("extends"),
        }
        if response_profile == "scoped":
            selected["pins"] = selected_pins
        base = library_read_base("symbol-info", payload, project_path)
        return {**base, "response_profile": response_profile, "selected": selected}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def search_footprints(query: str, limit: int = 20, project_path: str | None = None,
                      response_profile: Literal["summary", "scoped", "full"] = "summary",
                      match_mode: Literal["auto", "all", "any"] = "auto") -> dict[str, Any]:
    """Search footprints by a multi-word query over footprint names and their descr/tags.

    Terms match as ordered token subsequences (``USB_C_Receptacle_16P``), package terms also
    without separators (``SOT23-5`` = ``SOT-23-5``).  ``match_mode`` as in ``search_symbols``:
    ``auto`` falls back to the best partial matches when nothing matches every term.
    ``summary`` returns lib IDs plus ``match``; ``scoped`` adds per-result matched terms.
    """
    return _search_library("footprint", library_search_footprints, query, limit, project_path,
                           response_profile, match_mode=match_mode)


@mcp.tool()
def get_footprint_info(
    lib_id: str, project_path: str | None = None, response_profile: ReadProfile = "summary",
    pad_numbers: list[str] | None = None,
) -> dict[str, Any]:
    """Return compact package metadata; pad details require scoped/full profiles."""
    try:
        validate_response_profile(response_profile)
        if response_profile == "scoped" and not pad_numbers:
            raise KicadAutoError("scope_required", "a scoped response requires pad_numbers")
        footprint = footprint_info(lib_id, project_path)
        payload = {"success": True, "footprint": footprint}
        if response_profile == "full":
            return payload
        wanted = {str(number) for number in pad_numbers or []}
        selected = {key: footprint.get(key) for key in (
            "lib_id", "pad_count", "physical_pad_primitive_count", "body_size_mm",
            "pitch_candidates_mm", "has_exposed_pad",
        )}
        if response_profile == "scoped":
            selected["pads"] = [pad for pad in footprint.get("pads", [])
                                if str(pad.get("number")) in wanted]
        base = library_read_base("footprint-info", payload, project_path)
        return {**base, "response_profile": response_profile, "selected": selected}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def validate_symbol_footprint_contract(
    symbol_lib_id: str,
    footprint_lib_id: str,
    allowed_unconnected_pad_numbers: list[str] | None = None,
    response_profile: ReadProfile = "summary",
    issue_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Compare pins/pads; detailed issue evidence requires scoped/full profiles."""
    try:
        validate_response_profile(response_profile)
        if response_profile == "scoped" and not issue_codes:
            raise KicadAutoError("scope_required", "a scoped response requires issue_codes")
        contract = library_validate_contract(
            symbol_lib_id, footprint_lib_id, allowed_unconnected_pad_numbers,
        )
        payload = {"success": True, "contract": contract}
        if response_profile == "full":
            return payload
        issues = contract.get("issues", [])
        blockers = [item for item in issues if item.get("blocking", True)]
        selected = {"symbol_lib_id": symbol_lib_id, "footprint_lib_id": footprint_lib_id,
                    "valid": contract.get("valid"), "issue_count": len(issues)}
        if response_profile == "scoped":
            wanted = set(issue_codes or [])
            selected["issues"] = [item for item in issues if item.get("code") in wanted]
        base = library_read_base("symbol-footprint-contract", payload, None, blockers)
        return {**base, "response_profile": response_profile, "selected": selected}
    except Exception as exc:
        return error_response(exc)


def _intent_mapping(value: Any) -> dict[str, Any]:
    """Accept a typed contract model or a plain object, and drop unset optional selectors.

    The resolver treats a present-but-null selector differently from an absent one, so a model's
    unset fields must not arrive as explicit nulls.
    """
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    return {key: item for key, item in dict(value or {}).items() if item is not None}


@mcp.tool()
def resolve_footprint_candidates(
    symbol_lib_id: str, intent: FootprintIntent, project_path: str | None = None,
    limit: int = 20, response_profile: ReadProfile = "summary",
    candidate_lib_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Hard-filter candidates; summary inlines only the selected best candidate.

    `candidate_lib_ids` filters the returned rows in the scoped profile. To restrict which
    footprints are searched at all, set `intent.candidate_lib_ids`.
    """
    try:
        validate_response_profile(response_profile)
        if response_profile == "scoped" and not candidate_lib_ids:
            raise KicadAutoError("scope_required", "a scoped response requires candidate_lib_ids")
        intent = _intent_mapping(intent)
        result = library_resolve_footprint_candidates(symbol_lib_id, intent, project_path, limit)
        if response_profile == "full":
            return result
        candidates = result.get("candidates", [])
        if response_profile == "scoped":
            wanted = set(candidate_lib_ids or [])
            candidates = [item for item in candidates
                          if item.get("footprint_lib_id") in wanted]
        best = candidates[0] if candidates else None
        diagnostics = result.get("resolution_diagnostics") or {}
        blockers = [] if best else [{
            "code": diagnostics.get("blocker_code") or "no_hard_filtered_candidate",
            "symbol_lib_id": symbol_lib_id,
        }]
        base = library_read_base("footprint-candidates", result, project_path, blockers)
        return {**base, "response_profile": response_profile,
                "library_index_hash": result.get("library_index_hash"),
                "library_table_hash": result.get("library_table_hash"),
                "selected": best, "performance": result.get("performance"),
                "resolution_diagnostics": None if best else diagnostics}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def resolve_footprints_batch(
    components: list[FootprintResolutionRequest], project_path: str | None = None,
    response_profile: ReadProfile = "summary", component_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve a batch using validated defaults or an indexed candidate scan.

    A component with no resolvable candidate reports the specific reason in its blocker code and
    `resolution_diagnostics`, not a bare `no_hard_filtered_candidate`. The indexed scan reads
    selectors from the nested `intent` object (`candidate_lib_ids`, `package_family`,
    `manufacturer_package_code`, or `approximate_name`). A symbol whose default Footprint is
    empty and whose intent has no recognized package selector must be sent to
    `resolve_footprint_candidates` with explicit `candidate_lib_ids`; the batch tool never does
    an unbounded full-library guess.
    """
    try:
        validate_response_profile(response_profile)
        if response_profile == "scoped" and not component_ids:
            raise KicadAutoError("scope_required", "a scoped response requires component_ids")
        components = [_intent_mapping(item) for item in components]
        for item in components:
            item["intent"] = _intent_mapping(item.get("intent") or {})
        result = library_resolve_footprints_batch(components, project_path)
        if response_profile == "full":
            return result
        wanted = {str(item) for item in component_ids or []}
        rows = result.get("results", [])
        if response_profile == "scoped":
            rows = [row for row in rows if str(row.get("component_id")) in wanted]
        selected = []
        blockers = []
        for row in rows:
            best = row.get("best_candidate") or {}
            compact = {
                "component_id": row.get("component_id"),
                "symbol_lib_id": row.get("symbol_lib_id"),
                "exact_mpn": row.get("exact_mpn"),
                "footprint_lib_id": best.get("footprint_lib_id"),
                "binding_key": row.get("binding_key"),
                "resolution_id": row.get("resolution_id"),
                "acquisition_mode": row.get("acquisition_mode"),
            }
            selected.append(compact)
            if row.get("error") or not best or row.get("receipt_error"):
                blockers.append({
                    "component_id": row.get("component_id"),
                    "code": row.get("error") or row.get("receipt_error") or
                            "no_hard_filtered_candidate",
                    **({"message": row["error_message"]} if row.get("error_message") else {}),
                    "resolution_diagnostics": row.get("resolution_diagnostics"),
                })
        base = library_read_base("footprint-batch", result, project_path, blockers)
        return {**base, "response_profile": response_profile,
                "library_index_hash": result.get("library_index_hash"),
                "library_table_hash": result.get("library_table_hash"),
                "selected": selected, "count": len(selected),
                "performance": result.get("performance")}
    except Exception as exc:
        return error_response(exc)


@mcp.tool()
def create_footprint_resolution_receipt(symbol_lib_id: str, footprint_lib_id: str,
                                        datasheet_evidence_hash: str,
                                        project_path: str | None = None,
                                        allowed_unconnected_pad_numbers: list[str] | None = None,
                                        exact_mpn: str | None = None) -> dict[str, Any]:
    """Create an opaque receipt; provide exact_mpn for a reusable semantic component binding."""
    try:
        return {"success": True, "receipt": library_create_footprint_resolution_receipt(
            symbol_lib_id, footprint_lib_id, datasheet_evidence_hash, project_path,
            allowed_unconnected_pad_numbers, exact_mpn,
        )}
    except Exception as exc:
        return error_response(exc)



@mcp.tool()
def resolve_component_preferences(
    project_dir: str | None, needs: list[ComponentPreferenceNeed] | None = None,
    scope: Literal["effective", "project", "global"] = "effective",
    response_profile: Literal["summary", "full"] = "summary",
    categories: list[str] | None = None,
    tiers: list[Literal["project", "global"]] | None = None,
    ids: list[str] | None = None,
) -> dict[str, Any]:
    """Look up the user's component preferences before choosing a part.

    Per need: status hit|miss|conflict|unknown_category; candidates ranked project tier first,
    then by specificity; conflicts; overrides (lower-tier entries a higher tier beat); avoided
    parts; proposed_status (preferred|allowed|avoided|conflicts_with_must) when proposed_mpn is
    given; lock_candidates (project_spec.locks objects) for a winning must. needs=null describes
    the tables: summary (default) gives each tier's snapshot_ref (the next write's guard) and
    entry counts by category/level plus the category vocabulary; categories/tiers/ids list the
    first four matching entries. Summary answers every need with the first row of each match list;
    full lists every selected entry and the attribute registry. Read-only
    except that the global table's organization-default seed is written once.
    """
    try:
        rows = [item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
                for item in needs or []]
        result = resolve_preferences(project_dir, rows, scope, response_profile=response_profile,
                                     categories=categories, tiers=tiers, ids=ids)
        if response_profile == "summary":
            def preview(container: dict, key: str, limit: int) -> None:
                items = container.get(key)
                if items is not None and len(items) > limit:
                    container[key] = items[:limit]
                    container[f"{key}_count"] = len(items)
                    container[f"{key}_truncated"] = True

            preview(result, "missing_ids", 8)
            for table in result["tables"].values():
                preview(table, "entries", 4)
            for need in result.get("needs", []):
                for key in ("candidates", "conflicts", "overrides", "avoided", "lock_candidates"):
                    preview(need, key, 1)
        return result
    except Exception as exc:
        return error_response(exc)


def _schematic_at_git_ref(schematic: Path, ref: str, directory: Path) -> Path:
    """``schematic``, every sub-sheet it reaches and its .kicad_pro as committed at ``ref``."""
    if not ref.strip() or ref.startswith("-"):
        raise ValueError("before_git_ref must name a commit, branch or tag")
    root = schematic.parent

    def show(relative: str) -> bytes | None:
        return git_show(root, ref, relative)

    pending, seen = [schematic.name], set()
    while pending:
        relative = pending.pop()
        if relative in seen:
            continue
        seen.add(relative)
        data = show(relative)
        if data is None:
            raise ValueError(f"cannot read {relative} at {ref}")
        target = (directory / relative).resolve()
        if not target.is_relative_to(directory.resolve()):
            raise ValueError(f"sub-sheet {relative} lies outside the root schematic's directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        for name in referenced_sheet_names(data):
            child_file = sheet_file(target.parent, name, directory)
            if not child_file.is_relative_to(directory.resolve()):
                raise ValueError(f"sub-sheet {name} lies outside the root schematic's directory")
            pending.append(child_file.relative_to(directory).as_posix())
    project = show(schematic.with_suffix(".kicad_pro").name)
    if project is not None:
        (directory / schematic.with_suffix(".kicad_pro").name).write_bytes(project)
    return directory / schematic.name


@mcp.tool()
def diff_schematic_files(schematic_path: str, before_schematic_path: str | None = None,
                         before_git_ref: str | None = None,
                         limit: SliceMaxItems = 20) -> dict[str, Any]:
    """Semantic diff of a schematic (with its sub-sheets) against an earlier one.

    The earlier one is ``before_schematic_path``, or ``schematic_path`` as committed at
    ``before_git_ref``. Parts match by symbol UUID, so re-annotation reads as a reference change.
    Layers: parts, connectivity (pins joined per net, no-connects, PWR_FLAG), net_naming
    (names, netclass), presentation (poses, wires, labels, groups). ``fresh`` reports semantic handoff freshness.
    Lists are capped at ``limit``.
    """
    try:
        schematic = resolve_schematic_path(schematic_path)
        if (before_schematic_path is None) == (before_git_ref is None):
            raise ValueError("give exactly one of before_schematic_path or before_git_ref")
        if not 1 <= int(limit) <= 500:
            raise ValueError("limit must be between 1 and 500")
        with tempfile.TemporaryDirectory(prefix="kicad-auto-sch-diff-") as scratch:
            if before_git_ref is not None:
                before = _schematic_at_git_ref(schematic, before_git_ref, Path(scratch))
                before_label = f"{before_git_ref}:{schematic.name}"
            else:
                before = resolve_schematic_path(before_schematic_path or "")
                before_label = str(before)
            diff = diff_schematic_projections(schematic_projection(before),
                                              schematic_projection(schematic), "semantic_handoff", int(limit))
        # Component keys are symbol UUIDs; the model reads references.
        affected = diff.pop("affected_components", None)
        if affected:
            diff["affected_references"] = sorted(set(affected.values()))
        if "mechanical_additions" in diff:
            diff["mechanical_additions"] = {
                "references": diff["mechanical_additions"]["references"]}
        return {"success": True, "schema_version": "schematic_semantic_diff.v2",
                "before": before_label, "after": str(schematic), **diff,
                "response_profile": "compact"}
    except Exception as exc:
        return error_response(exc)


__all__ = [name for name in globals() if not name.startswith("__")]
