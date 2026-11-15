"""What each publication wrote into the active project, and the guard that keeps it written.

KiCad's project manager loads ``.kicad_pro`` once and writes its in-memory copy back whenever the
project is saved.  A publication made while KiCad had the project open was therefore reverted
by the user's next save -- twice: the upstream conversion lost its netclasses on 2026-09-30, and
the sc035hgs v1.0 release shipped Espressif's original netclasses and presets although the
publication had written 35 rule paths.  Nothing noticed, because every later workspace started
from the reverted file.

Two defences:

* :func:`kicad_open_locks` -- publication (and the fabrication-profile write) refuses while KiCad
  holds a lock on the project, board or schematic, so a stale in-memory copy cannot exist.
* :func:`published_rules_status` -- the ledger at ``<project>/.kicad-auto/pcb-publications.json``
  records every rule path a publication wrote with its value before and after.  A path that is
  back at a value it had before a publication is a stale-copy revert; a workspace created from
  the active board restores it into the candidate, and the next publication writes it back.  A
  path changed to anything else is the user's edit and is only reported.

Active publication also needs the user's recorded confirmation:
:func:`record_publication_confirmation` writes it under
``<project>/.kicad-auto/confirmations/pcb-active-publications/`` bound to the workspace, the
candidate, review and active board hashes and the ``include_project_rules`` choice, and
:func:`verify_publication_confirmation` accepts it once, for exactly that publication.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.fileio import project_rules_document, write_json_atomic
from ..core.hash_utils import file_sha256
from .pcb_project_rules import MISSING, _keyed, render_path
from ..sch.schematic import editor_lock_files

LEDGER_SCHEMA = "pcb_publication_ledger.v1"
CONFIRMATION_SCHEMA = "pcb_active_publication_confirmation.v1"
#: What a confirmation binds; every key must match the publication that consumes it.
CONFIRMATION_BINDING = ("workspace", "candidate_sha256", "active_before_sha256", "review_sha256",
                        "include_project_rules")
_CONFIRMATION_ID = re.compile(r"pcb-publication-confirmation-[0-9a-f]{32}")
ABSENT: dict[str, bool] = {"$absent": True}
_NUMBER_TOLERANCE = 1e-9


def ledger_path(active: Path) -> Path:
    return active.parent / ".kicad-auto" / "pcb-publications.json"


def confirmation_dir(active: Path) -> Path:
    return active.parent / ".kicad-auto" / "confirmations" / "pcb-active-publications"


class PublicationConfirmationError(KicadAutoError, ValueError):
    """The confirmation ID is unknown, malformed, used, or bound to another publication."""

    def __init__(self, confirmation_id: str, reason: str) -> None:
        super().__init__("publication_confirmation_invalid",
                         f"active-board publication confirmation {confirmation_id!r} {reason}; "
                         "nothing was published", confirmation_id=confirmation_id, received=reason)


def record_publication_confirmation(active: Path, binding: dict[str, Any],
                                    reason: str) -> dict[str, Any]:
    """Persist the user's confirmation of one active publication; returns its id, path, hash."""
    if not reason.strip():
        raise ValueError("reason must record the user's confirmation")
    confirmation_id = f"pcb-publication-confirmation-{uuid.uuid4().hex}"
    path = confirmation_dir(active) / f"{confirmation_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {
        "schema_version": CONFIRMATION_SCHEMA, "confirmation_id": confirmation_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "authority": {"kind": "explicit_user_instruction"}, "reason": reason.strip(),
        "binding": {key: binding[key] for key in CONFIRMATION_BINDING},
    })
    return {"confirmation_id": confirmation_id, "path": str(path), "sha256": file_sha256(path)}


