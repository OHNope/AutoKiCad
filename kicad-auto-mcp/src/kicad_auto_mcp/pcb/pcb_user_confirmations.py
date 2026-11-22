"""Project store and footprint identity shared by PCB user confirmations."""

import json
from pathlib import Path
from typing import Any

from ..core.hash_utils import canonical_json_sha256
from .pcb_workspace_helpers import candidate_workspace

#: What a confirmation binds besides the reference; a change in either invalidates it.
FOOTPRINT_BINDING = ("library_id", "pad_geometry_sha256")


def confirmation_project(board: Path) -> Path:
    """The project's store: beside the active board, also for a workspace candidate."""
    workspace = candidate_workspace(Path(board))
    active = ((workspace[1].get("active_board") or {}).get("path") if workspace else None)
    return Path(active or board).parent


def confirmation_dir(board: Path, kind: str) -> Path:
    return confirmation_project(board) / ".kicad-auto" / "confirmations" / kind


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
