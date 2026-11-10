"""Two-tier component preference tables: which parts a person wants a design to use.

A preference is user intent, not chip knowledge: "use TLV75533 for a 3.3 V LDO", "never use
AMS1117", "a 100 nF 0402 capacitor is JLCPCB C307331".  Two tables share one format
(``component_preferences.v1``):

``project``
    ``<project>/component-preferences.json``, committed with the project next to
    ``pcb-assembly-order.json``; git is its history.
``global``
    ``<global library>/records/component_preferences/global.json``, stored through
    ``global_library``; applies to every project and carries the ``organization_default`` seed.

An AI asks with a *need* (category, attributes, tags, optionally a proposed MPN).  An entry hits
when every constraint in its ``match`` is satisfied by the need and its tags are a subset of the
need's tags.  The project tier beats the global tier outright; inside a tier the more specific
entry wins, and equally specific entries naming different parts are a ``conflict`` that is
reported, never decided.  Every write is guarded by the snapshot of the file it replaces: its
full ``sha256:`` digest, or the short ``snapshot:`` reference MCP responses carry.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from ..core.errors import KicadAutoError
from ..core.fileio import json_text, write_bytes_atomic
from ..core.hash_utils import canonical_json_bytes, sha256_hex, sha256_ref
from . import global_library
from ..core.snapshot_refs import snapshot_matches


SCHEMA = "component_preferences.v1"
PROJECT_FILE = "component-preferences.json"
SCOPES = ("project", "global")
TIER_RANK = {"project": 0, "global": 1}
CATEGORIES = ("mcu", "soc", "module", "ldo", "buck", "boost", "power_converter", "usb_connector",
              "connector", "esd", "crystal", "led", "capacitor", "resistor", "inductor", "other")
PASSIVE_UNITS = {"capacitor": "F", "resistor": "ohm", "inductor": "H"}
#: Attributes a passive entry may constrain, with the direction each is compared in.
#: ``exact``: the need must state the value and it must equal the entry's.
#: ``entry_at_least`` / ``entry_at_most``: the entry states what its parts provide; a need that
#: states a requirement is met when the entry's value is >= / <= it, and a need that omits it
#: does not care.  A need that states a requirement the entry does not declare is not met.
PASSIVE_ATTRIBUTES: dict[str, dict[str, Any]] = {
    "value": {"compare": "exact", "type": "number", "rel_tol": "1e-6",
              "unit": "F (capacitor), ohm (resistor), H (inductor)"},
    "package": {"compare": "exact", "type": "string",
                "normalize": "imperial chip size: 1005Metric and C_0402 both mean 0402"},
    "voltage_min_v": {"compare": "entry_at_least", "type": "number", "unit": "V"},
    "tolerance_max_pct": {"compare": "entry_at_most", "type": "number", "unit": "%"},
}
LEVELS = ("must", "prefer", "avoid")
SOURCES = ("user_request", "user_confirmed", "organization_default")
OPS = ("add", "replace", "remove", "promote")
ENTRY_FIELDS = {"id", "level", "category", "match", "tags", "parts", "source", "statement", "reason"}
PART_FIELDS = {"mpn", "manufacturer", "symbol_lib_id", "footprint_lib_id", "vendor_parts"}
_ATTRIBUTE_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_LCSC_CODE = re.compile(r"^C\d+$")
_METRIC = {"0603Metric": "0201", "1005Metric": "0402", "1608Metric": "0603", "2012Metric": "0805",
           "3216Metric": "1206", "3225Metric": "1210"}

#: Organization defaults written into the global table once (``seed_version``): JLCPCB
#: basic-library passives, the parts the order planner resolves plain passives to by default.
SEED_VERSION = 1
_SEED_REASON = "JLCPCB basic-library part: no extended-part loading fee"
_SEED_PASSIVES: tuple[tuple[str, float, str, str, float | None, float], ...] = (
    # category, value, package, LCSC code, voltage rating V, tolerance %
    ("capacitor", 100e-9, "0402", "C307331", 50, 10),
    ("capacitor", 10e-6, "0603", "C19702", 10, 10),
    ("capacitor", 1e-9, "0402", "C1523", 50, 10),
    ("capacitor", 1e-6, "0402", "C52923", 25, 10),
    ("resistor", 10e3, "0402", "C25744", None, 1),
    ("resistor", 2.2e3, "0402", "C25879", None, 1),
    ("resistor", 100e3, "0402", "C25741", None, 1),
)


class PreferenceError(KicadAutoError, ValueError):
    """A request the preference store refuses, with a machine-readable code."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(error_code, message)


