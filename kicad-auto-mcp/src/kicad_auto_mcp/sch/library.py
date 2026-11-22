from __future__ import annotations

import os
import re
import json
import secrets
import time
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any


from copy import deepcopy
from ..core.errors import KicadAutoError, as_typed
from . import global_library
from ..core.profiling import stage

from ..core.sexpr_lite import child as _first, children as _children, loads, tag as _tag
from .pins import pin_definitions
from ..core.fileio import write_json_atomic
from ..core.hash_utils import (GENERIC_PART_EVIDENCE_HASH, canonical_json_sha256,
                               component_binding_key, file_sha256, non_mpn_reason, same_mpn)
from .library_index import (_build_index, _exact_library_item, _normalized_token, _selector_tokens,
                            _symbol_index, _tokens_match)
from ..core.library_tables import kicad_config_version, resolve_effective_library_tables


_FOOTPRINT_INFO_CACHE: dict[tuple[str, str, str, str], tuple[int, dict[str, Any]]] = {}
_SYMBOL_INFO_CACHE: dict[tuple[str, str, str, str], tuple[int, dict[str, Any]]] = {}
_SYMBOL_LIBRARY_CACHE: dict[str, "SymbolLibraryDocument"] = {}
_SYMBOL_LIBRARY_CACHE_LIMIT = 16
_FILE_SHA256_CACHE: dict[str, tuple[int, int, str]] = {}
_RESOLUTION_RECEIPTS: dict[str, dict[str, Any]] = {}
# A receipt is an opaque token, so it still expires; staleness itself is caught on consumption,
# which revalidates the table, index, resource and binding hashes.  The lifetime therefore only has
# to outlast one generation run from library_contract to the last topology/footprint write.
RECEIPT_TTL_ENV = "KICAD_AUTO_FOOTPRINT_RECEIPT_TTL_SECONDS"
DEFAULT_RECEIPT_TTL_SECONDS = 24 * 60 * 60


def receipt_ttl_seconds() -> int:
    """Footprint-resolution receipt lifetime: 24 h unless the environment overrides it."""
    raw = os.environ.get(RECEIPT_TTL_ENV, "").strip()
    if not raw:
        return DEFAULT_RECEIPT_TTL_SECONDS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{RECEIPT_TTL_ENV} must be a positive integer of seconds") from exc
    if value <= 0:
        raise ValueError(f"{RECEIPT_TTL_ENV} must be a positive integer of seconds")
    return value


class FootprintResolutionReceiptError(KicadAutoError, ValueError):
    """A machine-readable refusal to consume a footprint-resolution receipt."""

    def __init__(self, diagnostic: dict[str, Any]):
        self.diagnostic = diagnostic
        super().__init__("footprint_resolution_receipt_refused",
                         str(diagnostic.get("message") or diagnostic.get("status")),
                         diagnostic=diagnostic)


def _receipt_project_root(project_path: str | Path | None) -> Path | None:
    """Use the KiCad project directory as the durable receipt namespace.

    A writer passes a schematic path while resolution normally receives a project path.
    Both therefore resolve to the same nearest .kicad_pro directory (or the immediate
    directory for a deliberately project-less test/workspace).
    """
    if project_path is None:
        return None
    candidate = Path(project_path).resolve()
    directory = candidate if candidate.is_dir() else candidate.parent
    for parent in (directory, *directory.parents):
        if any(parent.glob("*.kicad_pro")):
            return parent
    return directory


def _receipt_path(resolution_id: str, project_path: str | Path | None) -> Path | None:
    root = _receipt_project_root(project_path)
    return None if root is None else root / ".kicad-auto" / "footprint-resolution-receipts" / f"{resolution_id}.json"


def _receipt_digest(receipt: dict[str, Any]) -> str:
    payload = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    return canonical_json_sha256(payload)


def _cached_file_sha256(path: str | Path) -> str:
    """``file_sha256`` memoized by (mtime, size); library files are hashed on every search."""
    resolved = Path(path).resolve()
    stat = resolved.stat()
    cached = _FILE_SHA256_CACHE.get(str(resolved))
    if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
        return cached[2]
    value = file_sha256(resolved)
    _FILE_SHA256_CACHE[str(resolved)] = (stat.st_mtime_ns, stat.st_size, value)
    return value


def _binding_contract_sha256(binding: dict[str, Any]) -> str:
    return canonical_json_sha256({key: binding[key] for key in (
        "binding_id", "exact_mpn", "binding_key", "symbol_lib_id", "footprint_lib_id", "contract",
    )})


def _persist_resolution_receipt(receipt: dict[str, Any], project_path: str | Path | None) -> None:
    path = _receipt_path(receipt["resolution_id"], project_path)
    if path is not None:
        write_json_atomic(path, receipt)


def _load_resolution_receipt(resolution_id: str, project_path: str | Path | None) -> dict[str, Any] | None:
    receipt = _RESOLUTION_RECEIPTS.get(resolution_id)
    if receipt is not None:
        return receipt.copy()
    path = _receipt_path(resolution_id, project_path)
    if path is None or not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict) or loaded.get("receipt_sha256") != _receipt_digest(loaded):
        return None
    _RESOLUTION_RECEIPTS[resolution_id] = loaded
    return loaded.copy()


_CATEGORY_LIBRARY_RULES = {
    # Custom/organization libraries are allowed unless intent pins an exact library. Known
    # category libraries remain mutually exclusive so a matching pad count cannot cross classes.
    "resistor": {"forbidden": ("fuse", "capacitor", "inductor", "diode", "led", "connector")},
    "capacitor": {"forbidden": ("resistor", "fuse", "inductor", "diode", "led", "connector")},
    "inductor": {"forbidden": ("resistor", "fuse", "capacitor", "diode", "led", "connector")},
    "fuse": {"forbidden": ("resistor", "capacitor", "inductor", "diode", "led", "connector")},
    "diode": {"forbidden": ("resistor", "fuse", "capacitor", "inductor", "connector")},
    "led": {"forbidden": ("resistor", "fuse", "capacitor", "inductor", "connector")},
}


def _component_category(symbol_lib_id: str, intent: dict[str, Any]) -> str | None:
    explicit = str(intent.get("component_category") or intent.get("category") or "").strip().casefold()
    aliases = {"r": "resistor", "res": "resistor", "c": "capacitor", "cap": "capacitor",
               "l": "inductor", "ind": "inductor", "f": "fuse", "d": "diode"}
    if explicit:
        return aliases.get(explicit, explicit)
    library, _, name = symbol_lib_id.partition(":")
    if library == "Device":
        prefix = name.split("_", 1)[0].casefold()
        return aliases.get(prefix)
    return None


def _package_hard_filter(symbol_lib_id: str, footprint: dict[str, Any],
                         intent: dict[str, Any]) -> list[str]:
    """Return every violated category/library/package/geometry hard constraint."""
    lib_id = str(footprint.get("lib_id", ""))
    nickname, _, _ = lib_id.partition(":")
    normalized_library = _normalized_token(nickname)
    reasons: list[str] = []

    candidate_lib_ids = intent.get("candidate_lib_ids")
    if candidate_lib_ids:
        values = (candidate_lib_ids if isinstance(candidate_lib_ids, list)
                  else [candidate_lib_ids])
        if lib_id not in {str(value) for value in values}:
            reasons.append("candidate_lib_ids")

    requested_libraries = (intent.get("allowed_libraries") or intent.get("footprint_libraries") or
                           intent.get("footprint_library") or intent.get("library"))
    if requested_libraries:
        values = requested_libraries if isinstance(requested_libraries, list) else [requested_libraries]
        allowed = {_normalized_token(value) for value in values if str(value).strip()}
        if allowed and normalized_library not in allowed:
            reasons.append("library")

    category = _component_category(symbol_lib_id, intent)
    rule = _CATEGORY_LIBRARY_RULES.get(category or "")
    if rule:
        if any(token in normalized_library for token in rule["forbidden"]):
            reasons.append("category")

    package_family = str(intent.get("package_family", "")).strip()
    if package_family and not _tokens_match(package_family, lib_id):
        reasons.append("package_family")

    desired_count = intent.get("pad_count") or intent.get("pin_count")
    if desired_count is not None and footprint.get("pad_count") != int(desired_count):
        reasons.append("pad_count")
    desired_pitch = intent.get("pitch_mm")
    if desired_pitch is not None and not any(
            abs(float(desired_pitch) - float(pitch)) <= 0.02
            for pitch in footprint.get("pitch_candidates_mm", [])):
        reasons.append("pitch")
    desired_body = intent.get("body_size_mm") or intent.get("body_size")
    if desired_body is not None:
        desired = ([float(desired_body["x"]), float(desired_body["y"])]
                   if isinstance(desired_body, dict) else [float(value) for value in desired_body])
        actual = footprint.get("body_size_mm")
        if (len(desired) != 2 or not actual or
                not (all(abs(desired[i] - actual[i]) <= 0.25 for i in range(2)) or
                     all(abs(desired[i] - actual[1 - i]) <= 0.25 for i in range(2)))):
            reasons.append("body_size")
    wants_ep = intent.get("exposed_pad")
    if wants_ep is True and not footprint.get("has_exposed_pad"):
        reasons.append("exposed_pad")
    if wants_ep is False and footprint.get("has_exposed_pad"):
        reasons.append("unexpected_exposed_pad")
    return sorted(set(reasons))


