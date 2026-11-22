"""Rebase a generation workspace onto rule and presentation edits made on the active board.

Applying a fabrication profile or a layer-role change rewrites the active board's
``general``/``layers``/``setup`` forms and its ``.kicad_pro``/``.kicad_dru``; moving silkscreen
text or editing the title block in KiCad rewrites presentation forms.  Either makes an open
workspace stale although its footprints and copper are still valid, and rebuilding it means
replaying placement, outline, zones and routes.

A rebase carries those edits into the candidate, as a three-way merge with the workspace's entry
copy as base (the active board when the workspace was created):

* the active board may differ from the entry copy in the rule forms, in non-copper graphics and
  the title block, and in footprint text fields (merged field by field, so the candidate keeps
  its own footprint poses); any other change (a footprint pose or pad, copper, outline) still
  needs a new workspace;
* each form, and each ``.kicad_pro`` JSON path (the publication merge, ``pcb_project_rules``), is
  taken from the active side when only the active side changed it and kept when only the
  candidate changed it; both changed differently is a conflict and nothing is written;
  ``.kicad_dru`` is one whole-file value;
* any other stale input (schematic, semantic handoff, review) is not rebased.

After the merge the entry copy is re-taken from the active board (so later publication merges
and the DRC baseline see the new content), the candidate is re-checked by KiCad DRC, and the
change is recorded as a candidate change.  The candidate hash changes, so any earlier pcb-review
of it is stale and must be re-run.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import pcb_workspace_tx
from ..core.fileio import project_rules_document, write_bytes_atomic, write_json_atomic
from ..core.hash_utils import file_sha256
from .pcb_schematic_sync import bind_sync, sync_board, sync_changes
from .pcb_board import read_pcb_graph
from .pcb_board_constraints import _persist_board_routing_constraints
from .pcb_design_rules import design_rules_fingerprint
from .pcb_drc_phase import _drc_summary, drc_severity_summary
from ..core.sexpr_lite import find_form_span
from .pcb_generation import copy_entry_board
from .pcb_input_equivalence import _board_tree, _tree_head
from .pcb_lifecycle import _workspace, inspect_workspace, resume_workspace
from .pcb_project_rules import MISSING, _diff, _merge, _ordered_like, render_path
from .pcb_workspace_tx import DESIGN_RULE_SIDECARS, workspace_binding_digest

RULE_FORMS = ("general", "layers", "setup")
PRESENTATION_GRAPHICS = {"gr_line", "gr_rect", "gr_arc", "gr_poly", "gr_circle", "gr_curve",
                         "gr_text", "gr_text_box", "dimension", "image", "target"}
FOOTPRINT_TEXT = {"property", "fp_text"}


def _rule_forms(tree: list[Any]) -> dict[str, Any]:
    return {_tree_head(item): item for item in tree[1:] if _tree_head(item) in RULE_FORMS}


def _children_by_head(form: Any) -> dict[str, Any] | None:
    """A form's child forms keyed by head, or None when heads repeat or atoms are present."""
    if not isinstance(form, list):
        return None
    out: dict[str, Any] = {}
    for item in form[1:]:
        head = _tree_head(item)
        if head is None or head in out:
            return None
        out[head] = item
    return out


def _form_text(text: str, path: tuple[str, ...]) -> str | None:
    span = _span(text, path)
    return text[span[0]:span[1]] if span else None


def _span(text: str, path: tuple[str, ...]) -> tuple[int, int] | None:
    span = find_form_span(text, "kicad_pcb")
    for name in path:
        if span is None:
            return None
        span = find_form_span(text, name, span)
    return span


def _replace(text: str, path: tuple[str, ...], replacement: str | None) -> str:
    """Replace (``None``: remove) the form at ``path``, inserting it when it is absent."""
    span = _span(text, path)
    if span is not None:
        return text[:span[0]] + (replacement or "") + text[span[1]:]
    if replacement is None:
        return text
    parent = _span(text, path[:-1])
    if parent is None:
        raise ValueError(f"candidate board has no {'/'.join(path[:-1]) or 'root'} form")
    return text[:parent[1] - 1] + "\n\t" + replacement + "\n" + text[parent[1] - 1:]


