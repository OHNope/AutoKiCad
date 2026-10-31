"""The user's acceptance of a 3+-row pad array whose escape capacity the placement gate cannot check.

The placement gate reports every BGA/LGA-style array as a blocking ``pin_field_escape_unchecked``
finding (``pcb_placement_fanout``): its model reasons about one row or two facing rows, never
about interior pads.  Only the user can accept that gap.  After they do so in chat,
``confirm_pcb_pin_field_escape`` records the decision under
``<project>/.kicad-auto/confirmations/pcb-pin-field-escape/`` bound to exactly that footprint:
its reference, library id and a digest of its pad geometry in the footprint frame (number, type,
shape, local position, size, drill -- no nets and no board position, so moving or rotating the
part keeps the acceptance).  The gate then keeps the finding visible but non-blocking
(``user_accepted``) and pcb-review lists it as a residual risk.  A different library id or pad
geometry no longer matches: the finding blocks again and names the stale confirmation.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.fileio import write_json_atomic
from ..core.hash_utils import canonical_json_sha256, file_sha256
from .pcb_board import read_pcb_graph
from .pcb_workspace_helpers import candidate_workspace

CONFIRMATION_SCHEMA = "pcb_pin_field_escape_confirmation.v1"
_PREFIX = "pcb-pin-field-confirmation-"
#: What a confirmation binds besides the reference; a change in either invalidates it.
FOOTPRINT_BINDING = ("library_id", "pad_geometry_sha256")


def confirmation_dir(board: Path) -> Path:
    """The project's store: beside the active board, also for a workspace candidate."""
    workspace = candidate_workspace(Path(board))
    active = ((workspace[1].get("active_board") or {}).get("path") if workspace else None)
    return Path(active or board).parent / ".kicad-auto" / "confirmations" / "pcb-pin-field-escape"


def footprint_binding(graph: dict[str, Any], footprint: dict[str, Any]) -> dict[str, Any]:
    def mm(value: dict[str, Any] | None, key: str) -> float:
        return round(float((value or {}).get(key, 0.0)), 4)

    pads = sorted((
        [str(pad.get("number")), pad.get("pad_type"), pad.get("shape"),
         mm(pad.get("local_position"), "x_mm"), mm(pad.get("local_position"), "y_mm"),
         mm(pad.get("size"), "x_mm"), mm(pad.get("size"), "y_mm"), pad.get("drill")]
        for pad in graph["objects"]["pads"] if pad.get("footprint_id") == footprint["object_id"]),
        key=lambda row: json.dumps(row, sort_keys=True, default=str))
    return {"reference": str(footprint.get("reference") or ""),
            "library_id": str(footprint.get("library_id") or ""),
            "pad_geometry_sha256": canonical_json_sha256(pads)}


def record_pin_field_confirmation(board: Path, reference: str, reason: str) -> dict[str, Any]:
    """Persist the user's acceptance of ``reference``'s unchecked pad array on ``board``."""
    if not reason.strip():
        raise ValueError("reason must record the user's acceptance")
    graph = read_pcb_graph(Path(board))
    matches = [item for item in graph["objects"]["footprints"]
               if str(item.get("reference") or "") == reference]
    if len(matches) != 1:
        raise ValueError(f"footprint {reference!r} matched {len(matches)} footprints on the board")
    binding = footprint_binding(graph, matches[0])
    confirmation_id = f"{_PREFIX}{uuid.uuid4().hex}"
    path = confirmation_dir(board) / f"{confirmation_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {
        "schema_version": CONFIRMATION_SCHEMA, "confirmation_id": confirmation_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "authority": {"kind": "explicit_user_instruction"}, "reason": reason.strip(),
        "accepts": "pin_field_escape_unchecked", "binding": binding,
    })
    return {"success": True, "status": "confirmation_recorded",
            "confirmation_id": confirmation_id, "path": str(path),
            "sha256": file_sha256(path), "binding": binding}


def pin_field_confirmations(board: Path, graph: dict[str, Any] | None = None
                            ) -> dict[str, dict[str, Any]]:
    """``{reference: row}`` for every footprint on ``board`` with a recorded acceptance.

    ``status`` is ``accepted`` when some confirmation still matches the footprint's library id
    and pad geometry, else ``invalidated`` with what ``changed`` against the latest one.
    """
    directory = confirmation_dir(board)
    if not directory.is_dir():
        return {}
    documents: dict[str, list[tuple[dict[str, Any], Path]]] = {}
    for path in sorted(directory.glob(f"{_PREFIX}*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(document, dict) and document.get("schema_version") == CONFIRMATION_SCHEMA:
            reference = str((document.get("binding") or {}).get("reference") or "")
            documents.setdefault(reference, []).append((document, path))
    if not documents:
        return {}
    graph = graph if graph is not None else read_pcb_graph(Path(board))
    rows: dict[str, dict[str, Any]] = {}
    for footprint in graph["objects"]["footprints"]:
        reference = str(footprint.get("reference") or "")
        if reference not in documents:
            continue
        current = footprint_binding(graph, footprint)
        recorded = sorted(documents[reference], key=lambda item: str(item[0].get("created_at")))
        matching = [item for item in recorded
                    if all(item[0]["binding"].get(key) == current[key]
                           for key in FOOTPRINT_BINDING)]
        document, path = (matching or recorded)[-1]
        row = {"reference": reference, "library_id": current["library_id"],
               "status": "accepted" if matching else "invalidated",
               "confirmation_id": document.get("confirmation_id"),
               "reason": document.get("reason"), "path": str(path),
               "sha256": file_sha256(path)}
        if not matching:
            row["changed"] = [key.removesuffix("_sha256") for key in FOOTPRINT_BINDING
                              if document["binding"].get(key) != current[key]]
        rows[reference] = row
    return rows


def apply_pin_field_confirmations(findings: list[dict[str, Any]],
                                  confirmations: dict[str, dict[str, Any]]) -> None:
    """Mark each ``pin_field_escape_unchecked`` finding with the user's decision, in place.

    An accepted array stays visible but non-blocking with ``user_accepted``; one whose
    acceptance no longer matches the footprint keeps blocking with ``confirmation_invalidated``.
    """
    for item in findings:
        row = (confirmations.get(item["reference"])
               if item["kind"] == "pin_field_escape_unchecked" else None)
        if row is not None and row["status"] == "accepted":
            item["blocking"] = False
            item["user_accepted"] = {key: row[key] for key in
                                     ("confirmation_id", "reason", "path", "sha256")}
        elif row is not None:
            item["confirmation_invalidated"] = {key: row[key]
                                                for key in ("confirmation_id", "changed")}


__all__ = ["CONFIRMATION_SCHEMA", "apply_pin_field_confirmations", "confirmation_dir",
           "footprint_binding", "pin_field_confirmations", "record_pin_field_confirmation"]
