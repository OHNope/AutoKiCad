"""Read and write KiCad footprint poses, with explicit affine-format validation."""
from __future__ import annotations

import math
from typing import Any

from ..core.errors import KicadAutoError
from ..core.sexpr_lite import Symbol, child, children, tag

AFFINE_FOOTPRINT_VERSION = 20260616


def footprint_pose(node: list[Any]) -> tuple[float, float, float, bool]:
    """Return x, y, board rotation and whether the affine form is present.

    Scale other than unity is refused: applying it only to positions would make
    pad, courtyard, drill and text geometry disagree with KiCad.
    """
    transforms, positions = children(node, "transform"), children(node, "at")
    if len(transforms) > 1 or len(positions) > 1 or (transforms and positions):
        raise ValueError("footprint has ambiguous pose forms")
    if not transforms:
        at = positions[0] if positions else [Symbol("at"), 0, 0]
        if len(at) < 3 or len(at) > 4:
            raise ValueError("invalid footprint at form")
        values = (float(at[1]), float(at[2]), float(at[3]) if len(at) > 3 else 0.0)
        if not all(math.isfinite(v) for v in values):
            raise ValueError("footprint pose must be finite")
        return (*values, False)
    transform = transforms[0]
    keys = [tag(part[0]) for part in transform[1:] if isinstance(part, list) and part]
    if len(keys) != len(transform) - 1 or set(keys) != {"translate", "rotate", "scale"} or len(keys) != 3:
        raise KicadAutoError("engine_capability_missing", "unsupported or incomplete footprint transform")
    translate, rotate, scale = (child(transform, key) for key in ("translate", "rotate", "scale"))
    if len(translate) != 3 or len(rotate) != 2 or len(scale) != 3:
        raise ValueError("invalid footprint transform")
    x, y, angle, sx, sy = (float(translate[1]), float(translate[2]), float(rotate[1]),
                           float(scale[1]), float(scale[2]))
    if not all(math.isfinite(value) for value in (x, y, angle, sx, sy)):
        raise ValueError("footprint transform must be finite")
    if sx != 1.0 or sy != 1.0:
        raise KicadAutoError("engine_capability_missing", "scaled footprint geometry is not supported")
    return x, y, angle, True


def set_footprint_pose(node: list[Any], x: float, y: float, rotation: float) -> None:
    """Write the affine pose; caller owns child-coordinate handling and version closure."""
    _, _, _, modern = footprint_pose(node)
    if not modern:
        raise ValueError("legacy footprint must be normalized by KiCad before editing")
    transform = child(node, "transform")
    translate, rotate = child(transform, "translate"), child(transform, "rotate")
    translate[1:] = [float(x), float(y)]
    rotate[1:] = [float(rotation) % 360.0]