def _child_spans(text: str, span: tuple[int, int]) -> list[tuple[int, int]]:
    """The spans of the direct child forms of the form at ``span``, in file order."""
    spans: list[tuple[int, int]] = []
    depth, in_string, escaped, start = 0, False, False, 0
    for index in range(span[0], span[1]):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
            if depth == 2:
                start = index
        elif ch == ")":
            if depth == 2:
                spans.append((start, index + 1))
            depth -= 1
    return spans


def _keyed_forms(node: list[Any], text: str, span: tuple[int, int], key_of: Any,
                 keep: Any) -> dict[Any, tuple[Any, tuple[int, int]]]:
    """The kept child forms of ``node`` by identity, with their spans in ``text``.

    A form without an identity is keyed by its head and position among its kind.
    """
    forms = [item for item in node[1:] if isinstance(item, list)]
    spans = _child_spans(text, span)
    if len(forms) != len(spans):
        raise ValueError("board text and parsed tree disagree on form boundaries")
    seen: dict[Any, int] = {}
    out: dict[Any, tuple[Any, tuple[int, int]]] = {}
    for form, form_span in zip(forms, spans):
        if not keep(form):
            continue
        key = key_of(form)
        if key is None:
            head = _tree_head(form)
            seen[head] = seen.get(head, 0) + 1
            key = (head, seen[head])
        if key in out:
            raise ValueError(f"board has two forms with identity {key}")
        out[key] = (form, form_span)
    return out


def _field(node: list[Any], head: str) -> Any:
    found = next((item for item in node[1:] if _tree_head(item) == head), None)
    return found[1] if isinstance(found, list) and len(found) > 1 else None


def _board_key(node: Any) -> Any:
    identity = _field(node, "uuid") or _field(node, "tstamp")
    return (_tree_head(node), identity) if identity is not None else None


def _text_key(node: Any) -> Any:
    if _tree_head(node) == "property":
        return ("property", node[1])
    return ("fp_text", _field(node, "uuid") or _field(node, "tstamp") or tuple(node[1:3]))


def _not_rule(node: Any) -> bool:
    return _tree_head(node) not in RULE_FORMS


def _is_text(node: Any) -> bool:
    return _tree_head(node) in FOOTPRINT_TEXT


def _presentation_graphic(node: Any) -> bool:
    """Non-copper board graphics and the title block: what the plot shows, never the circuit."""
    if _tree_head(node) == "title_block":
        return True
    layer = _field(node, "layer")
    return (_tree_head(node) in PRESENTATION_GRAPHICS and isinstance(layer, str)
            and not layer.endswith(".Cu") and layer != "Edge.Cuts")


def _without_text(footprint: list[Any]) -> list[Any]:
    return [item for item in footprint if not _is_text(item)]


class _Edits:
    """Candidate text edits taking each form only the active side changed, applied end-first."""

    def __init__(self, active_text: str) -> None:
        self.active_text = active_text
        self.edits: list[tuple[int, int, str]] = []
        self.taken: list[str] = []
        self.conflicts: list[str] = []

    def three_way(self, base: dict[Any, Any], ours: dict[Any, tuple[Any, tuple[int, int]]],
                  theirs: dict[Any, tuple[Any, tuple[int, int]]], insert_at: int,
                  label: str) -> None:
        for key in dict.fromkeys([*base, *theirs]):
            b = base[key][0] if key in base else None
            o = ours[key][0] if key in ours else None
            t = theirs[key][0] if key in theirs else None
            if t == b or o == t:
                continue
            name = f"{label}{key[0]}:{key[1]}"
            if o != b:
                self.conflicts.append(name)
                continue
            replacement = self.active_text[slice(*theirs[key][1])] if t is not None else ""
            if o is None:
                self.edits.append((insert_at, insert_at, "\n\t" + replacement))
            else:
                self.edits.append((*ours[key][1], replacement))
            self.taken.append(name)

    def apply(self, text: str) -> str:
        for start, end, replacement in sorted(self.edits, key=lambda item: item[0], reverse=True):
            text = text[:start] + replacement + text[end:]
        return text


