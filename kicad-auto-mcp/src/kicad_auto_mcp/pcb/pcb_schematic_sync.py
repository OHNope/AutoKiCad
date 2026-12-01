"""The schematic fields last synchronized into the workspace candidate."""
import json
from functools import lru_cache
from pathlib import Path

from ..core.fileio import write_json_atomic
from ..core.schematic_files import schematic_snapshot_sha256
from ..core.hash_utils import file_sha256
from ..core.sexpr_lite import children, dumps, loads
from ..sch.field_reads import consumer_freshness
from ..sch.schematic_projection import schematic_projection
from .pcb_board import _property, _set_footprint_attributes, node_uuid

SYNC_FILE = "schematic_sync.json"


def sync_snapshot(schematic: Path) -> dict:
    digest = schematic_snapshot_sha256(schematic)
    projection = schematic_projection(schematic)
    if digest != schematic_snapshot_sha256(schematic):
        raise ValueError("schematic changed during projection")
    return {"schematic_sha256": digest, "projection": projection}


def bind_sync(root: Path, manifest: dict, snapshot: dict) -> None:
    path = root / SYNC_FILE
    write_json_atomic(path, snapshot)
    manifest["schematic_sync"] = {"path": SYNC_FILE, "sha256": file_sha256(path)}


def sync_changes(root: Path, manifest: dict) -> tuple[dict, dict]:
    ref = manifest.get("schematic_sync") or {}
    path = root / SYNC_FILE
    if ref.get("path") != SYNC_FILE or not path.is_file() or file_sha256(path) != ref["sha256"]:
        raise ValueError("schematic sync record missing or hash-mismatched; recreate workspace")
    schematic = Path(manifest["input_closure"]["schematic_path"])
    return _compare_sync(path, ref["sha256"], schematic, schematic_snapshot_sha256(schematic))


@lru_cache(maxsize=8)
def _compare_sync(path: Path, record_sha256: str, schematic: Path, schematic_sha256: str) -> tuple[dict, dict]:
    # Workspace mutations repeatedly inspect the same pair of immutable byte states.
    before = json.loads(path.read_text())
    if before["schematic_sha256"] == schematic_sha256:
        return before, {}
    now = sync_snapshot(schematic)
    diff = consumer_freshness(before["projection"], now["projection"], "pcb_workspace")
    changes = {now["projection"]["references"][key]: fields
               for key, fields in diff["read_changes"].items()}
    changes.update(diff.get("mechanical_revisions", {}))
    return now, changes


def sync_board(text: str, changes: dict, projection: dict) -> tuple[str, dict]:
    board = loads(text)
    footprints = {_property(fp, "Reference"): fp for fp in children(board, "footprint")}
    pushed = {}
    for key, reference in projection["references"].items():
        if reference not in changes:
            continue
        part = projection["parts"]["components"][key]
        if "property:exclude_from_board" in part or not part.get("footprint"):
            continue
        fp = footprints[reference]
        flags = {flag: raw in part
                 for field, flag, raw in (("in_bom", "exclude_from_bom", "property:exclude_from_bom"),
                                          ("in_pos_files", "exclude_from_pos_files", "property:exclude_from_pos_files"))
                 if field in changes[reference]}
        applied = {}
        if flags:
            _set_footprint_attributes(board, {"kicad_uuid": node_uuid(fp)}, flags)
            applied.update(flags)
        if "ki_fp_filters" in changes[reference]:
            node = next((row for row in children(fp, "property") if str(row[1]) == "ki_fp_filters"), None)
            if node is not None:
                value = part.get("property:ki_fp_filters")
                if value is None:
                    fp.remove(node)
                else:
                    node[2] = value
                applied["ki_fp_filters"] = value
        if applied:
            pushed[reference] = applied
    return (dumps(board) + "\n" if pushed else text), pushed
