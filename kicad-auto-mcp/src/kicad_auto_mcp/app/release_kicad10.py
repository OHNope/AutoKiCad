"""Temporary: write released KiCad files back down to the KiCad 10.0 format.

The workspace runs KiCad 10.99 nightly, while the release CI (KiBot) and the people who
open a published board run KiCad 10.0 stable, which refuses the nightly's newer board
format.  ``export_project_release`` therefore rewrites every published file to what
KiCad 10.0.5 reads.  Delete this module, and its call in ``project_release``, once
KiCad 11 is released.

Only the format changes the nightly actually writes into our files are handled
(KiCad source, tag 10.0.5 against nightly 5ac898839d):

* board ``20261031`` -> ``20260206``.  A footprint's ``(transform (translate X Y)
  (rotate A) (scale 1 1))`` goes back to ``(at X Y A)``, and its child zones move from
  footprint to board coordinates.  Dielectric-model stackup fields and new plot
  parameters, which 10.0 skips anyway, are dropped.
* ``.kicad_pro`` schema versions go back to 10.0's; the migrations between them only
  touch empty lists in our projects, and a non-empty one refuses.
* schematics, symbol and footprint libraries and library tables must already be in a
  10.0 version; anything newer refuses, as does any other post-10.0 board construct.
"""

from __future__ import annotations

import json
import math
import re

from ..core.drc_custom_rules import form_end
from ..core.errors import KicadAutoError

GENERATOR_VERSION = "10.0"
BOARD_VERSION = 20260206
_NIGHTLY_BOARD_VERSION = 20261031
_MAX_VERSION = {".kicad_sch": 20260306, ".kicad_sym": 20251024, ".kicad_mod": 20260206}
_PROJECT_VERSIONS = {("meta",): 3, ("board", "design_settings", "meta"): 2,
                     ("erc", "meta"): 0, ("tuning_profiles", "meta"): 0}
_MIGRATED_LISTS = (("board", "design_settings", "drc_exclusions"), ("erc", "erc_exclusions"))
# Board constructs added after 10.0 that have no 10.0 spelling.
_UNSUPPORTED = re.compile(
    r"\((extruded|fp_ellipse|gr_ellipse|net_chains?|thieving|sim_electrical_type|grid_item|"
    r"start_shape|end_shape|exclude_from_sim|custom_property|drill_chart|drill_map|"
    r"overall_height|stackup_table|non_component|image|constraint)[\s)]|\(bold yes\)")
_DROPPED = ("(spec_frequency ", "(dielectric_model ", "(pngdpi ", "(pngantialias ")
_VERSION = re.compile(r"\(version (\d+)\)")
_TRANSFORM = re.compile(r"\(transform\s+\(translate (\S+) (\S+)\)\s+\(rotate (\S+)\)\s+"
                        r"\(scale (\S+) (\S+)\)\s*\)")
_XY = re.compile(r"\(xy (\S+) (\S+)\)")


def _refuse(path: str, message: str, **reason: object) -> KicadAutoError:
    return KicadAutoError("release_format_unsupported", f"{path}: {message}", path=path, **reason)


def _forms(text: str, head: str) -> list[tuple[int, int]]:
    spans, cursor = [], 0
    while (start := text.find(head, cursor)) >= 0:
        cursor = form_end(text, start)
        spans.append((start, cursor))
    return spans


def _number(value: float) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _strip(text: str, head: str) -> str:
    for start, end in reversed(_forms(text, head)):
        line = text.rfind("\n", 0, start) + 1
        if not text[line:start].strip() and text.startswith("\n", end):
            start, end = line, end + 1
        text = text[:start] + text[end:]
    return text


def _footprint(path: str, text: str) -> str:
    """One ``(footprint ...)`` form with its placement in the 10.0 spelling."""
    match = _TRANSFORM.search(text)
    if match is None:
        return text
    x, y, angle, sx, sy = (float(value) for value in match.groups())
    if (sx, sy) != (1.0, 1.0):
        raise _refuse(path, "a scaled footprint has no KiCad 10.0 form",
                      transform=match.group(0))
    at = f"(at {match.group(1)} {match.group(2)}" + (f" {match.group(3)})" if angle else ")")
    text = text[:match.start()] + at + text[match.end():]
    cos, sin = math.cos(math.radians(angle)), math.sin(math.radians(angle))

    def to_board(point: re.Match[str]) -> str:
        # KiCad's RotatePoint: y grows downwards, positive angles turn counter-clockwise.
        px, py = float(point.group(1)), float(point.group(2))
        return f"(xy {_number(px * cos + py * sin + x)} {_number(py * cos - px * sin + y)})"

    for start, end in reversed(_forms(text, "(zone")):
        text = text[:start] + _XY.sub(to_board, text[start:end]) + text[end:]
    return text


def _board(path: str, text: str) -> str:
    version = int(_VERSION.search(text).group(1))
    if version <= BOARD_VERSION:
        return text
    if version > _NIGHTLY_BOARD_VERSION:
        raise _refuse(path, f"board format {version} is newer than the downgrade knows",
                      version=version)
    unsupported = sorted({match.group(0).strip() for match in _UNSUPPORTED.finditer(text)})
    if unsupported:
        raise _refuse(path, "the board uses constructs KiCad 10.0 cannot express",
                      constructs=unsupported)
    for head in _DROPPED:
        text = _strip(text, head)
    for start, end in reversed(_forms(text, "\t(footprint ")):
        text = text[:start] + _footprint(path, text[start:end]) + text[end:]
    return _VERSION.sub(f"(version {BOARD_VERSION})", text, count=1)


def _project(path: str, text: str) -> str:
    document = json.loads(text)
    for keys in _MIGRATED_LISTS:
        node = document
        for key in keys:
            node = node.get(key) if isinstance(node, dict) else None
        if node:
            raise _refuse(path, f"{'.'.join(keys)} is not empty; its format differs in 10.0")
    for *parents, leaf in _PROJECT_VERSIONS:
        node = document
        for key in parents:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict) and isinstance(node.get(leaf), dict):
            node[leaf]["version"] = min(node[leaf]["version"], _PROJECT_VERSIONS[(*parents, leaf)])
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def downgrade(path: str, data: bytes) -> bytes:
    """``data`` rewritten so KiCad 10.0 loads it; files that need nothing come back as is."""
    suffix = path[path.rfind("."):] if "." in path.rsplit("/", 1)[-1] else ""
    if suffix == ".kicad_pro":
        return _project(path, data.decode("utf-8")).encode("utf-8")
    if suffix not in (".kicad_pcb", *_MAX_VERSION):
        return data
    text = data.decode("utf-8")
    if suffix == ".kicad_pcb":
        text = _board(path, text)
    else:
        version = int(_VERSION.search(text).group(1))
        if version > _MAX_VERSION[suffix]:
            raise _refuse(path, f"format {version} is newer than KiCad 10.0 reads",
                          version=version)
    text = re.sub(r'\(generator_version "10\.99[^"]*"\)',
                  f'(generator_version "{GENERATOR_VERSION}")', text, count=1)
    return text.encode("utf-8")