def _require_real_mpn(exact_mpn: str | None, symbol_lib_id: str | None,
                      footprint_lib_id: str | None = None) -> None:
    reason = non_mpn_reason(exact_mpn, symbol_lib_id, footprint_lib_id)
    if reason:
        raise ValueError(f"not_an_exact_mpn: {reason}; omit exact_mpn (null) for a generic part")


def _publish_resolved_component(mpn: str, symbol: dict[str, Any], footprint: dict[str, Any],
                                contract: dict[str, Any], resolution_mode: str) -> dict[str, Any]:
    symbol_record = global_library.publish_kicad_resource(
        mpn, "symbol", symbol["lib_id"], symbol["path"],
        {key: symbol[key] for key in ("properties", "pins", "units", "extends") if key in symbol},
        table_source=symbol["table_source"],
    )
    footprint_record = global_library.publish_kicad_resource(
        mpn, "footprint", footprint["lib_id"], footprint["path"],
        {key: footprint[key] for key in ("pad_count", "physical_pad_primitive_count", "pads",
                                         "pitch_candidates_mm", "exposed_pad_numbers",
                                         "has_exposed_pad", "body_size_mm") if key in footprint},
        table_source=footprint["table_source"],
    )
    binding = global_library.publish_kicad_binding(
        mpn, symbol_record["resource_id"], footprint_record["resource_id"],
        contract, resolution_mode,
    )
    return _global_library_view(binding)


_GLOBAL_LIBRARY_VIEW_FIELDS = ("binding_id", "binding_key", "exact_mpn", "symbol_lib_id",
                               "footprint_lib_id", "symbol_resource_id", "footprint_resource_id",
                               "symbol_resource_sha256", "footprint_resource_sha256",
                               "component_binding")


def _global_library_view(binding: dict[str, Any]) -> dict[str, Any]:
    """How a batch result cites the global binding it used or published."""
    return {field: binding[field] for field in _GLOBAL_LIBRARY_VIEW_FIELDS}


def _resolve_global_binding(mpn: str, symbol_lib_id: str, intent: dict[str, Any],
                            project_path: str | Path | None) -> dict[str, Any] | None:
    if not mpn:
        return None
    for binding in global_library.find_kicad_bindings(
            mpn, symbol_lib_id,
            exclude_origin_prefixes=intent.get("exclude_global_origin_prefixes")):
        footprint_lib_id = str(binding.get("footprint_lib_id", ""))
        symbol_item = _exact_library_item("symbol", symbol_lib_id, project_path)
        footprint_item = _exact_library_item("footprint", footprint_lib_id, project_path)
        if not symbol_item or not footprint_item:
            continue
        evidence = binding.get("resource_evidence")
        if not isinstance(evidence, dict):
            continue
        symbol_summary = evidence.get("symbol_summary")
        footprint_summary = evidence.get("footprint_summary")
        if not isinstance(symbol_summary, dict) or not isinstance(footprint_summary, dict):
            continue
        symbol_sha256 = str(evidence.get("symbol_sha256") or "")
        footprint_sha256 = str(evidence.get("footprint_sha256") or "")
        if (not symbol_sha256 or not footprint_sha256 or
                _cached_file_sha256(symbol_item["path"]) != symbol_sha256 or
                _cached_file_sha256(footprint_item["path"]) != footprint_sha256):
            continue
        contract = binding.get("contract")
        allowances = sorted(str(number) for number in
                            (intent.get("allowed_unconnected_pad_numbers") or []))
        if (not isinstance(contract, dict) or not contract.get("valid") or
                contract.get("symbol_lib_id") != symbol_lib_id or
                contract.get("footprint_lib_id") != footprint_lib_id or
                sorted(str(number) for number in
                       (contract.get("allowed_unconnected_pad_numbers") or [])) != allowances):
            continue
        symbol = {**symbol_item, **symbol_summary, "lib_id": symbol_lib_id}
        footprint = {**footprint_item, **footprint_summary, "lib_id": footprint_lib_id}
        if _package_hard_filter(symbol_lib_id, footprint, intent):
            continue
        return {"binding": binding, "symbol": symbol, "footprint": footprint,
                "contract": contract, "table_source": footprint_item["table_source"],
                "validation_mode": "trusted_global_binding_fingerprint_v1",
                "symbol_sha256": symbol_sha256, "footprint_sha256": footprint_sha256}
    return None


def _global_binding_exclusions(mpn: str, symbol_lib_id: str) -> dict[str, Any]:
    """Footprints a global retirement forbids for this exact MPN and symbol."""
    if not mpn:
        return {"symbol": None, "footprints": {}}
    return global_library.retired_binding_exclusions(mpn, symbol_lib_id)


def _retired_global_binding(mpn: str, symbol_lib_id: str,
                            footprint_lib_id: str) -> dict[str, Any] | None:
    exclusions = _global_binding_exclusions(mpn, symbol_lib_id)
    return exclusions["symbol"] or exclusions["footprints"].get(footprint_lib_id)


def _materialize_global_component_reference(mpn: str,
                                            project_path: str | Path | None) -> str | None:
    if not project_path:
        return None
    project = Path(project_path).expanduser().resolve()
    project_root = project.parent if project.suffix else project
    reference = global_library.materialize_component_reference(mpn, project_root)
    return reference.get("reference_path")


# A KiCad footprint states its description and tags in the file header, before the geometry.
# Reading the whole of 15k .kicad_mod files to find them would cost more than the rest of the
# index build put together.


_SYMBOL_BLOCK_RE = re.compile(r'\(symbol\s+"([^"]+)"')


def block_end(text: str, start: int) -> int:
    """Return the offset just past the s-expression opening at ``start``."""
    depth = 0
    index = start
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            index += 1
            while index < length and text[index] != '"':
                index += 2 if text[index] == "\\" else 1
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return length


def top_level_symbol_spans(text: str) -> dict[str, tuple[int, int]]:
    """Locate each library-level symbol block by name without parsing the whole file."""
    spans: dict[str, tuple[int, int]] = {}
    position = 0
    while True:
        match = _SYMBOL_BLOCK_RE.search(text, position)
        if match is None:
            return spans
        end = block_end(text, match.start())
        # Sub-unit definitions ("R_0_1") live inside their parent block, so resuming the search at
        # the end of each accepted block keeps this to the library's own symbols.
        spans.setdefault(match.group(1), (match.start(), end))
        position = end


class SymbolLibraryDocument:
    """One KiCad symbol library, parsed one requested symbol at a time.

    ``loads`` over a whole library costs ~0.5 s and retains ~26 MB for a 2.4 MB
    Device.kicad_sym, while resolving a symbol out of the parsed tree costs ~2 ms.  Reading every
    lib_id from its own full parse therefore dominated batch symbol placement.  Blocks are located
    once with a paren scan (~0.2 s) and only the requested symbol is parsed (~1 ms).
    """

    def __init__(self, path: Path, mtime_ns: int) -> None:
        self.mtime_ns = mtime_ns
        with stage("parse"):
            self._text = path.read_text(encoding="utf-8")
            self._spans = top_level_symbol_spans(self._text)
        self._symbols: dict[str, list[Any] | None] = {}

    def symbol(self, name: str) -> list[Any] | None:
        """Return the library-level symbol block, or None when the library has no such symbol."""
        if name in self._symbols:
            return self._symbols[name]
        with stage("parse"):
            span = self._spans.get(name)
            if span is not None:
                parsed = loads(self._text[span[0]:span[1]])
            else:
                # A library that does not follow KiCad's own block layout still has to resolve.  The
                # full parse is not retained, so an unscannable file costs time rather than memory.
                document = loads(self._text)
                parsed = next((item for item in _children(document, "symbol")
                               if len(item) > 1 and str(item[1]) == name), None)
        self._symbols[name] = parsed
        return parsed


