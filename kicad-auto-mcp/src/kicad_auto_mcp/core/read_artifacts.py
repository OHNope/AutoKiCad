"""Complete read evidence persisted beside the project, so responses can stay compact."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from .fileio import write_bytes_atomic
from .hash_utils import canonical_json_bytes, digest_hex, sha256_ref


def persist_read_artifact(kind: str, payload: dict[str, Any],
                           project_path: str | None = None) -> dict[str, str]:
    """Persist complete read evidence while keeping normal MCP responses compact."""
    encoded = canonical_json_bytes(payload)
    digest = sha256_ref(encoded)
    name = digest_hex(digest)[:20]
    if project_path:
        project = Path(project_path).expanduser().resolve()
        # A not-yet-written schematic or project file still names a file: its artifacts belong
        # beside it, never in a directory created at the file's own path.
        if project.is_file() or (project.suffix and not project.is_dir()):
            project = project.parent
        root = project / ".kicad-auto" / "read-artifacts"
    else:
        root = Path(tempfile.gettempdir()) / "kicad-auto" / "read-artifacts"
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{kind}-{name}.json"
    if not target.exists():
        write_bytes_atomic(target, encoded + b"\n")
    return {"artifact_id": f"{kind}:{name}", "response_hash": digest,
            "artifact_path": str(target)}


#: The response profiles of an API whose complete result is artifact-sized.
LARGE_RESPONSE_PROFILES = frozenset({"compact", "summary", "full"})


def validate_large_response_options(
    response_profile: str, artifact_backed: bool, max_failure_items: int = 5,
) -> None:
    """Validate the shared contract for APIs whose complete result is artifact-sized."""
    if response_profile not in LARGE_RESPONSE_PROFILES:
        raise ValueError("response_profile must be compact, summary or full")
    if not isinstance(artifact_backed, bool):
        raise ValueError("artifact_backed must be a boolean")
    if (isinstance(max_failure_items, bool) or not isinstance(max_failure_items, int)
            or not 0 <= max_failure_items <= 20):
        raise ValueError("max_failure_items must be an integer between 0 and 20")
