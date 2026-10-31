#!/usr/bin/env python3
"""Condition-keyed, provenance-bearing component fact store.

The datasheet extraction cache answers "what does this datasheet say about this
part". This module answers a different question: "what did we already learn
about this part *for a usage like this one*, and what is still missing".

Two record kinds live in one per-MPN store:

facts
    Reusable design-intent statements, each scoped by a condition set. A fact
    applies to the current design only when its conditions are a subset of the
    conditions the caller declares. ``IO0`` needing a pull-up under
    ``{manual_boot_control}`` is a different fact from ``IO0`` under ``{}``;
    both may coexist without contradicting each other. Every fact carries its
    own provenance, guidance strength, confidence, and schema version.

page_hints
    Pure acceleration. Which PDF pages previously answered which topic, keyed
    by the source PDF hash. Hints never carry guidance strength and never enter
    an evidence chain: a wrong hint costs a few wasted pages, nothing more.

Freshness is per predicate, not per store. ``PREDICATE_VERSIONS`` records the
schema version of each predicate's ``object`` payload; bumping one predicate
stales only the facts using it and leaves the rest of the accumulated library
intact. This is the difference that lets the store grow instead of being
repeatedly invalidated wholesale the way ``EXTRACTION_VERSION`` invalidates a
whole extraction.

Recorded facts are trusted by default: on a clean hit the caller does not have to
re-read the original PDF or page images. A store nobody trusts is pure overhead,
so distrust is not the safety mechanism.

The safety mechanism is ``verify_facts``. Every cache miss sends a reader back to
the datasheet, and the pages it opens usually also carry facts recorded earlier;
re-checking those costs nothing because the pages are already open. The store
therefore re-audits itself in proportion to how often it fails. What that loop
cannot reach are facts that always hit, so each fact tracks ``verification.count``
and every query surfaces the least-audited ones as ``reverification_targets``.

Trust still stops where the store reports that it does not know: conflicting
facts, a source-hash mismatch, or a stale predicate schema.
See ``references/component-fact-store.md``.

Storage is owned by the global component library; there is no project-local
fallback store, because a per-project fact store would defeat the only purpose
of the store.

Zero external dependencies -- stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
try:
    from kicad_auto_mcp.api import component_facts_evidence_eligible as _evidence_opt_in
    from kicad_auto_mcp.api import find_component_facts as _find_component_facts
    from kicad_auto_mcp.api import publish_component_facts as _publish_component_facts
except ImportError:  # Global library absent: the store cannot exist.
    _evidence_opt_in = None
    _find_component_facts = None
    _publish_component_facts = None


FACT_STORE_SCHEMA = "component_fact_store.v1"
FACT_QUERY_SCHEMA = "component_fact_query.v1"

# Per-predicate payload schema versions. Bump one entry to re-extract only the
# facts that use that predicate. Never bump every entry at once to force a
# global refresh -- that is exactly the whole-file invalidation this store exists
# to avoid.
PREDICATE_VERSIONS = {
    "requires_external": 1,     # object: {component, value, tolerance, notes}
    "decoupling": 2,            # object: {value, return_net, quantity, dielectric, per_pin}
    "pull": 2,                  # object: {direction, net, value_ohm, reason}
    "strap_state": 1,           # object: {level, sampled_at, prohibited_states}
    "unused_disposition": 1,    # object: {disposition, reason}
    "peripheral_requirement": 1,  # object: {peripheral, requirement}
    "rail_requirement": 1,      # object: {voltage_v, tolerance_pct, current_ma}
    "thermal_or_mechanical": 1,  # object: {requirement, notes}
    "network": 1,               # object: {nodes, edges, formula}
}

# Keys a `known` fact must carry, per predicate. Documenting a key in a table
# achieves nothing if nothing enforces it, and the missing keys here were real
# holes: a `pull` that does not say which rail it pulls to is ambiguous the
# moment a part has more than one supply domain, and a `decoupling` fact with an
# implicit return path silently assumes GND.
PREDICATE_REQUIRED_KEYS = {
    "requires_external": ("component",),
    "decoupling": ("value", "return_net"),
    "pull": ("direction", "net"),
    "strap_state": ("level",),
    "unused_disposition": ("disposition",),
    "peripheral_requirement": ("peripheral", "requirement"),
    "rail_requirement": ("voltage_v",),
    "thermal_or_mechanical": ("requirement",),
    "network": ("nodes", "edges"),
}

NETWORK_NODE_KINDS = ("device_pin", "rail", "passive", "junction")

# Fields of the extraction schema's `application_circuit` that a fact of the given
# predicate can also express. Both layers can state the same thing, so precedence
# is fixed rather than left to whichever consumer looks first:
#
#   a fact wins, and `application_circuit` is the fallback when no fact applies.
#
# The two are not redundant. `application_circuit` holds the datasheet's
# unconditional recommendation at whole-file granularity; a fact is scoped to a
# usage, carries its own page-level provenance, and can be re-verified or revoked
# on its own. Reading a value out of `application_circuit` is therefore a signal
# that a fact is worth recording for the usage at hand.
APPLICATION_CIRCUIT_OVERLAP = {
    "decoupling": ("decoupling_cap",),
    "requires_external": ("inductor_recommended", "input_cap_recommended",
                          "output_cap_recommended", "compensation_cap", "bootstrap_cap"),
    "network": ("feedback_resistor_top_ohm", "feedback_resistor_bottom_ohm", "vout_formula"),
}

# Where an element's value comes from. `datasheet_fixed` values are chip facts and
# are stored; `design_calculated` values are outputs of this design's parameter
# calculation and must not be, because freezing one design's numbers into a shared
# chip record is precisely how an evidence cache degrades into a circuit template.
VALUE_SOURCES = ("datasheet_fixed", "design_calculated")

GUIDANCE_STRENGTHS = ("must", "recommended", "preferred")
FACT_STATUSES = ("known", "needs_confirmation", "not_applicable")
CONFIDENCES = ("high", "medium", "low", "unknown")
FACT_TYPES = ("datasheet_fact", "file_fact", "user_fact")
SUBJECT_KINDS = ("pin", "pin_group", "rail", "interface", "device")

# Topics a page hint may describe. Aligned with the section vocabulary of
# references/field-extraction-guide.md so hints and page selection speak the same language.
PAGE_HINT_TOPICS = (
    "pin_table", "absolute_maximum_ratings", "recommended_operating_conditions",
    "electrical_characteristics", "application_circuit", "strapping",
    "power_supply", "peripheral", "package_dimensions", "land_pattern",
    "placement_guidance", "other",
)

# Superseded and revoked records are kept for audit, bounded so a heavily
# revised part cannot grow its store without limit.
MAX_HISTORY_ENTRIES = 200


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _normalize_conditions(conditions: Iterable[str] | None) -> list[str]:
    return sorted({str(item).strip() for item in (conditions or []) if str(item).strip()})


def fact_id(mpn: str, subject_kind: str, subject_ref: str, predicate: str,
            conditions: Iterable[str] | None) -> str:
    """Stable identity for a fact.

    Conditions are part of the identity: the same pin under a different usage is
    a different fact, not an overwrite of the existing one.
    """
    payload = "\0".join([
        mpn.strip().casefold(), subject_kind, str(subject_ref).strip(), predicate,
        ",".join(_normalize_conditions(conditions)),
    ])
    return "fact." + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Fact construction and validation
# ---------------------------------------------------------------------------

def make_fact(mpn: str, subject_kind: str, subject_ref: str, predicate: str,
              obj: dict[str, Any], *, conditions: Iterable[str] | None = None,
              guidance_strength: str = "recommended", status: str = "known",
              confidence: str = "unknown", fact_type: str = "datasheet_fact",
              provenance: dict[str, Any] | None = None,
              recorded_by: str = "") -> dict[str, Any]:
    """Build a normalized fact record. Validate it before recording."""
    normalized_conditions = _normalize_conditions(conditions)
    return {
        "fact_id": fact_id(mpn, subject_kind, subject_ref, predicate, normalized_conditions),
        "subject": {"kind": subject_kind, "ref": str(subject_ref).strip()},
        "predicate": predicate,
        "object": obj,
        "conditions": normalized_conditions,
        "guidance_strength": guidance_strength,
        "status": status,
        "confidence": confidence,
        "fact_type": fact_type,
        "provenance": provenance or {},
        "field_version": PREDICATE_VERSIONS.get(predicate, 0),
        "recorded_at": _now(),
        "recorded_by": recorded_by,
        "verification": _new_verification(),
        "revoked": False,
        "revoked_reason": None,
        "superseded_by": None,
    }


def _new_verification() -> dict[str, Any]:
    """A freshly recorded fact has never been independently re-observed.

    ``count == 0`` does not make a fact untrusted; it marks a fact that has only
    ever been asserted once. Because re-verification happens on a cache miss, a
    fact that always hits is never re-observed -- so this counter is what keeps
    the least-audited facts visible instead of invisible.
    """
    return {"count": 0, "last_verified_at": None, "last_verified_source_hash": None}


def _validate_provenance(provenance: Any, path: str, issues: list[str],
                         require_source: bool) -> None:
    if not isinstance(provenance, dict):
        issues.append(f"{path}: expected object")
        return
    source_hash = provenance.get("source_hash")
    if source_hash is None:
        if require_source:
            issues.append(f"{path}.source_hash: required for datasheet_fact")
    elif not isinstance(source_hash, str) or not source_hash.startswith("sha256:") or \
            len(source_hash) != 71:
        issues.append(f"{path}.source_hash: expected sha256:<64 hex>")
    page = provenance.get("pdf_page")
    if page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 1):
        issues.append(f"{path}.pdf_page: expected positive integer")
    if require_source and not str(provenance.get("evidence") or "").strip():
        issues.append(f"{path}.evidence: required for datasheet_fact")


def _validate_network(obj: dict[str, Any], conditions: Sequence[str],
                      issues: list[str]) -> None:
    """Validate a multi-terminal network payload.

    Concrete values are welcome. What is not allowed is an *unconditional* value
    that only holds at one operating point: a TPS61023 divider of 1M/845k is
    correct for a 5 V output and wrong for 3.3 V, so storing it with no condition
    hands the next design a value that is simply incorrect. Tag it
    ``conditions: ["vout_5v0"]`` and it is fine.

    That is a correctness rule, not a precision one -- it bites a quick hobby
    board exactly as hard as a production one. Values fixed by the part or by a
    spec (Rd = 5.1 k, 100 nF per supply pin) depend on nothing and need no
    condition at all.
    """
    nodes = obj.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        issues.append("object.nodes: expected non-empty array")
        return
    node_ids: set[str] = set()
    for index, node in enumerate(nodes):
        path = f"object.nodes[{index}]"
        if not isinstance(node, dict):
            issues.append(f"{path}: expected object")
            continue
        identifier = str(node.get("id") or "").strip()
        if not identifier:
            issues.append(f"{path}.id: required")
        elif identifier in node_ids:
            issues.append(f"{path}.id: duplicate {identifier!r}")
        else:
            node_ids.add(identifier)
        if node.get("kind") not in NETWORK_NODE_KINDS:
            issues.append(f"{path}.kind: unexpected {node.get('kind')!r}")

    edges = obj.get("edges")
    if not isinstance(edges, list) or not edges:
        issues.append("object.edges: expected non-empty array")
        return
    needs_formula = False
    for index, edge in enumerate(edges):
        path = f"object.edges[{index}]"
        if not isinstance(edge, dict):
            issues.append(f"{path}: expected object")
            continue
        for end in ("from", "to"):
            reference = str(edge.get(end) or "")
            if reference not in node_ids:
                issues.append(f"{path}.{end}: unknown node {reference!r}")
        if not str(edge.get("element") or "").strip():
            issues.append(f"{path}.element: required")
        value_source = edge.get("value_source")
        has_value = edge.get("value") not in (None, "")
        if value_source not in VALUE_SOURCES:
            issues.append(f"{path}.value_source: unexpected {value_source!r}")
        elif value_source == "datasheet_fixed":
            if not has_value:
                issues.append(f"{path}.value: required when value_source is 'datasheet_fixed'")
        elif has_value:
            # A calculated number is storable and reusable, but only once the
            # conditions say which operating point it was calculated for.
            if not conditions:
                issues.append(
                    f"{path}.value: a design_calculated value holds only at one operating "
                    "point; declare the conditions it was sized for, or drop the value and "
                    "record the sizing formula instead"
                )
        else:
            needs_formula = True
    if needs_formula and not str(obj.get("formula") or "").strip():
        issues.append("object.formula: required when a design_calculated element has no value")


def validate_fact(fact: Any) -> list[str]:
    """Return a list of schema issues. Empty list means the fact is recordable."""
    issues: list[str] = []
    if not isinstance(fact, dict):
        return ["fact: expected object"]

    subject = fact.get("subject")
    if not isinstance(subject, dict):
        issues.append("subject: expected object")
    else:
        if subject.get("kind") not in SUBJECT_KINDS:
            issues.append(f"subject.kind: unexpected {subject.get('kind')!r}")
        if not str(subject.get("ref") or "").strip():
            issues.append("subject.ref: required")

    predicate = fact.get("predicate")
    if predicate not in PREDICATE_VERSIONS:
        issues.append(f"predicate: unknown {predicate!r}")

    status = fact.get("status")
    if status not in FACT_STATUSES:
        issues.append(f"status: unexpected {status!r}")
    if fact.get("guidance_strength") not in GUIDANCE_STRENGTHS:
        issues.append(f"guidance_strength: unexpected {fact.get('guidance_strength')!r}")
    if fact.get("confidence") not in CONFIDENCES:
        issues.append(f"confidence: unexpected {fact.get('confidence')!r}")

    fact_type = fact.get("fact_type")
    if fact_type not in FACT_TYPES:
        issues.append(f"fact_type: unexpected {fact_type!r}")

    if not isinstance(fact.get("conditions"), list) or \
            not all(isinstance(item, str) and item.strip() for item in fact.get("conditions") or []):
        issues.append("conditions: expected array of non-empty strings")

    obj = fact.get("object")
    if status == "known":
        if not isinstance(obj, dict) or not obj:
            issues.append("object: required and non-empty when status is 'known'")
        else:
            for key in PREDICATE_REQUIRED_KEYS.get(predicate, ()):
                if obj.get(key) in (None, ""):
                    issues.append(f"object.{key}: required for predicate {predicate!r}")
            if predicate == "network":
                _validate_network(obj, fact.get("conditions") or [], issues)
    elif obj not in (None, {}) and not isinstance(obj, dict):
        issues.append("object: expected object or null")

    version = fact.get("field_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        issues.append("field_version: expected positive integer")
    elif predicate in PREDICATE_VERSIONS and version > PREDICATE_VERSIONS[predicate]:
        # Claiming a future version would make the fact permanently immune to the
        # staleness check that is supposed to force its re-extraction.
        issues.append(
            f"field_version: {version} exceeds the known {predicate} version "
            f"{PREDICATE_VERSIONS[predicate]}"
        )

    # A datasheet fact without a locatable source cannot be re-verified later,
    # so it must never enter the store: an unverifiable claim is the exact way a
    # shared library silently poisons every downstream board.
    _validate_provenance(fact.get("provenance"), "provenance", issues,
                         require_source=(fact_type == "datasheet_fact" and status == "known"))
    return issues


def fact_staleness(fact: dict[str, Any]) -> str:
    """Return a staleness reason for one fact, or '' when the fact is current."""
    predicate = fact.get("predicate")
    required = PREDICATE_VERSIONS.get(predicate)
    if required is None:
        return "unknown_predicate"
    if (fact.get("field_version") or 0) < required:
        return f"predicate_schema_upgrade ({predicate} v{fact.get('field_version')} < v{required})"
    return ""


# ---------------------------------------------------------------------------
# Store access
# ---------------------------------------------------------------------------

def _empty_store(mpn: str) -> dict[str, Any]:
    return {
        "schema_version": FACT_STORE_SCHEMA,
        "mpn": mpn,
        "updated_at": "",
        "facts": [],
        "page_hints": {},
        "history": [],
    }


def _require_backend() -> None:
    if _publish_component_facts is None or _find_component_facts is None:
        raise ValueError(
            "the global component library is required for the component fact store; "
            "install kicad-auto-mcp or disable fact recording"
        )


def load_store(mpn: str, *, config_path: str | Path | None = None) -> dict[str, Any]:
    """Load the per-MPN store, or an empty one when the part is unknown."""
    if _find_component_facts is None:
        return _empty_store(mpn)
    store = _find_component_facts(mpn, config_path)
    if not store:
        return _empty_store(mpn)
    empty = _empty_store(mpn)
    for key, value in empty.items():
        store.setdefault(key, value)
    return store


def _active_index(store: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["fact_id"]: item for item in store.get("facts", [])
            if isinstance(item, dict) and item.get("fact_id")}


def _push_history(store: dict[str, Any], entry: dict[str, Any]) -> None:
    history = store.setdefault("history", [])
    history.append(entry)
    if len(history) > MAX_HISTORY_ENTRIES:
        del history[:len(history) - MAX_HISTORY_ENTRIES]


# Fields the store owns. A caller may not set them, because each one, if taken on
# trust, makes a fact look better audited or more settled than it is: a supplied
# id lets one fact overwrite an unrelated one, a supplied verification count sinks
# a never-checked fact to the bottom of the re-verification worklist, and a
# supplied revoked flag parks a record in the active list where nothing serves it
# and nothing re-audits it.
_STORE_OWNED_FIELDS = ("fact_id", "conditions", "verification", "revoked",
                       "revoked_reason", "superseded_by")


def _normalize_for_record(mpn: str, fact: dict[str, Any]) -> dict[str, Any]:
    """Recompute every store-owned field, discarding whatever the caller supplied."""
    subject = fact["subject"]
    # Duplicate conditions would otherwise inflate the specificity ranking.
    conditions = _normalize_conditions(fact.get("conditions"))
    return dict(
        fact,
        fact_id=fact_id(mpn, subject["kind"], subject["ref"], fact["predicate"], conditions),
        conditions=conditions,
        verification=_new_verification(),
        revoked=False,
        revoked_reason=None,
        superseded_by=None,
    )


def record_facts(mpn: str, facts: Sequence[dict[str, Any]], *, actor: str = "",
                 config_path: str | Path | None = None) -> dict[str, Any]:
    """Merge facts into the per-MPN store.

    Every fact is validated first and the whole batch is rejected if any fact is
    malformed, so a partially-written batch can never leave the store in a state
    nobody intended. A fact with an existing ``fact_id`` supersedes the previous
    record; the previous record moves to ``history`` rather than disappearing,
    so a bad extraction stays traceable after it has been corrected.
    """
    _require_backend()
    issues: list[str] = []
    for index, fact in enumerate(facts):
        issues.extend(f"facts[{index}].{issue}" for issue in validate_fact(fact))
    if issues:
        raise ValueError("invalid facts: " + "; ".join(issues))

    store = load_store(mpn, config_path=config_path)
    store["mpn"] = mpn
    index_by_id = _active_index(store)
    recorded, superseded, unchanged = 0, 0, 0

    for fact in facts:
        fact = _normalize_for_record(mpn, fact)
        identifier = fact["fact_id"]
        previous = index_by_id.get(identifier)
        if previous is not None:
            if _canonical({key: previous.get(key) for key in
                           ("object", "status", "guidance_strength", "confidence",
                            "fact_type", "provenance", "field_version")}) == \
               _canonical({key: fact.get(key) for key in
                           ("object", "status", "guidance_strength", "confidence",
                            "fact_type", "provenance", "field_version")}):
                unchanged += 1
                continue
            retired = dict(previous)
            retired["superseded_by"] = identifier
            retired["superseded_at"] = _now()
            retired["superseded_by_actor"] = actor
            _push_history(store, retired)
            superseded += 1
        else:
            recorded += 1
        index_by_id[identifier] = dict(fact, recorded_by=fact.get("recorded_by") or actor)

    store["facts"] = sorted(index_by_id.values(), key=lambda item: item["fact_id"])
    store["updated_at"] = _now()
    published = _publish_component_facts(mpn, store, config_path)
    return {
        "mpn": mpn, "recorded": recorded, "superseded": superseded,
        "unchanged": unchanged, "active_facts": len(store["facts"]),
        "published": bool(published.get("enabled", True)),
    }


def revoke_fact(mpn: str, identifier: str, *, reason: str, actor: str,
                config_path: str | Path | None = None) -> dict[str, Any]:
    """Retire exactly one fact.

    Single-fact granularity is the point: correcting one bad extraction must not
    require discarding everything else learned about the part.
    """
    _require_backend()
    if not reason.strip():
        raise ValueError("a revocation reason is required")
    store = load_store(mpn, config_path=config_path)
    index_by_id = _active_index(store)
    target = index_by_id.pop(identifier, None)
    if target is None:
        raise ValueError(f"fact not found in active store: {identifier}")
    retired = dict(target, revoked=True, revoked_reason=reason,
                   revoked_at=_now(), revoked_by=actor)
    _push_history(store, retired)
    store["facts"] = sorted(index_by_id.values(), key=lambda item: item["fact_id"])
    store["updated_at"] = _now()
    _publish_component_facts(mpn, store, config_path)
    return {"mpn": mpn, "revoked": identifier, "active_facts": len(store["facts"])}


def verify_facts(mpn: str, *, source_hash: str, confirmed: Iterable[str] = (),
                 contradicted: Iterable[dict[str, Any]] = (), actor: str = "",
                 config_path: str | Path | None = None) -> dict[str, Any]:
    """Fold a fresh reading of the datasheet back into the existing facts.

    This is the audit loop that makes default trust defensible. Whenever a cache
    miss sends a reader back to the PDF, the pages it opens usually also carry
    facts recorded earlier. Checking those costs nothing extra -- the pages are
    already open -- so every miss re-audits part of the store.

    ``confirmed`` stamps facts still observed to hold. ``contradicted`` entries
    are ``{fact_id, reason, evidence}``; a contradicted fact is revoked
    immediately, because the caller is holding the document open and is better
    placed to judge than the earlier reader was. The revoked record stays in
    ``history`` with the contradicting evidence, so the correction is auditable
    and reversible, and the caller should record the corrected fact next.

    The audit is blind to facts that always hit, which is exactly why
    ``verification.count`` is tracked and surfaced by ``query_facts``.
    """
    _require_backend()
    if not (isinstance(source_hash, str) and source_hash.startswith("sha256:")
            and len(source_hash) == 71):
        raise ValueError("source_hash must be sha256:<64 hex>")

    store = load_store(mpn, config_path=config_path)
    index_by_id = _active_index(store)
    stamp = _now()

    confirmed_ids = list(dict.fromkeys(confirmed))
    contradictions = list(contradicted)
    unknown = [identifier for identifier in confirmed_ids if identifier not in index_by_id]
    unknown += [str(item.get("fact_id")) for item in contradictions
                if str(item.get("fact_id")) not in index_by_id]
    if unknown:
        raise ValueError("fact not found in active store: " + ", ".join(sorted(set(unknown))))

    for identifier in confirmed_ids:
        fact = index_by_id[identifier]
        verification = dict(fact.get("verification") or _new_verification())
        verification["count"] = int(verification.get("count") or 0) + 1
        verification["last_verified_at"] = stamp
        verification["last_verified_source_hash"] = source_hash
        index_by_id[identifier] = dict(fact, verification=verification)

    revoked: list[str] = []
    for item in contradictions:
        identifier = str(item.get("fact_id"))
        reason = str(item.get("reason") or "").strip()
        if not reason:
            raise ValueError(f"contradiction for {identifier} requires a reason")
        target = index_by_id.pop(identifier)
        _push_history(store, dict(
            target, revoked=True, revoked_reason=f"contradicted_on_reread: {reason}",
            revoked_at=stamp, revoked_by=actor,
            contradicting_evidence=item.get("evidence"),
            contradicting_source_hash=source_hash,
        ))
        revoked.append(identifier)

    store["facts"] = sorted(index_by_id.values(), key=lambda item: item["fact_id"])
    store["updated_at"] = stamp
    _publish_component_facts(mpn, store, config_path)
    return {"mpn": mpn, "source_hash": source_hash, "confirmed": len(confirmed_ids),
            "contradicted": revoked, "active_facts": len(store["facts"])}


def record_page_hints(mpn: str, source_hash: str, hints: Sequence[dict[str, Any]], *,
                      config_path: str | Path | None = None) -> dict[str, Any]:
    """Record which pages answered which topic for one specific source PDF.

    Hints are keyed by ``source_hash``, so a revised datasheet simply has no
    hints and the reader falls back to the page-selection heuristics.
    """
    _require_backend()
    if not (isinstance(source_hash, str) and source_hash.startswith("sha256:")
            and len(source_hash) == 71):
        raise ValueError("source_hash must be sha256:<64 hex>")
    normalized: list[dict[str, Any]] = []
    for index, hint in enumerate(hints):
        topic = hint.get("topic")
        if topic not in PAGE_HINT_TOPICS:
            raise ValueError(f"hints[{index}].topic: unknown {topic!r}")
        pages = hint.get("pages")
        if not isinstance(pages, list) or not pages or not all(
                isinstance(page, int) and not isinstance(page, bool) and page >= 1
                for page in pages):
            raise ValueError(f"hints[{index}].pages: expected non-empty positive integer array")
        normalized.append({
            "topic": topic,
            "pages": sorted(set(pages)),
            "conditions": _normalize_conditions(hint.get("conditions")),
            "recorded_at": _now(),
        })

    store = load_store(mpn, config_path=config_path)
    store["mpn"] = mpn
    bucket = store.setdefault("page_hints", {}).setdefault(source_hash, [])
    by_topic = {(item["topic"], tuple(item.get("conditions", []))): item for item in bucket}
    for hint in normalized:
        key = (hint["topic"], tuple(hint["conditions"]))
        previous = by_topic.get(key)
        hint["hit_count"] = (previous.get("hit_count", 1) + 1) if previous else 1
        by_topic[key] = hint
    store["page_hints"][source_hash] = sorted(
        by_topic.values(), key=lambda item: (item["topic"], item["conditions"]))
    store["updated_at"] = _now()
    _publish_component_facts(mpn, store, config_path)
    return {"mpn": mpn, "source_hash": source_hash,
            "hints": len(store["page_hints"][source_hash])}


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------

def _applies(fact: dict[str, Any], requested: set[str]) -> bool:
    return set(fact.get("conditions") or []).issubset(requested)


def _subject_key(fact: dict[str, Any]) -> tuple[str, str, str]:
    subject = fact.get("subject") or {}
    return (str(subject.get("kind")), str(subject.get("ref")), str(fact.get("predicate")))


def _resolve_specificity(candidates: list[dict[str, Any]]) -> tuple[list[dict[str, Any]],
                                                                   list[dict[str, Any]],
                                                                   list[dict[str, Any]]]:
    """Split same-subject candidates into winners, overridden, and conflicting.

    The most specific applicable condition set wins. Equally specific facts that
    disagree are never silently resolved -- the caller must confirm.
    """
    if len(candidates) == 1:
        return candidates, [], []
    top = max(len(item.get("conditions") or []) for item in candidates)
    winners = [item for item in candidates if len(item.get("conditions") or []) == top]
    overridden = [item for item in candidates if len(item.get("conditions") or []) != top]
    if len(winners) > 1 and len({_canonical(item.get("object")) for item in winners}) > 1:
        return [], overridden, winners
    return winners[:1], overridden + winners[1:], []


def query_facts(mpn: str, *, conditions: Iterable[str] | None = None,
                predicates: Iterable[str] | None = None,
                current_source_hash: str | None = None,
                config_path: str | Path | None = None) -> dict[str, Any]:
    """Answer 'what do we already know about this part for this usage'.

    The caller declares the conditions of the current design. A fact applies
    only when its condition set is a subset of those conditions.

    The result deliberately distinguishes four outcomes, because the value of
    the store is its ability to say a clear "no":

    ``facts``
        Applicable, current, source-matched, non-conflicting.
    ``needs_confirmation``
        Known but not trustworthy as-is -- recorded against a different revision
        of the datasheet, self-declared as needing confirmation, or contested by
        an equally specific fact.
    ``stale``
        The predicate schema moved on; these must be re-extracted.
    ``gaps``
        Requested predicates with nothing to say. This is the signal that drives
        the reader back to the PDF, and it is why an approximate retriever
        cannot replace this store.
    """
    requested = set(_normalize_conditions(conditions))
    predicate_filter = set(predicates) if predicates else None
    store = load_store(mpn, config_path=config_path)

    facts: list[dict[str, Any]] = []
    needs_confirmation: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    overridden: list[dict[str, Any]] = []
    unlocked_by: set[str] = set()

    applicable: list[dict[str, Any]] = []
    for fact in store.get("facts", []):
        if not isinstance(fact, dict) or fact.get("revoked"):
            continue
        if predicate_filter and fact.get("predicate") not in predicate_filter:
            continue
        if not _applies(fact, requested):
            unlocked_by.update(set(fact.get("conditions") or []) - requested)
            continue
        reason = fact_staleness(fact)
        if reason:
            stale.append({**fact, "stale_reason": reason})
            continue
        applicable.append(fact)

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for fact in applicable:
        grouped[_subject_key(fact)].append(fact)

    for key, candidates in sorted(grouped.items()):
        winners, losers, contested = _resolve_specificity(candidates)
        overridden.extend({**item, "overridden_by_more_specific_conditions": True}
                          for item in losers)
        if contested:
            conflicts.append({
                "subject_kind": key[0], "subject_ref": key[1], "predicate": key[2],
                "candidates": contested,
                "reason": "equally_specific_conditions_disagree",
            })
            needs_confirmation.extend({**item, "hold_reason": "conflicting_facts"}
                                      for item in contested)
            continue
        for fact in winners:
            hold = _hold_reason(fact, current_source_hash)
            if hold:
                needs_confirmation.append({**fact, "hold_reason": hold})
            else:
                facts.append(fact)

    requested_predicates = sorted(predicate_filter) if predicate_filter else []
    answered = {fact.get("predicate") for fact in facts}
    gaps = [predicate for predicate in requested_predicates if predicate not in answered]

    page_hints = _select_page_hints(store, current_source_hash, requested)

    if not facts and not needs_confirmation and not stale:
        reuse_mode = "miss"
    elif facts and not (needs_confirmation or stale or gaps):
        reuse_mode = "hit"
    else:
        reuse_mode = "partial"

    return {
        "schema_version": FACT_QUERY_SCHEMA,
        "mpn": mpn,
        "requested_conditions": sorted(requested),
        "requested_predicates": requested_predicates,
        "current_source_hash": current_source_hash,
        "reuse_mode": reuse_mode,
        "facts": facts,
        "needs_confirmation": needs_confirmation,
        "stale": stale,
        "conflicts": conflicts,
        "overridden": overridden,
        "gaps": gaps,
        "unlocked_by_conditions": sorted(unlocked_by),
        "page_hints": page_hints,
        "unverified": [item["fact_id"] for item in facts
                       if not (item.get("verification") or {}).get("count")],
        "reverification_targets": _reverification_targets(facts),
        "evidence_eligible": _query_evidence_eligible(facts, conflicts,
                                                      current_source_hash, config_path),
        "advisory_only_reason": _advisory_reason(current_source_hash, config_path),
    }


def _reverification_targets(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A worklist of facts worth re-checking while the datasheet is already open.

    Least-audited first. When a query has gaps the reader is going back to the
    PDF anyway; anything on this list that lives on a page it opens is free to
    re-verify, which is what keeps the store honest without a separate audit pass.
    """
    targets = []
    for fact in facts:
        provenance = fact.get("provenance") or {}
        if not provenance.get("pdf_page"):
            continue
        verification = fact.get("verification") or {}
        targets.append({
            "fact_id": fact["fact_id"],
            "pdf_page": provenance.get("pdf_page"),
            "section": provenance.get("section"),
            "verification_count": int(verification.get("count") or 0),
            "last_verified_at": verification.get("last_verified_at"),
        })
    return sorted(targets, key=lambda item: (item["verification_count"],
                                             item["last_verified_at"] or "",
                                             item["pdf_page"]))


