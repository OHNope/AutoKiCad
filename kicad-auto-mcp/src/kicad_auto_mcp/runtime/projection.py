"""Fixed projections of the shared envelopes onto the wire; no acceptance is recomputed here."""

from __future__ import annotations

from typing import Any

from ..app.recovery import recovery_for
from ..core.errors import KicadAutoError


def error_envelope(exc: KicadAutoError) -> dict[str, Any]:
    """The one error shape every tool, the dispatch gate and the CLI return."""
    envelope: dict[str, Any] = {"success": False, "error_code": exc.code, "message": exc.message}
    if exc.reason:
        envelope["reason"] = exc.reason
    recovery = recovery_for(exc)
    if recovery is not None:
        envelope["recovery_action"] = recovery.model_dump(exclude_defaults=True)
    return envelope