def _symbol_library_document(path: Path, mtime_ns: int) -> SymbolLibraryDocument:
    key = str(path)
    cached = _SYMBOL_LIBRARY_CACHE.get(key)
    if cached is not None and cached.mtime_ns == mtime_ns:
        return cached
    document = SymbolLibraryDocument(path, mtime_ns)
    _SYMBOL_LIBRARY_CACHE.pop(key, None)
    while len(_SYMBOL_LIBRARY_CACHE) >= _SYMBOL_LIBRARY_CACHE_LIMIT:
        _SYMBOL_LIBRARY_CACHE.pop(next(iter(_SYMBOL_LIBRARY_CACHE)))
    _SYMBOL_LIBRARY_CACHE[key] = document
    return document


def symbol_info(lib_id: str, project_path: str | Path | None = None,
                _index: dict[str, Any] | None = None) -> dict[str, Any]:
    match = (next((item for item in _index["items"] if item["lib_id"] == lib_id), None)
             if _index is not None else None)
    if match is None:
        match = _exact_library_item("symbol", lib_id, project_path)
    if not match:
        raise ValueError(f"symbol not found: {lib_id}")
    path = Path(match["path"])
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError as exc:
        raise ValueError(f"symbol not readable: {lib_id}") from exc
    cache_key = (str(path), lib_id, str(match.get("table_source", "")),
                 str(match.get("table_path", "")))
    cached = _SYMBOL_INFO_CACHE.get(cache_key)
    if cached and cached[0] == mtime_ns:
        return cached[1]
    symbol, inheritance_chain = resolved_symbol(
        _symbol_library_document(path, mtime_ns), match["name"],
    )
    result = {
        **match,
        "extends": inheritance_chain[-2] if len(inheritance_chain) > 1 else None,
        "inheritance_chain": inheritance_chain,
        "inheritance_expanded": len(inheritance_chain) > 1,
        "properties": {str(item[1]): str(item[2]) for item in _children(symbol, "property") if len(item) >= 3},
        "pins": pin_definitions(symbol),
    }
    _SYMBOL_INFO_CACHE[cache_key] = (mtime_ns, result)
    return result


def resolved_symbol(document: SymbolLibraryDocument, name: str,
                     stack: tuple[str, ...] = ()) -> tuple[list[Any], list[str]]:
    """Flatten a KiCad library alias into a self-contained symbol definition."""
    if name in stack:
        raise ValueError(f"cyclic symbol inheritance: {' -> '.join((*stack, name))}")
    symbol = document.symbol(name)
    if symbol is None:
        raise ValueError(f"inherited base symbol not found: {name}")
    extends = _first(symbol, "extends")
    if not extends or len(extends) < 2:
        return deepcopy(symbol), [name]

    base_name = str(extends[1])
    resolved, chain = resolved_symbol(document, base_name, (*stack, name))
    derived_properties = {
        str(item[1]): deepcopy(item)
        for item in _children(symbol, "property")
        if len(item) >= 3
    }
    merged: list[Any] = [deepcopy(resolved[0]), name]
    replaced: set[str] = set()
    for item in resolved[2:]:
        if isinstance(item, list) and item and _tag(item[0]) == "property" and len(item) >= 3:
            property_name = str(item[1])
            if property_name in derived_properties:
                merged.append(derived_properties[property_name])
                replaced.add(property_name)
                continue
        merged.append(deepcopy(item))
    merged.extend(node for key, node in derived_properties.items() if key not in replaced)
    for item in _children(merged, "symbol"):
        if len(item) > 1 and str(item[1]).startswith(base_name + "_"):
            item[1] = name + str(item[1])[len(base_name):]
    return merged, [*chain, name]


def symbol_definition(lib_id: str, project_path: str | Path | None = None) -> list[Any]:
    """Return a self-contained installed symbol definition for schematic embedding."""
    match = next((item for item in _symbol_index(project_path) if item["lib_id"] == lib_id), None)
    if not match:
        raise ValueError(f"symbol not found: {lib_id}")
    path = Path(match["path"])
    symbol, _ = resolved_symbol(
        _symbol_library_document(path, path.stat().st_mtime_ns), match["name"],
    )
    result = deepcopy(symbol)
    result[1] = lib_id
    return result


def _points_bbox(points: list[tuple[float, float]]) -> dict[str, float] | None:
    if not points:
        return None
    return {"min_x_mm": min(point[0] for point in points), "min_y_mm": min(point[1] for point in points),
            "max_x_mm": max(point[0] for point in points), "max_y_mm": max(point[1] for point in points)}


def footprint_info(lib_id: str, project_path: str | Path | None = None,
                   _index: dict[str, Any] | None = None) -> dict[str, Any]:
    match = (next((item for item in _index["items"] if item["lib_id"] == lib_id), None)
             if _index is not None else None)
    if match is None:
        match = _exact_library_item("footprint", lib_id, project_path)
    if not match:
        raise ValueError(f"footprint not found: {lib_id}")
    return _resolved_footprint_info(lib_id, match)


def footprint_assembly_attributes(lib_id: str, project_path: Path) -> dict[str, bool]:
    """Inherit assembly flags only from a footprint the project can resolve."""
    match = _exact_library_item("footprint", lib_id, project_path)
    if match is None:
        return {}
    return _resolved_footprint_info(lib_id, match)["assembly_attributes"]


def _resolved_footprint_info(lib_id: str, match: dict[str, Any]) -> dict[str, Any]:
    path = Path(match["path"])
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError as exc:
        raise ValueError(f"footprint not readable: {lib_id}") from exc
    cache_key = (str(path), lib_id, str(match.get("table_source", "")),
                 str(match.get("table_path", "")))
    cached = _FOOTPRINT_INFO_CACHE.get(cache_key)
    if cached and cached[0] == mtime_ns:
        return cached[1]
    with stage("parse"):
        parsed = loads(path.read_text(encoding="utf-8"))
    pads = []
    for pad in _children(parsed, "pad"):
        if len(pad) < 4:
            continue
        at, size, drill = _first(pad, "at"), _first(pad, "size"), _first(pad, "drill")
        pads.append({
            "number": str(pad[1]), "type": _tag(pad[2]), "shape": _tag(pad[3]),
            "position": [float(at[1]), float(at[2])] if at and len(at) >= 3 else None,
            "size": [float(size[1]), float(size[2])] if size and len(size) >= 3 else None,
            "drill": float(drill[1]) if drill and len(drill) >= 2 and isinstance(drill[1], (int, float)) else None,
        })
    numbered = [pad for pad in pads if pad["number"]]
    xs = sorted({pad["position"][0] for pad in numbered if pad["position"]})
    ys = sorted({pad["position"][1] for pad in numbered if pad["position"]})
    deltas = [round(b - a, 4) for axis in (xs, ys) for a, b in zip(axis, axis[1:]) if b > a]
    pad_numbers = {pad["number"] for pad in pads if pad["number"]}
    exposed = [pad["number"] for pad in pads if pad["number"].upper() in {"EP", "E", "PAD"}]
    has_exposed_pad = bool(exposed or re.search(
        r"(?:^|[_-])(?:\d+)?EP(?:\d|[_-]|$)", match["name"], re.I,
    ))
    layer_points: dict[str, list[tuple[float, float]]] = {"F.Fab": [], "F.CrtYd": []}
    for tag in ("fp_rect", "fp_line", "fp_poly"):
        for graphic in _children(parsed, tag):
            layer = _first(graphic, "layer")
            if not layer or len(layer) < 2 or str(layer[1]) not in layer_points:
                continue
            collected = layer_points[str(layer[1])]
            for point_tag in ("start", "end"):
                point = _first(graphic, point_tag)
                if point and len(point) >= 3:
                    collected.append((float(point[1]), float(point[2])))
            points = _first(graphic, "pts")
            if points:
                collected.extend(
                    (float(point[1]), float(point[2]))
                    for point in _children(points, "xy") if len(point) >= 3
                )
    fab_points = layer_points["F.Fab"]
    body_size = None
    if fab_points:
        body_size = [round(max(point[0] for point in fab_points) - min(point[0] for point in fab_points), 4),
                     round(max(point[1] for point in fab_points) - min(point[1] for point in fab_points), 4)]
    flags = {str(flag) for flag in (_first(parsed, "attr") or [])[1:]}
    assembly = {"in_bom": "exclude_from_bom" not in flags,
                "in_pos_files": "exclude_from_pos_files" not in flags}
    result = {**match, "assembly_attributes": assembly, "pads": pads, "pad_count": len(pad_numbers),
              "physical_pad_primitive_count": len(pads),
              "pitch_candidates_mm": sorted(set(deltas)), "exposed_pad_numbers": exposed,
              "has_exposed_pad": has_exposed_pad,
              "body_size_mm": body_size,
              "fab_bbox_mm": _points_bbox(fab_points),
              "courtyard_bbox_mm": _points_bbox(layer_points["F.CrtYd"])}
    _FOOTPRINT_INFO_CACHE[cache_key] = (mtime_ns, result)
    return result


