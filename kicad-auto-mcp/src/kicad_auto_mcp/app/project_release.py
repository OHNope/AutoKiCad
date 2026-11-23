"""Export a committed KiCad project into a checkout of its public repository.

What gets published is what someone else needs to open, review and build the board: the
project's KiCad files, the libraries and 3D models they reference through ``${KIPRJMOD}``,
the public datasheets ``export_project_sources`` put in ``sources/``, and root README and
LICENSE files.  Everything else the project tracks (prompts, run notes, generation reports,
kicad-auto side files, hand-added sources) stays out and is listed in ``excluded``; the
caller names extra paths in ``include`` and withholds selected ones with ``exclude``.  Content comes from ``HEAD``, never the working
tree, so the project's Git history never leaves it: the target gets one new tree to commit.
Every KiCad file is written in the KiCad 10.0 format (``release_kicad10``, temporary).

The target checkout keeps its own plumbing -- every dot path (``.git``, ``.github/``,
``.gitignore``) and, when the project has none, its root LICENSE/COPYING files.  Every other
file in it is replaced by the export or deleted.

``stealth`` also removes what marks the files as kicad-auto output: the hidden
``kicad_auto_*`` symbol and footprint properties, the ``kicad_auto`` key of the
``.kicad_pro``, kicad-auto generator names, and kicad-auto rule names and records in the
``.kicad_dru``.  It then refuses to apply while any mention of kicad-auto is left anywhere
in the resulting tree, preserved files included.  Stealth files cannot be fed back into
kicad-auto; the local project stays the only source.
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
from pathlib import Path
from typing import Any

from ..core.drc_custom_rules import form_end
from ..core.errors import KicadAutoError
from ..core.fileio import is_within, write_bytes_atomic
from ..core.git import git, git_output
from ..core.project_sources import load_export_manifest
from .release_kicad10 import GENERATOR_VERSION, downgrade

SCHEMA_VERSION = "project_release_export.v1"
MODES = ("plain", "stealth")
TRACE = re.compile(rb"kicad[-_]auto|autokicad", re.IGNORECASE)

_KIPRJMOD = re.compile(r"\$\{KIPRJMOD\}/([^\"\s)|]+)")
_SHEETFILE = re.compile(r'\(property "Sheetfile" "([^"]+)"')
_ROOT_LICENSE = re.compile(r"(LICEN[CS]E|COPYING)([.-].*)?", re.IGNORECASE)
_ROOT_DOC = re.compile(r"(README|LICEN[CS]E|COPYING)([.-].*)?", re.IGNORECASE)
_KICAD_TEXT = (".kicad_pro", ".kicad_sch", ".kicad_pcb", ".kicad_sym", ".kicad_mod",
               ".kicad_dru", "sym-lib-table", "fp-lib-table")
_GENERATOR = re.compile(r'\(generator "(?:kicad-auto-mcp|kicad_auto_mcp)"\)')
_GENERATOR_VERSION = re.compile(r'\(generator_version "[^"]*"\)')
_KICAD_GENERATOR = {".kicad_sch": "eeschema", ".kicad_sym": "kicad_symbol_editor",
                    ".kicad_pcb": "pcbnew", ".kicad_mod": "pcbnew"}
_PROPERTY = '(property "kicad_auto_'
_DRU_RECORD = re.compile(r"^[ \t]*#[^\n]*kicad[-_]auto[^\n]*\n?", re.IGNORECASE | re.MULTILINE)


def _tracked(root: Path) -> dict[str, str]:
    """Paths under ``root`` committed at HEAD, relative to ``root``, mapped to their Git mode."""
    if git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}").returncode:
        raise KicadAutoError("invalid_request", "the project has no commit to export",
                             project_root=str(root))
    listing = git_output(root, "ls-tree", "-r", "-z", "HEAD", "--", ".")
    tracked: dict[str, str] = {}
    for entry in filter(None, listing.split("\0")):
        meta, path = entry.split("\t", 1)
        tracked[path] = meta.split(" ", 1)[0]
    return tracked


def _blob(root: Path, path: str) -> bytes:
    shown = git(root, "show", f"HEAD:./{path}", text=False)
    if shown.returncode:
        raise KicadAutoError("provider_failed", f"git show HEAD:{path} failed",
                             stderr=shown.stderr.decode(errors="replace").strip())
    return shown.stdout


def _tracked_under(tracked: dict[str, str], ref: str) -> list[str]:
    ref = ref.rstrip("/")
    return [path for path in tracked if path == ref or path.startswith(ref + "/")]


def _matching(tracked: dict[str, str], pattern: str, label: str) -> list[str]:
    found = [path for path in tracked if fnmatch.fnmatchcase(path, pattern)] \
        or _tracked_under(tracked, pattern)
    if not found:
        raise KicadAutoError("invalid_request", f"{label} {pattern!r} matches no committed file",
                             **{label: pattern})
    return found


def _select(root: Path, tracked: dict[str, str], include: list[str], exclude: list[str],
            blobs: dict[str, bytes]) -> set[str]:
    projects = [path for path in tracked if "/" not in path and path.endswith(".kicad_pro")]
    if len(projects) != 1:
        raise KicadAutoError("invalid_request", "the project root must hold exactly one "
                             "committed .kicad_pro", found=sorted(projects))
    stem = projects[0][:-len(".kicad_pro")]
    picked = {projects[0]} | {name for name in (f"{stem}.kicad_pcb", f"{stem}.kicad_dru",
                                                 "sym-lib-table", "fp-lib-table")
                              if name in tracked}
    picked |= {path for path in tracked if "/" not in path and _ROOT_DOC.fullmatch(path)}
    picked |= {entry["path"] for entry in load_export_manifest(root).values()
               if isinstance(entry, dict) and entry.get("path") in tracked}

    sheets = [f"{stem}.kicad_sch"] if f"{stem}.kicad_sch" in tracked else []
    missing: list[str] = []
    while sheets:
        sheet = sheets.pop()
        if sheet in picked:
            continue
        if sheet not in tracked:
            missing.append(sheet)
            continue
        picked.add(sheet)
        text = blobs.setdefault(sheet, _blob(root, sheet)).decode("utf-8")
        sheets += [posixpath.normpath(posixpath.join(posixpath.dirname(sheet), name))
                   for name in _SHEETFILE.findall(text)]

    scanned: set[str] = set()
    while pending := sorted(path for path in picked - scanned if path.endswith(_KICAD_TEXT)):
        for path in pending:
            scanned.add(path)
            text = blobs.setdefault(path, _blob(root, path)).decode("utf-8")
            for ref in _KIPRJMOD.findall(text):
                found = _tracked_under(tracked, posixpath.normpath(ref))
                if not found:
                    missing.append(f"${{KIPRJMOD}}/{ref} (from {path})")
                picked.update(found)
    if missing:
        raise KicadAutoError("invalid_request", "the project references files that are not "
                             "committed", missing=sorted(set(missing)))

    for pattern in include:
        picked.update(_matching(tracked, pattern, "include"))
    for pattern in exclude:
        picked.difference_update(_matching(tracked, pattern, "exclude"))

    dotted = sorted(path for path in picked if _dotted(path))
    if dotted:
        raise KicadAutoError("invalid_request", "dot paths belong to the target repository",
                             paths=dotted)
    links = sorted(path for path in picked if tracked[path] == "120000")
    if links:
        raise KicadAutoError("invalid_request", "symlinks cannot be published", paths=links)
    return picked


def _dotted(path: str) -> bool:
    return any(part.startswith(".") for part in path.split("/"))


def _strip_forms(text: str, head: str) -> tuple[str, int]:
    """Remove every form starting with ``head``, with its line when it stands alone."""
    parts, cursor, count = [], 0, 0
    while (start := text.find(head, cursor)) >= 0:
        end = form_end(text, start)
        line = text.rfind("\n", 0, start) + 1
        if not text[line:start].strip() and text.startswith("\n", end):
            start, end = line, end + 1
        parts.append(text[cursor:start])
        cursor, count = end, count + 1
    parts.append(text[cursor:])
    return "".join(parts), count


def _scrub(path: str, data: bytes, version: str) -> tuple[bytes, dict[str, int]]:
    """``data`` without kicad-auto markers, and what was removed."""
    if not path.endswith(_KICAD_TEXT):
        return data, {}
    text = data.decode("utf-8")
    removed: dict[str, int] = {}
    if path.endswith(".kicad_pro"):
        document = json.loads(text)
        if document.pop("kicad_auto", None) is not None:
            removed["project_key"] = 1
            text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    elif path.endswith(".kicad_dru"):
        text, records = _DRU_RECORD.subn("", text)
        renamed = text.count("kicad_auto_")
        text = text.replace("kicad_auto_", "")
        removed.update({"rule_records": records, "rule_names": renamed})
    else:
        text, removed["properties"] = _strip_forms(text, _PROPERTY)
        generator = _KICAD_GENERATOR.get(posixpath.splitext(path)[1])
        if generator:
            text, renamed = _GENERATOR.subn(f'(generator "{generator}")', text, count=1)
            if renamed:
                text = _GENERATOR_VERSION.sub(f'(generator_version "{version}")', text, count=1)
                removed["generator"] = 1
    removed = {key: value for key, value in removed.items() if value}
    return text.encode("utf-8"), removed


def _target(target_repo: str, project: Path) -> Path:
    target = Path(target_repo).expanduser().resolve()
    if not target.is_dir():
        raise KicadAutoError("invalid_request", "target_repo must be an existing directory",
                             target_repo=str(target))
    top = git(target, "rev-parse", "--show-toplevel")
    if top.returncode or Path(top.stdout.strip()).resolve() != target:
        raise KicadAutoError("invalid_request", "target_repo must be the root of a Git "
                             "checkout", target_repo=str(target))
    if is_within(target, project) or is_within(project, target):
        raise KicadAutoError("invalid_request", "target_repo must lie outside the project",
                             target_repo=str(target))
    dirty = git_output(target, "status", "--porcelain")
    if dirty:
        raise KicadAutoError("release_target_dirty", "target_repo has uncommitted changes; "
                             "commit or discard them first", status=dirty.splitlines()[:20])
    return target


def _target_files(target: Path) -> dict[str, Path]:
    return {path.relative_to(target).as_posix(): path for path in target.rglob("*")
            if path.is_file() and not path.relative_to(target).parts[0] == ".git"}


def export_project_release(project_root: str, target_repo: str, mode: str = "plain",
                           include: list[str] | None = None, exclude: list[str] | None = None,
                           dry_run: bool = True) -> dict[str, Any]:
    """Plan, and unless ``dry_run`` apply, the export of ``project_root`` into ``target_repo``."""
    if mode not in MODES:
        raise KicadAutoError("invalid_request", f"mode must be one of {', '.join(MODES)}",
                             mode=mode)
    project = Path(project_root).expanduser().resolve()
    target = _target(target_repo, project)
    tracked = _tracked(project)
    blobs: dict[str, bytes] = {}
    picked = _select(project, tracked, list(include or []), list(exclude or []), blobs)

    dirty = git_output(project, "status", "--porcelain", "--untracked-files=no", "--",
                       *sorted(picked))
    if dirty:
        raise KicadAutoError("release_source_dirty", "published files differ from HEAD; "
                             "commit them first", status=dirty.splitlines()[:20])

    exported: dict[str, bytes] = {}
    scrubbed: dict[str, dict[str, int]] = {}
    for path in sorted(picked):
        data = downgrade(path, blobs.get(path) or _blob(project, path))
        if mode == "stealth":
            data, removed = _scrub(path, data, GENERATOR_VERSION)
            if removed:
                scrubbed[path] = removed
        exported[path] = data

    existing = _target_files(target)
    kept = {path for path in existing if _dotted(path)
            or ("/" not in path and _ROOT_LICENSE.fullmatch(path) and path not in exported)}
    create = sorted(path for path in exported if path not in existing)
    replace = sorted(path for path in exported
                     if path in existing and existing[path].read_bytes() != exported[path])
    delete = sorted(set(existing) - set(exported) - kept)

    traces: list[dict[str, Any]] = []
    if mode == "stealth":
        tree = {**{path: existing[path].read_bytes() for path in kept}, **exported}
        for path, data in sorted(tree.items()):
            hits = len(TRACE.findall(data)) + len(TRACE.findall(path.encode()))
            if hits:
                traces.append({"path": path, "matches": hits})

    if not dry_run:
        if traces:
            raise KicadAutoError("release_trace_remaining", "kicad-auto is still mentioned in "
                                 "the stealth tree", traces=traces)
        for path in create + replace:
            write_bytes_atomic(target / path, exported[path])
        for path in delete:
            existing[path].unlink()
        for directory in sorted({(target / path).parent for path in delete},
                                key=lambda item: len(item.parts), reverse=True):
            while directory != target and directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
                directory = directory.parent

    return {"schema_version": SCHEMA_VERSION, "mode": mode,
            "project_root": str(project), "target_repo": str(target),
            "source_commit": git_output(project, "rev-parse", "HEAD"),
            "files": sorted(exported), "excluded": sorted(set(tracked) - picked),
            "kept": sorted(kept), "scrubbed": scrubbed,
            "changes": {"create": create, "replace": replace, "delete": delete,
                        "unchanged": len(exported) - len(create) - len(replace)},
            "traces": traces}
