"""KiCad Value text to an exact SI quantity: ``4k7``, ``0.1uF/50V``, ``10k_0402 1%``.

The leading quantity is read whole; what follows must be separated from it and is a qualifier
(tolerance, rating, package).  ``None`` means the field does not say one value: two values
(``10k/20k``), a not-fitted marker, a bare number beside a package code, a package code alone
(``0603``) or a capacitance with neither prefix nor unit (``104``, ``0.1``).
"""

from __future__ import annotations

import re
from fractions import Fraction

_PREFIX = {"": Fraction(1), "R": Fraction(1), "r": Fraction(1), "E": Fraction(1),
           "p": Fraction(1, 10**12), "n": Fraction(1, 10**9), "u": Fraction(1, 10**6),
           "\u00b5": Fraction(1, 10**6), "\u03bc": Fraction(1, 10**6), "m": Fraction(1, 1000),
           "k": Fraction(1000), "K": Fraction(1000), "M": Fraction(10**6), "G": Fraction(10**9)}
_LETTERS = "pnu\u00b5\u03bcmkKMG"
_UNITS = {"resistance": r"(?:[\u03a9\u2126]|[Oo]hms?|OHMS?|R)?", "capacitance": r"[Ff]?"}
_TOLERANCE = re.compile(
    r"(?:(?:^|[\s/_,(])\s*(?:\u00b1|\+/-|<=|\u2264)?|\u00b1|\+/-)\s*(?:\d+(?:\.\d*)?|\.\d+)\s*%\)?")
_END = r"(?=$|[\s/_,])"
_NOT_FITTED = re.compile(r"DNP|DNF|DNI|NOPOP|NOFIT|NO_POP", re.IGNORECASE)
_RATING = re.compile(r"[<>=\u2264\u2265]*\d+(?:[.,]\d+)?[mkM]?[VWA]")


def parse_si_value(text: str, quantity: str) -> Fraction | None:
    """The value ``text`` states for ``resistance`` (ohm) or ``capacitance`` (farad)."""
    unit = _UNITS[quantity]
    text = _TOLERANCE.sub("", text.strip(), count=1).strip()
    if "%" in text:
        return None
    infix = re.match(rf"(\d+)([{_LETTERS}RrE])(\d+){unit}{_END}", text)
    if infix and (quantity == "resistance" or infix[2] not in "RrE"):
        value = (Fraction(infix[1]) + Fraction(int(infix[3]), 10 ** len(infix[3]))) * _PREFIX[infix[2]]
        return None if _second_value(text[infix.end():], unit) else value
    plain = re.match(rf"(\d+(?:\.\d+|,\d{{1,2}}(?!\d))?|\.\d+)\s*([{_LETTERS}]?)({unit}){_END}", text)
    if plain is None:
        return None
    if not plain[2] and not plain[3] and (quantity == "capacitance"
                                          or re.fullmatch(r"0\d{3}", plain[1])):
        return None
    rest = text[plain.end():]
    if not plain[2] and not plain[3] and any(
            not _RATING.fullmatch(token) for token in re.split(r"[\s/()]+", rest) if token):
        return None
    return None if _second_value(rest, unit) else Fraction(plain[1].replace(",", ".")) * _PREFIX[plain[2]]


def _second_value(rest: str, unit: str) -> bool:
    for token in filter(None, re.split(r"[\s/()_,;]+", rest)):
        number = re.fullmatch(rf"(?:\d+(?:[.,]\d+)?|\.\d+)([{_LETTERS}]?)({unit})", token)
        if (_NOT_FITTED.fullmatch(token) or number and (number[1] or number[2])
                or re.fullmatch(rf"\d+[{_LETTERS}RrE]\d+{unit}", token)):
            return True
    return False
