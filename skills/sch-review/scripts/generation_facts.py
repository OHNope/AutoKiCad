#!/usr/bin/env python3
"""Index the facts a generation run already verified, scoped per semantic partition.

The semantic review worker used to re-read datasheets and re-derive facts the generation run had
recorded with source evidence (parameter results, constraint and semantic-manifest items,
connectivity-contract blocks and power tree, datasheet extractions).  This module turns those
artifacts into a compact, hash-bound index: each fact carries only its id, kind, artifact key,
component references, nets and ``[source_id, pages]`` citations, never its statement or value.
Facts whose artifact or source no longer matches its recorded hash, items that are explicitly
open, and items without any source citation are listed as open items instead, so the worker
spends its budget on deltas and open questions.

Facts are grouped by artifact key; a citation is a bare ``source_id`` or ``[source_id, pages]``
and the source hash lives once in the packet's ``source_registry``.  Each partition also receives a bounded object/net slice so the worker requests
``read_schematic_slices`` for that partition only, instead of the whole artifact inventory.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import file_sha256 as _file_sha256  # noqa: E402


SCHEMA_VERSION = "sch_review_verified_facts.v1"
EXTRACTION_DIR = Path(".kicad-auto") / "datasheets" / "extracted"

# Handoff artifacts that record design facts.  Bindings, snapshots, receipts, diagnostics and
# unknown kinds are not indexed; they stay in the packet's artifact inventory.
FACT_ARTIFACT_KINDS = frozenset({
    "parameter_results", "semantic_manifest", "constraint_set", "confidence_annotations",
    "footprint_assignment", "project_spec",
})
# Tables inside a fact artifact that hold one fact per row.  ``required_pins`` and ``devices``
# are per-pin connectivity rows the deterministic core already checks.
FACT_TABLES = ("items", "requirements", "locks", "core_parts", "open_questions",
               "functional_blocks", "decoupling_capacitors", "power_flags")
OPEN_TABLES = frozenset({"open_questions"})
# A requirement is what the review traces, never a fact the generation already proved.
TRACE_TABLES = frozenset({"requirements"})
USER_PROVENANCE = frozenset({"user", "user_confirmed", "user_stated", "user_requirement"})
ID_KEYS = ("block_id", "constraint_id", "requirement_id", "decision_id", "param_id",
           "parameter_id", "relation_id", "annotation_id", "lock_id", "question_id",
           "rail_id", "object_ref_id", "id", "reference", "mpn")
KIND_KEYS = ("kind", "anchor_kind", "category", "role", "strength")
OBJECT_KEYS = ("member_object_refs", "member_references", "objects", "object_refs",
               "anchor_object_ref", "object_ref_id", "references", "reference",
               "component_ref", "source_objects")
NET_KEYS = ("net", "nets", "rail", "boundary_nets")
SOURCE_KEYS = ("source_refs", "evidence_refs", "source_ref", "source_id")
PAGE_KEYS = ("source_page", "pdf_page", "page", "pages")
OPEN_STATUSES = frozenset({
    "open", "unknown", "needs_user", "unverified", "pending", "blocked", "degraded",
    "failed", "fail", "assumed", "unresolved", "stale",
})
STALE_SOURCE_STATUSES = frozenset({"invalid", "stale"})

PARTITION_PATTERNS = {
    "power_and_decoupling": re.compile(
        r"\b(?:power\w*|rails?|ldo|regulat\w*|buck|boost|suppl\w*|decoupl\w*|bulk|batter\w*|"
        r"charg\w*|pmic|vdd\w*|vcc\w*|sequenc\w*|current|thermal|pwr\w*)\b"),
    "reset_enable_and_boot_straps": re.compile(
        r"\b(?:reset\w*|boot\w*|straps?|strapping|enable\w*|en|xshut\w*|shutdown|wake\w*|"
        r"sequenc\w*|por|chip_pu)\b"),
    "interface_protocol_roles": re.compile(
        r"\b(?:interface\w*|usb\w*|can|uart|spi|i2c|i2s|mipi|csi|dsi|sdio|connector\w*|"
        r"protocol\w*|io|level|shift\w*|gpio\w*|ethernet|rs485|swd|jtag|trigger\w*)\b"),
    "datasheet_profile_required_support": re.compile(
        r"\b(?:datasheet\w*|profile\w*|application\w*|support\w*|crystal|clock\w*|oscillat\w*|"
        r"esd|protect\w*|parameter\w*|extraction|footprint\w*|core_parts?)\b"),
    "requirements_traceability": re.compile(
        r"\b(?:requirements?|locks?|constraints?|open_questions?|project_spec|decisions?)\b"),
}
CONTRACT_EVIDENCE_PREFIX = "connectivity_contract#"
DATASHEET_ARTIFACT_KINDS = frozenset({"parameter_results", "footprint_assignment",
                                      "datasheet_extraction"})

MAX_FACTS = 240
MAX_FACT_OBJECTS = 8
MAX_FACT_NETS = 6
MAX_FACT_SOURCES = 4
MAX_SOURCE_PAGES = 8
MAX_PARTITION_OBJECTS = 48
MAX_PARTITION_NETS = 32
MAX_EXTRACTIONS = 64


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item.strip()]
    return []


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _pages(value: Any) -> list[int]:
    pages: list[int] = []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, bool):
            continue
        if isinstance(item, int) and item > 0:
            pages.append(item)
        elif isinstance(item, str) and item.strip().isdigit():
            pages.append(int(item.strip()))
    return sorted(set(pages))[:MAX_SOURCE_PAGES]


class _Index:
    def __init__(self, source_registry: dict[str, dict[str, Any]]) -> None:
        self.source_registry = source_registry
        self.artifacts: dict[str, dict[str, Any]] = {}
        self.facts: dict[str, dict[str, Any]] = {}
        self.fact_ids: set[str] = set()
        self.partitions: dict[str, dict[str, Any]] = {}
        self.object_names: dict[str, str] = {}
        self.stale_artifacts: list[str] = []
        self.truncated = 0

    # -- citations ---------------------------------------------------------------------------
    def _source_id(self, value: str) -> str | None:
        value = value.strip()
        if value in self.source_registry or value.startswith("source."):
            return value
        return None

    def sources(self, item: dict[str, Any]) -> list[list[Any]]:
        cited: dict[str, list[int]] = {}

        def add(source_id: str | None, pages: list[int]) -> None:
            if source_id:
                cited[source_id] = sorted(set(cited.get(source_id, [])) | set(pages))

        for key in SOURCE_KEYS:
            value = item.get(key)
            for entry in value if isinstance(value, list) else [value]:
                if isinstance(entry, str):
                    add(self._source_id(entry), [])
                elif isinstance(entry, dict):
                    ref = entry.get("source_id") or entry.get("source_ref")
                    pages: list[int] = []
                    for page_key in PAGE_KEYS:
                        pages.extend(_pages(entry.get(page_key)))
                    if isinstance(ref, str):
                        add(self._source_id(ref), pages)
        return [[source_id, pages[:MAX_SOURCE_PAGES]] if pages else source_id
                for source_id, pages in list(cited.items())[:MAX_FACT_SOURCES]]

    def objects(self, item: dict[str, Any]) -> list[str]:
        names: list[str] = []
        for key in OBJECT_KEYS:
            for value in _strings(item.get(key)):
                name = self.object_names.get(value)
                if name is None:
                    name = value.removeprefix("object.") if value.startswith("object.") else value
                if name not in names:
                    names.append(name)
        return names

    @staticmethod
    def nets(item: dict[str, Any]) -> list[str]:
        nets: list[str] = []
        for key in NET_KEYS:
            nets.extend(_strings(item.get(key)))
        for assertion in item.get("assertions") or []:
            if isinstance(assertion, dict):
                nets.extend(_strings(assertion.get("net")))
        return list(dict.fromkeys(nets))

    # -- recording ---------------------------------------------------------------------------
    def add_artifact(self, key: str, path: str, sha256: str | None) -> None:
        self.artifacts[key] = {"path": path, "sha256": sha256}

    def add_fact(self, fact_id: str, *, artifact_key: str, kind: str, classify_text: str,
                 objects: list[str], nets: list[str], sources: list[Any],
                 open_reason: str | None, basis: str = "source",
                 extra_partitions: tuple[str, ...] = ()) -> None:
        if len(self.fact_ids) >= MAX_FACTS:
            self.truncated += 1
            return
        cited = [entry if isinstance(entry, str) else entry[0] for entry in sources]
        stale = [source_id for source_id in cited
                 if self.source_registry.get(source_id, {}).get("cache_status")
                 in STALE_SOURCE_STATUSES]
        if open_reason is None and stale:
            open_reason = "stale_source"
        if open_reason is None and not sources and basis == "source":
            open_reason = "no_source"
        unique = fact_id
        suffix = 2
        while unique in self.fact_ids:
            unique = f"{fact_id}#{suffix}"
            suffix += 1
        self.fact_ids.add(unique)
        record: dict[str, Any] = {"kind": kind}
        if objects:
            record["objects"] = objects[:MAX_FACT_OBJECTS]
            if len(objects) > MAX_FACT_OBJECTS:
                record["objects_more"] = len(objects) - MAX_FACT_OBJECTS
        if nets:
            record["nets"] = nets[:MAX_FACT_NETS]
        if sources:
            record["sources"] = sources
        if basis != "source":
            record["basis"] = basis
        if open_reason:
            record["open"] = open_reason
        self.facts.setdefault(artifact_key, {})[unique] = record
        text = re.sub(r"[^a-z0-9]+", " ", classify_text.lower().replace("_", " "))
        text = f"{text} {classify_text.lower()}"
        matched = [partition for partition, pattern in PARTITION_PATTERNS.items()
                   if pattern.search(text)]
        matched.extend(partition for partition in extra_partitions if partition not in matched)
        if not matched:
            matched = ["requirements_traceability"]
        for partition in matched:
            scope = self.partitions.setdefault(partition, {
                "verified_facts": [], "open_items": [], "objects": [], "nets": [],
            })
            scope["open_items" if open_reason else "verified_facts"].append(unique)
            for name in objects:
                if name not in scope["objects"]:
                    scope["objects"].append(name)
            for net in nets:
                if net not in scope["nets"]:
                    scope["nets"].append(net)


def _item_id(item: dict[str, Any], table: str, index: int) -> str:
    for key in ID_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return f"{table}[{index}]"


def _item_kind(item: dict[str, Any], table: str) -> str:
    for key in KIND_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return table


def _open_reason(item: dict[str, Any], table: str) -> str | None:
    if table in OPEN_TABLES:
        return "open_question"
    if table in TRACE_TABLES:
        return "trace_requirement"
    for key in ("status", "state", "binding_status"):
        value = item.get(key)
        if isinstance(value, str) and value.strip().casefold() in OPEN_STATUSES:
            return f"{key}:{value.strip()}"
    if str(item.get("confidence") or "").casefold() == "low":
        return "low_confidence"
    return None


def _index_items(index: _Index, document: dict[str, Any], *, artifact_key: str,
                 artifact_kind: str, open_reason: str | None, basis: str = "source") -> None:
    for table in FACT_TABLES:
        rows = document.get(table)
        if not isinstance(rows, list):
            continue
        for position, item in enumerate(rows):
            if not isinstance(item, dict):
                continue
            if artifact_kind == "footprint_assignment":
                receipt = item.get("resolution_receipt")
                if not isinstance(receipt, dict) or not receipt.get("datasheet_evidence_hash"):
                    continue
            kind = _item_kind(item, table)
            fact_id = _item_id(item, table, position)
            item_basis = basis
            provenance = str(item.get("provenance") or item.get("source") or "").casefold()
            if basis == "source" and (provenance in USER_PROVENANCE
                                      or provenance.startswith("user")):
                item_basis = "user_stated"
            # A footprint whose pin/pad contract generation validated, against package evidence
            # bound by hash, is checked mechanically; it is not a semantic question.  rec10 sent
            # its 33 such rows (every passive and connector) to the worker as no_source open items.
            # A relation whose only evidence is the generation's connectivity contract (a
            # decoupling service citing ``connectivity_contract#/decoupling_capacitors/N``)
            # restates a row indexed below with that basis; rec12 sent its 7 as no_source.
            cited = _strings(item.get("evidence_refs"))
            if basis == "source" and cited and all(ref.startswith(CONTRACT_EVIDENCE_PREFIX)
                                                   for ref in cited):
                item_basis = "generation_connectivity_contract"
            if artifact_kind == "footprint_assignment" and \
                    (item.get("contract_result") or {}).get("valid") is True and \
                    (item.get("package_evidence") or {}).get("datasheet_evidence_hash"):
                item_basis = "footprint_contract"
            index.add_fact(
                fact_id, artifact_key=artifact_key, kind=kind,
                classify_text=" ".join((artifact_kind, table, kind,
                                        str(item.get("anchor_kind") or ""), fact_id)),
                objects=index.objects(item), nets=index.nets(item),
                sources=index.sources(item),
                open_reason=open_reason or _open_reason(item, table), basis=item_basis,
                extra_partitions=(("datasheet_profile_required_support",)
                                  if artifact_kind in DATASHEET_ARTIFACT_KINDS else ()),
            )


def _object_names(document: Any) -> dict[str, str]:
    names: dict[str, str] = {}
    rows = document.get("items") if isinstance(document, dict) else None
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("object_ref_id"), str):
            continue
        locator = ((item.get("mcp_ref") or {}).get("locator") or {}) if isinstance(
            item.get("mcp_ref"), dict) else {}
        reference = item.get("reference") or locator.get("reference")
        if isinstance(reference, str) and reference.strip():
            names[item["object_ref_id"]] = reference.strip()
    return names


def _relative(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _connectivity_contract(handoff: dict[str, Any], handoff_path: Path | None,
                           root: Path) -> tuple[Path | None, str | None]:
    """The generation's connectivity contract and the hash its semantic handoff bound."""
    if handoff_path is None:
        return None, None
    candidate = handoff_path.parent / "connectivity_contract.json"
    declared = (handoff.get("input_hashes") or {}).get("connectivity_contract")
    semantic = handoff.get("semantic_analysis")
    if declared is None and isinstance(semantic, dict):
        semantic_path = semantic.get("handoff_path")
        if isinstance(semantic_path, str):
            semantic_handoff = _load((root / semantic_path).resolve())
            if isinstance(semantic_handoff, dict):
                declared = (semantic_handoff.get("input_hashes") or {}).get(
                    "connectivity_contract")
    return (candidate if candidate.is_file() else None), declared