def _merge_presentation(base_tree: list[Any], base_text: str, active_tree: list[Any],
                        active_text: str, candidate_tree: list[Any], text: str
                        ) -> dict[str, Any]:
    """Plan the candidate text with the active board's presentation edits.

    A changed top-level form must be a non-copper graphic or the title block; a changed footprint
    may differ only in its text fields, which merge field by field so the candidate keeps its own
    pose.  Anything else needs a new workspace.
    """
    root = _span(text, ())
    base = _keyed_forms(base_tree, base_text, _span(base_text, ()), _board_key, _not_rule)
    theirs = _keyed_forms(active_tree, active_text, _span(active_text, ()), _board_key, _not_rule)
    ours = _keyed_forms(candidate_tree, text, root, _board_key, _not_rule)
    edits = _Edits(active_text)
    graphics_base: dict[Any, Any] = {}
    graphics_theirs: dict[Any, Any] = {}
    for key in dict.fromkeys([*base, *theirs]):
        b = base[key][0] if key in base else None
        t = theirs[key][0] if key in theirs else None
        if b == t:
            continue
        if all(item is None or _presentation_graphic(item) for item in (b, t)):
            if b is not None:
                graphics_base[key] = base[key]
            if t is not None:
                graphics_theirs[key] = theirs[key]
            continue
        if (b is not None and t is not None and _tree_head(b) == "footprint"
                and _without_text(b) == _without_text(t)):
            if key not in ours:
                edits.conflicts.append(f"footprint:{key[1]}")
                continue
            ours_form, ours_span = ours[key]
            reference = next((item[2] for item in b[1:] if _is_text(item)
                              and _text_key(item) == ("property", "Reference")), key[1])
            edits.three_way(
                _keyed_forms(b, base_text, base[key][1], _text_key, _is_text),
                _keyed_forms(ours_form, text, ours_span, _text_key, _is_text),
                _keyed_forms(t, active_text, theirs[key][1], _text_key, _is_text),
                ours_span[1] - 1, f"{reference}.")
            continue
        changed = b if b is not None else t
        return {"eligible": False,
                "reason": f"active board changed a {_tree_head(changed)} outside rules and "
                          "presentation (footprints, copper, outline or other board content); "
                          "create a new workspace"}
    edits.three_way(graphics_base, ours, graphics_theirs, root[1] - 1, "")
    if edits.conflicts:
        return {"eligible": False, "conflicts": edits.conflicts,
                "reason": "the candidate and the active board changed the same presentation "
                          "items differently"}
    return {"eligible": True, "items": edits.taken, "text": edits.apply(text)}


def _merge_board(entry: Path, active: Path, candidate: Path) -> dict[str, Any]:
    """Plan the candidate board text with the active board's rule and presentation changes."""
    base_text = entry.read_text(encoding="utf-8")
    active_text = active.read_text(encoding="utf-8")
    text = candidate.read_text(encoding="utf-8")
    base_tree, active_tree, candidate_tree = (_board_tree(item.encode("utf-8"))
                                              for item in (base_text, active_text, text))
    presentation = _merge_presentation(base_tree, base_text, active_tree, active_text,
                                       candidate_tree, text)
    if not presentation["eligible"]:
        return presentation
    text = presentation["text"]
    base_rules, active_rules, candidate_rules = (_rule_forms(tree) for tree in
                                                 (base_tree, active_tree, candidate_tree))
    taken: list[str] = []
    conflicts: list[str] = []
    for head in RULE_FORMS:
        base, ours, theirs = (base_rules.get(head), candidate_rules.get(head),
                              active_rules.get(head))
        if theirs == base or ours == theirs:
            continue
        if ours == base:
            text = _replace(text, (head,), _form_text(active_text, (head,)))
            taken.append(head)
            continue
        children = [_children_by_head(form) for form in (base, ours, theirs)]
        if any(item is None for item in children):
            conflicts.append(head)
            continue
        base_c, ours_c, theirs_c = children
        for child in dict.fromkeys([*base_c, *ours_c, *theirs_c]):
            b, o, t = base_c.get(child), ours_c.get(child), theirs_c.get(child)
            if t == b or o == t:
                continue
            if o != b:
                conflicts.append(f"{head}.{child}")
                continue
            text = _replace(text, (head, child), _form_text(active_text, (head, child)))
            taken.append(f"{head}.{child}")
    changed = bool(taken or presentation["items"])
    return {"eligible": not conflicts, "conflicts": conflicts, "board_forms": taken,
            "presentation_items": presentation["items"][:40],
            "presentation_item_count": len(presentation["items"]),
            "text": text if changed and not conflicts else None,
            **({"reason": "the candidate and the active board changed the same forms "
                          "differently"} if conflicts else {})}


