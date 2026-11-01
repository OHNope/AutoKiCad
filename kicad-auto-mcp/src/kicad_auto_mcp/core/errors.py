"""Typed errors: a stable code from one closed registry, a message for people, a structured reason.

The code is the contract.  Nothing reads the message to decide anything: transports map the code
and the reason to their own representation, and the application layer, which knows the project
state, attaches the recovery action.
"""

from __future__ import annotations

from typing import Any, Literal

ErrorCategory = Literal["input", "stale", "conflict", "gate", "provider", "internal"]

#: Every error code the package raises, with its category.  A code not listed here is a bug.
ERROR_CODES: dict[str, ErrorCategory] = {
    # input
    "invalid_tool_input": "input",
    "invalid_request": "input",
    "invalid_batch_item": "input",
    "target_outside_project": "input",
    "plan_not_found": "input",
    # stale
    "artifact_format_outdated": "stale",
    "plan_stale": "stale",
    "stale_snapshot": "stale",
    # conflict
    "writer_busy": "conflict",
    "workspace_recovery_required": "conflict",
    # gate
    "plan_not_applicable": "gate",
    "validation_rejected": "gate",
    "validation_unavailable": "gate",
    "operation_canceled": "gate",
    "operation_timeout": "gate",
    # provider
    "provider_unavailable": "provider",
    "provider_rejected": "provider",
    # internal
    "commit_failed": "internal",
    "internal_error": "internal",
}


class KicadAutoError(Exception):
    """An error with a registered ``code`` and a structured ``reason``."""

    def __init__(self, code: str, message: str, **reason: Any) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unregistered error code {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason

    @property
    def category(self) -> ErrorCategory:
        return ERROR_CODES[self.code]