def verify_publication_confirmation(active: Path, confirmation_id: str | None,
                                    binding: dict[str, Any]) -> dict[str, Any]:
    """The stored confirmation for exactly this publication, or ``PublicationConfirmationError``."""
    if not confirmation_id or not _CONFIRMATION_ID.fullmatch(confirmation_id):
        raise PublicationConfirmationError(str(confirmation_id or ""), "is not a recorded "
                                           "confirmation ID")
    path = confirmation_dir(active) / f"{confirmation_id}.json"
    document = _load(path)
    if document is None or document.get("schema_version") != CONFIRMATION_SCHEMA:
        raise PublicationConfirmationError(confirmation_id, "is not in the project's "
                                           "confirmation store")
    recorded = document.get("binding") or {}
    mismatched = [key for key in CONFIRMATION_BINDING if recorded.get(key) != binding.get(key)]
    if mismatched:
        raise PublicationConfirmationError(
            confirmation_id, "was recorded for a different " + ", ".join(mismatched))
    if any(entry.get("confirmation_id") == confirmation_id for entry in publications(active)):
        raise PublicationConfirmationError(confirmation_id, "was already used by a publication")
    return {"confirmation_id": confirmation_id, "path": str(path), "sha256": file_sha256(path)}


def kicad_open_locks(active: Path) -> list[str]:
    """KiCad lock files on the board's project, board or schematic (any means "open")."""
    paths = [active.with_suffix(suffix) for suffix in (".kicad_pro", ".kicad_pcb", ".kicad_sch")]
    return sorted({lock for path in paths for lock in editor_lock_files(path)})


class KiCadProjectOpenError(KicadAutoError):
    """KiCad has the project open; writing it now would be reverted by KiCad's next save."""

    def __init__(self, locks: list[str]) -> None:
        names = ", ".join(Path(lock).name for lock in locks)
        self.lock_files = locks
        super().__init__(
            "kicad_project_open",
            f"KiCad has this project open ({names}). It keeps the project settings in memory and "
            "writes them back on its next save, which would silently revert what this write "
            "changes; nothing was written", lock_files=locks)


def parse_path(text: str) -> list[str]:
    """``net_settings.classes[PWR_3V3].via_drill`` -> ``["net_settings", "classes",
    "[PWR_3V3]", "via_drill"]`` (the parts ``render_path`` joined)."""
    return re.findall(r"\[[^\]]*\]|[^.\[\]]+", text)


def resolve(document: Any, parts: list[str]) -> Any:
    """The value at a rules path, or ``MISSING``; keyed lists are looked up by identity."""
    node = document
    prefix: list[str] = []
    for part in parts:
        if part.startswith("["):
            keyed = _keyed(tuple(prefix), node)
            if keyed is None:
                return MISSING
            node = keyed.get(part[1:-1], MISSING)
        elif isinstance(node, dict):
            node = node.get(part, MISSING)
            prefix.append(part)
        else:
            return MISSING
        if node is MISSING:
            return MISSING
    return node


def assign(document: dict[str, Any], parts: list[str], value: Any) -> bool:
    """Set (or, for ``MISSING``, remove) the value at a rules path; False when unreachable."""
    node: Any = document
    prefix: list[str] = []
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part.startswith("["):
            keyed = _keyed(tuple(prefix), node)
            if keyed is None:
                return False
            key = part[1:-1]
            if last:
                position = next((i for i, item in enumerate(node) if item is keyed.get(key)), None)
                if value is MISSING:
                    if position is not None:
                        del node[position]
                elif position is None:
                    node.append(value)
                else:
                    node[position] = value
                return True
            node = keyed.get(key)
            if not isinstance(node, dict):
                return False
        else:
            if not isinstance(node, dict):
                return False
            if last:
                if value is MISSING:
                    node.pop(part, None)
                else:
                    node[part] = value
                return True
            if part not in node:
                node[part] = {}
            node = node[part]
            prefix.append(part)
    return False


def _encode(value: Any) -> Any:
    return ABSENT if value is MISSING else value


def _decode(value: Any) -> Any:
    return MISSING if value == ABSENT else value


def same_value(published: Any, current: Any) -> bool:
    """Whether ``current`` still carries ``published``: numbers within float noise, and an
    object may gain fields KiCad adds with defaults (a new netclass key, say)."""
    if published is MISSING or current is MISSING:
        return published is current
    if isinstance(published, dict) and isinstance(current, dict):
        return all(key in current and same_value(value, current[key])
                   for key, value in published.items())
    if isinstance(published, list) and isinstance(current, list):
        return len(published) == len(current) and all(
            same_value(left, right) for left, right in zip(published, current))
    if (isinstance(published, (int, float)) and isinstance(current, (int, float))
            and not isinstance(published, bool) and not isinstance(current, bool)):
        return math.isclose(float(published), float(current), rel_tol=_NUMBER_TOLERANCE,
                            abs_tol=_NUMBER_TOLERANCE)
    return published == current


