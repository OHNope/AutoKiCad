"""Symbol and footprint search indexes: built from the effective library tables, cached in
memory and on disk by content signature, and searched by tokenized selectors."""

from __future__ import annotations

import os
import re
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any
from ..core.profiling import mark_cache_hit, stage
from ..core.fileio import write_text_atomic
from ..core.hash_utils import sha256_ref
from ..core.library_tables import (fallback_entries, kicad_config_version, kicad_major_version, library_entries,
                                   resolve_effective_library_tables)


_INDEX_CACHE: dict[tuple[str, str, int], dict[str, Any]] = {}


_INDEX_BY_HASH: dict[tuple[str, str], dict[str, Any]] = {}


# v2: symbol prose includes the KiCad 8+ ``Description`` property, and symbols carry their
# package text (Footprint, ki_fp_filters) and pin names.  A v1 cache file is simply not reused.
_INDEX_CACHE_SCHEMA = "kicad_auto_library_index.v2"


_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


_NON_ALNUM_OR_SPACE_RE = re.compile(r"[^a-z0-9\s]+")


def _normalized_token(value: Any) -> str:
    return _NON_ALNUM_RE.sub("", str(value).casefold())


def _selector_tokens(value: Any) -> list[str]:
    """Split a package selector into ordered alphanumeric tokens.

    Package selectors used to be compared as one concatenated substring, which silently required
    the caller to already know the footprint's full name: ``USB_C_Receptacle_16P`` could not match
    ``USB_C_Receptacle_GCT_USB4105-xx-A_16P_TopMnt_Horizontal`` because the manufacturer segment
    sits between the two halves the caller does know.  Tokens make a partial, ordered package
    description a usable filter.
    """
    return [token for token in _NON_ALNUM_RE.split(str(value).casefold()) if token]


def _tokens_match(selector: Any, lib_id: str) -> bool:
    """Report whether a package selector is an ordered token subsequence of ``lib_id``.

    Each selector token must be contained in a distinct library-id token, and the tokens must
    appear in the selector's order.  Containment (not equality) keeps ``0603`` matching both
    ``R_0603_1608Metric`` and a vendor library's ``R0603``.
    """
    wanted = _selector_tokens(selector)
    if not wanted:
        return True
    return _ordered_tokens_in(wanted, _selector_tokens(lib_id))


_DESCR_RE = re.compile(r'\((?:descr|tags)\s+"((?:[^"\\]|\\.)*)"')


# Unanchored on purpose: a line-anchored MULTILINE pattern has no literal prefix to scan for and
# made the header pass ~15x slower on a full KiCad installation.  ``(symbol "`` only occurs as a
# symbol or unit header in a .kicad_sym file.
_SYMBOL_HEADER_RE = re.compile(r'\(symbol\s+"([^"]+)"')


_SYMBOL_PROPERTY_RE = re.compile(
    r'\(property\s+"(ki_keywords|ki_description|Description|Footprint|ki_fp_filters)"'
    r'\s+"((?:[^"\\]|\\.)*)"')


_PIN_NAME_RE = re.compile(r'\(name\s+"([^"\\]*(?:\\.[^"\\]*)*)"')


_EXTENDS_RE = re.compile(r'\(extends\s+"([^"]+)"')


_PIN_MARKUP_RE = re.compile(r'[~_^]\{([^}]*)\}')


_FOOTPRINT_HEADER_BYTES = 4096


def _unescape(value: str) -> str:
    return value.replace('\\"', '"').replace("\\n", " ").replace("\\\\", "\\")


def _footprint_description(path: Path) -> str:
    """Return the searchable prose a footprint states about itself: its descr and tags."""
    try:
        with path.open("rb") as stream:
            header = stream.read(_FOOTPRINT_HEADER_BYTES)
    except OSError:
        return ""
    text = header.decode("utf-8", "replace")
    return " ".join(_unescape(match.group(1)) for match in _DESCR_RE.finditer(text))


def _is_unit_name(name: str) -> bool:
    parts = name.rsplit("_", 2)
    return len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit()


def _pin_label(raw: str) -> str:
    """A pin name without KiCad's overbar/sub/superscript markup: ``~{FLG}`` -> ``FLG``."""
    label = _PIN_MARKUP_RE.sub(r"\1", _unescape(raw)).strip()
    return "" if label in {"", "~"} else label


