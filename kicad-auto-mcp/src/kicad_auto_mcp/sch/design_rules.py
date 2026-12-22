"""Reusable design rules judged by netlist queries (``rules.v1``).

A rule file (``resources/rules/*.json``) describes a part family or an interface once: which parts
it matches, its pins by role, its package pin tables, and rules that each cite a document page.  It
names no reference, net or project.  ``judge`` binds every file to every fitted part it matches and
answers each rule ``pass``, ``violation``, ``unknown`` (with what is missing) or ``not_applicable``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from fractions import Fraction
from importlib.resources import files
from typing import Any

from ..core.hash_utils import canonical_json_sha256
from .rule_circuit import Board, Part

RULE_FORMAT = "rules.v1"
BOARD_FILE = "board"
CHECKS = ("is", "same_net", "apart", "volts", "reaches", "defined", "pulled", "part_to", "offboard")
_PART_NUMBER = re.compile(r"(?=\S*[A-Za-z])(?=\S*\d\S*\d)(?!\+?\d+(\.\d+)?V\d*$)\S{4,}")
_PART_NUMBER_FIELD = re.compile(r"mpn|part.?n|mfr.?p|manufacturer.?p", re.IGNORECASE)
_SUPPLIER_FIELD = re.compile(r"lcsc|jlc|digi|mouser|supplier", re.IGNORECASE)
_UNNAMED_PIN = re.compile(r"(~|\d+|Pin_?\d+|P\d+)?", re.IGNORECASE)


class Unknown(Exception):
    """The drawing does not say enough to answer.

    ``kind`` says who can: ``mode`` the designer, ``symbol`` whoever classifies the part named by
    ``subject``, ``drawing`` a reviewer who reads the schematic.
    """

    def __init__(self, kind: str, subject: str, reason: str):
        super().__init__(reason)
        self.kind, self.subject = kind, subject


class NoSuchPin(Unknown):
    """The check reads a role the rule file calls optional, and this part has no such pin."""


def rule_files() -> list[dict[str, Any]]:
    """Every rule file kicad-auto ships."""
    directory = files("kicad_auto_mcp") / "resources" / "rules"
    return [json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(directory.iterdir(), key=lambda item: item.name)
            if path.name.endswith(".json")]


def rule_set_sha256(specs: list[dict[str, Any]]) -> str:
    return canonical_json_sha256([RULE_FORMAT, specs])


def modes_of(expression: Any) -> set[str]:
    """The designer modes a rule or expression asks about."""
    if isinstance(expression, list):
        return set().union(*map(modes_of, expression))
    if not isinstance(expression, dict):
        return set()
    own = {expression["mode"]} if "mode" in expression else set()
    return own.union(*map(modes_of, expression.values()))


def roles_of(expression: Any) -> set[str]:
    """The pin roles an expression reads."""
    if isinstance(expression, list):
        return set().union(*map(roles_of, expression))
    if not isinstance(expression, dict):
        return set()
    own = {expression[key] for key in ("pin", "same_net", "apart") if key in expression}
    if expression.get("to") not in (None, "ground", "supply"):
        own.add(expression["to"])
    return own.union(*(roles_of(expression[key]) for key in ("all", "any", "not", "when", "check")
                       if key in expression))


def in_family(spec: dict[str, Any], text: str) -> bool:
    """Whether a part number or name is one of the rule file's family."""
    match = spec["match"]
    return "regex" in match and bool(re.search(match["regex"], text, re.IGNORECASE)) and not (
        "exclude" in match and re.search(match["exclude"], text, re.IGNORECASE))


def applies_to(item: dict[str, Any], text: str) -> bool:
    """Whether a rule or note holds for the variant the text names."""
    return bool(re.search(item.get("applies", ""), text, re.IGNORECASE))