def _merge_sidecars(entry: Path, active: Path, candidate: Path) -> dict[str, Any]:
    """Plan the candidate ``.kicad_pro``/``.kicad_dru`` with the active project's rule changes."""
    writes: list[dict[str, Any]] = []
    paths: list[str] = []
    conflicts: list[str] = []
    base_path, ours_path, theirs_path = (entry.with_suffix(".kicad_pro"),
                                         candidate.with_suffix(".kicad_pro"),
                                         active.with_suffix(".kicad_pro"))
    documents = [project_rules_document(path) if path.is_file() else MISSING
                 for path in (base_path, ours_path, theirs_path)]
    if any(item is None for item in documents):
        raise ValueError("a workspace or active .kicad_pro is not a JSON object")
    base, ours, theirs = documents
    if theirs is MISSING and base is not MISSING:
        conflicts.append("kicad_pro:removed_from_active")
    elif theirs != base and ours != theirs:
        found: list[dict[str, Any]] = []
        merged = _merge(base, ours, theirs, (), found)
        conflicts.extend(item["path"] for item in found)
        if not found and merged != ours:
            changes: list[Any] = []
            _diff(ours, merged, (), changes)
            paths.extend(render_path(path) for path, _, _ in changes)
            original = (json.loads(ours_path.read_text(encoding="utf-8"))
                        if ours_path.is_file() else {})
            document = _ordered_like(dict(merged), original) if original else dict(merged)
            meta = document.setdefault("meta", {})
            meta["filename"] = ours_path.name
            writes.append({"path": ours_path,
                           "content": (json.dumps(document, indent=2) + "\n").encode("utf-8")})
    base_path, ours_path, theirs_path = (entry.with_suffix(".kicad_dru"),
                                         candidate.with_suffix(".kicad_dru"),
                                         active.with_suffix(".kicad_dru"))
    base_t, ours_t, theirs_t = [path.read_bytes() if path.is_file() else None
                                for path in (base_path, ours_path, theirs_path)]
    if theirs_t != base_t and ours_t != theirs_t:
        if ours_t != base_t:
            conflicts.append("kicad_dru")
        else:
            paths.append("kicad_dru")
            writes.append({"path": ours_path, "content": theirs_t})
    return {"writes": writes, "paths": paths, "conflicts": conflicts}


def _rebound_design_rules(active: Path, candidate: Path, previous: dict[str, Any]
                          ) -> dict[str, Any]:
    files = [{"suffix": suffix, "source_path": str(active.with_suffix(suffix)),
              "sha256": file_sha256(active.with_suffix(suffix)),
              "candidate_path": candidate.with_suffix(suffix).name}
             for suffix in DESIGN_RULE_SIDECARS if active.with_suffix(suffix).is_file()]
    return {**previous, "files": files}


