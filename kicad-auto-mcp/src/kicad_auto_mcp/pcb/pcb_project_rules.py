"""Three-way merge of a generation candidate's project rules into the active project.

Publication used to copy a hand-maintained list of ``.kicad_pro`` keys, so every setting a
generation tool wrote outside that list (``board.design_settings.track_widths`` presets from
``apply_pcb_power_distribution_rules``, fabrication-profile design rules, ...) was silently
dropped.  This module has no key list: it merges by JSON path.

* base   = the workspace's entry copy of the sidecar (``entry.kicad_pro``/``entry.kicad_dru``,
  preserved at workspace creation -- the rules the candidate started from);
* theirs = the candidate sidecar;
* ours   = the active sidecar.

Every path the candidate changed relative to base is applied to active.  When active also
changed that path relative to base, to a different value, the path is a conflict and nothing is
written (``project_rules_conflict``).  Volatile paths KiCad rewrites on open are ignored with
the same normalisation the design-rules freshness check uses (``meta.filename``).

Lists compare as whole values at their path, with two exceptions keyed by identity so that a
candidate-added netclass and a user-added netclass do not collide on the whole list:
``net_settings.classes`` (keyed by ``name``; a class then merges field by field) and
``net_settings.netclass_patterns`` (keyed by the ``netclass``+``pattern`` pair, i.e. entries are
added/removed as a set).  A keyed list that is not a list of unique-keyed objects falls back to
whole-value comparison.  The ``board.design_settings`` size presets (``track_widths``,
``via_dimensions``, ``diff_pair_dimensions``) merge as sets too: a preset either side added or
removed since base is added or removed.  ``.kicad_dru`` is a whole-file value through the same base/ours/theirs
check.
"""

from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable

from .pcb_design_rules import LOCAL_RULE_PREFIX
from ..core.hash_utils import sha256_ref
from ..core.fileio import project_rules_document, write_bytes_atomic


class _Missing:
    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<absent>"


MISSING: Any = _Missing()

_KEYED_LISTS: dict[tuple[str, ...], Callable[[dict[str, Any]], Any]] = {
    ("net_settings", "classes"): lambda item: item.get("name"),
    ("net_settings", "netclass_patterns"):
        lambda item: f"{item.get('netclass')}:{item.get('pattern')}",
}
_PRESET_KEYS = {"track_widths", "via_dimensions", "diff_pair_dimensions"}
_GROUPS = ("netclasses", "presets", "design_rules", "other")
DIFF_LIMIT = 40


class ProjectRulesConflictError(ValueError):
    """Active and candidate changed the same project-rule path differently since the base."""

    error_code = "project_rules_conflict"

    def __init__(self, conflicts: list[str], details: list[dict[str, Any]] | None = None) -> None:
        shown = ", ".join(conflicts[:10]) + (" ..." if len(conflicts) > 10 else "")
        super().__init__(
            "active project rules and the candidate changed the same paths differently since "
            f"the workspace was created: {shown}; nothing was written")
        self.conflicts = conflicts
        self.expected = "each conflicting path changed on one side only"
        self.received = details[:DIFF_LIMIT] if details else conflicts
        self.next_action = ("reconcile the listed paths in the active project or the candidate "
                            "so both agree, then publish again")



def _keyed(path: tuple[str, ...], value: Any) -> dict[Any, Any] | None:
    """A keyed list as an ordered ``{key: item}`` dict, or None when it is not keyable."""
    key_of = _KEYED_LISTS.get(path)
    if key_of is None or not isinstance(value, list):
        return None
    out: dict[Any, Any] = {}
    for item in value:
        if not isinstance(item, dict):
            return None
        key = key_of(item)
        if key is None or key in out:
            return None
        out[key] = item
    return out


def _union_keys(*documents: Any) -> list[Any]:
    keys: list[Any] = []
    for document in documents:
        if isinstance(document, dict):
            keys.extend(key for key in document if key not in keys)
    return keys


def _merge(base: Any, ours: Any, theirs: Any, path: tuple[str, ...],
           conflicts: list[dict[str, Any]]) -> Any:
    if theirs == base:
        return ours
    if ours == base or ours == theirs:
        return theirs
    if isinstance(ours, dict) and isinstance(theirs, dict) and (
            isinstance(base, dict) or base is MISSING):
        base_map = base if isinstance(base, dict) else {}
        merged: dict[str, Any] = {}
        for key in _union_keys(ours, theirs):
            value = _merge(base_map.get(key, MISSING), ours.get(key, MISSING),
                           theirs.get(key, MISSING), path + (str(key),), conflicts)
            if value is not MISSING:
                merged[key] = value
        return merged
    if (path[:2] == ("board", "design_settings") and path[2:] and path[2] in _PRESET_KEYS
            and len(path) == 3 and all(isinstance(item, list) for item in (base, ours, theirs))):
        # Selectable size presets are a set: keep both sides' additions and removals.
        added = [item for item in theirs if item not in base and item not in ours]
        return [item for item in ours if item in theirs or item not in base] + added
    ours_keyed, theirs_keyed = _keyed(path, ours), _keyed(path, theirs)
    base_keyed = {} if base is MISSING else _keyed(path, base)
    if ours_keyed is not None and theirs_keyed is not None and base_keyed is not None:
        items = []
        for key in _union_keys(ours_keyed, theirs_keyed):
            value = _merge(base_keyed.get(key, MISSING), ours_keyed.get(key, MISSING),
                           theirs_keyed.get(key, MISSING), path + (f"[{key}]",), conflicts)
            if value is not MISSING:
                items.append(value)
        return items
    conflicts.append({"path": render_path(path), "base": _shown(base),
                      "active": _shown(ours), "candidate": _shown(theirs)})
    return ours