def _load(path: Path) -> dict[str, Any] | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def publications(active: Path) -> list[dict[str, Any]]:
    """Every recorded publication to ``active``, oldest first."""
    ledger = _load(ledger_path(active)) or {}
    recorded = [entry for entry in ledger.get("publications") or [] if isinstance(entry, dict)]
    return sorted(recorded, key=lambda entry: str(entry.get("published_at") or ""))


def record_publication(active: Path, entry: dict[str, Any]) -> Path:
    """Append one publication to the ledger."""
    path = ledger_path(active)
    history = [item for item in publications(active)]
    history.append({"source": "publication",
                    "published_at": datetime.now(timezone.utc).isoformat(), **entry})
    write_json_atomic(path, {"schema_version": LEDGER_SCHEMA, "board": active.name,
                             "publications": history})
    return path


def predecessor(active: Path, active_sha256: str) -> dict[str, Any] | None:
    """The last publication to ``active``, which a new workspace records as its predecessor so
    successive workspaces chain into one change history; ``None`` before any publication.

    ``active_board_unchanged`` says whether the board still holds the bytes that publication left
    (false after an edit or a KiCad re-save since); ``bundle`` is the generation bundle that
    published the same candidate, or ``None`` when the workspace published none for it.
    """
    history = publications(active)
    if not history:
        return None
    last = history[-1]
    return {"generation_id": last.get("generation_id"), "workspace": last.get("workspace"),
            "published_at": last.get("published_at"),
            "candidate_sha256": last.get("candidate_sha256"),
            "active_after_sha256": last.get("active_after_sha256"),
            "active_board_unchanged": last.get("active_after_sha256") == active_sha256,
            "bundle": last.get("bundle")}


def ledger_changes(changes: list[tuple[tuple[str, ...], Any, Any]]) -> list[dict[str, Any]]:
    """Ledger rows for the ``(path, before, after)`` changes a publication wrote."""
    return [{"path": list(path), "rendered": render_path(path),
             "before": _encode(before), "after": _encode(after)} for path, before, after in changes]


def published_rules_status(active: Path) -> dict[str, Any]:
    """Compare the active ``.kicad_pro`` with every rule value publications wrote into it.

    ``reverted`` paths are back at a value they had before a publication (KiCad saving a stale
    copy, an old file restored); ``changed`` paths hold some other value (an edit since).
    """
    history = publications(active)
    if not history:
        return {"status": "no_publications", "reverted": [], "changed": [], "checked_count": 0}
    project = active.with_suffix(".kicad_pro")
    document = project_rules_document(project) if project.is_file() else None
    expected: dict[str, dict[str, Any]] = {}
    for entry in history:
        for change in (entry.get("project_rules") or {}).get(".kicad_pro") or []:
            row = expected.setdefault(change["rendered"], {"path": change["path"], "earlier": []})
            row["earlier"].append(_decode(change["before"]))
            row["after"] = _decode(change["after"])
            row["published_at"] = entry.get("published_at")
    reverted, changed = [], []
    for rendered, row in expected.items():
        current = resolve(document, row["path"]) if document is not None else MISSING
        if same_value(row["after"], current):
            continue
        item = {"path": rendered, "published": _encode(row["after"]), "current": _encode(current),
                "published_at": row.get("published_at")}
        (reverted if any(same_value(value, current) for value in row["earlier"])
         else changed).append(item)
    return {"status": "reverted" if reverted else "changed" if changed else "consistent",
            "reverted": reverted, "changed": changed, "checked_count": len(expected)}


def restore_reverted_rules(project: Path, status: dict[str, Any]) -> list[str]:
    """Write the published value of every reverted path into ``project``; the paths restored."""
    if not status.get("reverted") or not project.is_file():
        return []
    document = _load(project)
    if document is None:
        return []
    restored = []
    for item in status["reverted"]:
        if assign(document, parse_path(item["path"]), _decode(item["published"])):
            restored.append(item["path"])
    if restored:
        project.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return restored
