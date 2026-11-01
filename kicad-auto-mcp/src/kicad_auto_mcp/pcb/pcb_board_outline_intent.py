"""The user's board-outline decision and the check that a drawn outline honours it.

Who decides the board size is a user decision, never an agent default.  The decision lives
next to the KiCad project as ``pcb-board-outline.json`` and takes one of two modes:

- ``fixed``: the user gave the size up front; the drawn outline's bounding box must equal
  ``width_mm`` x ``height_mm`` within ``tolerance_mm``.
- ``max_envelope``: the user gave an upper bound; the agent places and routes without an
  outline, draws one at the end, and its bounding box must fit ``width_mm`` x ``height_mm``.

A user who is unsure is asked: the agent recommends a size from :func:`outline_suggestion`
and records whichever mode the user confirms with ``decided_by="user_confirmed_recommendation"``.
Publication fails closed without a decision or with an outline that breaks it.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from ..core.errors import KicadAutoError
from ..core.fileio import write_json_atomic
from ..core.hash_utils import file_sha256
from .pcb_board import read_pcb_graph

INTENT_FILE = "pcb-board-outline.json"
INTENT_SCHEMA = "pcb_board_outline_intent.v1"
OutlineMode = Literal["fixed", "max_envelope"]
DecidedBy = Literal["user_specified", "user_confirmed_recommendation"]
#: Suggested outlines snap outward to this grid so the recommendation is a size a person
#: would actually write down.
SUGGESTION_GRID_MM = 0.5
_EPSILON_MM = 1e-6


class BoardOutlineIntentError(KicadAutoError, ValueError):
    """The candidate's outline is missing or breaks the user's recorded board-outline decision."""

    def __init__(self, verdict: dict[str, Any]) -> None:
        self.verdict = verdict
        super().__init__(verdict["status"], verdict["message"], expected=verdict.get("limit_mm"),
                         received=verdict.get("outline_mm"))


def intent_path(board: Path) -> Path:
    return board.expanduser().resolve().parent / INTENT_FILE


def record_intent(board: Path, mode: str, width_mm: float, height_mm: float,
                  decided_by: str, allow_rotation: bool = True, tolerance_mm: float = 0.1,
                  note: str | None = None) -> dict[str, Any]:
    if mode not in {"fixed", "max_envelope"}:
        raise ValueError("mode must be 'fixed' or 'max_envelope'")
    if decided_by not in {"user_specified", "user_confirmed_recommendation"}:
        raise ValueError("decided_by must be 'user_specified' or 'user_confirmed_recommendation'")
    for name, value in (("width_mm", width_mm), ("height_mm", height_mm)):
        if not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0):
            raise ValueError(f"{name} must be a positive number")
    if not (math.isfinite(tolerance_mm) and tolerance_mm >= 0):
        raise ValueError("tolerance_mm must be a non-negative number")
    intent = {"schema_version": INTENT_SCHEMA, "mode": mode,
              "width_mm": float(width_mm), "height_mm": float(height_mm),
              "allow_rotation": bool(allow_rotation), "decided_by": decided_by,
              "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if mode == "fixed":
        intent["tolerance_mm"] = float(tolerance_mm)
    if note:
        intent["note"] = note
    path = intent_path(board)
    write_json_atomic(path, intent)
    return {"path": str(path), "sha256": file_sha256(path), "intent": intent}


def load_intent(board: Path) -> dict[str, Any] | None:
    path = intent_path(board)
    if not path.is_file():
        return None
    intent = json.loads(path.read_text(encoding="utf-8"))
    if intent.get("schema_version") != INTENT_SCHEMA:
        raise ValueError(f"{path.name} has unsupported schema_version {intent.get('schema_version')!r}")
    return intent


def _dimensions(bbox: dict[str, float]) -> tuple[float, float]:
    return bbox["max_x_mm"] - bbox["min_x_mm"], bbox["max_y_mm"] - bbox["min_y_mm"]


def outline_verdict(intent: dict[str, Any] | None,
                    outline_bbox: dict[str, float] | None) -> dict[str, Any]:
    """Whether an outline bounding box honours the recorded decision.

    ``status`` is ``pass``, ``board_outline_intent_missing``, ``board_outline_missing``,
    ``outline_exceeds_max_envelope`` or ``outline_dimensions_mismatch``.
    """
    if intent is None:
        return {"status": "board_outline_intent_missing", "passed": False,
                "message": (f"no {INTENT_FILE} next to the project: ask the user for a fixed "
                            "size, a maximum size, or to confirm a recommended size, then "
                            "record it with record_pcb_board_outline_intent")}
    if outline_bbox is None:
        return {"status": "board_outline_missing", "passed": False, "intent": intent,
                "message": "the board has no closed Edge.Cuts outline"}
    width, height = _dimensions(outline_bbox)
    target = (intent["width_mm"], intent["height_mm"])
    orientations = [target, target[::-1]] if intent.get("allow_rotation", True) else [target]
    measured = {"width_mm": round(width, 3), "height_mm": round(height, 3)}
    if intent["mode"] == "max_envelope":
        passed = any(width <= w + _EPSILON_MM and height <= h + _EPSILON_MM
                     for w, h in orientations)
        status = "pass" if passed else "outline_exceeds_max_envelope"
        message = (f"outline {measured['width_mm']} x {measured['height_mm']} mm "
                   f"{'fits' if passed else 'exceeds'} the user's maximum "
                   f"{target[0]} x {target[1]} mm")
    else:
        tolerance = intent.get("tolerance_mm", 0.1) + _EPSILON_MM
        passed = any(abs(width - w) <= tolerance and abs(height - h) <= tolerance
                     for w, h in orientations)
        status = "pass" if passed else "outline_dimensions_mismatch"
        message = (f"outline {measured['width_mm']} x {measured['height_mm']} mm "
                   f"{'matches' if passed else 'differs from'} the user's fixed "
                   f"{target[0]} x {target[1]} mm (tolerance {intent.get('tolerance_mm', 0.1)} mm)")
    return {"status": status, "passed": passed, "mode": intent["mode"],
            "decided_by": intent["decided_by"], "limit_mm": list(target),
            "outline_mm": [measured["width_mm"], measured["height_mm"]], "message": message}


def board_verdict(board: Path) -> dict[str, Any]:
    return outline_verdict(load_intent(board), read_pcb_graph(board)["board"].get("outline_bbox"))


def require_outline_intent(active_board: Path, candidate: Path) -> dict[str, Any]:
    """The publication gate: the candidate outline must honour the project's decision."""
    verdict = outline_verdict(load_intent(active_board),
                              read_pcb_graph(candidate)["board"].get("outline_bbox"))
    if not verdict["passed"]:
        raise BoardOutlineIntentError(verdict)
    return verdict


