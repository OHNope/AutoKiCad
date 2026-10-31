"""File primitives shared by the server and the skill scripts.

* Crash-safe replacement for every manifest, artifact and design-file writer: a reader sees either
  the previous complete bytes or the new complete bytes, never a torn write.  The data goes to a
  temporary file in the same directory, is fsynced, and is swapped in with ``os.replace``.
* Reading a JSON document that must be an object, a KiCad ``.kicad_pro`` among them.
* Path containment, the check behind every "artifact must stay inside the workspace" rule.

Standard library only, so skill scripts can import it without the server's dependencies.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def write_bytes_atomic(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_text_atomic(path: Path, text: str) -> None:
    write_bytes_atomic(path, text.encode("utf-8"))


def json_text(value: Any) -> str:
    """The repository's on-disk JSON form: sorted keys, 2-space indent, UTF-8, trailing newline."""
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def write_json_atomic(path: Path, value: Any) -> None:
    write_text_atomic(path, json_text(value))


def read_json_object(path: Path) -> dict[str, Any]:
    with Path(path).open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected JSON object")
    return value


def load_project_document(project: Path) -> dict[str, Any]:
    """Parse a ``.kicad_pro``, failing closed with the file named when it cannot be used."""
    try:
        document = json.loads(Path(project).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"unreadable KiCad project {project}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"KiCad project {project} is not a JSON object")
    return document


def project_rules_document(path: Path) -> dict[str, Any] | None:
    """A ``.kicad_pro`` minus its self-referencing ``meta.filename``, for content comparison."""
    try:
        document = load_project_document(path)
    except ValueError:
        return None
    meta = document.get("meta")
    if isinstance(meta, dict):
        document["meta"] = {key: value for key, value in meta.items() if key != "filename"}
    return document


def is_within(path: Path, root: Path) -> bool:
    """True when ``path`` resolves to ``root`` or somewhere beneath it (symlinks followed)."""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def resolve_within(root: Path, value: str | Path, label: str) -> Path:
    """Resolve ``value`` -- absolute, or relative to ``root`` -- and require it inside ``root``."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(root) / path
    path = path.resolve()
    if not is_within(path, root):
        raise ValueError(f"{label} must be inside project root")
    return path


__all__ = ["is_within", "load_project_document", "project_rules_document", "resolve_within", "json_text",
           "read_json_object", "write_bytes_atomic", "write_json_atomic", "write_text_atomic"]