def _symbol_records(content: str) -> list[tuple[str, str, str, str]]:
    """Return ``(name, prose, package, pins)`` for every library-level symbol, in file order.

    ``prose`` is ki_keywords plus the description (``Description`` in KiCad 8+ files,
    ``ki_description`` before); ``package`` is the default Footprint and the ki_fp_filters globs;
    ``pins`` are the distinct pin names of every unit.  Properties are written before the
    symbol's unit blocks, so the slice up to the next ``(symbol`` header is exactly the symbol's
    own metadata; each ``Name_<unit>_<style>`` unit block adds its pins to its parent.  A derived
    (``extends``) symbol without pins or package of its own inherits its parent's.
    """
    headers = list(_SYMBOL_HEADER_RE.finditer(content))
    records: dict[str, dict[str, Any]] = {}
    for position, header in enumerate(headers):
        start = header.end()
        end = headers[position + 1].start() if position + 1 < len(headers) else len(content)
        name = header.group(1)
        pins = [label for label in (_pin_label(match.group(1))
                                    for match in _PIN_NAME_RE.finditer(content, start, end)) if label]
        if _is_unit_name(name):
            parent = records.get(name.rsplit("_", 2)[0])
            if parent is not None:
                parent["pins"].extend(pins)
            continue
        prose: list[str] = []
        package: list[str] = []
        for match in _SYMBOL_PROPERTY_RE.finditer(content, start, end):
            value = _unescape(match.group(2)).strip()
            if value and value != "~":
                (package if match.group(1) in {"Footprint", "ki_fp_filters"} else prose).append(value)
        extends = _EXTENDS_RE.search(content, start, end)
        records[name] = {"prose": prose, "package": package, "pins": pins,
                         "extends": extends.group(1) if extends else None}
    result: list[tuple[str, str, str, str]] = []
    for name, record in records.items():
        parent = records.get(record["extends"]) if record["extends"] else None
        pins = record["pins"] or (parent["pins"] if parent else [])
        package = record["package"] or (parent["package"] if parent else [])
        result.append((name, " ".join(record["prose"]), " ".join(package),
                       " ".join(dict.fromkeys(pins))))
    return result


def _index_cache_root() -> Path | None:
    """Locate the cross-process index cache, or None when it is switched off."""
    configured = os.environ.get("KICAD_AUTO_LIBRARY_INDEX_CACHE")
    if configured is not None:
        stripped = configured.strip()
        if not stripped or stripped.casefold() in {"0", "off", "false", "none"}:
            return None
        return Path(stripped).expanduser()
    return Path.home() / ".kicad-auto" / "cache" / "library-index"


def _index_cache_path(key: tuple[str, str, int]) -> Path | None:
    root = _index_cache_root()
    if root is None:
        return None
    digest = hashlib.sha256("\0".join(str(part) for part in key).encode()).hexdigest()[:32]
    return root / f"{key[0]}-{digest}.json"


def _index_members(entries: list[dict[str, Any]],
                   items: list[dict[str, Any]]) -> list[list[Any]] | None:
    """Reduce items to (entry index, name) pairs, or None when an item is not reproducible.

    An effective library table holds one entry per nickname, so the nickname an item was built
    from identifies its entry.  Anything that does not round-trip is simply not cached.
    """
    by_nickname: dict[str, int] = {}
    for position, entry in enumerate(entries):
        by_nickname.setdefault(str(entry.get("nickname")), position)
    members: list[list[Any]] = []
    for item in items:
        position = by_nickname.get(str(item["library"]))
        if position is None:
            return None
        members.append([position, item["name"]])
    return members