def normalize_package(value: str) -> str | None:
    """Imperial chip size of a package or footprint name (``C_0402_1005Metric`` -> ``0402``)."""
    for metric, imperial in _METRIC.items():
        if metric in value:
            return imperial
    match = re.search(r"(?<!\d)(0201|0402|0603|0805|1206|1210)(?!\d)", value)
    return match.group(1) if match else None


def _norm_mpn(value: str) -> str:
    """Uppercase alphanumerics; ``*`` survives as the series wildcard (``IL-G-*P-S3L2-SA``)."""
    return re.sub(r"[^0-9A-Z*]", "", value.upper())


def _names(part: dict[str, Any], mpn: str) -> bool:
    """Whether ``part`` names the concrete ``mpn``, reading ``*`` in its MPN as a wildcard for
    any run, empty included (``*P-VH*`` names ``B2P-VH`` and ``S2P-VH(LF)(SN)``)."""
    if not part.get("mpn"):
        return False
    pattern = ".*".join(re.escape(chunk) for chunk in _norm_mpn(part["mpn"]).split("*"))
    return re.fullmatch(pattern, _norm_mpn(mpn)) is not None


def _text(value: Any, where: str, *, required: bool = True) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise PreferenceError("invalid_preference", f"{where} must be a non-empty string")
    return value.strip()


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PreferenceError("invalid_preference", f"{where} must be a finite number")
    return float(value)


# --- entries ----------------------------------------------------------------------------------

def _attributes(category: str, values: Any, where: str) -> dict[str, Any]:
    """Validate and normalize an entry ``match`` or a need's ``attributes``."""
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise PreferenceError("invalid_preference", f"{where} must be an object")
    result: dict[str, Any] = {}
    for name, value in values.items():
        if not isinstance(name, str) or not _ATTRIBUTE_NAME.match(name):
            raise PreferenceError("invalid_preference", f"{where}.{name} is not a snake_case attribute name")
        if category not in PASSIVE_UNITS:
            result[name] = (value if isinstance(value, bool) else
                            _number(value, f"{where}.{name}") if isinstance(value, (int, float)) else
                            _text(value, f"{where}.{name}"))
            continue
        spec = PASSIVE_ATTRIBUTES.get(name)
        if spec is None:
            raise PreferenceError("unregistered_attribute",
                                  f"{where}.{name} is not a registered {category} attribute; "
                                  f"use one of {sorted(PASSIVE_ATTRIBUTES)}")
        if spec["type"] == "string":
            text = _text(value, f"{where}.{name}")
            result[name] = normalize_package(text) or text.upper()
            continue
        if isinstance(value, str):
            # Listings show a float the 4-decimal response rounding would erase as a numeric
            # string ("1e-07"), so accept it back.
            try:
                value = float(value.strip())
            except ValueError:
                pass
        number = _number(value, f"{where}.{name}")
        if not (number >= 0 if name == "tolerance_max_pct" else number > 0):
            raise PreferenceError("invalid_preference", f"{where}.{name} is out of range")
        result[name] = number
    return dict(sorted(result.items()))