def _hold_reason(fact: dict[str, Any], current_source_hash: str | None) -> str:
    """Why an otherwise applicable fact must be confirmed before it is trusted."""
    if fact.get("status") == "needs_confirmation":
        return "recorded_as_needs_confirmation"
    if fact.get("fact_type") != "datasheet_fact":
        return ""
    recorded_hash = (fact.get("provenance") or {}).get("source_hash")
    if not recorded_hash:
        return "provenance_incomplete"
    if current_source_hash and recorded_hash != current_source_hash:
        # The part is the same but the document is not. Downgrade rather than
        # drop: the old fact is still the best available starting point, it just
        # stops being self-certifying.
        return "source_hash_mismatch"
    return ""


def _select_page_hints(store: dict[str, Any], current_source_hash: str | None,
                       requested: set[str]) -> list[dict[str, Any]]:
    buckets = store.get("page_hints") or {}
    if current_source_hash:
        selected = {current_source_hash: buckets.get(current_source_hash, [])}
    else:
        selected = buckets
    results: list[dict[str, Any]] = []
    for source_hash, hints in sorted(selected.items()):
        for hint in hints:
            if not set(hint.get("conditions") or []).issubset(requested):
                continue
            results.append({**hint, "source_hash": source_hash})
    return results


def _config_flag(config_path: str | Path | None) -> bool:
    if _evidence_opt_in is None:
        return False
    try:
        return bool(_evidence_opt_in(config_path))
    except Exception:
        return False


