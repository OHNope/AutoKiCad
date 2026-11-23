"""Plan and commit KiCad's native schematic-to-board update."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..core.cli import generate_netlist, pcb_drc_report, resave_pcb_native
from ..core.errors import KicadAutoError
from ..core.fileio import json_text, write_bytes_atomic
from ..core.hash_utils import file_sha256, sha256_ref
from ..core.kicad_ipc import import_netlist
from ..core.library_tables import resolve_effective_library_tables
from ..core.outcome import PlanResult, SolverRef, SubjectRef
from ..core.sexpr_lite import child, children, loads, text
from ..core.transaction import commit_files
from ..pcb.pcb_board import read_pcb_graph
from ..pcb.pcb_sch_review_gate import inspect_sch_review_gate
from ..pcb.pcb_semantic_inputs import inspect_manual_update_correspondence, inspect_semantic_analysis_handoff
from ..pcb.pcb_generation import (create_preboard_workspace_from_semantic_input,
                                  create_workspace_from_manual_update)
from ..pcb.pcb_workspace_tx import write_board_operations
from . import plan_store
from .context import RequestContext, bind_target, mutation
from .plan_store import OperationsBody, PlanKind

KIND = plan_store.register(PlanKind(
    kind="schematic-update", body_version="schematic-update.v1", body_model=OperationsBody,
    planner="plan_pcb_update_from_schematic", apply_operation="apply_pcb_update_from_schematic",
    required_dependencies=("inputs",), freshness="exact", evaluator_version="exact.v1"))

_EMPTY_BOARD = '''(kicad_pcb (version 20260206) (generator "kicad-auto")
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (5 "F.SilkS" user)
          (7 "B.SilkS" user) (1 "F.Mask" user) (3 "B.Mask" user)
          (13 "F.Paste" user) (15 "B.Paste" user) (25 "Edge.Cuts" user)
          (31 "F.CrtYd" user) (29 "B.CrtYd" user) (35 "F.Fab" user) (33 "B.Fab" user))
  (setup) (net 0 ""))\n'''


def _workspace_target(workspace_root: Path, generation_id: str | None) -> tuple[str, Path]:
    identifier = generation_id or f"pcbgen-{uuid.uuid4()}"
    root = Path(workspace_root).expanduser().resolve()
    target = (root / identifier).resolve()
    if target.parent != root or target.exists():
        raise KicadAutoError("invalid_request", "workspace identifier must name a new directory")
    return identifier, target


def _finish_workspace_entry(target: Path, token: str, *, keep: bool) -> None:
    marker = target / ".entry-owner"
    try:
        owned = marker.is_file() and marker.read_text(encoding="utf-8") == token
    except OSError:
        owned = False
    if owned:
        if keep:
            marker.unlink()
        else:
            shutil.rmtree(target)


def create_manual_workspace(ctx: RequestContext, board: Path, schematic: Path, workspace_root: Path,
                            generation_id: str | None, semantic: Path | None, review: Path | None,
                            *, final_object_binding_receipt: Path | None = None,
                            template_manifest: Path | None = None,
                            sch_review_gate_override: Path | None = None,
                            seed_workspace: Path | None = None,
                            reset: dict[str, bool] | None = None) -> dict[str, Any]:
    board = board.expanduser().resolve()
    root = bind_target(ctx, board.parent)
    identifier, target = _workspace_target(workspace_root, generation_id)
    token = uuid.uuid4().hex
    with mutation(ctx, root, root):
        try:
            result = create_workspace_from_manual_update(
                board, schematic, workspace_root, identifier, semantic, review,
                final_object_binding_receipt, template_manifest, sch_review_gate_override,
                ownership_token=token, seed_workspace=seed_workspace, reset=reset)
        except BaseException:
            _finish_workspace_entry(target, token, keep=False)
            raise
        _finish_workspace_entry(target, token, keep=bool(result.get("success")))
        return result


def create_manual_preboard_workspace(ctx: RequestContext, board: Path, schematic: Path,
                                     workspace_root: Path, generation_id: str | None,
                                     semantic: Path | None, binding: Path | None, *,
                                     require_confirmation_state: bool = True,
                                     template_manifest: Path | None = None) -> dict[str, Any]:
    board = board.expanduser().resolve()
    root = bind_target(ctx, board.parent)
    identifier, target = _workspace_target(workspace_root, generation_id)
    token = uuid.uuid4().hex
    with mutation(ctx, root, root):
        try:
            result = create_preboard_workspace_from_semantic_input(
                board, schematic, workspace_root, identifier, semantic, binding,
                require_confirmation_state=require_confirmation_state, template_manifest=template_manifest,
                ownership_token=token)
        except BaseException:
            _finish_workspace_entry(target, token, keep=False)
            raise
        _finish_workspace_entry(target, token, keep=bool(result.get("success")))
        return result


def _hash(path: Path) -> str:
    return file_sha256(path) if path.is_file() else "absent"


def _sheets(schematic: Path, root: Path) -> list[Path]:
    pending, seen = [schematic], set()
    while pending:
        path = pending.pop().resolve()
        if path in seen:
            continue
        if not path.is_relative_to(root) or not path.is_file():
            raise KicadAutoError("invalid_request", "schematic hierarchy escapes the project or is missing", path=str(path))
        seen.add(path)
        tree = loads(path.read_text(encoding="utf-8"))
        for sheet in children(tree, "sheet"):
            for prop in children(sheet, "property"):
                if len(prop) >= 3 and str(prop[1]).replace(" ", "").lower() == "sheetfile":
                    pending.append(path.parent / str(prop[2]))
    return sorted(seen)


def _input_files(schematic: Path, board: Path, review: Path, topology: dict[str, Any],
                 semantic: Path, binding: Path | None) -> tuple[dict[str, str], dict[str, Any]]:
    root = board.parent
    files = set(_sheets(schematic, root)) | {board, board.with_suffix(".kicad_pro"),
             board.with_suffix(".kicad_dru"), root / "fp-lib-table", root / "sym-lib-table", review}
    semantic_result = inspect_semantic_analysis_handoff(schematic, semantic, binding)
    if semantic_result.get("state") not in {"ready", "partial"}:
        raise KicadAutoError("semantic_handoff_invalid", "semantic handoff is not usable", semantic=semantic_result)
    files.add(semantic)
    if binding is not None:
        files.add(binding)
    for entry in semantic_result.get("artifacts", {}).values():
        if isinstance(entry, dict) and entry.get("path"):
            files.add(Path(entry["path"]))
    projection = review.parent / "schematic_projection.json"
    files.add(projection)
    tables = resolve_effective_library_tables(root)
    for path in tables.get("table_files", []):
        files.add(Path(path))
    entries = {entry["nickname"]: entry for entry in tables["tables"]["footprint"]}
    resolved = {"$table_hash": tables["table_hash"]}
    for component in topology.get("components", []):
        ref, ident = component.get("reference", ""), component.get("footprint", "")
        if str(ref).startswith("#"):
            continue
        if not ident or ":" not in ident:
            raise KicadAutoError("footprint_unresolved", "schematic component has no qualified footprint", reference=ref)
        nickname, name = ident.split(":", 1)
        entry = entries.get(nickname)
        if not entry or not entry.get("table_resolvable") or not entry.get("resolved_uri"):
            raise KicadAutoError("footprint_unresolved", "footprint library cannot be resolved", footprint=ident)
        if Path(name).name != name:
            raise KicadAutoError("footprint_unresolved", "invalid footprint name", footprint=ident)
        path = Path(entry["resolved_uri"]) / (name + ".kicad_mod")
        if not path.is_file():
            raise KicadAutoError("footprint_unresolved", "footprint is missing", footprint=ident, path=str(path))
        files.add(path.resolve())
        if entry.get("table_path"):
            files.add(Path(entry["table_path"]))
        resolved[ident] = {"path": str(path.resolve()), "sha256": file_sha256(path)}
    return {str(path.resolve()): _hash(path) for path in sorted(files)}, resolved


def _proposal(root: Path, data: bytes) -> dict[str, str]:
    digest = sha256_ref(data)
    path = root / ".kicad-auto" / "sch2pcb-proposals" / (digest[7:] + ".bin")
    if path.is_file() and file_sha256(path) != digest:
        raise KicadAutoError("artifact_corrupt", "proposal digest collision", path=str(path))
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(path, data)
    return {"path": str(path), "sha256": digest}


def _stage_footprint_table(root: Path, stage: Path) -> None:
    """Flatten the effective table so nested KIPRJMOD references keep their original meaning."""
    tables = resolve_effective_library_tables(root)
    entries = []
    for entry in tables["tables"]["footprint"]:
        if not entry.get("table_resolvable") or not entry.get("resolved_uri"):
            continue
        name = json.dumps(entry["nickname"], ensure_ascii=False)
        kind = json.dumps(entry.get("type") or "KiCad", ensure_ascii=False)
        uri = json.dumps(entry["resolved_uri"], ensure_ascii=False)
        entries.append(f"  (lib (name {name}) (type {kind}) (uri {uri}) (options \"\") (descr \"\"))")
    (stage / "fp-lib-table").write_text("(fp_lib_table\n" + "\n".join(entries) + "\n)\n", encoding="utf-8")


def _stage_new_footprints(board: Path, existing: set[str]) -> None:
    graph = read_pcb_graph(board)
    additions = sorted((item for item in graph["objects"]["footprints"]
                        if item["reference"] not in existing), key=lambda item: item["reference"])
    if not additions:
        return
    bbox = graph["board"].get("outline_bbox") or {}
    # Board-parser bboxes are x/y minima and maxima.  With no outline use a fixed origin.
    x = float(bbox.get("max_x_mm", 0.0)) + 30.0
    y = float(bbox.get("min_y_mm", 0.0))
    operations = [{"op": "move_footprint", "target": {"kicad_uuid": item["kicad_uuid"]},
                   "arguments": {"position": [x + (index % 8) * 30, y + (index // 8) * 30]}}
                  for index, item in enumerate(additions)]
    write_board_operations(board, operations)


def _verify(schematic: Path, board: Path, raw: str, delete_extra: bool) -> dict[str, Any]:
    correspondence = inspect_manual_update_correspondence(schematic, board)
    if not correspondence["correspondence_ok"] or (delete_extra and correspondence["details"]["board_only_references"]):
        raise KicadAutoError("schematic_board_mismatch", "native update failed correspondence", correspondence=correspondence)
    netlist = loads(raw)
    components = child(netlist, "components") or []
    board_tree = loads(board.read_text(encoding="utf-8"))
    footprints = {}
    for node in children(board_tree, "footprint"):
        props = children(node, "property")
        reference = next((str(p[2]) for p in props if len(p) > 2 and str(p[1]) == "Reference"), "")
        footprints[reference] = node
    for comp in children(components, "comp"):
        ref = text(comp, "ref", "")
        if str(ref).startswith("#"):
            continue
        node = footprints.get(ref)
        timestamps_node = child(comp, "tstamps") or []
        timestamps = [value for token in timestamps_node[1:] for value in str(token).split()]
        sheet = child(comp, "sheetpath") or []
        sheet_path = str(text(sheet, "tstamps", ""))
        path = str(text(node, "path", "")) if node else ""
        expected_paths = {"/" + "/".join(part for part in (sheet_path.strip("/"), stamp.strip("/")) if part)
                          for stamp in timestamps}
        if not node or not sheet_path or not timestamps or path not in expected_paths:
            raise KicadAutoError("schematic_board_mismatch", "footprint UUID path does not match schematic", reference=ref)
        value = text(comp, "value", "")
        props = children(node, "property")
        board_value = next((str(p[2]) for p in props if len(p) > 2 and str(p[1]) == "Value"), "")
        if str(value) != board_value:
            raise KicadAutoError("schematic_board_mismatch", "footprint value does not match schematic", reference=ref)
    return correspondence


def _verify_parity(board: Path, delete_extra: bool) -> dict[str, Any]:
    report_path = board.parent / "parity-report.json"
    project = board.with_suffix(".kicad_pro")
    original_project = project.read_bytes()
    try:
        document = json.loads(original_project)
        settings = document.setdefault("board", {}).setdefault("design_settings", {})
        severities = settings.setdefault("rule_severities", {})
        if not isinstance(severities, dict):
            raise ValueError("invalid rule severities")
        for key, value in list(severities.items()):
            if value == "ignore":
                severities[key] = "warning"
        settings["drc_exclusions"] = []
        project.write_text(json_text(document), encoding="utf-8")
        provider = pcb_drc_report(board, report_path, schematic_parity=True)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        violations = report["schematic_parity"]
        match = re.search(r"Found (\d+) schematic parity issue", provider.get("stdout", "") + "\n" + provider.get("stderr", ""))
        if (not isinstance(violations, list) or not match or int(match.group(1)) != len(violations)
                or any(not isinstance(item, dict) or not isinstance(item.get("type"), str) or not item["type"]
                       for item in violations)):
            raise ValueError("parity execution or report count is unverified")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise KicadAutoError("provider_failed", "KiCad did not provide a valid parity report") from exc
    finally:
        project.write_bytes(original_project)
    warnings = [item for item in violations if item["type"] == "footprint_filters_mismatch"
                or (not delete_extra and item["type"] == "extra_footprint")]
    failures = [item for item in violations if item["type"] != "footprint_filters_mismatch"
                and (delete_extra or item["type"] != "extra_footprint")]
    if failures:
        raise KicadAutoError("schematic_board_mismatch", "KiCad parity check failed", violations=failures)
    return {"provider": "kicad-cli", "schematic_parity": True, "violations": failures,
            "warnings": warnings}


def plan_update_from_schematic(ctx: RequestContext, schematic: Path, board: Path, review: Path, *,
                               semantic_handoff: Path, final_object_binding_receipt: Path | None = None,
                               match_mode: str = "uuid", delete_extra_footprints: bool = True,
                               update_footprints: bool = True, transfer_groups: bool = True,
                               override_locks: bool = False) -> dict[str, Any]:
    schematic, board, review = (Path(p).expanduser().resolve() for p in (schematic, board, review))
    semantic = Path(semantic_handoff).expanduser().resolve()
    binding = Path(final_object_binding_receipt).expanduser().resolve() if final_object_binding_receipt else None
    root = bind_target(ctx, board.parent)
    if schematic.parent != root or schematic.suffix != ".kicad_sch" or board.suffix != ".kicad_pcb":
        raise KicadAutoError("invalid_request", "schematic and board must be in the same project directory")
    if schematic.stem != board.stem:
        raise KicadAutoError("invalid_request", "schematic and board must share the project basename")
    options = {"match_mode": match_mode, "delete_extra_footprints": delete_extra_footprints,
               "update_footprints": update_footprints, "transfer_groups": transfer_groups,
               "override_locks": override_locks}
    with mutation(ctx, root, root):
        source_paths = _sheets(schematic, root) + [review, board, board.with_suffix(".kicad_pro"),
                       board.with_suffix(".kicad_dru"), root / "fp-lib-table", root / "sym-lib-table"]
        source_before = {str(path): _hash(path) for path in source_paths}
        gate = inspect_sch_review_gate(schematic, review)
        if not gate.get("ok"):
            raise KicadAutoError("sch_review_gate", "schematic review did not authorize update", review=gate)
        exported = generate_netlist(schematic)
        inputs, libraries = _input_files(schematic, board, review, exported["topology"], semantic, binding)
        if any(_hash(Path(path)) != digest for path, digest in source_before.items()):
            raise KicadAutoError("stale_snapshot", "schematic inputs changed during netlist export")
        with tempfile.TemporaryDirectory(prefix="kicad-auto-sch2pcb-") as directory:
            stage = Path(directory)
            for sheet in _sheets(schematic, root):
                destination = stage / sheet.relative_to(root)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sheet, destination)
            staged_board = stage / board.name
            if board.is_file():
                shutil.copy2(board, staged_board)
            else:
                staged_board.write_text(_EMPTY_BOARD, encoding="utf-8")
            project = board.with_suffix(".kicad_pro")
            staged_project = stage / project.name
            if project.is_file():
                shutil.copy2(project, staged_project)
            else:
                staged_project.write_text("{}\n", encoding="utf-8")
            rules = board.with_suffix(".kicad_dru")
            if rules.is_file():
                shutil.copy2(rules, stage / rules.name)
            _stage_footprint_table(root, stage)
            netlist = stage / "update.net"
            netlist.write_text(exported["raw"], encoding="utf-8")
            provider = import_netlist(staged_board, netlist, **options)
            if provider.get("error_count") != 0:
                raise KicadAutoError("native_update_failed", "KiCad reported import errors", provider=provider)
            before_graph = read_pcb_graph(board) if board.is_file() else {"objects": {"footprints": []}}
            _stage_new_footprints(staged_board, {item["reference"] for item in before_graph["objects"]["footprints"]})
            staged_board.write_bytes(resave_pcb_native(staged_board))
            correspondence = _verify(schematic, staged_board, exported["raw"], delete_extra_footprints)
            parity = _verify_parity(staged_board, delete_extra_footprints)
            board_bytes, project_bytes = staged_board.read_bytes(), staged_project.read_bytes()
            if str(stage).encode() in board_bytes or str(stage).encode() in project_bytes:
                raise KicadAutoError("native_update_failed", "staged paths leaked into output")
            after_graph = read_pcb_graph(staged_board)
            before = {x["reference"]: x for x in before_graph["objects"]["footprints"]}
            after = {x["reference"]: x for x in after_graph["objects"]["footprints"]}
            delta = {"added": sorted(after.keys() - before.keys()), "removed": sorted(before.keys() - after.keys()),
                     "changed": sorted(ref for ref in before.keys() & after.keys() if before[ref] != after[ref])}
            proposals = {"board": _proposal(root, board_bytes), "project": _proposal(root, project_bytes)}
        current_inputs, current_libraries = _input_files(schematic, board, review, exported["topology"], semantic, binding)
        if current_inputs != inputs or current_libraries != libraries:
            raise KicadAutoError("stale_snapshot", "inputs changed during native update")
        digest = sha256_ref(json_text(inputs))
        projection_path = review.parent / "schematic_projection.json"
        projection = {"path": str(projection_path), "sha256": file_sha256(projection_path)} if projection_path.is_file() else None
        body = {"operations": [], "root": str(root), "board": str(board), "schematic": str(schematic),
                "review": str(review), "inputs": inputs, "libraries": libraries, "options": options,
                "semantic_handoff": str(semantic), "object_binding": str(binding) if binding else None,
                "reviewed_projection": projection, "review_equivalence": gate.get("equivalence"),
                "netlist_sha256": exported["sha256"], "topology": exported["topology"],
                "proposals": proposals, "provider": provider, "correspondence": correspondence, "parity": parity, "delta": delta}
        envelope = plan_store.put(root, KIND, subject=SubjectRef(kind="pcb_board", identity={"board": str(board)},
                                  state={"board": _hash(board)}), dependencies={"inputs": digest},
                                  reach_mm=None, solver=SolverRef(provider="kicad-ipc"),
                                  result=PlanResult(status="solved", applicable=True, complete=True), body=body)
        plan_store.record_locator(root, envelope.plan_id)
        return {"success": True, "plan_id": envelope.plan_id, "delta": delta, "proposals": proposals,
                "provider": provider, "correspondence": correspondence, "parity": parity}


def apply_update_from_schematic(ctx: RequestContext, plan_id: str) -> dict[str, Any]:
    root = plan_store.locate(plan_id)
    bind_target(ctx, root)
    with mutation(ctx, root, root):
        envelope = plan_store.load(root, plan_id, "apply_pcb_update_from_schematic")
        body = envelope.body
        board, schematic, review = (Path(body[key]).resolve() for key in ("board", "schematic", "review"))
        if body.get("root") != str(root) or board.parent != root or schematic.parent != root or envelope.subject.identity.get("board") != str(board):
            raise KicadAutoError("invalid_request", "plan target does not match its project")
        receipt = root / ".kicad-auto" / "sch2pcb-receipts" / (plan_id.replace(":", "-") + ".json")
        if receipt.exists():
            raise KicadAutoError("plan_stale", "plan has already been applied", plan_id=plan_id)
        gate = inspect_sch_review_gate(schematic, review)
        if not gate.get("ok"):
            raise KicadAutoError("plan_stale", "schematic review no longer authorizes update")
        semantic = Path(body["semantic_handoff"])
        binding = Path(body["object_binding"]) if body.get("object_binding") else None
        inputs, libraries = _input_files(schematic, board, review, body["topology"], semantic, binding)
        plan_store.require_fresh(envelope, {"inputs": sha256_ref(json_text(inputs))}, {"board": _hash(board)})
        if libraries != body["libraries"]:
            raise KicadAutoError("plan_stale", "footprint libraries changed")
        output = {}
        for name, proposal in body["proposals"].items():
            path = Path(proposal["path"]).resolve()
            if not path.is_relative_to(root / ".kicad-auto" / "sch2pcb-proposals") or not path.is_file() or file_sha256(path) != proposal["sha256"]:
                raise KicadAutoError("artifact_corrupt", "planned output is missing or changed", output=name)
            output[name] = path.read_bytes()
        final_inputs, final_libraries = _input_files(schematic, board, review, body["topology"], semantic, binding)
        if final_inputs != inputs or final_libraries != libraries:
            raise KicadAutoError("plan_stale", "inputs changed while preparing the commit")
        record = {"schema_version": "sch2pcb_receipt.v1", "plan_id": plan_id, "operation_id": ctx.operation_id,
                  "root": str(root), "schematic": str(schematic), "board": str(board), "inputs": inputs,
                  "libraries": libraries, "options": body["options"], "netlist_sha256": body["netlist_sha256"],
                  "semantic_handoff": str(semantic), "object_binding": str(binding) if binding else None,
                  "reviewed_projection": body.get("reviewed_projection"),
                  "review_equivalence": body.get("review_equivalence"),
                  "before": {"board": _hash(board), "project": _hash(board.with_suffix(".kicad_pro"))},
                  "after": {name: sha256_ref(data) for name, data in output.items()}, "delta": body["delta"],
                  "provider": body["provider"], "parity": body.get("parity")}
        data = json_text(record).encode("utf-8")
        commit_files(root, ctx.operation_id, [(board, output["board"]),
                     (board.with_suffix(".kicad_pro"), output["project"])], (receipt, data))
        return {"success": True, "plan_id": plan_id, "receipt": {"path": str(receipt), "sha256": sha256_ref(data)},
                "board": str(board), "after": record["after"]}


def create_workspace_from_update(ctx: RequestContext, receipt: Path, workspace_root: Path, *,
                                 semantic_handoff: Path, generation_id: str | None = None,
                                 final_object_binding_receipt: Path | None = None,
                                 template_manifest: Path | None = None,
                                 preboard: bool = False) -> dict[str, Any]:
    receipt = Path(receipt).expanduser().resolve()
    try:
        record = json.loads(receipt.read_text(encoding="utf-8"))
        plan_id = record["plan_id"]
        root = plan_store.locate(plan_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise KicadAutoError("artifact_corrupt", "invalid schematic update receipt") from exc
    bind_target(ctx, root)
    with mutation(ctx, root, root):
        envelope = plan_store.load(root, plan_id, "apply_pcb_update_from_schematic")
        body = envelope.body
        expected_receipt = root / ".kicad-auto" / "sch2pcb-receipts" / (plan_id.replace(":", "-") + ".json")
        board, schematic, review = (Path(body[key]).resolve() for key in ("board", "schematic", "review"))
        expected_after = {name: item["sha256"] for name, item in body["proposals"].items()}
        if (receipt != expected_receipt or record.get("schema_version") != "sch2pcb_receipt.v1"
                or record.get("root") != str(root) or record.get("board") != str(board)
                or record.get("schematic") != str(schematic) or record.get("after") != expected_after
                or record.get("inputs") != body["inputs"] or record.get("options") != body["options"]
                or board.parent != root or _hash(board) != expected_after["board"]
                or _hash(board.with_suffix(".kicad_pro")) != expected_after["project"]):
            raise KicadAutoError("artifact_corrupt", "receipt does not bind the current board and plan")
        semantic = Path(body["semantic_handoff"])
        binding = Path(body["object_binding"]) if body.get("object_binding") else None
        if Path(semantic_handoff).expanduser().resolve() != semantic or (
                Path(final_object_binding_receipt).expanduser().resolve() if final_object_binding_receipt else None) != binding:
            raise KicadAutoError("invalid_request", "workspace semantic inputs differ from the update plan")
        current, libraries = _input_files(schematic, board, review, body["topology"], semantic, binding)
        for changed in (str(board), str(board.with_suffix(".kicad_pro"))):
            current.pop(changed, None)
        original = {key: value for key, value in body["inputs"].items()
                    if key not in {str(board), str(board.with_suffix(".kicad_pro"))}}
        if current != original or libraries != body["libraries"]:
            raise KicadAutoError("plan_stale", "schematic update inputs changed after commit")
        review_gate = inspect_sch_review_gate(schematic, review)
        if not review_gate.get("ok"):
            raise KicadAutoError("sch_review_gate", "schematic review no longer authorizes update")
        ref = {"role": "schematic_update_receipt", "path": str(receipt), "sha256": file_sha256(receipt)}
        identifier, target = _workspace_target(workspace_root, generation_id)
        token = uuid.uuid4().hex
        try:
            if preboard:
                result = create_preboard_workspace_from_semantic_input(
                    board, schematic, Path(workspace_root), identifier, Path(semantic_handoff),
                    final_object_binding_receipt, template_manifest=template_manifest,
                    update_receipt=ref, review_gate=review_gate, ownership_token=token)
            else:
                result = create_workspace_from_manual_update(board, schematic, Path(workspace_root), identifier,
                             Path(semantic_handoff), review, final_object_binding_receipt, template_manifest,
                             update_receipt=ref, ownership_token=token)
        except BaseException:
            _finish_workspace_entry(target, token, keep=False)
            raise
        _finish_workspace_entry(target, token, keep=bool(result.get("success")))
        return result