def _tags(values: Any, where: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise PreferenceError("invalid_preference", f"{where} must be a list of strings")
    return sorted({_text(value, f"{where}[]").casefold() for value in values})


def _part(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PreferenceError("invalid_preference", f"{where} must be an object")
    if set(value) - PART_FIELDS:
        raise PreferenceError("invalid_preference", f"{where} has unknown fields {sorted(set(value) - PART_FIELDS)}")
    vendor_parts = value.get("vendor_parts") or {}
    if not isinstance(vendor_parts, dict):
        raise PreferenceError("invalid_preference", f"{where}.vendor_parts must be an object")
    part: dict[str, Any] = {}
    for field in ("mpn", "manufacturer", "symbol_lib_id", "footprint_lib_id"):
        text = _text(value.get(field), f"{where}.{field}", required=False)
        if text is not None:
            if field.endswith("lib_id") and ":" not in text:
                raise PreferenceError("invalid_preference", f"{where}.{field} must be a Library:Name lib_id")
            part[field] = text
    vendors: dict[str, str] = {}
    for vendor, code in vendor_parts.items():
        name = _text(vendor, f"{where}.vendor_parts key").lower()
        code = _text(code, f"{where}.vendor_parts.{name}").upper()
        if name == "jlcpcb" and not _LCSC_CODE.match(code):
            raise PreferenceError("invalid_preference",
                                  f"{where}.vendor_parts.jlcpcb must be an LCSC code like C307331")
        vendors[name] = code
    if vendors:
        part["vendor_parts"] = dict(sorted(vendors.items()))
    if not set(part) & {"mpn", "vendor_parts", "symbol_lib_id", "footprint_lib_id"}:
        raise PreferenceError("invalid_preference",
                              f"{where} needs an mpn, a vendor_parts code or a symbol/footprint lib_id")
    return part


def _part_identity(part: dict[str, Any]) -> list[Any]:
    if part.get("mpn"):
        return ["mpn", _norm_mpn(part["mpn"])]
    if part.get("vendor_parts"):
        return ["vendor", sorted(part["vendor_parts"].items())]
    # A part with no MPN at all, such as a mounting hole, is its symbol and footprint.
    return ["lib", part.get("symbol_lib_id"), part.get("footprint_lib_id")]


def entry(raw: Any, where: str, *, user_confirmed: bool | None = None) -> dict[str, Any]:
    """The canonical stored form of an entry: validated, empties omitted, ``id`` derived.

    ``id`` is ``pref.<16 hex>`` of level, category, match, tags and the parts' identities; a
    caller's value is discarded.  ``user_confirmed`` is checked for writes and skipped on load.
    """
    if not isinstance(raw, dict):
        raise PreferenceError("invalid_preference", f"{where} must be an object")
    if set(raw) - ENTRY_FIELDS:
        raise PreferenceError("invalid_preference", f"{where} has unknown fields {sorted(set(raw) - ENTRY_FIELDS)}")
    level = raw.get("level", "prefer")
    if level not in LEVELS:
        raise PreferenceError("invalid_preference", f"{where}.level must be one of {list(LEVELS)}")
    category = raw.get("category")
    if category not in CATEGORIES:
        raise PreferenceError("unknown_category",
                              f"{where}.category {category!r} is not in the controlled vocabulary "
                              f"{list(CATEGORIES)}")
    match = _attributes(category, raw.get("match"), f"{where}.match")
    tags = _tags(raw.get("tags"), f"{where}.tags")
    if category == "other" and not tags:
        raise PreferenceError("invalid_preference", f"{where}: category 'other' needs at least one tag")
    parts = raw.get("parts")
    if not isinstance(parts, list) or not parts:
        raise PreferenceError("invalid_preference", f"{where}.parts must list at least one part")
    parts = [_part(part, f"{where}.parts[{index}]") for index, part in enumerate(parts)]
    source = raw.get("source")
    if source not in SOURCES:
        raise PreferenceError("invalid_source",
                              f"{where}.source must be one of {list(SOURCES)}; an AI's own selection "
                              "is not a preference and stays in the generation bundle")
    statement = _text(raw.get("statement"), f"{where}.statement", required=False)
    if source == "user_request" and statement is None:
        raise PreferenceError("invalid_preference",
                              f"{where}.statement must quote the user's words for source=user_request")
    if source == "user_confirmed" and user_confirmed is False:
        raise PreferenceError("user_confirmation_required",
                              f"{where}.source=user_confirmed needs user_confirmed=true")
    identity = {"level": level, "category": category, "match": match, "tags": tags,
                "parts": [_part_identity(part) for part in parts]}
    result: dict[str, Any] = {"id": "pref." + sha256_hex(canonical_json_bytes(identity))[:16],
                              "level": level, "category": category}
    if match:
        result["match"] = match
    if tags:
        result["tags"] = tags
    result.update(parts=parts, source=source)
    if statement is not None:
        result["statement"] = statement
    reason = _text(raw.get("reason"), f"{where}.reason", required=False)
    if reason is not None:
        result["reason"] = reason
    return result


def _scope_key(item: dict[str, Any]) -> str:
    return json.dumps([item["category"], item.get("match", {}), item.get("tags", [])], sort_keys=True)


# --- documents --------------------------------------------------------------------------------

def empty_document(scope: str) -> dict[str, Any]:
    document: dict[str, Any] = {"schema_version": SCHEMA, "scope": scope, "entries": []}
    if scope == "global":
        document["seed_version"] = None
    return document


def _validate_document(document: Any, scope: str, label: str) -> dict[str, Any]:
    """Return a stored table, failing closed on anything this store would not have written."""
    if not isinstance(document, dict) or document.get("schema_version") != SCHEMA:
        raise PreferenceError("invalid_preference_table", f"{label}: schema_version must be {SCHEMA}")
    if document.get("scope") != scope:
        raise PreferenceError("invalid_preference_table", f"{label}: scope must be {scope!r}")
    if not isinstance(document.get("entries"), list):
        raise PreferenceError("invalid_preference_table", f"{label}: entries must be a list")
    entries = []
    for index, raw in enumerate(document["entries"]):
        stored = entry(raw, f"{label}.entries[{index}]")
        if raw.get("id") != stored["id"]:
            raise PreferenceError("invalid_preference_table",
                                  f"{label}.entries[{index}].id does not match its content ({stored['id']})")
        if stored["id"] in {item["id"] for item in entries}:
            raise PreferenceError("invalid_preference_table", f"{label}: {stored['id']} appears twice")
        entries.append(stored)
    return {**copy.deepcopy(document), "entries": entries}


def project_path(project_dir: str | Path) -> Path:
    return Path(project_dir).expanduser().resolve() / PROJECT_FILE


def load_project(project_dir: str | Path) -> tuple[dict[str, Any], str | None]:
    """Return ``(table, sha256 or None when absent)`` for a project."""
    root = Path(project_dir).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"project_dir is not a directory: {root}")
    path = root / PROJECT_FILE
    if not path.is_file():
        return empty_document("project"), None
    data = path.read_bytes()
    try:
        document = json.loads(data)
    except ValueError as exc:
        raise PreferenceError("invalid_preference_table", f"{PROJECT_FILE} is not valid JSON: {exc}") from exc
    return _validate_document(document, "project", PROJECT_FILE), sha256_ref(data)


def write_project(project_dir: str | Path, table: dict[str, Any]) -> str:
    data = json_text(table).encode("utf-8")
    write_bytes_atomic(project_path(project_dir), data)
    return sha256_ref(data)


def load_global() -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Return ``(table or None when the library is disabled, sha256 or None when absent, warnings)``."""
    if not global_library.load_config().get("enabled", True):
        return None, None, ["global_library_disabled: the global preference tier is skipped"]
    found = global_library.find_component_preferences()
    if found is None:
        return empty_document("global"), None, []
    return _validate_document(found["store"], "global", "global component preferences"), found["sha256"], []


def publish_global(table: dict[str, Any]) -> str:
    published = global_library.publish_component_preferences(table)
    if not published.get("enabled"):
        raise PreferenceError("global_library_disabled", "the global library is disabled")
    return published["sha256"]


def seed_entries() -> list[dict[str, Any]]:
    """The organization-default entries of :data:`SEED_VERSION`."""
    seeds = []
    for category, value, package, code, voltage, tolerance in _SEED_PASSIVES:
        match: dict[str, Any] = {"value": value, "package": package, "tolerance_max_pct": tolerance}
        if voltage is not None:
            match["voltage_min_v"] = voltage
        seeds.append(entry({"category": category, "match": match, "source": "organization_default",
                            "parts": [{"vendor_parts": {"jlcpcb": code}}], "reason": _SEED_REASON}, "seed"))
    return seeds


def ensure_global_seed() -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Load the global table, writing the organization-default seed once.

    A seed entry is skipped when the table already holds its id or a prefer/must entry for the
    same category, match and tags (the user's wins).  ``seed_version`` is then set, so a seed
    entry the user removes is never written back.
    """
    table, sha, warnings = load_global()
    if table is None or (table.get("seed_version") or 0) >= SEED_VERSION:
        return table, sha, warnings
    ids = {item["id"] for item in table["entries"]}
    scopes = {_scope_key(item) for item in table["entries"] if item["level"] != "avoid"}
    table["entries"] += [seed for seed in seed_entries()
                         if seed["id"] not in ids and _scope_key(seed) not in scopes]
    table["seed_version"] = SEED_VERSION
    return table, publish_global(table), warnings


# --- writes -----------------------------------------------------------------------------------

def _index(table: dict[str, Any], identifier: Any, where: str) -> int:
    identifier = _text(identifier, where)
    for index, item in enumerate(table["entries"]):
        if item["id"] == identifier:
            return index
    raise PreferenceError("unknown_preference", f"{where}: no entry {identifier} in this table")


def _insert(table: dict[str, Any], new: dict[str, Any], *, replaces: int | None, where: str,
            warnings: list[str]) -> str:
    """Add ``new`` (in place of entry ``replaces``); refuse a silent second prefer for one scope."""
    entries = table["entries"]
    if replaces is not None and entries[replaces]["id"] == new["id"]:
        # Same identity, new details (a footprint, the statement, the reason): overwrite in place.
        entries[replaces] = new
        return new["id"]
    if any(item["id"] == new["id"] for item in entries):
        if replaces is not None and entries[replaces]["id"] != new["id"]:
            entries.pop(replaces)
        warnings.append(f"{where}: {new['id']} is already recorded")
        return new["id"]
    duplicate = [item["id"] for index, item in enumerate(entries)
                 if index != replaces and new["level"] != "avoid" and item["level"] != "avoid"
                 and _scope_key(item) == _scope_key(new)]
    if duplicate:
        raise PreferenceError("duplicate_preference_scope",
                              f"{where}: {duplicate[0]} has the same category, match and tags; "
                              "replace it with op=replace")
    if replaces is None:
        entries.append(new)
    else:
        entries[replaces] = new
    return new["id"]


def apply_operations(table: dict[str, Any], scope: str, operations: list[dict[str, Any]], *,
                     user_confirmed: bool = False, promote_from: dict[str, Any] | None = None,
                     ) -> tuple[dict[str, Any], list[str], list[str]]:
    """Return ``(new table, affected ids, warnings)``; fail closed on any error.

    ``promote_from`` is the project table, needed only by ``promote``.
    """
    if scope not in SCOPES:
        raise PreferenceError("invalid_scope", f"scope must be one of {list(SCOPES)}")
    if not isinstance(operations, list) or not operations:
        raise PreferenceError("invalid_preference", "operations must be a non-empty list")
    if scope == "global" and user_confirmed is not True:
        raise PreferenceError("global_preference_requires_user_confirmation",
                              "a global preference applies to every project; write it only after "
                              "the user confirms, with user_confirmed=true")
    result = copy.deepcopy(table)
    affected: list[str] = []
    warnings: list[str] = []
    for index, op in enumerate(operations):
        where = f"operations[{index}]"
        if not isinstance(op, dict) or op.get("op") not in OPS:
            raise PreferenceError("invalid_preference", f"{where}.op must be one of {list(OPS)}")
        kind = op["op"]
        if kind in {"add", "replace"}:
            new = entry(op.get("entry"), f"{where}.entry", user_confirmed=user_confirmed is True)
            replaces = _index(result, op.get("id"), f"{where}.id") if kind == "replace" else None
            if replaces is not None:
                affected.append(result["entries"][replaces]["id"])
            affected.append(_insert(result, new, replaces=replaces, where=where, warnings=warnings))
        elif kind == "remove":
            affected.append(result["entries"].pop(_index(result, op.get("id"), f"{where}.id"))["id"])
        else:  # promote
            if scope != "global" or promote_from is None:
                raise PreferenceError("invalid_scope", f"{where}: promote needs scope=global and project_dir")
            origin = promote_from["entries"][_index(promote_from, op.get("id"), f"{where}.id")]
            affected.append(_insert(result, copy.deepcopy(origin), replaces=None, where=where,
                                    warnings=warnings))
    return result, list(dict.fromkeys(affected)), warnings


# --- resolution -------------------------------------------------------------------------------

def _need(value: Any, index: int) -> dict[str, Any]:
    where = f"needs[{index}]"
    if not isinstance(value, dict):
        raise PreferenceError("invalid_need", f"{where} must be an object")
    category = _text(value.get("category"), f"{where}.category")
    need = {"need_id": str(value.get("need_id") or index), "category": category,
            "tags": _tags(value.get("tags"), f"{where}.tags"),
            "proposed_mpn": _text(value.get("proposed_mpn"), f"{where}.proposed_mpn", required=False),
            "attributes": {}}
    if category in CATEGORIES:
        need["attributes"] = _attributes(category, value.get("attributes"), f"{where}.attributes")
    return need


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, float) and isinstance(right, float):
        return math.isclose(left, right, rel_tol=1e-6)
    if isinstance(left, str) and isinstance(right, str):
        return left.casefold() == right.casefold()
    return False