def _query_evidence_eligible(facts: list[dict[str, Any]], conflicts: list[dict[str, Any]],
                             current_source_hash: str | None,
                             config_path: str | Path | None) -> bool:
    """Whether these facts may be consumed as generation evidence.

    True by default: on a clean hit the original PDF and page images do not need
    to be opened again. Three things still force it false, and none of them mean
    the store is distrusted -- they mean it cannot certify this particular answer:

    - conflicts: the store is reporting that it does not know;
    - no declared ``current_source_hash``: a caller that does not say which
      document it holds cannot be told its facts match that document, and
      silence must not be the cheapest way past the revision check;
    - the config opt-out.
    """
    return (bool(facts) and not conflicts and bool(current_source_hash)
            and _config_flag(config_path))


def _advisory_reason(current_source_hash: str | None,
                     config_path: str | Path | None) -> str | None:
    if not _config_flag(config_path):
        return ("component_facts.evidence_eligible is disabled: treat query results as "
                "page-reading hints, not as generation evidence")
    if not current_source_hash:
        return ("no current_source_hash was declared: facts cannot be checked against the "
                "document in use, so treat them as page-reading hints")
    return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _read_json_arg(value: str) -> Any:
    if value == "-":
        return json.load(sys.stdin)
    return json.loads(Path(value).read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config")
    subparsers = parser.add_subparsers(dest="command", required=True)

    recorder = subparsers.add_parser(
        "record", help="merge facts from a JSON file ('-' for stdin) into the store")
    recorder.add_argument("--mpn", required=True)
    recorder.add_argument("--facts", required=True,
                          help="JSON file containing a fact array, or '-' for stdin")
    recorder.add_argument("--actor", default="")

    querier = subparsers.add_parser("query", help="what is already known for this usage")
    querier.add_argument("--mpn", required=True)
    querier.add_argument("--condition", action="append", default=[],
                         help="declared design condition; repeatable")
    querier.add_argument("--predicate", action="append", default=[],
                         help="restrict to these predicates; repeatable")
    querier.add_argument("--source-hash", help="sha256:<hex> of the datasheet in use")

    revoker = subparsers.add_parser("revoke", help="retire exactly one fact")
    revoker.add_argument("--mpn", required=True)
    revoker.add_argument("--fact-id", required=True)
    revoker.add_argument("--reason", required=True)
    revoker.add_argument("--actor", required=True)

    hinter = subparsers.add_parser("hints", help="record page hints for one source PDF")
    hinter.add_argument("--mpn", required=True)
    hinter.add_argument("--source-hash", required=True)
    hinter.add_argument("--hints", required=True,
                        help="JSON file containing a hint array, or '-' for stdin")

    verifier = subparsers.add_parser(
        "verify", help="fold a fresh reading back into existing facts")
    verifier.add_argument("--mpn", required=True)
    verifier.add_argument("--source-hash", required=True)
    verifier.add_argument("--confirmed", action="append", default=[],
                          help="fact_id observed to still hold; repeatable")
    verifier.add_argument("--contradicted",
                          help="JSON file ('-' for stdin) of {fact_id, reason, evidence} entries")
    verifier.add_argument("--actor", default="")

    lister = subparsers.add_parser("list", help="dump the raw store")
    lister.add_argument("--mpn", required=True)

    subparsers.add_parser("schema", help="print predicate and enum vocabularies")

    args = parser.parse_args()
    try:
        if args.command == "record":
            result = record_facts(args.mpn, _read_json_arg(args.facts),
                                  actor=args.actor, config_path=args.config)
        elif args.command == "query":
            result = query_facts(args.mpn, conditions=args.condition,
                                 predicates=args.predicate or None,
                                 current_source_hash=args.source_hash,
                                 config_path=args.config)
        elif args.command == "revoke":
            result = revoke_fact(args.mpn, args.fact_id, reason=args.reason,
                                 actor=args.actor, config_path=args.config)
        elif args.command == "verify":
            result = verify_facts(
                args.mpn, source_hash=args.source_hash, confirmed=args.confirmed,
                contradicted=_read_json_arg(args.contradicted) if args.contradicted else (),
                actor=args.actor, config_path=args.config)
        elif args.command == "hints":
            result = record_page_hints(args.mpn, args.source_hash,
                                       _read_json_arg(args.hints), config_path=args.config)
        elif args.command == "schema":
            result = {
                "store_schema": FACT_STORE_SCHEMA, "query_schema": FACT_QUERY_SCHEMA,
                "predicate_versions": PREDICATE_VERSIONS,
                "guidance_strengths": list(GUIDANCE_STRENGTHS),
                "statuses": list(FACT_STATUSES), "confidences": list(CONFIDENCES),
                "fact_types": list(FACT_TYPES), "subject_kinds": list(SUBJECT_KINDS),
                "predicate_required_keys": {key: list(value) for key, value
                                            in PREDICATE_REQUIRED_KEYS.items()},
                "network_node_kinds": list(NETWORK_NODE_KINDS),
                "value_sources": list(VALUE_SOURCES),
                "page_hint_topics": list(PAGE_HINT_TOPICS),
                "application_circuit_overlap": {key: list(value) for key, value
                                                in APPLICATION_CIRCUIT_OVERLAP.items()},
                "evidence_eligible": _config_flag(args.config),
            }
        else:
            result = load_store(args.mpn, config_path=args.config)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
