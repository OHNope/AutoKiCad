"""Demo recording: one frame of project files after every tool call that changed them.

A project records once ``start_recording`` has written ``.kicad-auto/demo-recording/``.  Every
registered tool is wrapped by ``record_frames``: when a call returns, the projects it touched (its
path arguments and the roots ``note_write_roots`` reported) are looked up, and in each recording
project the tracked files are compared by content against the last frame.  A changed file is
copied into a new frame; a dry run, a plan or a refused apply changes nothing and records nothing.

Tracked files: the project's ``.kicad_pro`` and ``.kicad_pcb``, the root schematic with every
sub-sheet it reaches, and the ``candidate.kicad_pcb`` / ``candidate.kicad_pro`` of every PCB
generation workspace seen.  Recording only copies files; rendering is done afterwards.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import fcntl
import functools
import inspect
import json
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from .schematic_files import referenced_sheet_names, sheet_file
from .errors import KicadAutoError
from .fileio import read_json_object, write_json_atomic
from .hash_utils import file_sha256

RECORDING_DIR = Path(".kicad-auto") / "demo-recording"
RECORDING_SCHEMA = "kicad_auto_demo_recording.v1"
FRAME_SCHEMA = "kicad_auto_demo_frame.v1"
_WORKSPACE_FILES = ("candidate.kicad_pcb", "candidate.kicad_pro")
_ROOTS: contextvars.ContextVar[list[Path] | None] = contextvars.ContextVar(
    "kicad_auto_demo_recording_roots", default=None)
F = TypeVar("F", bound=Callable[..., Any])


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _home(root: Path) -> Path:
    return root / RECORDING_DIR


def _project_file(project: Path) -> Path:
    project = Path(project).expanduser().resolve()
    # A new project's run starts from inputs only: the named .kicad_pro may not exist yet, and its
    # first frame is the call that creates the project.
    if project.suffix == ".kicad_pro" and project.parent.is_dir():
        return project
    found = sorted(project.glob("*.kicad_pro")) if project.is_dir() else []
    if len(found) != 1:
        raise KicadAutoError("demo_recording_project_ambiguous",
                             "name the project's .kicad_pro file", project=str(project),
                             found=[path.name for path in found])
    return found[0]


def _sheets(root_sheet: Path) -> list[Path]:
    """The root schematic and every sub-sheet it reaches, each once."""
    seen: list[Path] = []
    pending = [root_sheet.resolve()]
    while pending:
        path = pending.pop()
        if path in seen or not path.is_file():
            continue
        seen.append(path)
        pending.extend(sheet_file(path.parent, name, root_sheet.parent)
                       for name in referenced_sheet_names(path.read_bytes()))
    return seen


def _key(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return f"external/{path.parent.name}/{path.name}"


def _tracked(root: Path, stem: str, workspaces: list[Path]) -> dict[str, Path]:
    files = [root / f"{stem}.kicad_pro", root / f"{stem}.kicad_pcb",
             *_sheets(root / f"{stem}.kicad_sch"),
             *(workspace / name for workspace in workspaces for name in _WORKSPACE_FILES)]
    return {_key(root, path): path for path in files if path.is_file()}


def _workspaces(root: Path, state: dict[str, Any], touched: list[Path]) -> list[Path]:
    found = {Path(path) for path in state.get("workspaces", [])}
    found.update(path.parent for path in (root / ".kicad-auto").glob("*/*/workspace.json"))
    found.update(path for path in touched if (path / "workspace.json").is_file())
    return sorted(path for path in found if path.is_dir())


@contextmanager
def _locked(home: Path) -> Iterator[None]:
    with (home / "lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _capture(root: Path, tool: str, touched: list[Path]) -> str | None:
    home = _home(root)
    with _locked(home):
        recording = read_json_object(home / "recording.json")
        if recording.get("status") != "recording":
            return None
        state = read_json_object(home / "state.json")
        workspaces = _workspaces(root, state, touched)
        previous: dict[str, dict[str, Any]] = state.get("files", {})
        current: dict[str, dict[str, Any]] = {}
        changed: dict[str, Path] = {}
        for key, path in _tracked(root, recording["project"], workspaces).items():
            stat = path.stat()
            entry = previous.get(key)
            if entry and entry["size"] == stat.st_size and entry["mtime_ns"] == stat.st_mtime_ns:
                current[key] = entry
                continue
            digest = file_sha256(path)
            if entry and entry["sha256"] == digest:
                current[key] = {**entry, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
                continue
            current[key] = {"sha256": digest, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
            changed[key] = path
        name = None
        if changed:
            number = int(state.get("frames", 0))
            name = f"{number:04d}-{tool}"
            staging = home / "frames" / f".tmp-{uuid.uuid4().hex}"
            for key, path in changed.items():
                target = staging / key
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                current[key]["frame"] = name
            write_json_atomic(staging / "frame.json", {
                "schema_version": FRAME_SCHEMA, "frame": number, "name": name, "tool": tool,
                "recorded_at": _now(), "changed": sorted(changed),
                "files": {key: {"sha256": entry["sha256"], "frame": entry["frame"]}
                          for key, entry in sorted(current.items())},
            })
            os.rename(staging, home / "frames" / name)
            state["frames"] = number + 1
        state["files"] = current
        state["workspaces"] = [str(path) for path in workspaces]
        write_json_atomic(home / "state.json", state)
        return name


def _recording_root(path: Path) -> Path | None:
    for directory in (path, *path.parents):
        marker = directory / RECORDING_DIR / "recording.json"
        if marker.is_file():
            return directory
    return None


def capture(tool: str, paths: list[Path]) -> list[str]:
    """Record a frame in every recording project ``paths`` reach whose tracked files changed."""
    resolved = [Path(path).expanduser().resolve() for path in paths]
    roots = {root for root in map(_recording_root, resolved) if root is not None}
    return [name for root in sorted(roots)
            if (name := _capture(root, tool, resolved)) is not None]


def note_write_roots(*roots: Path) -> None:
    """Report the roots a write touched, for calls whose arguments name no project path."""
    active = _ROOTS.get()
    if active is not None:
        active.extend(Path(root) for root in roots)


def _argument_paths(arguments: dict[str, Any]) -> list[Path]:
    return [Path(value) for value in arguments.values()
            if isinstance(value, (str, Path)) and os.sep in str(value)]


def record_frames(fn: F) -> F:
    """Wrap a tool so a returned call records its frame in any recording project it touched."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        roots: list[Path] = []
        token = _ROOTS.set(roots)
        try:
            result = fn(*args, **kwargs)
        finally:
            _ROOTS.reset(token)
        paths = [*roots, *_argument_paths(signature.bind_partial(*args, **kwargs).arguments)]
        try:
            capture(fn.__name__, paths)
        except OSError as exc:
            # The write already committed; a lost frame must not turn it into an error.  It is
            # logged where the renderer reports it instead.
            for root in {root for root in map(_recording_root, paths) if root is not None}:
                with (_home(root) / "errors.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"tool": fn.__name__, "at": _now(),
                                          "error": repr(exc)}) + "\n")
        return result

    return wrapped  # type: ignore[return-value]