def _specificity(item: dict[str, Any], need: dict[str, Any]) -> int | None:
    """Matched-constraint count when ``item`` hits ``need``, else None."""
    if item["category"] != need["category"] or not set(item.get("tags", [])) <= set(need["tags"]):
        return None
    passive = item["category"] in PASSIVE_UNITS
    match, attributes = item.get("match", {}), need["attributes"]
    compared = 0
    for name, wanted in match.items():
        compare = PASSIVE_ATTRIBUTES[name]["compare"] if passive else "exact"
        if name not in attributes:
            if compare == "exact":
                return None
            continue
        value = attributes[name]
        if ((compare == "exact" and not _same(wanted, value))
                or (compare == "entry_at_least" and wanted < value)
                or (compare == "entry_at_most" and wanted > value)):
            return None
        compared += 1
    if passive and any(PASSIVE_ATTRIBUTES[name]["compare"] != "exact" and name not in match
                       for name in attributes):
        # A rating the need requires but the entry does not declare is not proven, so not met.
        return None
    return compared + len(item.get("tags", []))


def _part_keys(part: dict[str, Any]) -> set[str]:
    keys = {f"vendor:{vendor}:{code}" for vendor, code in part.get("vendor_parts", {}).items()}
    keys |= {f"{field}:{part[field]}" for field in ("symbol_lib_id", "footprint_lib_id") if part.get(field)}
    if part.get("mpn"):
        keys.add("mpn:" + _norm_mpn(part["mpn"]))
    return keys