def _index_items(kind: str, entries: list[dict[str, Any]],
                 members: list[list[Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for position, name in members:
        entry = entries[position]
        root = Path(entry["resolved_uri"])
        path = root if kind == "symbol" else root / f"{name}.kicad_mod"
        items.append({"lib_id": f'{entry["nickname"]}:{name}', "library": entry["nickname"],
                      "name": name, "path": str(path), **entry})
    return items


def _load_index_from_disk(key: tuple[str, str, int], signature: str) -> dict[str, Any] | None:
    """Reuse an index another server process already built for this exact library state.

    The in-process cache dies with the server, so every restart paid the full multi-second scan of
    a complete KiCad installation again -- and the scan is dominated by cold directory metadata,
    which no in-process cache can survive.

    ``signature`` is the same invalidation boundary the in-process cache already relies on: the
    effective library tables, each symbol library file's own mtime, and each footprint directory's
    mtime, which moves whenever a .kicad_mod is added, removed or replaced.  The one state it
    cannot see is a .kicad_mod rewritten in place, and refresh_footprint_index is the public way to
    clear that.
    """
    path = _index_cache_path(key)
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (not isinstance(payload, dict) or payload.get("schema_version") != _INDEX_CACHE_SCHEMA
            or payload.get("signature") != signature or payload.get("kind") != key[0]
            or payload.get("config_version") != key[2]):
        return None
    try:
        items = _index_items(key[0], payload["entries"], payload["members"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"kind": key[0], "items": items, "count": len(items), "signature": signature,
            "library_index_hash": payload["library_index_hash"], "kicad_major": kicad_major_version(key[2]), "config_version": key[2],
            "search_text": payload.get("search_text") or {},
            "package_text": payload.get("package_text") or {},
            "pin_text": payload.get("pin_text") or {}}


def _store_index_on_disk(key: tuple[str, str, int], index: dict[str, Any],
                         entries: list[dict[str, Any]]) -> None:
    path = _index_cache_path(key)
    members = None if path is None else _index_members(entries, index["items"])
    if path is None or members is None:
        return
    payload = {"schema_version": _INDEX_CACHE_SCHEMA, "kind": index["kind"],
               "kicad_major": index["kicad_major"], "config_version": key[2], "signature": index["signature"],
               "library_index_hash": index["library_index_hash"], "entries": entries,
               "members": members, "search_text": index["search_text"],
               "package_text": index.get("package_text") or {},
               "pin_text": index.get("pin_text") or {}}
    try:
        write_text_atomic(path, json.dumps(payload, separators=(",", ":")))
    except OSError:
        # A cache that cannot be written is a slower server, never a failed call.
        pass


def _build_index(kind: str, project_path: str | Path | None = None,
                 kicad_major: int | str | None = None, force: bool = False) -> dict[str, Any]:
    with stage("library_index"):
        config = kicad_config_version(kicad_major)
        major = kicad_major_version(config)
        project = Path(project_path).expanduser().resolve() if project_path else None
        project_root = project.parent if project and project.suffix else project
        key = (kind, str(project_root) if project_root else "", config)
        # Index status is the hot path used by every resolver and authoring preflight.  Re-reading
        # all effective tables before consulting the cache made a nominal hit take seconds on a
        # full KiCad installation.  A process-local index is immutable until an explicit refresh;
        # refresh_* is the public invalidation boundary when library files or tables change.
        if not force and key in _INDEX_CACHE:
            mark_cache_hit(True)
            return _INDEX_CACHE[key]
        entries, signature = library_entries(kind, project_path, config)
        if not force:
            restored = _load_index_from_disk(key, signature)
            if restored is not None:
                mark_cache_hit(True)
                restored = _INDEX_BY_HASH.setdefault((kind, restored["library_index_hash"]), restored)
                _INDEX_CACHE[key] = restored
                return restored
        items: list[dict[str, Any]] = []
        item_signatures: list[str] = []
        search_text: dict[str, str] = {}
        package_text: dict[str, str] = {}
        pin_text: dict[str, str] = {}
        for entry in entries:
            if not entry.get("table_resolvable") and entry.get("table_source") != "unconfigured_disk_fallback":
                continue
            path = Path(entry["resolved_uri"])
            files = [path] if kind == "symbol" and path.is_file() else sorted(path.glob("*.kicad_mod")) if kind == "footprint" and path.is_dir() else []
            for file in files:
                if kind == "symbol":
                    try:
                        content = file.read_text(encoding="utf-8")
                    except OSError:
                        continue
                    for name, description, package, pins in _symbol_records(content):
                        lib_id = f'{entry["nickname"]}:{name}'
                        items.append({"lib_id": lib_id, "library": entry["nickname"],
                                      "name": name, "path": str(file), **entry})
                        if description:
                            search_text[lib_id] = description
                        if package:
                            package_text[lib_id] = package
                        if pins:
                            pin_text[lib_id] = pins
                else:
                    lib_id = f'{entry["nickname"]}:{file.stem}'
                    items.append({"lib_id": lib_id, "library": entry["nickname"],
                                  "name": file.stem, "path": str(file), **entry})
                    description = _footprint_description(file)
                    if description:
                        search_text[lib_id] = description
                try:
                    item_signatures.append(f"{file}:{file.stat().st_mtime_ns}")
                except OSError:
                    item_signatures.append(f"{file}:unavailable")
        index_hash = sha256_ref(signature + "\n" + "\n".join(item_signatures) + "\n" +
                                json.dumps(items, sort_keys=True))
        result = {"kind": kind, "items": items, "count": len(items), "signature": signature,
                  "library_index_hash": index_hash, "kicad_major": major, "config_version": config,
                  "search_text": search_text, "package_text": package_text,
                  "pin_text": pin_text}
        # Distinct path spellings/projects can resolve to the exact same effective index.  Intern
        # that immutable payload by its authoritative hash so downstream operations reuse one
        # in-process object rather than retaining and copying equivalent indexes.
        result = _INDEX_BY_HASH.setdefault((kind, index_hash), result)
        _INDEX_CACHE[key] = result
        _store_index_on_disk(key, result, entries)
        return result


def refresh_symbol_index(project_path: str | Path | None = None,
                         kicad_major: int | str | None = None) -> dict[str, Any]:
    return _build_index("symbol", project_path, kicad_major, force=True)


def refresh_footprint_index(project_path: str | Path | None = None,
                            kicad_major: int | str | None = None) -> dict[str, Any]:
    return _build_index("footprint", project_path, kicad_major, force=True)


def library_index_status(kind: str, project_path: str | Path | None = None,
                         kicad_major: int | str | None = None) -> dict[str, Any]:
    if kind not in {"symbol", "footprint"}:
        raise ValueError("library index kind must be symbol or footprint")
    return _build_index(kind, project_path, kicad_major, force=False)


def _symbol_index(project_path: str | Path | None = None) -> list[dict[str, Any]]:
    return _build_index("symbol", project_path)["items"]


def _exact_library_item(kind: str, lib_id: str,
                        project_path: str | Path | None = None) -> dict[str, Any] | None:
    """Resolve an exact table-backed ID without building the whole library index."""
    if ":" not in lib_id:
        return None
    nickname, name = lib_id.split(":", 1)
    entries = resolve_effective_library_tables(project_path, kicad_config_version(None))["tables"][kind]
    if not entries and project_path is None:
        entries = fallback_entries(kind)
    entry = next((candidate for candidate in entries
                  if candidate["nickname"] == nickname and
                  (candidate.get("table_resolvable") or
                   candidate.get("table_source") == "unconfigured_disk_fallback")), None)
    if not entry or not entry.get("resolved_uri"):
        return None
    root = Path(entry["resolved_uri"])
    path = root if kind == "symbol" else root / f"{name}.kicad_mod"
    if not path.is_file():
        return None
    return {"lib_id": lib_id, "library": nickname, "name": name, "path": str(path), **entry}


#: Search match modes.  ``auto`` keeps the results that match every query term and, only when
#: there are none, falls back to the best partial matches; ``all`` never falls back; ``any``
#: always ranks partial matches after the complete ones.
SEARCH_MATCH_MODES = ("auto", "all", "any")


#: Where a query term matched, best first, with the weight it adds to a result's rank.
_FIELD_QUALITY = {"name": 3, "library": 2, "description": 2, "package": 2, "pins": 1}


_SEARCH_ROWS: dict[int, tuple[dict[str, Any], list[tuple[Any, ...]]]] = {}


_SEARCH_ROWS_LIMIT = 4


def _ordered_tokens_in(wanted: list[str], available: list[str]) -> bool:
    position = 0
    for token in wanted:
        while position < len(available) and token not in available[position]:
            position += 1
        if position == len(available):
            return False
        position += 1
    return True


@lru_cache(maxsize=4096)
def _filter_glob(pattern: str) -> re.Pattern[str] | None:
    """Compile a ki_fp_filters glob into separator-free space, or None when it is too loose.

    ``SOT?23*`` becomes ``sot.?23.*``, which accepts ``SOT-23-5``, ``SOT23-5`` and ``sot235``
    alike once separators are removed.  A glob with fewer than two literal characters (``R_*``)
    would accept nearly every term, so it never matches.
    """
    parts: list[str] = []
    literal = 0
    for char in pattern.casefold():
        if char == "*":
            parts.append(".*")
        elif char == "?":
            parts.append(".?")
        elif char.isalnum():
            parts.append(re.escape(char))
            literal += 1
    return re.compile("".join(parts)) if literal >= 2 else None


def _search_row(index: dict[str, Any], item: dict[str, Any]) -> tuple[Any, ...]:
    lib_id = item["lib_id"]
    prose = ((index.get("search_text") or {}).get(lib_id) or "").casefold()
    package = ((index.get("package_text") or {}).get(lib_id) or "").casefold()
    pins = (index.get("pin_text") or {}).get(lib_id) or ""
    return (_selector_tokens(item["name"]), _normalized_token(item["name"]),
            _selector_tokens(lib_id), _normalized_token(lib_id),
            prose, _selector_tokens(prose),
            package, _selector_tokens(package), _normalized_token(package),
            tuple(word for word in package.split() if "*" in word or "?" in word),
            # One substitution per symbol: pin names carry no internal whitespace worth keeping.
            frozenset(_NON_ALNUM_OR_SPACE_RE.sub("", pins.casefold()).split()))


def _search_rows(index: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Per-item match data, computed once per index object rather than once per search."""
    cached = _SEARCH_ROWS.get(id(index))
    if cached is not None and cached[0] is index and len(cached[1]) == len(index["items"]):
        return cached[1]
    rows = [_search_row(index, item) for item in index["items"]]
    while len(_SEARCH_ROWS) >= _SEARCH_ROWS_LIMIT:
        _SEARCH_ROWS.pop(next(iter(_SEARCH_ROWS)))
    _SEARCH_ROWS[id(index)] = (index, rows)
    return rows


def _query_term(term: str) -> tuple[str, list[str], str, bool]:
    normalized = _normalized_token(term)
    # Only part-number/package-like terms (letters and digits) match with separators removed:
    # SOT23-5 must find SOT-23-5, but a plain word must not match across word boundaries.
    packageish = any(char.isdigit() for char in normalized) and len(normalized) >= 3
    return term, _selector_tokens(term), normalized, packageish


def _package_matches(term: tuple[str, list[str], str, bool], row: tuple[Any, ...]) -> bool:
    """Whether a term matches the symbol's default Footprint or one of its ki_fp_filters."""
    raw, tokens, normalized, packageish = term
    package, package_tokens, package_norm, globs = row[6:10]
    return bool(package) and (raw in package or _ordered_tokens_in(tokens, package_tokens) or (
        packageish and (normalized in package_norm
                        or any((glob := _filter_glob(word)) is not None
                               and glob.fullmatch(normalized) for word in globs))))


def _term_field(term: tuple[str, list[str], str, bool], row: tuple[Any, ...]) -> str | None:
    """Return the best field a query term matches in one search row, or None."""
    raw, tokens, normalized, packageish = term
    name_tokens, name_norm, lib_tokens, lib_norm, prose, prose_tokens = row[:6]
    pins = row[10]
    if _ordered_tokens_in(tokens, name_tokens) or (packageish and normalized in name_norm):
        return "name"
    if _ordered_tokens_in(tokens, lib_tokens) or (packageish and normalized in lib_norm):
        return "library"
    if prose and (raw in prose or _ordered_tokens_in(tokens, prose_tokens)):
        return "description"
    if _package_matches(term, row):
        return "package"
    if normalized in pins:
        return "pins"
    return None


_FIELD_TOKENS = {"name": 0, "library": 2, "description": 5, "package": 7}


def _term_is_whole_token(term: tuple[str, list[str], str, bool], field: str,
                         row: tuple[Any, ...]) -> bool:
    """Whether every token of the term is a whole token of the field it matched, not a part.

    ``device`` is a whole token of ``Device:R`` but ``r`` is only part of ``SD_Card_Device``'s
    ``card``; without this, "Device R" ranked every name containing "device" above Device:R.
    """
    if field == "pins":
        return True
    available = set(row[_FIELD_TOKENS[field]])
    return all(token in available for token in term[1])


def query_terms(query: str) -> list[str]:
    """The distinct casefolded whitespace-separated terms of a search query that carry a token."""
    return list(dict.fromkeys(term for term in re.split(r"\s+", query.casefold().strip())
                              if _selector_tokens(term)))


def _search_index(index: dict[str, Any], query: str, limit: int, *, match_mode: str = "auto",
                  package: str | None = None,
                  pin_names: list[str] | None = None) -> list[dict[str, Any]]:
    """Rank library items by how many whitespace-separated query terms they match.

    Each term is tokenized and matched, best field first, against the item name, the whole
    library id (nickname included), the prose the library publishes (footprint descr/tags; symbol
    ki_keywords and description), the symbol's package text (default Footprint, ki_fp_filters
    globs) and its pin names (exact).  A term is matched like a resolver package selector, as an
    ordered token subsequence, so ``USB_C_Receptacle_16P`` finds
    ``USB_C_Receptacle_HCTL_HC-TYPE-C-16P-01A``; a term with digits also matches with separators
    removed (``SOT23-5`` = ``SOT-23-5``) and against fp-filter globs (``SOT?23*``).

    Results matching every term rank first.  A natural query used to return nothing as soon as
    one word ("flag") matched no field, so ``auto`` falls back to the best partial matches when no
    item matches every term; ``all`` keeps the strict filter and ``any`` always appends partial
    matches.  ``package`` and ``pin_names`` are hard filters.  Every returned item is a copy
    annotated with ``matched_terms``, ``unmatched_terms`` and ``match_fields``.
    """
    if match_mode not in SEARCH_MATCH_MODES:
        raise ValueError("match_mode must be auto, all or any")
    needle = query.casefold().strip()
    terms = query_terms(query)
    wanted_pins = {token for token in (_normalized_token(_pin_label(pin)) for pin in pin_names or [])
                   if token}
    package_term = _query_term(package.casefold().strip()) if package and _selector_tokens(package) else None
    if not terms and not (wanted_pins or package_term):
        return []
    parsed = [_query_term(term) for term in terms]
    rows = _search_rows(index)
    candidates: list[tuple[dict[str, Any], tuple[Any, ...]]] = []
    for item, row in zip(index["items"], rows):
        if wanted_pins and not wanted_pins <= row[10]:
            continue
        if package_term and not (_package_matches(package_term, row)
                                 or _ordered_tokens_in(package_term[1], row[0])):
            continue
        candidates.append((item, row))

    def evaluate(row: tuple[Any, ...], strict: bool) -> list[str | None] | None:
        fields: list[str | None] = []
        for term in parsed:
            field = _term_field(term, row)
            if field is None and strict:
                return None
            fields.append(field)
        return fields

    scored: list[tuple[dict[str, Any], tuple[Any, ...], list[str | None]]] = []
    if match_mode in {"auto", "all"}:
        scored = [(item, row, fields) for item, row in candidates
                  if (fields := evaluate(row, True)) is not None]
    if match_mode == "any" or (match_mode == "auto" and not scored):
        scored = [(item, row, fields) for item, row in candidates
                  if (fields := evaluate(row, False)) is not None
                  and (not parsed or any(field is not None for field in fields))]

    def rank(entry: tuple[dict[str, Any], tuple[Any, ...], list[str | None]]) -> tuple[Any, ...]:
        # Token matching lets a one-letter term land inside an unrelated word, so "R_0603" also
        # reaches C_0603 and L_0603, and prose matching widens that again.  Ranking the narrower
        # matches first keeps the obvious hit at the top and leaves the rest as discoveries below.
        item, row, fields = entry
        lib_id = item["lib_id"].casefold()
        matched = [term for term, field in zip(terms, fields) if field is not None]
        return (-len(matched),
                0 if item["name"].casefold() == needle else 1,
                0 if all(term in lib_id for term in matched) else 1,
                0 if all(field in {"name", "library"} for field in fields if field) else 1,
                -sum(1 for term, field in zip(parsed, fields)
                     if field and _term_is_whole_token(term, field, row)),
                -sum(_FIELD_QUALITY[field] for field in fields if field),
                len(item["name"]), item["lib_id"])

    scored.sort(key=rank)
    results: list[dict[str, Any]] = []
    for item, _row, fields in scored[: max(1, min(limit, 100))]:
        results.append({**item,
                        "matched_terms": [term for term, field in zip(terms, fields) if field],
                        "unmatched_terms": [term for term, field in zip(terms, fields) if not field],
                        "match_fields": {term: field for term, field in zip(terms, fields) if field}})
    return results


def search_symbols(query: str, limit: int = 20, project_path: str | Path | None = None, *,
                   match_mode: str = "auto", package: str | None = None,
                   pin_names: list[str] | None = None) -> list[dict[str, Any]]:
    return _search_index(_build_index("symbol", project_path), query, limit,
                         match_mode=match_mode, package=package, pin_names=pin_names)


def _footprint_index(project_path: str | Path | None = None) -> list[dict[str, Any]]:
    return _build_index("footprint", project_path)["items"]


def search_footprints(query: str, limit: int = 20, project_path: str | Path | None = None, *,
                      match_mode: str = "auto") -> list[dict[str, Any]]:
    return _search_index(_build_index("footprint", project_path), query, limit,
                         match_mode=match_mode)