def build_index(
    handoff: dict[str, Any], *, root: Path, handoff_path: Path | None,
    source_registry: dict[str, dict[str, Any]],
    resolve_artifact: Callable[[object], Path | None],
    partitions: list[str] | tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Return ``(verified_generation_facts, partition_scopes)`` for one semantic packet."""
    index = _Index(source_registry)
    entries = [item for item in handoff.get("artifacts", []) if isinstance(item, dict)]
    for entry in entries:
        if entry.get("kind") == "object_refs":
            path = resolve_artifact(entry.get("path"))
            if path:
                index.object_names.update(_object_names(_load(path)))

    for entry in entries:
        kind = str(entry.get("kind") or "artifact")
        if kind not in FACT_ARTIFACT_KINDS:
            continue
        path = resolve_artifact(entry.get("path"))
        document = _load(path) if path else None
        if not isinstance(document, dict):
            continue
        actual = _file_sha256(path)
        declared = entry.get("sha256")
        key = f"art.{kind}"
        index.add_artifact(key, _relative(path, root), actual)
        stale = isinstance(declared, str) and declared != actual
        if stale:
            index.stale_artifacts.append(key)
        _index_items(index, document, artifact_key=key, artifact_kind=kind,
                     open_reason="stale_artifact" if stale else None)

    contract_path, declared = _connectivity_contract(handoff, handoff_path, root)
    contract = _load(contract_path) if contract_path else None
    if isinstance(contract, dict):
        actual = _file_sha256(contract_path)
        key = "art.connectivity_contract"
        index.add_artifact(key, _relative(contract_path, root), actual)
        stale = isinstance(declared, str) and declared != actual
        if stale:
            index.stale_artifacts.append(key)
        reason = "stale_artifact" if stale else None
        _index_items(index, contract, artifact_key=key, artifact_kind="connectivity_contract",
                     open_reason=reason, basis="generation_connectivity_contract")
        tree = contract.get("power_tree")
        if isinstance(tree, dict):
            _index_items(index, {"items": tree.get("rails") or []}, artifact_key=key,
                         artifact_kind="power_tree", open_reason=reason)

    mpn_objects: dict[str, list[str]] = {}
    for record in source_registry.values():
        for mpn in _strings(record.get("mpn")):
            mpn_objects.setdefault(mpn.casefold(), []).extend(_strings(record.get("components")))
    extraction_dir = root / EXTRACTION_DIR
    files = sorted(path for path in extraction_dir.glob("*.json")
                   if path.name != "manifest.json") if extraction_dir.is_dir() else []
    for path in files[:MAX_EXTRACTIONS]:
        document = _load(path)
        if not isinstance(document, dict):
            continue
        metadata = document.get("extraction_metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        mpn = str(document.get("mpn") or path.stem)
        key = f"art.extraction.{mpn}"
        index.add_artifact(key, _relative(path, root), _file_sha256(path))
        source_id = metadata.get("source_id")
        sources: list[list[Any]] = []
        reason = None
        if isinstance(source_id, str) and source_id.strip():
            pages = _pages(metadata.get("extracted_from_pages"))
            sources = [[source_id, pages] if pages else source_id]
            registered = source_registry.get(source_id, {}).get("sha256")
            if registered and metadata.get("source_pdf_hash") not in {None, registered}:
                reason = "stale_source"
        index.add_fact(
            f"extraction.{mpn}", artifact_key=key, kind="datasheet_extraction",
            classify_text=f"datasheet_extraction {document.get('category') or ''}",
            objects=list(dict.fromkeys(mpn_objects.get(mpn.casefold(), []))), nets=[],
            sources=sources, open_reason=reason,
            extra_partitions=("datasheet_profile_required_support",),
        )

    scopes: dict[str, dict[str, Any]] = {}
    for partition in partitions or tuple(PARTITION_PATTERNS):
        scope = index.partitions.get(partition, {
            "verified_facts": [], "open_items": [], "objects": [], "nets": [],
        })
        objects, nets = scope["objects"], scope["nets"]
        compact: dict[str, Any] = {
            "verified_facts": scope["verified_facts"],
            "open_items": scope["open_items"],
            "objects": objects[:MAX_PARTITION_OBJECTS],
            "nets": nets[:MAX_PARTITION_NETS],
        }
        if len(objects) > MAX_PARTITION_OBJECTS or len(nets) > MAX_PARTITION_NETS:
            compact["truncated"] = {"objects": max(0, len(objects) - MAX_PARTITION_OBJECTS),
                                    "nets": max(0, len(nets) - MAX_PARTITION_NETS)}
        scopes[partition] = compact

    open_count = sum(1 for records in index.facts.values()
                     for record in records.values() if record.get("open"))
    facts = {
        "schema_version": SCHEMA_VERSION,
        "artifacts": index.artifacts,
        "facts": index.facts,
        "counts": {
            "verified": len(index.fact_ids) - open_count,
            "open": open_count,
            "stale_artifacts": len(index.stale_artifacts),
            "truncated": index.truncated,
        },
    }
    if index.stale_artifacts:
        facts["stale_artifacts"] = index.stale_artifacts
    return facts, scopes