def rebase_workspace(workspace: Path, apply: bool) -> dict[str, Any]:
    """Preview (``apply=False``) or perform the rebase of a stale workspace onto the active board."""
    root, manifest_path, manifest, candidate, active = _workspace(workspace)
    status = inspect_workspace(root)
    freshness = status["freshness"]
    if status["resumable"]:
        return {"eligible": False, "reason": "workspace is fresh; nothing to rebase"}
    blockers = [issue for issue in freshness["closure_issues"]
                if not issue.startswith(("design_rules:", "schematic_sync:"))]
    if manifest.get("state") in {"published_to_active", "corrupt"}:
        blockers.append(f"state:{manifest.get('state')}")
    if not freshness["candidate"]:
        blockers.append("candidate changed outside the workspace")
    if blockers:
        return {"eligible": False, "reason": "stale inputs a rebase does not cover",
                "blockers": blockers}
    entry = root / str((manifest.get("entry_board") or {}).get("path") or "entry.kicad_pcb")
    board = _merge_board(entry, active, candidate)
    if not board["eligible"]:
        return {key: value for key, value in board.items() if key != "text"}
    sidecars = _merge_sidecars(entry, active, candidate)
    if sidecars["conflicts"]:
        return {"eligible": False, "conflicts": sidecars["conflicts"],
                "reason": "the candidate and the active project changed the same rule paths "
                          "differently; reconcile them, then rebase"}
    snapshot = None
    pushed = {}
    if any(issue.startswith("schematic_sync:") for issue in freshness["closure_issues"]):
        snapshot, changes = sync_changes(root, manifest)
        board["text"], pushed = sync_board(board["text"] or candidate.read_text(),
                                           changes, snapshot["projection"])
    plan = {"eligible": True, "schematic_fields": pushed, "board_forms": board["board_forms"],
            "presentation_items": board["presentation_items"],
            "presentation_item_count": board["presentation_item_count"],
            "project_rule_paths": sidecars["paths"][:40],
            "project_rule_path_count": len(sidecars["paths"])}
    if not apply:
        return plan

    originals = {path: path.read_bytes() if path.is_file() else None
                 for path in [candidate, *(item["path"] for item in sidecars["writes"])]}
    candidate_before = manifest["candidate_board"]["sha256"]
    try:
        if board["text"] is not None:
            write_bytes_atomic(candidate, board["text"].encode("utf-8"))
        for item in sidecars["writes"]:
            write_bytes_atomic(item["path"], item["content"])
        graph = read_pcb_graph(candidate)
        drc = pcb_workspace_tx.run_pcb_drc(candidate)
    except Exception:
        for path, data in originals.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                write_bytes_atomic(path, data)
        raise
    # The entry copy is the base of every later merge: re-take it from the active project,
    # exactly as workspace creation would now.
    for suffix in DESIGN_RULE_SIDECARS:
        entry.with_suffix(suffix).unlink(missing_ok=True)
    copy_entry_board(active, entry)
    candidate_hash, entry_hash = file_sha256(candidate), file_sha256(entry)
    rules_sha256 = design_rules_fingerprint(candidate)
    summary = _drc_summary(drc)
    severity = drc_severity_summary(drc)
    pcb_workspace_tx.record_drc_state(root, candidate_hash, summary, "rebase_drc", rules_sha256)
    write_json_atomic(root / "pcb_graph.json", graph)
    changes = manifest.setdefault("candidate_rule_changes", [])
    change_id = f"rebase-{len(changes) + 1:04d}"
    receipt = {
        "schema_version": "pcb_workspace_rebase.v2", "schematic_fields": pushed, "change_id": change_id,
        "applied_at": datetime.now(timezone.utc).isoformat(),
        "active_board": {"before_sha256": manifest["active_board"]["sha256"],
                         "after_sha256": file_sha256(active)},
        "candidate_board": {"before_sha256": candidate_before, "after_sha256": candidate_hash},
        "entry_board": {"before_sha256": (manifest.get("entry_board") or {}).get("sha256"),
                        "after_sha256": entry_hash},
        "board_forms": board["board_forms"], "presentation_items": board["presentation_items"],
        "project_rule_paths": sidecars["paths"],
        "design_rules_sha256": rules_sha256,
        "drc": {key: severity[key] for key in
                ("blocking", "error_count", "footprint_intrinsic_count", "warning_count",
                 "unconnected_count", "by_type")},
    }
    receipt_path = root / f"{change_id}.json"
    write_json_atomic(receipt_path, receipt)
    changes.append({
        "change_id": change_id, "patch_id": None, "applied_at": receipt["applied_at"],
        "ops": ["rebase_onto_active_board"], "design_rules_sha256": rules_sha256,
        "receipt": {"artifact_id": f"artifact:{receipt_path.name}",
                    "schema_version": receipt["schema_version"], "path": receipt_path.name,
                    "workspace_relative_path": receipt_path.name,
                    "sha256": file_sha256(receipt_path)}})
    if snapshot is not None:
        bind_sync(root, manifest, snapshot)
    manifest["active_board"]["sha256"] = receipt["active_board"]["after_sha256"]
    manifest["candidate_board"]["sha256"] = candidate_hash
    manifest["pcb_graph"]["source_board_sha256"] = candidate_hash
    manifest["entry_board"]["sha256"] = entry_hash
    manifest["design_rules"] = _rebound_design_rules(active, candidate,
                                                     manifest.get("design_rules") or {})
    binding = manifest.get("workspace_binding")
    if isinstance(binding, dict) and isinstance(binding.get("entry_board"), dict):
        binding["entry_board"]["sha256"] = entry_hash
        binding["binding_sha256"] = workspace_binding_digest(binding)
    manifest = _persist_board_routing_constraints(root, manifest, graph)
    write_json_atomic(manifest_path, manifest)
    resumed = resume_workspace(root)
    if not resumed.get("success"):
        raise RuntimeError(f"rebased workspace is still stale: {resumed.get('freshness')}")
    return {**plan, "applied": True, "change_id": change_id,
            "receipt": {"path": receipt_path.name, "sha256": file_sha256(receipt_path)},
            "drc": receipt["drc"], "review_required": True}


__all__ = ["RULE_FORMS", "rebase_workspace"]