def _row(tier: str, item: dict[str, Any], specificity: int, parts: list[dict[str, Any]]) -> dict[str, Any]:
    row = {"tier": tier, "id": item["id"], "level": item["level"], "specificity": specificity,
           "source": item["source"], "parts": parts}
    if item.get("reason"):
        row["reason"] = item["reason"]
    return row


def _locks(row: dict[str, Any], item: dict[str, Any]) -> list[dict[str, Any]]:
    """``project_spec.locks`` objects for a winning ``must`` candidate's first part."""
    part = row["parts"][0]
    reason = item.get("reason") or item.get("statement") or f"{item['source']} component preference"
    return [{"lock_id": f"lock.{item['id']}.{kind}", "kind": kind, "value": part[field],
             "reason": reason, "preference_id": item["id"], "tier": row["tier"]}
            for kind, field in (("part", "mpn"), ("symbol", "symbol_lib_id"), ("footprint", "footprint_lib_id"))
            if part.get(field)]


def resolve_need(need: dict[str, Any], tiers: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """Resolve one validated need against ``[(tier, table)]`` in tier order."""
    result: dict[str, Any] = {"need_id": need["need_id"], "category": need["category"],
                              "status": "miss", "candidates": [], "conflicts": [], "overrides": [],
                              "avoided": [], "lock_candidates": []}
    if need["category"] not in CATEGORIES:
        result.update(status="unknown_category",
                      message=f"category is not in the controlled vocabulary {list(CATEGORIES)}")
        if need["proposed_mpn"]:
            result["proposed_status"] = "allowed"
        return result
    hits = sorted(((tier, item, specificity) for tier, table in tiers for item in table["entries"]
                   if (specificity := _specificity(item, need)) is not None),
                  key=lambda hit: (TIER_RANK[hit[0]], -hit[2], hit[1]["level"] != "must", hit[1]["id"]))
    prefers = [hit for hit in hits if hit[1]["level"] != "avoid"]
    # An avoid binds its own tier and every lower one; a higher tier's prefer overrides it.
    preferred_rank: dict[str, int] = {}
    for tier, item, _ in prefers:
        for part in item["parts"]:
            for key in _part_keys(part):
                preferred_rank.setdefault(key, TIER_RANK[tier])
    avoids = []
    for tier, item, specificity in (hit for hit in hits if hit[1]["level"] == "avoid"):
        rank = TIER_RANK[tier]
        bound = [part for part in item["parts"]
                 if not any(preferred_rank.get(key, rank) < rank for key in _part_keys(part))]
        if len(bound) < len(item["parts"]):
            result["overrides"].append({**_row(tier, item, specificity,
                                               [part for part in item["parts"] if part not in bound]),
                                        "overridden_by": SCOPES[0]})
        if bound:
            avoids.append((rank, item, bound))
    candidates, rows_by_id = [], {}
    for tier, item, specificity in prefers:
        kept = []
        for part in item["parts"]:
            blocker = next((avoid for rank, avoid, bound in avoids if rank <= TIER_RANK[tier]
                            and any(_part_keys(part) & _part_keys(other) for other in bound)), None)
            if blocker is None:
                kept.append(part)
            else:
                result["avoided"].append({"part": part, "avoided_by": blocker["id"], "filtered_from": item["id"]})
        if kept:
            candidates.append(_row(tier, item, specificity, kept))
            rows_by_id[item["id"]] = item
    listed = {(row["avoided_by"], json.dumps(row["part"], sort_keys=True)) for row in result["avoided"]}
    for _, item, bound in avoids:
        result["avoided"] += [{"part": part, "avoided_by": item["id"], "filtered_from": None} for part in bound
                              if (item["id"], json.dumps(part, sort_keys=True)) not in listed]
    winning = candidates[0]["tier"] if candidates else None
    top: list[dict[str, Any]] = []
    if candidates:
        effective = [row for row in candidates if row["tier"] == winning]
        result["overrides"] += [{**row, "overridden_by": winning} for row in candidates if row["tier"] != winning]
        top = [row for row in effective if row["specificity"] == effective[0]["specificity"]]
        if len({json.dumps([sorted(_part_keys(part)) for part in row["parts"]]) for row in top}) > 1:
            result.update(status="conflict", conflicts=[row["id"] for row in top])
        else:
            result["status"] = "hit"
            if top[0]["level"] == "must":
                result["lock_candidates"] = _locks(top[0], rows_by_id[top[0]["id"]])
    result["candidates"] = candidates
    if proposed := need["proposed_mpn"]:
        musts = [row for row in top if row["level"] == "must"]
        if any(_names(part, proposed) for _, _, bound in avoids for part in bound):
            result["proposed_status"] = "avoided"
        elif musts and not any(_names(part, proposed) for row in musts for part in row["parts"]):
            result["proposed_status"] = "conflicts_with_must"
        elif any(_names(part, proposed) for row in candidates if row["tier"] == winning for part in row["parts"]):
            result["proposed_status"] = "preferred"
        else:
            result["proposed_status"] = "allowed"
    return result


def load_tiers(project_dir: str | Path | None, scope: str = "effective",
               ) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, dict[str, Any]], list[str]]:
    """Load the tables a scope reads, seeding the global one; returns ``(tiers, info, warnings)``."""
    if scope not in {"effective", "project", "global"}:
        raise PreferenceError("invalid_scope", "scope must be effective, project or global")
    tiers: list[tuple[str, dict[str, Any]]] = []
    info: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    if scope != "global" and project_dir is not None:
        table, sha = load_project(project_dir)
        tiers.append(("project", table))
        info["project"] = {"path": str(project_path(project_dir)), "snapshot_ref": sha}
    elif scope == "project":
        raise PreferenceError("project_dir_required", "scope=project needs project_dir")
    if scope != "project":
        table, sha, warnings = ensure_global_seed()
        if table is not None:
            tiers.append(("global", table))
            info["global"] = {"snapshot_ref": sha, "seed_version": table.get("seed_version")}
    return tiers, info, warnings


