#!/usr/bin/env python3
"""Synthesize the board-level ``board_spec`` section into ``project_spec.json``.

Stage 1 writes ``project_spec.json`` *before* datasheet extractions exist, so the
board-level maxima (max working current, max concern frequency) cannot be written
eagerly.  This Stage-2 pass reads the core-parts MPNs, loads their cached
datasheet extractions, and merges a synthesized ``board_spec`` back into the
canonical ``project_spec.json``.

    python board_spec.py --project-spec <path-to-project_spec.json> \\
                         --project-dir <project-root>

Additive by design: an existing ``board_spec`` is left untouched when synthesis
produces no value for either field (nothing to say beats overwriting a prior
user-confirmed value with ``null``).  When it does produce a value, the section
is written with a per-row ``derivation`` so the number is auditable, not assumed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

DATASHEET_SCRIPTS = Path(__file__).resolve().parents[2] / "datasheets" / "scripts"
sys.path.insert(0, str(DATASHEET_SCRIPTS))

from datasheet_extract_cache import (  # noqa: E402
    EXTRACTION_VERSION,
    MIN_SCORE,
    get_cached_extraction,
    resolve_extract_dir,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    read_json_object as _load, write_json_atomic as _write_json_atomic,
)

#: Pin ``function`` categories that carry board working current.  GND/IO/CLK/etc.
#: do not; VIN/VOUT are the rails the "max working current" figure is about.
_POWER_PIN_FUNCTIONS = {"VIN", "VOUT"}

#: electrical_characteristics keys, in milliamps, that state a part's max output
#: current.  Read in order; the first present value wins per component.
_CURRENT_MA_KEYS = ("output_current_max_ma", "iout_max_ma")

#: electrical_characteristics keys, in hertz, that state a part's concern
#: frequency.  A part contributes its maximum over all present keys.
_FREQUENCY_HZ_KEYS = (
    "rf_frequency_hz", "clock_frequency_hz", "data_rate_hz", "gbw_hz",
)

#: USB speed tier -> concern frequency in Hz.  FS/HS/SS map to their bit-rate
#: carrier; a USB PHY does not radiate at the RF frequency of an onboard radio,
#: but it is the honest "highest clocked interface" term a USB part contributes.
_USB_SPEED_HZ = {"FS": 12_000_000.0, "HS": 480_000_000.0, "SS": 5_000_000_000.0}


def _extraction(extract_dir: Path, mpn: str) -> tuple[dict[str, Any] | None, str | None]:
    """Load a usable extraction for ``mpn``, or ``(None, reason)``."""
    ext = get_cached_extraction(extract_dir, mpn)
    if not ext:
        return None, "extraction_not_cached"
    meta = ext.get("extraction_metadata") or {}
    if (meta.get("extraction_version") or 0) < EXTRACTION_VERSION:
        return None, "extraction_version_stale"
    if (meta.get("extraction_score") or 0) < MIN_SCORE:
        return None, "extraction_score_below_minimum"
    return ext, None


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _component_ma(ext: dict[str, Any]) -> list[tuple[float, str]]:
    """Max-current contributions of one component, as (value_mA, field) pairs."""
    found: list[tuple[float, str]] = []
    electrical = ext.get("electrical_characteristics")
    if isinstance(electrical, dict):
        for key in _CURRENT_MA_KEYS:
            value = _as_float(electrical.get(key))
            if value is not None:
                found.append((value, key))
                break
    ratings = ext.get("absolute_maximum_ratings")
    if isinstance(ratings, dict):
        for key, raw in ratings.items():
            if not key.endswith("_max_ma"):
                continue
            value = _as_float(raw)
            if value is not None:
                found.append((value, key))
    for pin in ext.get("pins") or []:
        if not isinstance(pin, dict):
            continue
        if pin.get("function") not in _POWER_PIN_FUNCTIONS:
            continue
        value = _as_float(pin.get("current_max_ma"))
        if value is not None:
            found.append((value, "pins[].current_max_ma"))
    return found


def _component_hz(ext: dict[str, Any]) -> list[tuple[float, str]]:
    """Concern-frequency contributions of one component, as (value_Hz, field) pairs."""
    found: list[tuple[float, str]] = []
    electrical = ext.get("electrical_characteristics")
    if isinstance(electrical, dict):
        for key in _FREQUENCY_HZ_KEYS:
            value = _as_float(electrical.get(key))
            if value is not None:
                found.append((value, key))
        khz = _as_float(electrical.get("switching_frequency_khz"))
        if khz is not None:
            found.append((khz * 1000.0, "switching_frequency_khz"))
    peripherals = ext.get("peripherals")
    if isinstance(peripherals, dict):
        usb = peripherals.get("usb")
        if isinstance(usb, dict):
            speed = usb.get("speed")
            if speed in _USB_SPEED_HZ:
                found.append((_USB_SPEED_HZ[speed], f"peripherals.usb.speed:{speed}"))
    return found


def synthesize(project_spec: dict[str, Any], extract_dir: Path) -> dict[str, Any] | None:
    """Return the ``board_spec`` to merge, or None when nothing is knowable."""
    core_parts = project_spec.get("core_parts") or []
    current_rows: list[tuple[float, str, str]] = []  # (value_ma, field, component_ref)
    frequency_rows: list[tuple[float, str, str]] = []  # (value_hz, field, component_ref)
    missing: list[str] = []
    for part in core_parts:
        if not isinstance(part, dict):
            continue
        mpn = part.get("mpn")
        ref = str(part.get("component_ref") or mpn or "")
        if not mpn:
            continue
        ext, reason = _extraction(extract_dir, str(mpn))
        if ext is None:
            missing.append(f"{ref}:{reason}")
            continue
        for value, field in _component_ma(ext):
            current_rows.append((value, field, ref))
        for value, field in _component_hz(ext):
            frequency_rows.append((value, field, ref))

    current_amps = max((value for value, _, _ in current_rows), default=None)
    frequency_hz = max((value for value, _, _ in frequency_rows), default=None)
    if current_amps is None and frequency_hz is None:
        return None
    derivation: list[dict[str, Any]] = []
    for value, field, ref in current_rows:
        derivation.append({"component_ref": ref, "field": field,
                           "value": value, "unit": "mA"})
    for value, field, ref in frequency_rows:
        derivation.append({"component_ref": ref, "field": field,
                           "value": value, "unit": "Hz"})
    return {
        "max_working_current_amps": (current_amps / 1000.0) if current_amps is not None else None,
        "max_concern_frequency_hz": frequency_hz,
        "derivation": derivation,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-spec", required=True,
                        help="Path to the canonical project_spec.json.")
    parser.add_argument("--project-dir", required=True,
                        help="Project root whose .kicad-auto/datasheets/extracted/ holds the cache.")
    args = parser.parse_args(argv)

    spec_path = Path(args.project_spec).expanduser().resolve()
    project_dir = Path(args.project_dir).expanduser().resolve()
    extract_dir = resolve_extract_dir(project_dir=project_dir)

    document = _load(spec_path)
    board_spec = synthesize(document, extract_dir)
    if board_spec is None:
        print(json.dumps({"merged": False,
                          "reason": "no_component_contributed_a_value",
                          "project_spec": str(spec_path)}, ensure_ascii=False))
        return 0
    document["board_spec"] = board_spec
    _write_json_atomic(spec_path, document)
    print(json.dumps({"merged": True,
                      "board_spec": board_spec,
                      "project_spec": str(spec_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
