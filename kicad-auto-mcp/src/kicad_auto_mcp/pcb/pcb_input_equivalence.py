"""Whether a changed workspace input is still the input the workspace was built on.

Byte identity is the first test.  A KiCad re-save, a moved schematic label or a zone refill changes
the bytes without changing what a candidate depends on, and calling that stale forced a new
workspace and a replay of placement and routing.  When the bytes differ:

* the schematic is fresh when its electrical projection (connectivity, net names, parts) equals the
  one the bound semantic handoff analysed; presentation edits never reach the board, and a changed
  netclass is a design-rules change (publishing project rules re-resolves it), which the
  workspace's ``design_rules`` binding tracks;
* the active board is fresh when its content equals the workspace's entry copy both ways, within
  KiCad's re-save tolerance.  Zone fills are left out: publication replaces them with the
  candidate's.  Any real edit, silkscreen included, is a change, because publication would
  overwrite it; ``pcb_workspace_rebase`` carries rule and presentation edits into the candidate.

Verdicts are memoized per byte state, so an input proven once costs one hash per later check.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import file_sha256
from ..core.cli import resave_pcb_native
from ..core.sexpr_lite import child
from .pcb_footprint_transform import AFFINE_FOOTPRINT_VERSION
from .pcb_board import _decode_board_bytes, _load_text
from .pcb_semantic_inputs import handoff_circuit_status
from ..sch.schematic_projection import ELECTRICAL_LAYERS
from ..core.sexpr_lite import Symbol

_FILL_FORMS = {"filled_polygon", "fill_segments"}
_VERDICTS: dict[tuple[str, ...], dict[str, Any]] = {}


#: KiCad re-rounds a few coordinates on save (arc midpoints move by tens of nanometres).
NATIVE_FORMAT_TOLERANCE_MM = 1e-3


def _board_tree(data: bytes) -> Any:
    def normalize(node: Any) -> Any:
        if isinstance(node, list):
            return [normalize(item) for item in node]
        if isinstance(node, Symbol):
            return ("symbol", node.value())
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            return float(node)
        return node
    return normalize(_load_text(_decode_board_bytes(data)))


def _tree_head(node: Any) -> str | None:
    return node[0][1] if isinstance(node, list) and node and isinstance(node[0], tuple) else None


def _same_atom(left: Any, right: Any, angle: bool = False) -> bool:
    if isinstance(left, float) and isinstance(right, float):
        if angle:
            turn = (left - right) % 360.0
            return min(turn, 360.0 - turn) <= NATIVE_FORMAT_TOLERANCE_MM
        return abs(left - right) <= NATIVE_FORMAT_TOLERANCE_MM
    return left == right


def _board_tree_difference(reviewed: Any, resaved: Any, path: str = "") -> str | None:
    """Where the reviewed board is not contained in KiCad's re-save of it, else ``None``.

    KiCad's own save may only do what loading and saving a board does: add default fields
    (via tenting, embedded fonts, 3D models, a zero ``at`` angle), reorder items, write an
    angle as -90 instead of 270, and re-round coordinates by nanometres.  UUIDs are not
    compared.  Every reviewed node must survive with its values (within the tolerance); a
    removed or changed one is a difference, reported against its UUID's counterpart.
    """
    head = _tree_head(reviewed)
    if head != _tree_head(resaved):
        return f"{path or '/'}: {head} became {_tree_head(resaved)}"
    if head in {"uuid", "tstamp"}:
        return None
    here = f"{path}/{head}" if head else path
    atoms = [item for item in reviewed[1:] if not isinstance(item, list)]
    others = [item for item in resaved[1:] if not isinstance(item, list)]
    if head == "at":  # an omitted angle is 0 (rec11, rec12: every field position re-saved)
        atoms, others = [values + [0.0] if len(values) == 2 else values
                         for values in (atoms, others)]
    if len(atoms) != len(others) or not all(
            _same_atom(left, right, angle=head == "at" and index == 2)
            for index, (left, right) in enumerate(zip(atoms, others))):
        return f"{here}: {atoms[:6]} vs {others[:6]}"
    pool = [item for item in resaved[1:] if isinstance(item, list)]
    used: set[int] = set()
    by_head: dict[str | None, list[int]] = {}
    by_uuid: dict[Any, int] = {}
    for index, item in enumerate(pool):
        by_head.setdefault(_tree_head(item), []).append(index)
        uuid_node = next((child for child in item[1:] if _tree_head(child) == "uuid"), None)
        if uuid_node is not None and len(uuid_node) > 1:
            by_uuid.setdefault(uuid_node[1], index)
    for child in (item for item in reviewed[1:] if isinstance(item, list)):
        uuid_node = next((part for part in child[1:] if _tree_head(part) == "uuid"), None)
        first = by_uuid.get(uuid_node[1]) if uuid_node is not None and len(uuid_node) > 1 else None
        order = ([first] if first is not None and first not in used else []) + [
            index for index in by_head.get(_tree_head(child), []) if index not in used and index != first]
        reasons = []
        for index in order:
            reason = _board_tree_difference(child, pool[index], here)
            if reason is None:
                used.add(index)
                break
            reasons.append(reason)
        else:
            return reasons[0] if reasons else f"{here}: {_tree_head(child)} {str(child)[:120]} is missing"
    return None


def _without_fills(node: Any) -> Any:
    """The board tree without zone fill results, which a refill or publication regenerates."""
    if not isinstance(node, list):
        return node
    if _tree_head(node) == "zone":
        return [item for item in node if _tree_head(item) not in _FILL_FORMS]
    return [_without_fills(item) for item in node]


def board_content_difference(base: bytes, other: bytes) -> str | None:
    """Compare content, first normalizing both boards when crossing the affine boundary."""
    base_root = _load_text(_decode_board_bytes(base))
    other_root = _load_text(_decode_board_bytes(other))
    def version(root: list[Any]) -> int:
        node = child(root, "version")
        return int(node[1]) if node and len(node) > 1 else 0
    if (version(base_root) < AFFINE_FOOTPRINT_VERSION) != (version(other_root) < AFFINE_FOOTPRINT_VERSION):
        with tempfile.TemporaryDirectory(prefix="kicad-auto-compare-") as directory:
            first, second = Path(directory) / "first.kicad_pcb", Path(directory) / "second.kicad_pcb"
            first.write_bytes(base)
            second.write_bytes(other)
            base, other = resave_pcb_native(first), resave_pcb_native(second)
    left = _without_fills(_board_tree(base))
    right = _without_fills(_board_tree(other))
    return _board_tree_difference(left, right) or _board_tree_difference(right, left)


def active_board_status(root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    """Whether the active board still holds what the workspace bound, by bytes or by content."""
    bound = manifest["active_board"]
    active = Path(str(bound["path"])).expanduser().resolve()
    if not active.is_file():
        return {"fresh": False, "basis": "missing"}
    current = file_sha256(active)
    if current == bound["sha256"]:
        return {"fresh": True, "basis": "bytes"}
    # The entry copy is the active board as bound (creation and rebase both re-take it).
    entry = root / str((manifest.get("entry_board") or {}).get("path") or "entry.kicad_pcb")
    if not entry.is_file() or file_sha256(entry) != bound["sha256"]:
        return {"fresh": False, "basis": "content",
                "difference": "the entry copy no longer holds the bound active board"}
    key = ("active", str(bound["sha256"]), current)
    if key not in _VERDICTS:
        difference = board_content_difference(entry.read_bytes(), active.read_bytes())
        _VERDICTS[key] = {"fresh": difference is None, "basis": "content",
                          **({"difference": difference[:300]} if difference else {})}
    return _VERDICTS[key]


def schematic_input_status(closure: dict[str, Any]) -> dict[str, Any]:
    """Whether the bound schematic still has the circuit the workspace was built on."""
    schematic = Path(str(closure["schematic_path"]))
    if not schematic.is_file():
        return {"fresh": False, "basis": "missing"}
    try:
        current = schematic_snapshot_sha256(schematic)
    except KicadAutoError as exc:
        return {"fresh": False, "basis": exc.code, "reason": str(exc)}
    if current == closure.get("schematic_sha256"):
        return {"fresh": True, "basis": "bytes"}
    handoff = Path(str(closure.get("semantic_handoff_path") or ""))
    if not handoff.is_file():
        return {"fresh": False, "basis": "electrical", "reason": "semantic handoff is missing"}
    key = ("schematic", current, file_sha256(handoff))
    if key in _VERDICTS:
        return _VERDICTS[key]
    try:
        project = json.loads(handoff.read_text(encoding="utf-8")).get("project") or {}
        circuit = handoff_circuit_status(schematic, handoff, project)
    except Exception as exc:  # a failed netlist export proves nothing either way; not memoized
        return {"fresh": False, "basis": "electrical", "reason": str(exc)[:300]}
    if circuit.get("equivalent") is True:
        verdict: dict[str, Any] = {"fresh": True, "basis": "electrical"}
    else:
        changed = [layer for layer in (circuit.get("diff") or {}).get("changed_layers", [])
                   if layer in ELECTRICAL_LAYERS]
        verdict = {"fresh": False, "basis": "electrical",
                   "reason": circuit.get("reason") or f"the circuit changed ({', '.join(changed)})"}
    _VERDICTS[key] = verdict
    return verdict