def _model_value(value: Any) -> Any:
    """A float the transport's 4-decimal rounding would change, as its exact numeric string."""
    if isinstance(value, float) and round(value, 4) != value:
        return repr(value)
    return value


def _listed_entry(item: dict[str, Any]) -> dict[str, Any]:
    if "match" not in item:
        return item
    return {**item, "match": {name: _model_value(value) for name, value in item["match"].items()}}


def resolve(project_dir: str | Path | None, needs: Iterable[dict[str, Any]] | None,
            scope: str = "effective", *, response_profile: str = "summary",
            categories: Iterable[str] | None = None, tiers: Iterable[str] | None = None,
            ids: Iterable[str] | None = None) -> dict[str, Any]:
    """Resolve needs, or with no needs describe both tables.

    The table listing is a ``summary`` by default: per tier its snapshot and entry counts by
    category and level.  ``categories``/``tiers``/``ids`` select entries to list in full;
    ``response_profile="full"`` lists every selected entry plus the attribute registry.
    """
    if response_profile not in {"summary", "full"}:
        raise PreferenceError("invalid_response_profile", "response_profile must be summary or full")
    categories, tiers, ids = (sorted(set(values or [])) for values in (categories, tiers, ids))
    if unknown := sorted(set(categories) - set(CATEGORIES)):
        raise PreferenceError("unknown_category",
                              f"categories {unknown} are not in the controlled vocabulary {list(CATEGORIES)}")
    if unknown := sorted(set(tiers) - set(SCOPES)):
        raise PreferenceError("invalid_scope", f"tiers {unknown} must be among {list(SCOPES)}")
    loaded, info, warnings = load_tiers(project_dir, scope)
    response: dict[str, Any] = {"success": True, "schema_version": SCHEMA, "scope": scope, "tables": info}
    needs = list(needs or [])
    filtered = bool(categories or tiers or ids)
    if needs:
        if filtered:
            raise PreferenceError("invalid_filter",
                                  "categories, tiers and ids select table entries; omit them with needs")
        response["needs"] = [resolve_need(_need(need, index), loaded) for index, need in enumerate(needs)]
    else:
        response["response_profile"] = response_profile
        found: set[str] = set()
        for tier, table in loaded:
            entries = table["entries"]
            info[tier]["counts"] = {
                "entries": len(entries),
                "by_category": dict(sorted(Counter(item["category"] for item in entries).items())),
                "by_level": dict(sorted(Counter(item["level"] for item in entries).items())),
            }
            selected = [item for item in entries
                        if (not tiers or tier in tiers)
                        and (not categories or item["category"] in categories)
                        and (not ids or item["id"] in ids)]
            found.update(item["id"] for item in selected)
            if filtered or response_profile == "full":
                info[tier]["entries"] = [_listed_entry(item) for item in selected]
        if missing := sorted(set(ids) - found):
            response["missing_ids"] = missing
        response["categories"] = list(CATEGORIES)
        if response_profile == "full":
            response["attribute_registry"] = {
                "passive_categories": PASSIVE_UNITS,
                "passive_attributes": PASSIVE_ATTRIBUTES,
                "other_categories": "snake_case scalar attributes, exact match"}
    if warnings:
        response["warnings"] = warnings
    return response


