"""Uniform float rounding applied to every MCP tool response.

Binary floating point turns exact millimetre arithmetic into values like ``159.07500000000002``
and ``110.22500000000001``.  Each one spends roughly ten extra characters of an agent's context on
digits that are below any useful model-facing precision, and geometry responses are mostly
coordinates, so the waste is proportional to the most-read part of the surface.  This is a
transport-only presentation rule: persisted artifacts and hash inputs retain their exact values.

Individual producers already round their own output; doing it here instead makes the guarantee
uniform, including for values that pass through untouched from :mod:`.sexpr_lite` parsing.
"""

from __future__ import annotations

import functools
import math
from typing import Any, Callable, TypeVar


#: Four decimal places are finer than ordinary PCB fabrication tolerances while keeping model
#: responses compact.  This does not alter the persisted board, artifacts, or their hashes.
DEFAULT_DECIMALS = 4

F = TypeVar("F", bound=Callable[..., Any])


def round_floats(value: Any, decimals: int = DEFAULT_DECIMALS) -> Any:
    """Return ``value`` with every nested float rounded, preserving structure and key order."""
    if isinstance(value, float):
        # NaN and infinity round to themselves but raise on int conversion, so short-circuit.
        if not math.isfinite(value):
            return value
        rounded = round(value, decimals)
        # Avoid spending a token on a sign that carries no geometric information.
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, dict):
        return {key: round_floats(child, decimals) for key, child in value.items()}
    if isinstance(value, list):
        return [round_floats(child, decimals) for child in value]
    if isinstance(value, tuple):
        return tuple(round_floats(child, decimals) for child in value)
    return value


def round_response_floats(fn: F) -> F:
    """Wrap a tool so its returned payload uses compact model-facing float precision.

    Only plain JSON containers are rewritten.  A tool that returns a pydantic model or any other
    object is passed through untouched rather than being coerced into a dict, so this can never
    change a response's type.
    """

    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        result = fn(*args, **kwargs)
        if isinstance(result, (dict, list)):
            return round_floats(result)
        return result

    return wrapped  # type: ignore[return-value]
