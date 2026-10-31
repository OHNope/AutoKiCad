"""Supersession, transcription and citation rules shared by every confirmation consumer.

A decision binds the user's *intent* (for example "use the official camera-subboard map"), and
through it the cited source.  It does not make a table the model transcribed into ``evidence``
user-authoritative: such a table stays ``unverified`` until a hash-bound extraction from the cited
source has been compared with it.  A later decision replaces an earlier one only through an
explicit, bidirectional ``supersedes`` / ``superseded_by`` link, and every consumer must follow
that link to the superseding item instead of acting on the superseded decision.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable


TRANSCRIPTION_VERIFIED = "verified"
TRANSCRIPTION_UNVERIFIED = "unverified"
TRANSCRIPTION_MISMATCH = "mismatch"
CONFIRMATION_VIEW_SCHEMA = "confirmation_decision_view.v1"

_TABLE_KEY = re.compile(r"(?:^|_)(?:map|mapping|pinout|pin_map|table)$", re.IGNORECASE)
_TABLE_ROW = re.compile(r"^[A-Za-z]{0,2}\d+(?:/[A-Za-z]{0,2}\d+)*\s*[:=]?\s+\S")
_SOURCE_OPTION = re.compile(r"official|reference|datasheet|vendor|source", re.IGNORECASE)
_SOURCE_EVIDENCE_KEY = re.compile(r"source|official|datasheet|reference|url", re.IGNORECASE)
CONFIRMATION_ID_PATTERN = re.compile(r"(?<![\w.])conf\.[A-Za-z0-9](?:[A-Za-z0-9_.:-]*[A-Za-z0-9])?")
_CONFIRMATION_CLAIM = re.compile(
    r"user[- ]?(?:confirmed|approved)|already[- ](?:user[- ])?(?:confirmed|approved)"
    r"|(?:approved|confirmed) (?:pin )?(?:map|mapping|pinout)|用户已?(?:确认|批准)",
    re.IGNORECASE,
)


def value_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load_confirmation_queue(path: Path) -> dict[str, Any] | None:
    """Read a queue file; ``None`` when it does not exist, ``ValueError`` when malformed."""
    if not path.is_file():
        return None
    try:
        queue = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"confirmation queue is unreadable: {path}") from exc
    if not isinstance(queue, dict) or not isinstance(queue.get("items"), list):
        raise ValueError("confirmation queue must contain an items array")
    return queue


# --- transcribed tables -------------------------------------------------------------------------

def _normalize_key(value: Any) -> str:
    return re.sub(r"\s*/\s*", "/", str(value).strip()).upper()


def _normalize_cell(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value).strip()).upper()


def table_rows(value: Any) -> dict[str, str] | None:
    """Parse a ``"1 GND; 2 SDA"`` string or a ``{pin: signal}`` object into normalized rows."""
    if isinstance(value, dict):
        return {_normalize_key(key): _normalize_cell(cell) for key, cell in value.items()}
    if not isinstance(value, str):
        return None
    rows: dict[str, str] = {}
    for entry in re.split(r"[;\n]", value):
        entry = entry.strip()
        if not entry:
            continue
        match = re.match(r"^(\S+?)\s*[:=]?\s+(.+)$", entry)
        if not match:
            return None
        rows[_normalize_key(match.group(1))] = _normalize_cell(match.group(2))
    return rows or None


def _table_like(value: Any) -> bool:
    if isinstance(value, dict):
        return len(value) >= 3 and all(isinstance(cell, (str, int, float)) for cell in value.values())
    if not isinstance(value, str):
        return False
    entries = [entry.strip() for entry in re.split(r"[;\n]", value) if entry.strip()]
    return len(entries) >= 3 and sum(bool(_TABLE_ROW.match(entry)) for entry in entries) >= 3


def adopts_cited_source(item: dict[str, Any]) -> bool:
    """Whether an option resolves the item by adopting a cited source ("use official map")."""
    options = [option for option in item.get("options", []) if isinstance(option, dict)]
    if item.get("adopts_source") or any(option.get("adopts_source") for option in options):
        return True
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    cites_source = bool(item.get("source_refs")) or any(
        _SOURCE_EVIDENCE_KEY.search(str(key)) for key in evidence
    )
    return cites_source and any(
        _SOURCE_OPTION.search(f"{option.get('option_id', '')} {option.get('label', '')}")
        for option in options
    )


def transcribed_table_keys(item: dict[str, Any]) -> list[str]:
    """Evidence keys holding a model-transcribed table that the decision could be mistaken for."""
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    declared = item.get("transcribed_tables")
    keys = {str(key) for key in declared if str(key) in evidence} if isinstance(declared, list) else set()
    if adopts_cited_source(item):
        keys.update(
            str(key) for key, value in evidence.items()
            if (_TABLE_KEY.search(str(key)) and isinstance(value, (str, dict))) or _table_like(value)
        )
    return sorted(keys)


def transcription_states(item: dict[str, Any]) -> dict[str, str]:
    """Status of each transcribed table, bound to the current evidence value."""
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    checks = item.get("transcription_checks")
    checks = checks if isinstance(checks, dict) else {}
    states = {}
    for key in transcribed_table_keys(item):
        check = checks.get(key)
        status = TRANSCRIPTION_UNVERIFIED
        if (isinstance(check, dict)
                and check.get("status") in {TRANSCRIPTION_VERIFIED, TRANSCRIPTION_MISMATCH}
                and check.get("table_sha256") == value_sha256(evidence.get(key))):
            status = str(check["status"])
        states[key] = status
    return states


def unverified_transcriptions(item: dict[str, Any]) -> dict[str, str]:
    return {key: status for key, status in transcription_states(item).items()
            if status != TRANSCRIPTION_VERIFIED}


def compare_transcription(transcribed: Any, extracted: Any) -> list[dict[str, Any]]:
    """Row-level differences between a transcribed table and a source extraction."""
    left, right = table_rows(transcribed), table_rows(extracted)
    if left is None or right is None:
        raise ValueError("transcribed and extracted tables must be 'pin signal; ...' text or objects")
    return [
        {"row": key, "transcribed": left.get(key), "extracted": right.get(key)}
        for key in sorted({*left, *right}) if left.get(key) != right.get(key)
    ]


# --- supersession -------------------------------------------------------------------------------

def _decided(item: dict[str, Any]) -> bool:
    decision = item.get("decision")
    return isinstance(decision, dict) and isinstance(decision.get("option_id"), str)


def supersession_index(items: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Validate supersession links and return ``{superseded_id: superseding_id}``.

    Links must be bidirectional, target a decided item, and be acyclic, so a hand-edited
    ``superseded_by`` cannot silently retire a decision.
    """
    by_id = {str(item.get("confirmation_id")): item for item in items if isinstance(item, dict)}
    index: dict[str, str] = {}
    for identifier, item in by_id.items():
        target = item.get("superseded_by")
        if target is None:
            continue
        if not isinstance(target, str) or not target.strip():
            raise ValueError(f"{identifier}: superseded_by must be a non-empty confirmation_id")
        if target == identifier:
            raise ValueError(f"{identifier}: an item cannot supersede itself")
        successor = by_id.get(target)
        if successor is None:
            raise ValueError(f"{identifier}: superseded_by names unknown confirmation {target}")
        if not _decided(successor):
            raise ValueError(f"{identifier}: superseding confirmation {target} is not decided")
        if identifier not in (successor.get("supersedes") or []):
            raise ValueError(f"{identifier}: {target}.supersedes does not list it")
        index[identifier] = target
    for identifier, item in by_id.items():
        supersedes = item.get("supersedes")
        if supersedes is None:
            continue
        if not isinstance(supersedes, list) or any(not isinstance(value, str) for value in supersedes):
            raise ValueError(f"{identifier}: supersedes must be an array of confirmation_ids")
        for target in supersedes:
            if index.get(target) != identifier:
                raise ValueError(f"{identifier}: supersedes {target} but {target}.superseded_by differs")
    for start in index:
        seen = {start}
        current = index[start]
        while current in index:
            if current in seen:
                raise ValueError(f"{start}: supersession chain contains a cycle")
            seen.add(current)
            current = index[current]
    return index