def _diff(before: Any, after: Any, path: tuple[str, ...], out: list[tuple[tuple[str, ...], Any, Any]]
          ) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in _union_keys(before, after):
            _diff(before.get(key, MISSING), after.get(key, MISSING), path + (str(key),), out)
        return
    before_keyed, after_keyed = _keyed(path, before), _keyed(path, after)
    if before_keyed is not None and after_keyed is not None:
        for key in _union_keys(before_keyed, after_keyed):
            _diff(before_keyed.get(key, MISSING), after_keyed.get(key, MISSING),
                  path + (f"[{key}]",), out)
        return
    out.append((path, before, after))


def _ordered_like(value: Any, reference: Any) -> Any:
    """``value`` with object keys in ``reference`` order (new keys last); values unchanged."""
    if isinstance(value, dict) and isinstance(reference, dict):
        keys = [key for key in reference if key in value] + [
            key for key in value if key not in reference]
        return {key: _ordered_like(value[key], reference.get(key, MISSING)) for key in keys}
    if isinstance(value, list) and isinstance(reference, list):
        return [_ordered_like(item, reference[index] if index < len(reference) else MISSING)
                for index, item in enumerate(value)]
    return value


def render_path(path: tuple[str, ...]) -> str:
    text = ""
    for part in path:
        text += part if part.startswith("[") or not text else f".{part}"
    return text or "<root>"


def _shown(value: Any) -> Any:
    return "<absent>" if value is MISSING else value


def _group(path: tuple[str, ...]) -> str:
    if path[:1] == ("net_settings",):
        return "netclasses"
    if path[:2] == ("board", "design_settings"):
        return "presets" if path[2:3] and path[2] in _PRESET_KEYS else "design_rules"
    return "other"