def record(project_dir: str | Path | None, scope: str, operations: list[dict[str, Any]],
           expected_snapshot_ref: str | None, user_confirmed: bool = False) -> dict[str, Any]:
    """Apply operations to one table under its snapshot guard and write it.

    The guard is the table's full ``sha256:`` digest or its ``snapshot:`` reference, and null
    exactly while the table does not exist.
    """
    promote_from = None
    if scope == "project":
        if project_dir is None:
            raise PreferenceError("project_dir_required", "scope=project needs project_dir")
        table, current = load_project(project_dir)
        path = str(project_path(project_dir))
    elif scope == "global":
        table, current, warnings = load_global()
        if table is None:
            raise PreferenceError("global_library_unavailable", "; ".join(warnings))
        path = None
        if project_dir is not None:
            promote_from = load_project(project_dir)[0]
    else:
        raise PreferenceError("invalid_scope", f"scope must be one of {list(SCOPES)}")
    fresh = (expected_snapshot_ref is None if current is None
             else expected_snapshot_ref is not None
             and snapshot_matches(current, expected_snapshot_ref))
    if not fresh:
        raise KicadAutoError(
            "stale_snapshot", f"the {scope} preference table changed; re-read its snapshot_ref and retry",
            scope=scope, snapshot_ref=current, reread_operation="resolve_component_preferences",
            reread_arguments={"project_dir": None if project_dir is None else str(project_dir),
                              "scope": scope})
    updated, affected, warnings = apply_operations(table, scope, operations, user_confirmed=user_confirmed,
                                                   promote_from=promote_from)
    sha = write_project(project_dir, updated) if scope == "project" else publish_global(updated)
    response = {"success": True, "scope": scope, "snapshot_ref": sha, "affected_ids": affected,
                "counts": {"entries": len(updated["entries"])}}
    if path is not None:
        response["path"] = path
    if warnings:
        response["warnings"] = warnings
    return response