def effective_confirmation_id(index: dict[str, str], identifier: str) -> str:
    while identifier in index:
        identifier = index[identifier]
    return identifier


def confirmation_decision_view(queue: dict[str, Any]) -> dict[str, Any]:
    """Decisions as consumers must read them: superseded items redirect to their successor."""
    items = [item for item in queue.get("items", []) if isinstance(item, dict)]
    index = supersession_index(items)
    active = []
    for item in items:
        identifier = str(item.get("confirmation_id"))
        if identifier in index:
            continue
        decision = item.get("decision") if isinstance(item.get("decision"), dict) else {}
        active.append({
            "confirmation_id": identifier,
            "status": item.get("status"),
            "option_id": decision.get("option_id"),
            "summary": item.get("summary"),
            "objects": item.get("objects", []),
            "supersedes": list(item.get("supersedes") or []),
            "unverified_transcriptions": unverified_transcriptions(item),
        })
    return {
        "schema_version": CONFIRMATION_VIEW_SCHEMA,
        "active": sorted(active, key=lambda entry: entry["confirmation_id"]),
        "superseded": {
            identifier: {"superseded_by": successor,
                         "effective_confirmation_id": effective_confirmation_id(index, identifier)}
            for identifier, successor in sorted(index.items())
        },
        "rule": ("A decision binds its intent and cited source. Tables listed under "
                 "unverified_transcriptions are model transcriptions, not user-authoritative data; "
                 "read the cited source instead. Superseded items must not be applied."),
    }