def _grouped_changes(changes: list[tuple[tuple[str, ...], Any, Any]]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {name: [] for name in _GROUPS}
    for path, before, after in changes[:DIFF_LIMIT]:
        entry: dict[str, Any] = {"path": render_path(path)}
        if before is not MISSING:
            entry["before"] = before
        if after is not MISSING:
            entry["after"] = after
        groups[_group(path)].append(entry)
    return {"change_count": len(changes), "truncated": len(changes) > DIFF_LIMIT,
            "changes": {name: rows for name, rows in groups.items() if rows}}


def _base_sidecar(root: Path, manifest: dict[str, Any], active: Path, suffix: str
                  ) -> tuple[Path | None, str]:
    """The base copy for ``suffix`` and how it was established."""
    entry_rel = (manifest.get("entry_board") or {}).get("path")
    if entry_rel:
        entry = (root / str(entry_rel)).with_suffix(suffix)
        if entry.is_file():
            return entry, "entry"
    bound = next((item for item in (manifest.get("design_rules") or {}).get("files", [])
                  if item.get("suffix") == suffix), None)
    if bound is None:
        return None, "absent"
    target = active.with_suffix(suffix)
    if target.is_file() and sha256_ref(target.read_bytes()) == bound.get("sha256"):
        return target, "bound_active"
    return None, "unavailable"


def plan_project_rules(root: Path, manifest: dict[str, Any], candidate: Path, active: Path
                       ) -> dict[str, Any]:
    """Compute the merged active sidecars; ``report`` is public, ``writes`` is internal."""
    report: dict[str, Any] = {"baseline": {}, "kicad_pro": None, "kicad_dru": None,
                              "changed_any": False, "conflicts": []}
    writes: list[dict[str, Any]] = []
    conflict_details: list[dict[str, Any]] = []

    # .kicad_pro: path-level three-way merge.
    source, target = candidate.with_suffix(".kicad_pro"), active.with_suffix(".kicad_pro")
    if source.is_file():
        base_path, how = _base_sidecar(root, manifest, active, ".kicad_pro")
        report["baseline"][".kicad_pro"] = how
        theirs = project_rules_document(source)
        ours_raw = target.read_bytes() if target.is_file() else None
        ours = project_rules_document(target) if ours_raw is not None else MISSING
        if theirs is None or (ours_raw is not None and ours is None):
            raise ValueError("candidate or active .kicad_pro is not a JSON object")
        if how == "unavailable":
            base: Any = None
            conflicts = [{"path": "<root>", "base": "<unavailable>",
                          "active": "<changed since binding>", "candidate": "<changed>"}]
            merged = ours
        else:
            base = MISSING if base_path is None else project_rules_document(base_path)
            if base is None:
                raise ValueError(f"workspace base project file is not a JSON object: {base_path}")
            conflicts = []
            merged = _merge(base, ours, theirs, (), conflicts)
        candidate_changes: list[Any] = []
        _diff(base if base is not None else MISSING, theirs, (), candidate_changes)
        changes: list[Any] = []
        if not conflicts:
            _diff(ours, merged, (), changes)
        section = _grouped_changes(changes)
        section["candidate_change_count"] = len(candidate_changes)
        section["conflicts"] = conflicts[:DIFF_LIMIT]
        section["conflict_count"] = len(conflicts)
        report["kicad_pro"] = section
        conflict_details.extend(conflicts)
        if changes and not conflicts:
            document = dict(merged)
            # Re-instate the volatile self-reference the comparison ignored, and keep the
            # active file's key order so the written diff is only the merged values.
            if ours is not MISSING:
                original = json.loads(ours_raw.decode("utf-8"))
                meta = original.get("meta") or {}
                if isinstance(document.get("meta"), dict) and "filename" in meta:
                    document["meta"] = {**document["meta"], "filename": meta["filename"]}
                document = _ordered_like(document, original)
            else:
                document.setdefault("meta", {})["filename"] = target.name
            writes.append({"suffix": ".kicad_pro", "target": target,
                           "content": (json.dumps(document, indent=2) + "\n").encode("utf-8"),
                           "expected_sha256": sha256_ref(ours_raw) if ours_raw else None,
                           "paths": [render_path(path) for path, _, _ in changes],
                           # (path, before, after) per written path, for the publication ledger.
                           "changes": changes})

    # .kicad_dru: whole-file value through the same base/ours/theirs check.
    source, target = candidate.with_suffix(".kicad_dru"), active.with_suffix(".kicad_dru")
    if source.is_file():
        base_path, how = _base_sidecar(root, manifest, active, ".kicad_dru")
        report["baseline"][".kicad_dru"] = how
        theirs_text = source.read_text(encoding="utf-8")
        ours_raw = target.read_bytes() if target.is_file() else None
        ours_text = ours_raw.decode("utf-8") if ours_raw is not None else MISSING
        base_text: Any = (MISSING if base_path is None else base_path.read_text(encoding="utf-8"))
        candidate_changed = theirs_text != base_text
        active_changed = how == "unavailable" or ours_text != base_text
        conflict = (candidate_changed and active_changed and ours_text != theirs_text)
        to_write = candidate_changed and not conflict and ours_text != theirs_text
        report["kicad_dru"] = {
            "changed": to_write, "active_exists": ours_raw is not None,
            "candidate_changed": candidate_changed, "active_changed": active_changed,
            "conflict": conflict,
            "local_clearance_rules": sorted(set(re.findall(
                r'\(rule\s+"(' + LOCAL_RULE_PREFIX + r'[^"]*)"', theirs_text))),
        }
        if conflict:
            conflict_details.append({"path": "kicad_dru", "base": "<file>",
                                     "active": "<changed>", "candidate": "<changed>"})
        if to_write:
            writes.append({"suffix": ".kicad_dru", "target": target,
                           "content": theirs_text.encode("utf-8"),
                           "expected_sha256": sha256_ref(ours_raw) if ours_raw else None,
                           "paths": ["kicad_dru"]})

    report["conflicts"] = [item["path"] for item in conflict_details][:DIFF_LIMIT]
    report["conflict_count"] = len(conflict_details)
    report["changed_any"] = bool(writes)
    return {"report": report, "writes": writes, "conflict_details": conflict_details}


def write_project_rules(writes: list[dict[str, Any]], backup_dir: Path) -> list[dict[str, Any]]:
    """Apply planned sidecar writes with backups; returns the written records (for rollback)."""
    written: list[dict[str, Any]] = []
    try:
        for item in writes:
            target: Path = item["target"]
            current = sha256_ref(target.read_bytes()) if target.is_file() else None
            if current != item["expected_sha256"]:
                raise ProjectRulesConflictError(
                    [f"{item['suffix']}:changed_during_publication"])
            backup = None
            if target.is_file():
                backup = backup_dir / f"{target.name}.before-{uuid.uuid4()}"
                shutil.copy2(target, backup)
            record = {"suffix": item["suffix"], "path": str(target), "before_sha256": current,
                      "backup": str(backup) if backup else None, "paths": item["paths"]}
            write_bytes_atomic(target, item["content"])
            record["after_sha256"] = sha256_ref(item["content"])
            written.append(record)
    except Exception:
        restore_project_rules(written)
        raise
    return written


def restore_project_rules(written: list[dict[str, Any]]) -> None:
    for record in reversed(written):
        target = Path(record["path"])
        if record.get("backup"):
            shutil.copy2(record["backup"], target)
        else:
            target.unlink(missing_ok=True)