# --- passive vendor parts (order planning) ----------------------------------------------------

def passive_need(kind: str, value: float, package: str, voltage_v: float | None,
                 tolerance_pct: float | None) -> dict[str, Any]:
    attributes: dict[str, Any] = {"value": value, "package": package}
    if voltage_v is not None:
        attributes["voltage_min_v"] = voltage_v
    if tolerance_pct is not None:
        attributes["tolerance_max_pct"] = tolerance_pct
    return {"category": kind, "attributes": attributes}


def vendor_preference(need: dict[str, Any], tiers: list[tuple[str, dict[str, Any]]],
                      vendor: str) -> dict[str, Any]:
    """The first ``vendor`` code among a need's winning candidates.

    Returns ``{status, tier?, vendor_part?, mpn?, preference_id?, conflicts?}``; ``vendor_part``
    is None when the winning parts carry only an MPN (``mpn`` is then the first one).
    """
    result = resolve_need(_need(need, 0), tiers)
    if result["status"] != "hit":
        return {"status": result["status"], "conflicts": result["conflicts"]}
    winning = result["candidates"][0]["tier"]
    rows = [row for row in result["candidates"] if row["tier"] == winning]
    for row in rows:
        for part in row["parts"]:
            code = part.get("vendor_parts", {}).get(vendor)
            if code:
                return {"status": "hit", "tier": winning, "vendor_part": code, "preference_id": row["id"]}
    first = next((part for row in rows for part in row["parts"] if part.get("mpn")), None)
    return {"status": "hit", "tier": winning, "vendor_part": None,
            "mpn": first["mpn"] if first else None, "preference_id": rows[0]["id"]}