def start_recording(project: Path) -> dict[str, Any]:
    """Start recording a project and capture its current state as frame ``0000-start``.

    A project that does not exist yet has nothing to capture; its first frame is the first call
    that writes a tracked file."""
    project_file = _project_file(project)
    root = project_file.parent
    home = _home(root)
    if home.exists():
        raise KicadAutoError("demo_recording_exists",
                             "the project already has a recording; render or remove it first",
                             recording=str(home))
    (home / "frames").mkdir(parents=True)
    write_json_atomic(home / "recording.json", {
        "schema_version": RECORDING_SCHEMA, "project": project_file.stem,
        "status": "recording", "started_at": _now()})
    write_json_atomic(home / "state.json", {"frames": 0, "files": {}, "workspaces": []})
    _capture(root, "start", [])
    return recording_status(project_file)


def stop_recording(project: Path) -> dict[str, Any]:
    root = _project_file(project).parent
    home = _home(root)
    with _locked(home):
        recording = read_json_object(home / "recording.json")
        write_json_atomic(home / "recording.json",
                          {**recording, "status": "stopped", "stopped_at": _now()})
    return recording_status(root)


def recording_status(project: Path) -> dict[str, Any]:
    project_file = _project_file(project)
    root = project_file.parent
    home = _home(root)
    if not (home / "recording.json").is_file():
        raise KicadAutoError("demo_recording_missing", "the project has no recording",
                             project=str(root))
    errors = home / "errors.jsonl"
    return {**read_json_object(home / "recording.json"), "recording_dir": str(home),
            "frames": len(list_frames(project_file)),
            "capture_errors": len(errors.read_text().splitlines()) if errors.is_file() else 0}


def list_frames(project: Path) -> list[dict[str, Any]]:
    """Every frame's ``frame.json``, in order, each with its directory as ``path``."""
    root = _project_file(project).parent
    frames = sorted(path for path in (_home(root) / "frames").iterdir()
                    if path.is_dir() and not path.name.startswith("."))
    return [{**read_json_object(path / "frame.json"), "path": str(path)} for path in frames]


def frame_files(frame: dict[str, Any]) -> dict[str, Path]:
    """The copy of every tracked file as it stood at ``frame``, keyed by project-relative path."""
    frames_dir = Path(frame["path"]).parent
    return {key: frames_dir / entry["frame"] / key for key, entry in frame["files"].items()}


__all__ = ["RECORDING_DIR", "capture", "note_write_roots", "record_frames", "start_recording",
           "stop_recording", "recording_status", "list_frames", "frame_files"]