def validate_symbol_footprint_contract(
    symbol_lib_id: str,
    footprint_lib_id: str,
    allowed_unconnected_pad_numbers: list[str] | None = None,
    project_path: str | Path | None = None,
    _symbol_index_data: dict[str, Any] | None = None,
    _footprint_index_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Conservatively validate whether a footprint can be assigned to a symbol.

    Installed inheritance is expanded before this function runs. Multi-unit symbols
    and hidden power pins remain blocked because those cases need schematic-level
    semantic expansion before a numeric pin/pad comparison can be authoritative.
    Numbered mechanical or NC pads must be acknowledged explicitly instead of being
    silently accepted as extras.
    """
    symbol = symbol_info(symbol_lib_id, project_path, _symbol_index_data)
    footprint = footprint_info(footprint_lib_id, project_path, _footprint_index_data)
    return validate_symbol_footprint_data(
        symbol_lib_id, footprint_lib_id, symbol, footprint,
        allowed_unconnected_pad_numbers,
    )


def validate_symbol_footprint_data(
    symbol_lib_id: str,
    footprint_lib_id: str,
    symbol: dict[str, Any],
    footprint: dict[str, Any],
    allowed_unconnected_pad_numbers: list[str] | None = None,
) -> dict[str, Any]:
    """Validate already parsed definitions so candidate scans do not reread files."""
    allowed_unconnected = {str(number) for number in (allowed_unconnected_pad_numbers or [])}
    pin_numbers = {str(pin["number"]) for pin in symbol["pins"] if str(pin["number"]) != "~"}
    pad_numbers = {str(pad["number"]) for pad in footprint["pads"] if str(pad["number"])}
    duplicate_pads = sorted({number for number in pad_numbers if sum(1 for pad in footprint["pads"] if str(pad["number"]) == number) > 1})
    missing_pads = sorted(pin_numbers - pad_numbers)
    extra_pads = sorted(pad_numbers - pin_numbers - allowed_unconnected)
    unknown_allowances = sorted(allowed_unconnected - pad_numbers)
    units = sorted({int(pin["unit"]) for pin in symbol["pins"] if int(pin["unit"]) > 0})
    hidden_power_pins = sorted({
        str(pin["number"])
        for pin in symbol["pins"]
        if pin.get("hidden") and pin.get("type") in {"power_in", "power_out"}
    })
    issues = []
    if len(units) > 1:
        issues.append({
            "code": "multi_unit_symbol_unsupported", "blocking": True, "units": units,
            "note": "unit allocation and shared pins require schematic-level validation",
        })
    if hidden_power_pins:
        issues.append({
            "code": "hidden_power_pins_unsupported", "blocking": True,
            "numbers": hidden_power_pins,
            "note": "implicit power connectivity must be expanded before assignment approval",
        })
    if missing_pads:
        issues.append({"code": "symbol_pins_without_pads", "blocking": True, "numbers": missing_pads})
    if extra_pads:
        issues.append({"code": "footprint_pads_without_symbol_pins", "blocking": True, "numbers": extra_pads})
    if duplicate_pads:
        issues.append({"code": "duplicate_pad_numbers", "blocking": False, "numbers": duplicate_pads, "note": "may be intentional for stacked or thermal pads"})
    if unknown_allowances:
        issues.append({
            "code": "allowed_unconnected_pads_not_found", "blocking": True,
            "numbers": unknown_allowances,
        })
    return {
        "valid": not any(issue["blocking"] for issue in issues),
        "symbol_lib_id": symbol_lib_id,
        "footprint_lib_id": footprint_lib_id,
        "symbol_pin_numbers": sorted(pin_numbers),
        "footprint_pad_numbers": sorted(pad_numbers),
        "allowed_unconnected_pad_numbers": sorted(allowed_unconnected),
        "contract_mode": "exact_numbers_with_explicit_unconnected_pads",
        "issues": issues,
    }


PACKAGE_SELECTOR_KEYS = ("manufacturer_package_code", "approximate_name", "package_family")


def _candidate_shortlist(items: list[dict[str, Any]], intent: dict[str, Any],
                         symbol_default: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select cheap name-level candidates before any footprint file is opened.

    An MPN normally does not occur in KiCad's generic footprint library.  Treating a
    missing MPN as permission to parse every installed footprint turned a typo into a
    multi-minute operation.  We instead use the package-level selectors and, when
    none are available, only retain the symbol default for validation.

    Returns the shortlist plus the selector diagnostics a caller needs to correct an intent that
    matched nothing.
    """
    explicit = intent.get("candidate_lib_ids")
    if explicit:
        values = {str(value) for value in
                  (explicit if isinstance(explicit, list) else [explicit])}
        shortlist = [item for item in items if item["lib_id"] in values]
        return shortlist, {"selector_mode": "candidate_lib_ids",
                           "selectors_used": sorted(values),
                           "unknown_candidate_lib_ids": sorted(
                               values - {item["lib_id"] for item in shortlist})}

    exact_mpn = _normalized_token(intent.get("exact_mpn", ""))
    package_keys = [key for key in PACKAGE_SELECTOR_KEYS
                    if len(_normalized_token(intent.get(key, ""))) >= 3]
    # An exact MPN match is useful, but its absence must never cause a full-library
    # fuzzy scan.  Package evidence is the safe fallback.
    exact_matches = [item for item in items
                     if exact_mpn and exact_mpn in _normalized_token(item["lib_id"])]
    if exact_matches:
        selectors = {"exact_mpn": str(intent.get("exact_mpn", ""))}
    else:
        selectors = {key: str(intent.get(key, "")) for key in package_keys}
    diagnostics = {"selector_mode": "exact_mpn" if exact_matches else "package_selectors",
                   "selectors_used": selectors}
    if not selectors:
        shortlist = [item for item in items if item["lib_id"] == symbol_default]
        diagnostics["selector_mode"] = "symbol_default_only"
        diagnostics["symbol_default"] = symbol_default or None
        return shortlist, diagnostics
    shortlist = [item for item in items
                 if item["lib_id"] == symbol_default
                 or any(_tokens_match(value, item["lib_id"]) for value in selectors.values())]
    return shortlist, diagnostics


def _selector_match_quality(selector: Any, lib_id: str) -> tuple[int, int]:
    """Score how precisely a package selector matched a library id.

    Imperial and metric size codes collide inside KiCad's names: ``0603`` occurs in both
    ``R_0603_1608Metric`` (the imperial size the caller asked for) and ``R_0201_0603Metric``
    (an 0201 part whose metric suffix happens to read 0603).  Exact token equality and an
    earlier token position both indicate the caller's own size field, so rank on those before
    falling back to generic name similarity.
    """
    wanted = _selector_tokens(selector)
    if not wanted:
        return (0, 0)
    available = _selector_tokens(lib_id)
    exact, earliest = 0, len(available)
    for token in wanted:
        for index, candidate in enumerate(available):
            if candidate == token:
                exact += 1
                earliest = min(earliest, index)
                break
            if token in candidate:
                earliest = min(earliest, index)
                break
    return (exact, -earliest)


def _category_library_affinity(symbol_lib_id: str, intent: dict[str, Any], lib_id: str) -> int:
    """Prefer the footprint library named after the component's own class.

    ``LED_SMD`` and ``Diode_SMD`` both legitimately hold LED packages, so this stays a ranking
    preference rather than another hard filter.
    """
    category = _component_category(symbol_lib_id, intent)
    if not category:
        return 0
    nickname, _, _ = lib_id.partition(":")
    return 1 if _normalized_token(category) in _normalized_token(nickname) else 0


def _resolution_diagnostics(resolved: bool, selectors: dict[str, Any], shortlist_size: int,
                            rejected_by: Counter[str], symbol_default: str,
                            retired: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Explain an empty candidate list well enough to correct the intent without probing.

    A bare ``no_hard_filtered_candidate`` forces the caller to guess whether the intent selected
    nothing, selected the wrong package, or was rejected by geometry.  Those three cases need
    different corrections, so name which one happened.
    """
    if resolved:
        blocker_code = None
    elif shortlist_size == 0:
        blocker_code = ("no_matching_candidate_lib_id"
                        if selectors.get("selector_mode") == "candidate_lib_ids"
                        else "no_package_selector_matched_any_footprint"
                        if selectors.get("selectors_used")
                        else "intent_has_no_package_selector")
    else:
        blocker_code = "all_shortlisted_candidates_rejected_by_hard_filter"
    return {
        "schema_version": "footprint_resolution_diagnostics.v1",
        "blocker_code": blocker_code,
        "shortlist_candidates": shortlist_size,
        "rejected_by": dict(sorted(rejected_by.items())),
        "symbol_default_footprint": symbol_default or None,
        **({"retired_global_bindings": retired} if retired else {}),
        **selectors,
    }


def resolve_footprint_candidates(symbol_lib_id: str, intent: dict[str, Any],
                                 project_path: str | Path | None = None,
                                 limit: int = 20,
                                 _footprint_index: dict[str, Any] | None = None,
                                 _symbol_index_data: dict[str, Any] | None = None,
                                 _contract_cache: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] | None = None,
                                 _symbol_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Hard-filter category, library, package and geometry before ranking candidates."""
    started_at = time.monotonic()
    symbol = _symbol_data or symbol_info(symbol_lib_id, project_path, _symbol_index_data)
    symbol_default = str(symbol.get("properties", {}).get("Footprint", "")).strip()
    exact_mpn = str(intent.get("exact_mpn", "")).strip()
    exclusions = _global_binding_exclusions(exact_mpn, symbol_lib_id)
    if exclusions["symbol"]:
        raise ValueError(f"global_binding_retired: symbol {symbol_lib_id} is retired for exact MPN "
                         f"{exact_mpn}: {exclusions['symbol'].get('retired_reason')}")
    retired_footprints = exclusions["footprints"]
    default_item = (_exact_library_item("footprint", symbol_default, project_path)
                    if symbol_default and symbol_default not in retired_footprints else None)
    if default_item:
        default_info = footprint_info(symbol_default, project_path, _footprint_index)
        hard_reasons = _package_hard_filter(symbol_lib_id, default_info, intent)
        contract = validate_symbol_footprint_data(
            symbol_lib_id, symbol_default, symbol, default_info,
            intent.get("allowed_unconnected_pad_numbers"),
        )
        if not hard_reasons and contract["valid"]:
            return {
                "success": True, "intent": intent, "symbol_lib_id": symbol_lib_id,
                "resolution_mode": "validated_symbol_default",
                "library_index_hash": (_footprint_index or {}).get("library_index_hash"),
                "library_table_hash": resolve_effective_library_tables(
                    project_path, kicad_config_version(None),
                )["table_hash"],
                "candidates": [{
                    "footprint_lib_id": symbol_default, "name_similarity": 1.0,
                    "symbol_default": True, "table_source": default_item["table_source"],
                    "resolved_uri": default_item["resolved_uri"], "contract": contract,
                    "hard_constraints": {"passed": True, "rejected_by": []},
                    "package_evidence": default_info,
                }],
                "resolution_diagnostics": _resolution_diagnostics(
                    True, {"selector_mode": "symbol_default_only"}, 1, Counter(), symbol_default,
                ),
                "performance": {"shortlist_candidates": 1, "shortlist_seconds": 0.0,
                                "geometry_checks_seconds": round(time.monotonic() - started_at, 6),
                                "total_seconds": round(time.monotonic() - started_at, 6)},
            }

    index = _footprint_index or _build_index("footprint", project_path)
    symbol_index = _symbol_index_data or _build_index("symbol", project_path)
    query = " ".join(str(intent.get(key, "")) for key in
                     ("package_family", "manufacturer_package_code", "approximate_name", "exact_mpn")).strip()
    symbol = _symbol_data or symbol_info(symbol_lib_id, project_path, symbol_index)
    shortlist_started_at = time.monotonic()
    shortlist, selector_diagnostics = _candidate_shortlist(index["items"], intent, symbol_default)
    shortlist_elapsed = time.monotonic() - shortlist_started_at
    candidates = []
    rejected_by: Counter[str] = Counter()
    retired_rejections: list[dict[str, Any]] = []
    geometry_started_at = time.monotonic()
    allowances = tuple(sorted(str(number) for number in intent.get("allowed_unconnected_pad_numbers", []) or []))
    for item in shortlist:
        if item["lib_id"] in retired_footprints:
            rejected_by["retired_global_binding"] += 1
            retired_rejections.append({"footprint_lib_id": item["lib_id"],
                                       **retired_footprints[item["lib_id"]]})
            continue
        info = footprint_info(item["lib_id"], project_path, index)
        hard_reasons = _package_hard_filter(symbol_lib_id, info, intent)
        if hard_reasons:
            rejected_by.update(hard_reasons)
            continue
        contract_key = (symbol_lib_id, item["lib_id"], allowances)
        contract = _contract_cache.get(contract_key) if _contract_cache is not None else None
        if contract is None:
            contract = validate_symbol_footprint_data(
                symbol_lib_id, item["lib_id"], symbol, info,
                intent.get("allowed_unconnected_pad_numbers"),
            )
            if _contract_cache is not None:
                _contract_cache[contract_key] = contract
        if not contract["valid"]:
            hard_reasons.append("pin_pad_contract")
        if hard_reasons:
            rejected_by.update(hard_reasons)
            continue
        similarity = SequenceMatcher(None, query.casefold(), item["lib_id"].casefold()).ratio() if query else 0.0
        exact_tokens, token_position = _selector_match_quality(
            intent.get("package_family") or intent.get("manufacturer_package_code")
            or intent.get("approximate_name"), item["lib_id"],
        )
        candidates.append({"footprint_lib_id": item["lib_id"], "name_similarity": round(similarity, 6),
                           "symbol_default": item["lib_id"] == symbol_default,
                           "table_source": item["table_source"], "resolved_uri": item["resolved_uri"],
                           "contract": contract,
                           "hard_constraints": {"passed": True, "rejected_by": []},
                           "package_match": {"exact_selector_tokens": exact_tokens,
                                             "earliest_selector_token_index": -token_position},
                           "category_library_affinity": _category_library_affinity(
                               symbol_lib_id, intent, item["lib_id"]),
                           "package_evidence": info})
    candidates.sort(key=lambda item: (
        -int(item["symbol_default"]),
        -item["package_match"]["exact_selector_tokens"],
        item["package_match"]["earliest_selector_token_index"],
        -item["category_library_affinity"],
        -item["name_similarity"],
        item["footprint_lib_id"],
    ))
    return {"success": True, "intent": intent, "symbol_lib_id": symbol_lib_id,
            "resolution_mode": "indexed_candidate_scan",
            "library_index_hash": index["library_index_hash"], "candidates": candidates[:max(1, min(limit, 100))],
            "resolution_diagnostics": _resolution_diagnostics(
                bool(candidates), selector_diagnostics, len(shortlist), rejected_by, symbol_default,
                retired_rejections,
            ),
            "performance": {"shortlist_candidates": len(shortlist),
                            "shortlist_seconds": round(shortlist_elapsed, 6),
                            "geometry_checks_seconds": round(time.monotonic() - geometry_started_at, 6),
                            "total_seconds": round(time.monotonic() - started_at, 6)}}


def resolve_footprints_batch(components: list[dict[str, Any]],
                             project_path: str | Path | None = None) -> dict[str, Any]:
    """Resolve and receipt all components against one hard-filtered index snapshot."""
    batch_started_at = time.monotonic()
    if not components:
        return {"success": True, "results": [], "count": 0,
                "library_index_hash": None, "library_table_hash": None}
    if len(components) > 500:
        raise ValueError("components must contain at most 500 items")
    table_hash = resolve_effective_library_tables(project_path, kicad_config_version(None))["table_hash"]
    normalized: list[tuple[str, str, dict[str, Any], str, str]] = []
    global_hits: dict[int, dict[str, Any]] = {}
    global_errors: dict[int, Exception] = {}
    for position, component in enumerate(components):
        if not isinstance(component, dict):
            raise KicadAutoError("invalid_batch_item", f"components[{position}] must be an object",
                                 item_index=position, field_path=f"components[{position}]")
        symbol_lib_id = str(component.get("symbol_lib_id", "")).strip()
        intent = component.get("intent", {})
        if not symbol_lib_id or not isinstance(intent, dict):
            raise KicadAutoError("invalid_batch_item",
                                 f"components[{position}] requires symbol_lib_id and object intent",
                                 item_index=position, field_path=f"components[{position}]")
        component_id = str(component.get("component_id") or component.get("reference") or position)
        exact_mpn = str(intent.get("exact_mpn") or "").strip()
        evidence_hash = str(component.get("datasheet_evidence_hash") or
                            intent.get("datasheet_evidence_hash") or "").strip() or (
            "" if exact_mpn else GENERIC_PART_EVIDENCE_HASH)
        normalized.append((component_id, symbol_lib_id, intent, evidence_hash, exact_mpn))
        if non_mpn_reason(exact_mpn, symbol_lib_id):
            continue  # reported per component below; never looked up as a global MPN
        try:
            hit = _resolve_global_binding(exact_mpn, symbol_lib_id, intent, project_path)
        except (KicadAutoError, ValueError) as exc:  # reported on this component, not a miss
            global_errors[position] = exc
            continue
        if hit:
            global_hits[position] = hit
    index_started_at = time.monotonic()
    needs_indexed_scan = len(global_hits) + len(global_errors) != len(normalized)
    footprint_index = _build_index("footprint", project_path) if needs_indexed_scan else None
    symbol_index = _build_index("symbol", project_path) if needs_indexed_scan else None
    index_elapsed = time.monotonic() - index_started_at
    results: list[dict[str, Any]] = []
    resolution_cache: dict[str, dict[str, Any]] = {}
    contract_cache: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    symbol_cache: dict[str, dict[str, Any]] = {}
    cache_hits = 0
    for position, (component_id, symbol_lib_id, intent, evidence_hash,
                   exact_mpn) in enumerate(normalized):
        try:
            _require_real_mpn(exact_mpn, symbol_lib_id)
            if position in global_errors:
                raise global_errors[position]
            if position in global_hits:
                hit = global_hits[position]
                footprint = hit["footprint"]
                binding = hit["binding"]
                receipt = (_create_resolution_receipt_from_trusted_binding(
                    hit, evidence_hash, project_path, table_hash,
                ) if evidence_hash else None)
                results.append({
                    "component_id": component_id, "symbol_lib_id": symbol_lib_id,
                    "exact_mpn": exact_mpn, "footprint_lib_id": footprint["lib_id"],
                    "binding_key": binding["binding_key"],
                    "best_candidate": {
                        "footprint_lib_id": footprint["lib_id"], "name_similarity": 1.0,
                        "symbol_default": (hit["symbol"].get("properties", {}).get("Footprint") ==
                                           footprint["lib_id"]),
                        "table_source": hit["table_source"], "contract_valid": True,
                        "resolution_mode": "global_exact_mpn_binding",
                    },
                    "global_library": {
                        **_global_library_view(binding),
                        "project_reference": _materialize_global_component_reference(
                            exact_mpn, project_path,
                        ),
                    },
                    "resolution_id": receipt["resolution_id"] if receipt else None,
                    "receipt_error": None if receipt else "datasheet_evidence_hash_required",
                    "acquisition_mode": "global_hit", "error": None,
                })
                continue
            # The evidence hash is part of the identity deliberately: callers can
            # distinguish separate evidence chains while repeated references avoid
            # reopening and reparsing the same footprint candidates.
            resolution_key = json.dumps({"symbol_lib_id": symbol_lib_id, "intent": intent,
                                         "datasheet_evidence_hash": evidence_hash},
                                        sort_keys=True, default=str, separators=(",", ":"))
            resolution = resolution_cache.get(resolution_key)
            if resolution is not None:
                cache_hits += 1
            else:
                assert footprint_index is not None and symbol_index is not None
                symbol_data = symbol_cache.get(symbol_lib_id)
                if symbol_data is None:
                    symbol_data = symbol_info(symbol_lib_id, project_path, symbol_index)
                    symbol_cache[symbol_lib_id] = symbol_data
                resolution = resolve_footprint_candidates(
                    symbol_lib_id, intent, project_path, 1, footprint_index, symbol_index,
                    contract_cache, symbol_data,
                )
                resolution_cache[resolution_key] = resolution
            best = resolution["candidates"][0] if resolution["candidates"] else None
            resolution_mode = resolution.get("resolution_mode", "indexed_candidate_scan")
            published = None
            if best is not None:
                _require_real_mpn(exact_mpn, symbol_lib_id, best["footprint_lib_id"])
            if best is not None and exact_mpn:
                symbol_data = symbol_info(symbol_lib_id, project_path)
                footprint_data = footprint_info(best["footprint_lib_id"], project_path, footprint_index)
                contract = validate_symbol_footprint_data(
                    symbol_lib_id, best["footprint_lib_id"], symbol_data, footprint_data,
                    intent.get("allowed_unconnected_pad_numbers"),
                )
                if not contract["valid"]:
                    raise ValueError("best footprint candidate failed exact pin-pad contract")
                if symbol_data["table_source"] == footprint_data["table_source"] == "global":
                    published = _publish_resolved_component(
                        exact_mpn, symbol_data, footprint_data, contract, resolution_mode,
                    )
                    published["project_reference"] = _materialize_global_component_reference(
                        exact_mpn, project_path,
                    )
                else:
                    # A project-table library is a project copy; it never enters the global library.
                    published = {"published": False, "reason": "project_library",
                                 "symbol_table_source": symbol_data["table_source"],
                                 "footprint_table_source": footprint_data["table_source"]}
            summary = None if best is None else {
                "footprint_lib_id": best["footprint_lib_id"],
                "name_similarity": best["name_similarity"],
                "symbol_default": best["symbol_default"],
                "table_source": best["table_source"],
                "contract_valid": (contract["valid"] if exact_mpn
                                   else best.get("contract", {}).get("valid")),
                "resolution_mode": resolution_mode,
            }
            receipt = None
            if best is not None and evidence_hash:
                receipt = _create_resolution_receipt_from_validated(
                    symbol_lib_id, best["footprint_lib_id"], evidence_hash, project_path,
                    symbol_index, footprint_index, intent.get("allowed_unconnected_pad_numbers"),
                    exact_mpn,
                )
            diagnostics = resolution.get("resolution_diagnostics") or {}
            results.append({"component_id": component_id, "symbol_lib_id": symbol_lib_id,
                            "exact_mpn": exact_mpn or None,
                            "footprint_lib_id": best["footprint_lib_id"] if best else None,
                            "binding_key": (component_binding_key(
                                exact_mpn, symbol_lib_id, best["footprint_lib_id"],
                            ) if best and exact_mpn else None),
                            "best_candidate": summary, "global_library": published,
                            "resolution_id": receipt["resolution_id"] if receipt else None,
                            "receipt_error": (None if receipt else
                                              "datasheet_evidence_hash_required" if best else
                                              diagnostics.get("blocker_code") or
                                              "no_hard_filtered_candidate"),
                            "resolution_diagnostics": None if best else diagnostics,
                            "acquisition_mode": resolution_mode, "error": None})
        except (KicadAutoError, ValueError) as exc:
            # A refusal of this one component, by its typed code; a data defect (anything
            # untyped) raises for the whole batch.
            typed = as_typed(exc)
            results.append({"component_id": component_id, "symbol_lib_id": symbol_lib_id,
                            "exact_mpn": exact_mpn or None,
                            "best_candidate": None, "global_library": None,
                            "acquisition_mode": "failed", "error": typed.code,
                            "error_message": str(exc)})
    return {"success": True, "results": results, "count": len(results),
            "library_index_hash": (footprint_index["library_index_hash"]
                                   if footprint_index is not None else None),
            "library_table_hash": table_hash,
            "performance": {"index_seconds": round(index_elapsed, 6),
                            "index_mode": ("indexed_candidate_scan" if needs_indexed_scan
                                           else "skipped_trusted_bindings"),
                            "unique_resolution_requests": len(resolution_cache),
                            "reused_resolution_requests": cache_hits,
                            "total_seconds": round(time.monotonic() - batch_started_at, 6)}}


def _create_resolution_receipt_from_trusted_binding(
    hit: dict[str, Any],
    datasheet_evidence_hash: str,
    project_path: str | Path | None,
    table_hash: str,
) -> dict[str, Any]:
    binding = hit["binding"]
    contract = hit["contract"]
    exact_mpn, binding_key = binding["exact_mpn"], binding["binding_key"]
    symbol_lib_id, footprint_lib_id = binding["symbol_lib_id"], binding["footprint_lib_id"]
    resolution_id = secrets.token_urlsafe(32)
    now = time.time()
    project_root = _receipt_project_root(project_path)
    receipt = {
        "resolution_id": resolution_id,
        "symbol_lib_id": symbol_lib_id,
        "footprint_lib_id": footprint_lib_id,
        "library_table_hash": table_hash,
        "table_source": hit["table_source"],
        "contract_valid": True,
        "pin_pad_contract_sha256": canonical_json_sha256(contract),
        "allowed_unconnected_pad_numbers": sorted(
            str(value) for value in (contract.get("allowed_unconnected_pad_numbers") or [])
        ),
        "validation_mode": "trusted_global_binding_fingerprint_v1",
        "binding_id": binding["binding_id"],
        "exact_mpn": exact_mpn,
        "binding_key": binding_key,
        "component_binding": binding["component_binding"],
        "binding_contract_sha256": _binding_contract_sha256(binding),
        "symbol_resource_sha256": hit["symbol_sha256"],
        "footprint_resource_sha256": hit["footprint_sha256"],
        "datasheet_evidence_hash": datasheet_evidence_hash,
        "created_at_epoch": now,
        "expires_at_epoch": now + receipt_ttl_seconds(),
        "project_path": str(project_root) if project_root else None,
    }
    receipt["receipt_sha256"] = _receipt_digest(receipt)
    _RESOLUTION_RECEIPTS[resolution_id] = receipt
    _persist_resolution_receipt(receipt, project_path)
    return receipt.copy()


def _create_resolution_receipt_from_validated(
    symbol_lib_id: str,
    footprint_lib_id: str,
    datasheet_evidence_hash: str,
    project_path: str | Path | None,
    symbol_index: dict[str, Any],
    footprint_index: dict[str, Any],
    allowed_unconnected_pad_numbers: list[str] | None = None,
    exact_mpn: str | None = None,
) -> dict[str, Any]:
    contract = validate_symbol_footprint_contract(
        symbol_lib_id, footprint_lib_id, allowed_unconnected_pad_numbers, project_path,
        symbol_index, footprint_index,
    )
    if not contract["valid"]:
        raise ValueError("footprint contract is not valid")
    match = next((item for item in footprint_index["items"] if item["lib_id"] == footprint_lib_id), None)
    if not match or not match.get("table_resolvable"):
        raise ValueError("footprint is not resolvable through the effective KiCad library table")
    symbol_match = next((item for item in symbol_index["items"]
                         if item.get("lib_id") == symbol_lib_id), None)
    if symbol_match is None:
        symbol_match = _exact_library_item("symbol", symbol_lib_id, project_path)
    if not symbol_match:
        raise ValueError("symbol is not resolvable through the effective KiCad library table")
    resolution_id = secrets.token_urlsafe(32)
    now = time.time()
    project_root = _receipt_project_root(project_path)
    table_hash = resolve_effective_library_tables(project_path, kicad_config_version(None))["table_hash"]
    exact_mpn = str(exact_mpn or "").strip() or None
    _require_real_mpn(exact_mpn, symbol_lib_id, footprint_lib_id)
    component_binding = None
    if exact_mpn:
        retired = _retired_global_binding(exact_mpn, symbol_lib_id, footprint_lib_id)
        if retired:
            raise ValueError(f"global_binding_retired: {footprint_lib_id} with {symbol_lib_id} is "
                             f"retired for exact MPN {exact_mpn}: {retired.get('retired_reason')}")
        component_binding = {
            "exact_mpn": exact_mpn, "symbol_lib_id": symbol_lib_id,
            "footprint_lib_id": footprint_lib_id,
            "binding_key": component_binding_key(exact_mpn, symbol_lib_id, footprint_lib_id),
        }
    receipt = {"resolution_id": resolution_id, "symbol_lib_id": symbol_lib_id,
               "footprint_lib_id": footprint_lib_id, "exact_mpn": exact_mpn,
               "binding_key": (component_binding["binding_key"] if component_binding else None),
               "component_binding": component_binding,
               "symbol_resource_sha256": (_cached_file_sha256(symbol_match["path"])
                                           if symbol_match.get("path") else None),
               "footprint_resource_sha256": (_cached_file_sha256(match["path"])
                                              if match.get("path") else None),
               "library_index_hash": footprint_index["library_index_hash"],
               "symbol_index_hash": symbol_index["library_index_hash"],
               "library_table_hash": table_hash,
               "table_source": match["table_source"], "contract_valid": True,
               "pin_pad_contract_sha256": canonical_json_sha256(contract),
               "allowed_unconnected_pad_numbers": sorted(str(value) for value in
                                                          (allowed_unconnected_pad_numbers or [])),
               "datasheet_evidence_hash": datasheet_evidence_hash, "created_at_epoch": now,
               "expires_at_epoch": now + receipt_ttl_seconds(),
               "project_path": str(project_root) if project_root else None}
    receipt["receipt_sha256"] = _receipt_digest(receipt)
    _RESOLUTION_RECEIPTS[resolution_id] = receipt
    _persist_resolution_receipt(receipt, project_path)
    return receipt.copy()


def create_footprint_resolution_receipt(symbol_lib_id: str, footprint_lib_id: str,
                                        datasheet_evidence_hash: str,
                                        project_path: str | Path | None = None,
                                        allowed_unconnected_pad_numbers: list[str] | None = None,
                                        exact_mpn: str | None = None) -> dict[str, Any]:
    index = _build_index("footprint", project_path)
    symbol_index = _build_index("symbol", project_path)
    return _create_resolution_receipt_from_validated(
        symbol_lib_id, footprint_lib_id, datasheet_evidence_hash, project_path,
        symbol_index, index, allowed_unconnected_pad_numbers, exact_mpn,
    )


MPN_PROPERTY_NAMES = ("MPN", "Manufacturer_Part_Number", "Manufacturer Part Number", "MFR_PN")
_UNCHECKED: Any = object()


def symbol_exact_mpn(fields: dict[str, Any], explicit_mpn: str | None = None) -> str | None:
    """The exact MPN a symbol write carries: ``exact_mpn`` or an MPN field, never the Value.

    None means the part has no MPN (a generic part) or its MPN is still pending.
    """
    explicit = str(explicit_mpn or "").strip()
    if explicit:
        return explicit
    return next((str(fields[name] or "").strip() or None
                 for name in MPN_PROPERTY_NAMES if name in fields), None)


def consume_footprint_resolution_receipt(resolution_id: str, project_path: str | Path | None = None,
                                         expected_symbol_lib_id: str | None = None,
                                         expected_footprint_lib_id: str | None = None,
                                         expected_datasheet_evidence_hash: str | None = None,
                                         expected_exact_mpn: str | None = _UNCHECKED) -> dict[str, Any]:
    """Load and revalidate the receipt's index or trusted-fingerprint proof.

    A write passes ``expected_exact_mpn`` (None for a part without an MPN); it must equal the
    receipt's exact MPN, so an MPN-bound receipt never lands on a generic symbol or vice versa.
    """
    receipt = _load_resolution_receipt(resolution_id, project_path)
    expected = {"symbol_lib_id": expected_symbol_lib_id,
                "footprint_lib_id": expected_footprint_lib_id,
                "datasheet_evidence_hash": expected_datasheet_evidence_hash,
                "exact_mpn": None if expected_exact_mpn is _UNCHECKED else expected_exact_mpn,
                "project_path": str(_receipt_project_root(project_path)) if project_path else None}
    def reject(status: str, message: str, **extra: Any) -> None:
        raise FootprintResolutionReceiptError({"code": "footprint_resolution_receipt_rejected",
                                               "status": status, "resolution_id": resolution_id,
                                               "lookup_key": {"resolution_id": resolution_id,
                                                              "project_path": expected["project_path"]},
                                               "expected_binding": expected,
                                               "receipt_binding": receipt, "message": message,
                                               "recovery_action": extra.pop("recovery_action",
                                                   "resolve footprints again and submit the new resolution_id"),
                                               **extra})
    if not receipt:
        reject("missing", "footprint resolution receipt is missing, forged, or corrupt")
    if receipt.get("expires_at_epoch", 0) < time.time():
        _RESOLUTION_RECEIPTS.pop(resolution_id, None)
        reject("expired", "footprint resolution receipt expired",
               expired_at_epoch=receipt.get("expires_at_epoch"))
    if receipt.get("project_path") != expected["project_path"]:
        reject("project_mismatch", "footprint resolution receipt belongs to another project")
    for key in ("symbol_lib_id", "footprint_lib_id", "datasheet_evidence_hash"):
        if expected[key] is not None and receipt.get(key) != expected[key]:
            reject("binding_mismatch", f"footprint resolution receipt {key} does not match the write request",
                   mismatch_field=key)
    receipt_mpn = receipt.get("exact_mpn")
    if expected_exact_mpn is not _UNCHECKED and not same_mpn(receipt_mpn, expected_exact_mpn):
        reject("binding_mismatch", "footprint resolution receipt exact_mpn does not match the write "
               "request; a generic part binds with exact_mpn=null", mismatch_field="exact_mpn")
    if receipt_mpn:
        expected_key = component_binding_key(
            receipt_mpn, str(receipt.get("symbol_lib_id") or ""),
            str(receipt.get("footprint_lib_id") or ""),
        )
        if receipt.get("binding_key") != expected_key:
            reject("binding_changed", "footprint resolution receipt component binding key is invalid")
        retired = _retired_global_binding(receipt_mpn, str(receipt.get("symbol_lib_id") or ""),
                                          str(receipt.get("footprint_lib_id") or ""))
        if retired:
            reject("binding_retired", "the global binding behind this receipt was retired after "
                   f"resolution: {retired.get('retired_reason')}", retirement=retired,
                   recovery_action="resolve footprints again; retirement.superseded_by_footprint_lib_id "
                                   "names the successor when one was recorded")
    if receipt.get("validation_mode") == "trusted_global_binding_fingerprint_v1":
        table_hash = resolve_effective_library_tables(project_path, kicad_config_version(None))["table_hash"]
        if table_hash != receipt.get("library_table_hash"):
            reject("table_changed", "effective library table changed since trusted binding resolution",
                   current={"library_table_hash": table_hash})
        symbol_item = _exact_library_item("symbol", str(receipt["symbol_lib_id"]), project_path)
        footprint_item = _exact_library_item(
            "footprint", str(receipt["footprint_lib_id"]), project_path
        )
        if not symbol_item or not footprint_item:
            reject("library_id_unresolved",
                   "trusted symbol or footprint is no longer resolvable through the library table")
        current_fingerprints = {
            "symbol_resource_sha256": _cached_file_sha256(symbol_item["path"]),
            "footprint_resource_sha256": _cached_file_sha256(footprint_item["path"]),
        }
        if any(current_fingerprints[key] != receipt.get(key) for key in current_fingerprints):
            reject("resource_changed", "trusted symbol or footprint resource changed",
                   current=current_fingerprints)
        bindings = global_library.find_kicad_bindings(
            str(receipt.get("exact_mpn", "")), str(receipt["symbol_lib_id"]))
        binding = next((item for item in bindings
                        if item.get("binding_id") == receipt.get("binding_id")), None)
        if (binding is None or
                _binding_contract_sha256(binding) != receipt.get("binding_contract_sha256")):
            reject("binding_changed", "trusted global symbol-footprint binding changed")
        return receipt.copy()
    footprint_index = _build_index("footprint", project_path)
    symbol_index = _build_index("symbol", project_path)
    table_hash = resolve_effective_library_tables(project_path, kicad_config_version(None))["table_hash"]
    if (footprint_index["library_index_hash"] != receipt.get("library_index_hash") or
            symbol_index["library_index_hash"] != receipt.get("symbol_index_hash") or
            table_hash != receipt.get("library_table_hash")):
        reject("index_changed", "library table or index changed since resolution",
               current={"library_index_hash": footprint_index["library_index_hash"],
                        "symbol_index_hash": symbol_index["library_index_hash"],
                        "library_table_hash": table_hash})
    if receipt_mpn and receipt.get("symbol_resource_sha256") and receipt.get("footprint_resource_sha256"):
        symbol_item = _exact_library_item("symbol", str(receipt["symbol_lib_id"]), project_path)
        footprint_item = _exact_library_item(
            "footprint", str(receipt["footprint_lib_id"]), project_path,
        )
        if not symbol_item or not footprint_item:
            reject("library_id_unresolved", "exact component binding is no longer table-resolvable")
        current_fingerprints = {
            "symbol_resource_sha256": _cached_file_sha256(symbol_item["path"]),
            "footprint_resource_sha256": _cached_file_sha256(footprint_item["path"]),
        }
        if any(current_fingerprints[key] != receipt.get(key) for key in current_fingerprints):
            reject("resource_changed", "exact component binding resource changed",
                   current=current_fingerprints)
    contract = validate_symbol_footprint_contract(
        str(receipt["symbol_lib_id"]), str(receipt["footprint_lib_id"]),
        receipt.get("allowed_unconnected_pad_numbers"), project_path, symbol_index, footprint_index,
    )
    contract_sha = canonical_json_sha256(contract)
    if not contract.get("valid") or contract_sha != receipt.get("pin_pad_contract_sha256"):
        reject("contract_mismatch", "pin-pad contract no longer matches the validated receipt",
               current_contract=contract)
    return receipt.copy()


def footprint_assignment_evidence(resolution_id: str,
                                  project_path: str | Path | None = None,
                                  **expected: str | None) -> dict[str, Any]:
    """Revalidate one persisted resolution receipt and return the evidence an assignment records.

    The receipt is consumed exactly as a schematic write consumes it, so a stale, retired,
    expired or foreign receipt is refused with the same typed error. ``expected`` takes the
    ``expected_*`` bindings of ``consume_footprint_resolution_receipt``. The selected footprint is
    the receipt's; ``candidates`` holds that validated candidate, which is what a batch
    resolution keeps.
    """
    receipt = consume_footprint_resolution_receipt(resolution_id, project_path, **expected)
    symbol_lib_id = str(receipt["symbol_lib_id"])
    footprint_lib_id = str(receipt["footprint_lib_id"])
    symbol = symbol_info(symbol_lib_id, project_path)
    footprint = footprint_info(footprint_lib_id, project_path)
    contract = validate_symbol_footprint_data(
        symbol_lib_id, footprint_lib_id, symbol, footprint,
        receipt.get("allowed_unconnected_pad_numbers"),
    )
    if not contract["valid"]:
        raise ValueError(f"footprint contract is not valid for resolution {resolution_id}")
    package_evidence = {key: footprint.get(key) for key in (
        "lib_id", "table_source", "resolved_uri", "pad_count", "physical_pad_primitive_count",
        "pitch_candidates_mm", "exposed_pad_numbers", "has_exposed_pad", "body_size_mm",
    )}
    trusted = receipt.get("validation_mode") == "trusted_global_binding_fingerprint_v1"
    candidate = {
        "footprint_lib_id": footprint_lib_id,
        "symbol_default": (str(symbol.get("properties", {}).get("Footprint", "")).strip()
                           == footprint_lib_id),
        "table_source": receipt.get("table_source"),
        "contract_valid": True,
        "resolution_mode": ("global_exact_mpn_binding" if trusted
                            else "validated_resolution_receipt"),
    }
    return {
        "resolution_id": resolution_id,
        "symbol_lib_id": symbol_lib_id,
        "footprint_lib_id": footprint_lib_id,
        "exact_mpn": receipt.get("exact_mpn"),
        "binding_key": receipt.get("binding_key"),
        "component_binding": receipt.get("component_binding"),
        "library_index_hash": receipt.get("library_index_hash"),
        "candidates": [candidate],
        "package_evidence": package_evidence,
        "contract_result": contract,
        "resolution_receipt": receipt,
    }
