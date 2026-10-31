"""What a net's *name* says about it, shared by schematic and PCB code.

``is_rail_net_name`` decides whether a name spells a supply or ground rail and
``is_ground_net_name`` whether that rail is a ground; both always judge the hierarchical leaf as
well as the full name, so ``/Power/GND`` and ``GND`` agree.  PCB classification adds board
evidence (``power_out`` pins, plane pours) on top of this in ``pcb_routing_policy``.  The
polarity helpers read the ``+``/``-``/``P``/``N`` suffix convention differential pairs use.

Standard library only: skill scripts import this under a bare interpreter.
"""

from __future__ import annotations

import re

#: Rail spellings, matched case-insensitively against the full name and its leaf.
RAIL_NET_PATTERNS = (
    r"^GND", r"GND$", r"^AGND$", r"^DGND$", r"^PGND$", r"^EARTH$", r"^VSS",
    r"^VCC", r"^VDD", r"^VBUS$", r"^VIN$",
    r"^[+-]?\d+V\d*$", r"^[+-]?\d*\.\d+V\d*$",
)
_RAIL_MATCHERS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in RAIL_NET_PATTERNS)

#: Supply words: a name whose last ``_`` token (polarity suffix removed) is one of these is a
#: rail, e.g. ``VIN+``, ``SYS_VBAT``, ``USB_VBUS``.
POWER_BASE_NAMES = frozenset({
    "VIN", "VOUT", "VBAT", "VBATT", "VREF", "VSUP", "VMOT", "VSYS", "VDDA", "VSSA", "VEE",
    "VPP", "VCORE", "VANA", "VPWR", "PWR", "BAT", "BATT", "VCC", "VDD", "VBUS", "GND",
})

#: A leading voltage token (``1V8_DOVDD``, ``3V3_A``, ``5V_USB``) names a rail.
_VOLTAGE_TOKEN = re.compile(r"^[+-]?\d+V\d*$|^[+-]?\d*\.\d+V\d*$", re.IGNORECASE)

_GROUND = re.compile(r"^(GND|AGND|DGND|PGND|SGND|CGND|EARTH|VSS|0V$)|GND$", re.IGNORECASE)


def net_leaf(name: str) -> str:
    """The last hierarchical segment of a net name (``/Power/VSS`` -> ``VSS``)."""
    return str(name or "").rsplit("/", 1)[-1]


def net_polarity(net_name: str) -> int:
    """+1/-1 when ``net_name`` ends in +,-,P,N (up to two trailing digits), else 0."""
    skipped = 0
    for character in reversed(net_name):
        if character.isascii() and character.isdigit() and skipped < 2:
            skipped += 1
            continue
        return {"+": 1, "P": 1, "-": -1, "N": -1}.get(character, 0)
    return 0


def complementary_net_name(net_name: str) -> str:
    """The net name ``net_polarity`` would pair ``net_name`` with, or ``""``."""
    polarity = net_polarity(net_name)
    if polarity == 0:
        return ""
    skipped = 0
    for character in reversed(net_name):
        if character.isascii() and character.isdigit() and skipped < 2:
            skipped += 1
            continue
        complement = {"+": "-", "-": "+", "P": "N", "N": "P"}[character]
        head = net_name[:len(net_name) - skipped - 1]
        return f"{head}{complement}{net_name[len(net_name) - skipped:]}"
    return ""


def strip_polarity_suffix(net_name: str) -> str:
    """The net name with a trailing polarity suffix stripped (``VIN+`` -> ``VIN``)."""
    if net_polarity(net_name) == 0:
        return net_name
    skipped = 0
    for character in reversed(net_name):
        if character.isascii() and character.isdigit() and skipped < 2:
            skipped += 1
            continue
        break
    return net_name[:len(net_name) - skipped - 1]


def names_supply_word(net_name: str) -> bool:
    """Whether the name's last token, polarity suffix removed, is a supply word."""
    base = strip_polarity_suffix(net_name).upper().replace("/", "_").strip("_")
    return base.split("_")[-1] in POWER_BASE_NAMES


def is_rail_net_name(name: str) -> bool:
    """Whether a net name spells a supply or ground rail."""
    full = str(name or "")
    leaf = net_leaf(full)
    first_token = re.split(r"[_.\s]", leaf, maxsplit=1)[0]
    return (any(matcher.search(candidate) for candidate in {full, leaf}
                for matcher in _RAIL_MATCHERS)
            or names_supply_word(full) or names_supply_word(leaf)
            or bool(_VOLTAGE_TOKEN.match(first_token)) or is_ground_net_name(full))


def is_ground_net_name(name: str) -> bool:
    """Whether a net name spells a ground rail (judged on its leaf)."""
    return bool(_GROUND.search(net_leaf(name)))
