"""Short, model-facing references for immutable file snapshots.

The full ``sha256:`` digest remains the backend's authoritative freshness value.  A snapshot
reference is only a compact handle that can be copied into a subsequent tool call; the freshness
guards accept either the full digest or this handle.
"""

from __future__ import annotations

import re

from .hash_utils import digest_hex, require_digest


SNAPSHOT_REF_PREFIX = "snapshot:"
SNAPSHOT_REF_LENGTH = 20
_SNAPSHOT_REF_RE = re.compile(r"^snapshot:([0-9a-f]{16,64})$")


def normalize_snapshot_guard(value: str) -> str:
    """Validate a full ``sha256:`` digest or a short ``snapshot:`` guard."""
    if isinstance(value, str) and value.startswith(SNAPSHOT_REF_PREFIX):
        if not _SNAPSHOT_REF_RE.fullmatch(value):
            raise ValueError(
                "snapshot reference must be snapshot:<16-64 lowercase hex characters>"
            )
        return value
    return require_digest(value, field="snapshot guard")


def make_snapshot_ref(value: str) -> str:
    """Return a stable short reference while retaining the full digest in backend artifacts."""
    return f"{SNAPSHOT_REF_PREFIX}{digest_hex(value)[:SNAPSHOT_REF_LENGTH]}"


def snapshot_matches(actual_sha256: str, expected: str) -> bool:
    """Compare a full actual digest with either a full or short expected guard."""
    actual = digest_hex(actual_sha256)
    guard = normalize_snapshot_guard(expected)
    if guard.startswith(SNAPSHOT_REF_PREFIX):
        return actual.startswith(guard.removeprefix(SNAPSHOT_REF_PREFIX))
    return actual_sha256 == guard


__all__ = [
    "SNAPSHOT_REF_LENGTH",
    "SNAPSHOT_REF_PREFIX",
    "make_snapshot_ref",
    "normalize_snapshot_guard",
    "snapshot_matches",
]