def matched_text(spec: dict[str, Any], part: Part) -> str | None:
    """What the drawing calls the part, if that makes it one of the rule file's family.  An
    interface has no ``regex``: its pins, and a ``class`` where given, recognise it instead.

    Part-number fields decide, then the value, then the symbol name: a part number of another
    family drawn with this family's symbol is another part.
    """
    if "regex" not in spec["match"]:
        return part.symbol
    foreign = re.compile("|".join(f"(?:{name})" for name in spec["match"].get("without", ["$^"])), re.IGNORECASE)
    if any(name and foreign.fullmatch(re.sub(r"[~{}]", "", name)) for name in part.pin_names.values()):
        return None
    numbers = [value for name, value in part.fields.items() if value
               and _PART_NUMBER_FIELD.search(name) and not _SUPPLIER_FIELD.search(name)]
    for text in (*numbers, part.value):
        if in_family(spec, text):
            return text
        if _PART_NUMBER.fullmatch(text):
            return None
    return part.symbol if in_family(spec, part.symbol) else None


class Binding:
    """One rule file on one part: its roles as pin numbers, and the checks on them."""

    def __init__(self, board: Board, spec: dict[str, Any], part: Part,
                 modes: dict[str, bool] | None = None):
        self.board, self.spec, self.part, self.modes = board, spec, part, modes or {}
        names = dict(part.pin_names)
        for number, _, use in board.pins.get(part.key, []):
            if not names.get(number):
                names[number] = use.name
        self.names = {number: re.sub(r"[~{}]", "", name) for number, name in names.items()}
        numbers = set(self.names)
        table = next((package["pins"] for package in spec.get("packages", [])
                      if re.search(package["footprint"], part.footprint, re.IGNORECASE)
                      and (numbers <= set(package["pins"]) or numbers >= set(package["pins"]))), {})
        self.table = {number: role for number, role in table.items() if number in numbers}
        self._spelled = {role: re.compile("|".join(f"(?:{name})" for name in spellings), re.IGNORECASE)
                         for role, spellings in spec["pins"].items()}
        self.roles: dict[str, list[str]] = {role: [] for role in spec["pins"]}
        for number in sorted(numbers):
            role = self._role_of(number)
            if role:
                self.roles[role].append(number)

    def _role_of(self, number: str) -> str | None:
        """The package table decides, the symbol's name where there is none.  A name that is no
        role at all (ADJ where the table says GND) means another variant: the pin has no role."""
        name = self.names[number]
        named = next((role for role, spelling in self._spelled.items() if spelling.fullmatch(name)),
                     None)
        if number in self.table and (named or _UNNAMED_PIN.fullmatch(name)):
            return self.table[number]
        return named

    def nodes(self, role: str) -> list[tuple[str, int]]:
        """``(pin, node)`` of the role's pins."""
        at = {pin: self.board.node(index) for pin, index, _ in self.board.pins.get(self.part.key, [])}
        return [(pin, at[pin]) for pin in self.roles[role] if pin in at]

    def _known_nodes(self, role: str) -> list[tuple[str, int]]:
        found = self.nodes(role)
        if not self.roles[role] and role in self.spec.get("optional", []):
            raise NoSuchPin("drawing", role, f"the part has no {role} pin")
        if not found:
            raise Unknown("drawing", role, f"no pin of the symbol reads as {role}")
        return found

    def holds(self, expression: dict[str, Any]) -> bool:
        if "all" in expression:
            return _every(self.holds, expression["all"])
        if "any" in expression:
            return _some(self.holds, expression["any"])
        if "not" in expression:
            return not self.holds(expression["not"])
        if "mode" in expression:
            mode = expression["mode"]
            if mode not in self.modes:
                raise Unknown("mode", mode, self.spec["modes"][mode])
            return self.modes[mode]
        check = getattr(self, "_" + next(name for name in CHECKS if name in expression))
        combine = _some if expression.get("some", "offboard" in expression) else _every
        return combine(lambda pin: check(expression, *pin), self._known_nodes(expression["pin"]))

    def _is(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        board = self.board
        if board.shorted(node):
            raise Unknown("drawing", board.label(node), f"which rail {board.label(node)} is")
        if not board.supply(node) and not board.ground(node) and self._reaches(expression, pin, node):
            raise Unknown("drawing", board.label(node),
                          f"whether {board.label(node)} is a {expression['is']} net")
        return board.ground(node) if expression["is"] == "ground" else board.supply(node)

    def _same_net(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        return all(other == node for _, other in self._known_nodes(expression["same_net"]))

    def _apart(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        return all(other != node for _, other in self._known_nodes(expression["apart"]))

    def _volts(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        low, high = map(Fraction, expression["volts"])
        levels = self.board.levels[node]
        if len(levels) != 1:
            raise Unknown("drawing", self.board.label(node), f"the voltage of {self.board.label(node)}")
        return low <= next(iter(levels)) <= high

    def _reaches(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        """Something other than capacitors, one-pin parts and this part is on the node."""
        board = self.board
        return bool(board.levels[node]) or any(
            board.classes.get(key) != "capacitor" and len(board.pins[key]) > 1 and key != self.part.key
            for key, _ in board.others(node, self.part.key, pin)) or self._added_later(node)

    def _added_later(self, node: int) -> bool:
        """False, unless a part of three pins or more on the node is marked not fitted: a module that
        plugs in is, and a real gap looks the same."""
        for use in self.board.uses(node):
            if not self.board.fitted(use.part) and len(self.board.pin_numbers(use.part)) > 2:
                reference = self.board.parts[use.part].reference
                raise Unknown("drawing", reference, f"whether {reference}, marked not fitted, is added later")
        return False

    def _defined(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        """The level does not float: a rail, a resistor, or a pin of another part that can drive it.
        A connector, a diode or a part that may join its pins does not say what sets the level."""
        board, unread, undriven = self.board, None, None
        if board.ground(node) or board.supply(node) and board.levels[node]:
            return True
        for key, _ in board.others(node, self.part.key, pin):
            name = board.classes.get(key)
            if name in ("capacitor", "switch", "jumper_open") or len(board.pins[key]) == 1:
                continue
            if name is None and board.two_pin(key):
                unread = key
            elif name in (None, "active", "resistor"):
                return True
            else:
                undriven = key
        if unread:
            raise self._unclassified(unread)
        if undriven:
            reference = board.parts[undriven].reference
            raise Unknown("drawing", reference, f"whether anything behind {reference} sets the level")
        return self._added_later(node)

    def _offboard(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        """A connector carries the node, so the rest may be on another board."""
        board = self.board
        others = [key for key, _ in board.others(node, self.part.key, pin)
                  if len(board.pins[key]) > 1]
        if any(board.classes.get(key) == "connector" for key in others):
            return True
        unread = next((key for key in others if key not in board.classes), None)
        if unread:
            raise self._unclassified(unread)
        return False

    def _pulled(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        wanted = self.board.ground if expression["pulled"] == "down" else self.board.supply
        return self._joined(node, pin, "resistor", wanted, expression.get("ohms"),
                            self.board.unsettled)

    def _part_to(self, expression: dict[str, Any], pin: str, node: int) -> bool:
        to, unsettled = expression["to"], self.board.unsettled
        if to in ("ground", "supply"):
            wanted = self.board.ground if to == "ground" else self.board.supply
        else:
            wanted = {other for _, other in self._known_nodes(to)}.__contains__
            unsettled = lambda end: False  # noqa: E731
        return self._joined(node, pin, expression["part_to"], wanted, expression.get("range"),
                            unsettled)

    def _joined(self, node: int, pin: str, element: str, wanted: Callable[[int], bool],
                limits: list[str | None] | None, unsettled: Callable[[int], bool]) -> bool:
        """A part of the class joins the node to a wanted one; parts in parallel count as one."""
        board = self.board
        values, unread, unclassified, open_end = [], None, None, None
        for key, ends in dict(board.others(node, self.part.key, pin)).items():
            if board.classes.get(key) == element and any(map(wanted, ends)):
                if limits is None:
                    return True
                if key in board.values:
                    values.append(board.values[key])
                else:
                    unread = key
            elif board.classes.get(key) == element:
                open_end = next(filter(unsettled, ends), open_end)
            elif board.opaque(key):
                unclassified = key
        if limits is not None:
            low, high = (None if limit is None else Fraction(limit) for limit in limits)
            if values and not unread:
                value = sum(values) if element == "capacitor" else 1 / sum(1 / v for v in values)
                if (low is None or value >= low) and (high is None or value <= high):
                    return True
            if unread:
                reference = board.parts[unread].reference
                raise Unknown("drawing", reference, f"the value of {reference}")
        if unclassified:
            raise self._unclassified(unclassified)
        if open_end is not None:
            raise Unknown("drawing", board.label(open_end), f"whether {board.label(open_end)} is a rail")
        return False

    def _unclassified(self, key: str) -> Unknown:
        part = self.board.parts[key]
        kind = "drawing" if key in self.board.classes else "symbol"
        return Unknown(kind, part.lib_id, f"what {part.reference} ({part.lib_id}) does between its pins")

    def pinout(self) -> tuple[list[str], list[str]]:
        """Pins of the package table whose symbol name is another role's, and those whose name is
        nobody's.  A pin without a name contradicts nothing: it is judged by its number."""
        wrong, unread = [], []
        for number, role in self.table.items():
            name = self.names[number]
            if _UNNAMED_PIN.fullmatch(name) or self._spelled[role].fullmatch(name):
                continue
            another = any(spelling.fullmatch(name) for spelling in self._spelled.values())
            (wrong if another else unread).append(f"pin {number} is {role}, the symbol says {name!r}")
        return wrong, unread


def _every(holds: Callable[[Any], bool], items: list[Any]) -> bool:
    """Whether all hold; one that does not settles it whatever else is unknown.  A condition on a pin
    the part does not have cannot be met, so the whole is then about a pin it does not have."""
    unknown = absent = None
    for item in items:
        try:
            if not holds(item):
                return False
        except NoSuchPin as missing:
            absent = missing
        except Unknown as missing:
            unknown = unknown or missing
    if unknown or absent:
        raise unknown or absent
    return True


def _some(holds: Callable[[Any], bool], items: list[Any]) -> bool:
    """Whether one holds.  An alternative on a pin the part does not have is no alternative."""
    unknown = absent = None
    failed = not items
    for item in items:
        try:
            if holds(item):
                return True
            failed = True
        except NoSuchPin as missing:
            absent = missing
        except Unknown as missing:
            unknown = unknown or missing
    if unknown or not failed:
        raise unknown or absent
    return False


def judge(board: Board, specs: list[dict[str, Any]],
          modes: dict[tuple[str, str], dict[str, bool]] | None = None) -> list[dict[str, Any]]:
    """One record per rule and matching part.  ``modes`` holds the answered designer modes of
    ``(rule file, component key)``."""
    shorted = [board.names(node) for node in sorted(board.members) if board.shorted(node)]
    # The one rule no datasheet states; every other rule is data.
    records = [{"file": BOARD_FILE, "rule": "rail-on-ground", "component": "", "reference": "",
                "strength": "must", "outcome": "violation", "pins": {}, "nets": sum(shorted, []),
                "says": "A supply rail and ground are joined by parts that conduct as drawn."}
               ] if shorted else []
    for key, part in sorted(board.parts.items(), key=lambda item: _natural(item[1].reference)):
        for spec in specs:
            text = matched_text(spec, part)
            if text is not None and board.pins.get(key):
                binding = Binding(board, spec, part, (modes or {}).get((spec["id"], key)))
                records.extend(_judge_part(binding, text))
    return records


def _natural(reference: str) -> list[tuple[int, str]]:
    return [(int(token), "") if token.isdigit() else (-1, token)
            for token in re.findall(r"\d+|\D+", reference)]


def _judge_part(binding: Binding, text: str) -> list[dict[str, Any]]:
    spec, part, board = binding.spec, binding.part, binding.board
    base = {"file": spec["id"], "component": part.key, "reference": part.reference}
    absent = [role for role in spec["match"].get("needs", []) if not binding.roles[role]]
    wanted = spec["match"].get("class")
    if absent and ("regex" not in spec["match"] or board.classes.get(part.key, "active") != "active"):
        return []  # an LED or a connector named after the chip it serves
    if wanted and board.classes.get(part.key, wanted) != wanted:
        return []
    if not part.fitted:
        return [{**base, "rule": "*", "strength": "must", "outcome": "not_applicable",
                 "why": "not fitted"}]
    if absent or wanted and part.key not in board.classes:
        # Nothing of the file can be judged; whoever settles the item sees all it stands for.
        why = ({"kind": "drawing", "subject": part.lib_id,
                "why": f"no pin of the symbol reads as {', '.join(absent)}"} if absent else
               {"kind": "symbol", "subject": part.lib_id,
                "why": f"whether {part.lib_id} is a bare {wanted}"})
        return [{**base, "rule": "*", "strength": "must", "outcome": "unknown", **why, "pins": {},
                 "says": f"No {spec['id']} rule could be judged: " + " ".join(
                     rule["says"] for rule in spec["rules"] if rule["strength"] == "must"
                     and applies_to(rule, text))}]
    records = []
    if binding.table:
        wrong, unread = binding.pinout()
        records.append({**base, "rule": "pinout", "strength": "must",
                        "says": "The symbol's pin numbers do not match the package pinout.",
                        **({"outcome": "violation", "why": "; ".join(wrong)} if wrong else
                           {"outcome": "unknown", "kind": "drawing", "why": "; ".join(unread)}
                           if unread else {"outcome": "pass"})})
    for rule in spec["rules"]:
        if applies_to(rule, text):
            pins = {f"{part.reference}.{pin}": board.names(node)
                    for role in sorted(roles_of(rule["check"])) for pin, node in binding.nodes(role)}
            records.append({**base, "rule": rule["id"], "strength": rule["strength"],
                            "says": rule["says"], "pins": pins, **_outcome(binding, rule)})
    return records


def _outcome(binding: Binding, rule: dict[str, Any]) -> dict[str, str]:
    """A condition nobody answered matters only where the check is known not to hold: the designer
    is not asked about a pin the program could not read."""
    condition: Unknown | None = None
    try:
        if not binding.holds({"all": rule.get("when", [])}):
            return {"outcome": "not_applicable"}
    except NoSuchPin as missing:
        return {"outcome": "not_applicable", "no_such_pin": missing.subject}
    except Unknown as missing:
        condition = missing
    try:
        if binding.holds(rule["check"]):
            return {"outcome": "pass"}
    except NoSuchPin as missing:
        return {"outcome": "not_applicable", "no_such_pin": missing.subject}
    except Unknown as missing:
        condition = missing
    if condition is None:
        return {"outcome": "violation"}
    return {"outcome": "unknown", "kind": condition.kind, "subject": condition.subject,
            "why": str(condition)}


def answer_binding(board: Board, spec: dict[str, Any], part: Part, rule_ids: set[str]) -> str:
    """What a recorded answer about the part rests on: its identity and pin names, what the rules
    answered check, and the nets at the pins those rules read."""
    binding = Binding(board, spec, part)
    rules = [{name: rule[name] for name in ("id", "strength", "applies", "when", "check") if name in rule}
             for rule in spec["rules"] if rule["id"] in rule_ids or "*" in rule_ids]
    return canonical_json_sha256({
        "part": [part.key, part.lib_id, matched_text(spec, part), part.footprint, binding.names],
        "rules": [binding.table if "pinout" in rule_ids else None, *rules],
        "nets": {role: [[pin, board.signature(node)] for pin, node in binding.nodes(role)]
                 for role in sorted(roles_of(rules))}})