# --- citations ----------------------------------------------------------------------------------

def cited_confirmation_ids(text: str) -> list[str]:
    return sorted({match.rstrip(".:") for match in CONFIRMATION_ID_PATTERN.findall(text or "")})


def claims_user_confirmation(text: str) -> bool:
    return bool(_CONFIRMATION_CLAIM.search(text or ""))


def check_cited_confirmations(queue: dict[str, Any] | None,
                              identifiers: Iterable[str]) -> list[dict[str, Any]]:
    """Problems that make cited confirmations unusable as authority for a change."""
    identifiers = sorted(set(identifiers))
    if not identifiers:
        return []
    if queue is None:
        return [{"code": "confirmation_queue_missing", "confirmation_id": identifier,
                 "message": f"{identifier} is cited but the project has no confirmation queue"}
                for identifier in identifiers]
    items = [item for item in queue.get("items", []) if isinstance(item, dict)]
    by_id = {str(item.get("confirmation_id")): item for item in items}
    index = supersession_index(items)
    problems = []
    for identifier in identifiers:
        item = by_id.get(identifier)
        if item is None:
            problems.append({"code": "confirmation_missing", "confirmation_id": identifier,
                             "message": f"{identifier} is not in the confirmation queue"})
        elif identifier in index:
            effective = effective_confirmation_id(index, identifier)
            problems.append({
                "code": "confirmation_superseded", "confirmation_id": identifier,
                "superseded_by": index[identifier], "effective_confirmation_id": effective,
                "message": f"{identifier} is superseded by {index[identifier]}; cite and apply "
                           f"{effective} instead",
            })
        elif not _decided(item) or item.get("status") != "decided":
            problems.append({"code": "confirmation_undecided", "confirmation_id": identifier,
                             "message": f"{identifier} has no current user decision"})
        else:
            unverified = unverified_transcriptions(item)
            if unverified:
                problems.append({
                    "code": "confirmation_transcription_unverified", "confirmation_id": identifier,
                    "unverified_transcriptions": unverified,
                    "message": (
                        f"{identifier} carries transcribed table(s) {sorted(unverified)} that were "
                        "not checked against the cited source; the decision binds the source, not "
                        "the transcription. Run confirmation.py verify-transcription or cite the "
                        "hash-bound source evidence instead"
                    ),
                })
    return problems