def _content_extent(graph: dict[str, Any]) -> dict[str, float] | None:
    """Bounding box of everything that must sit inside the board: footprints, pads, copper."""
    xs: list[float] = []
    ys: list[float] = []

    def add(point: Any) -> None:
        if isinstance(point, dict):
            x, y = point.get("x_mm"), point.get("y_mm")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                xs.append(float(x))
                ys.append(float(y))

    objects = graph.get("objects", {})
    for footprint in objects.get("footprints", []):
        bbox = footprint.get("bbox") or {}
        if all(key in bbox for key in ("min_x_mm", "min_y_mm", "max_x_mm", "max_y_mm")):
            add({"x_mm": bbox["min_x_mm"], "y_mm": bbox["min_y_mm"]})
            add({"x_mm": bbox["max_x_mm"], "y_mm": bbox["max_y_mm"]})
        else:
            add(footprint.get("position"))
    for pad in objects.get("pads", []):
        add(pad.get("position"))
    for kind in ("tracks", "arcs", "vias"):
        for item in objects.get(kind, []):
            for key in ("start", "mid", "end", "position", "at"):
                add(item.get(key))
    if not xs:
        return None
    return {"min_x_mm": min(xs), "min_y_mm": min(ys), "max_x_mm": max(xs), "max_y_mm": max(ys)}


def outline_suggestion(graph: dict[str, Any], edge_margin_mm: float) -> dict[str, Any] | None:
    """The smallest grid-snapped rectangle holding the current content plus ``edge_margin_mm``.

    It is the default outline to draw in ``max_envelope`` mode and the size to recommend
    when the user has not decided; it is never recorded on its own.
    """
    extent = _content_extent(graph)
    if extent is None:
        return None
    grid = SUGGESTION_GRID_MM
    rect = {"min_x_mm": math.floor((extent["min_x_mm"] - edge_margin_mm) / grid) * grid,
            "min_y_mm": math.floor((extent["min_y_mm"] - edge_margin_mm) / grid) * grid,
            "max_x_mm": math.ceil((extent["max_x_mm"] + edge_margin_mm) / grid) * grid,
            "max_y_mm": math.ceil((extent["max_y_mm"] + edge_margin_mm) / grid) * grid}
    width, height = _dimensions(rect)
    content_width, content_height = _dimensions(extent)
    return {"content_extent_mm": [round(content_width, 3), round(content_height, 3)],
            "edge_margin_mm": edge_margin_mm,
            "size_mm": [round(width, 3), round(height, 3)],
            "outline": [[rect["min_x_mm"], rect["min_y_mm"]], [rect["max_x_mm"], rect["min_y_mm"]],
                        [rect["max_x_mm"], rect["max_y_mm"]], [rect["min_x_mm"], rect["max_y_mm"]]],
            "bbox": rect}


def check_workspace_outline_intent(workspace: Path, edge_margin_mm: float = 1.0) -> dict[str, Any]:
    root = workspace.expanduser().resolve()
    manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    active = Path(manifest["active_board"]["path"]).expanduser().resolve()
    graph = read_pcb_graph(root / manifest["candidate_board"]["path"])
    intent = load_intent(active)
    verdict = outline_verdict(intent, graph["board"].get("outline_bbox"))
    suggestion = outline_suggestion(graph, edge_margin_mm)
    if suggestion is not None and intent is not None:
        suggestion["verdict"] = outline_verdict(intent, suggestion["bbox"])["status"]
    return {"success": True, "intent_path": str(intent_path(active)), "intent": intent,
            "verdict": verdict, "suggestion": suggestion}
