"""The circuit design rules are judged on: fitted parts, what kind of element each is, and nets
joined into nodes.

A node is every net joined by a part that conducts at DC (net tie, closed jumper, zero-ohm
resistor, ferrite, inductor, fuse).  What a part is comes from the exact symbols of KiCad's own
libraries; for any other symbol it is what the project recorded (``schematic-rule-answers.json``),
and otherwise unknown.  Reference prefixes and keywords are never read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Iterator

from ..core.net_names import (
    is_ground_net_name, names_supply_net, net_voltage, resembles_supply_net,
)
from ..core.si_value import parse_si_value
from .field_reads import component_libpart

CONDUCTING = frozenset({"net_tie", "jumper_closed", "inductor", "ferrite", "fuse"})
#: Parts that may join their pins in a way the symbol does not say.
OPAQUE = frozenset({"jumper_open", "passive_network", "battery"})
ELEMENT_CLASSES = CONDUCTING | OPAQUE | {
    "resistor", "capacitor", "diode", "crystal", "switch", "connector", "sounder", "thermistor",
    "active"}
#: KiCad library -> (symbol pattern, class); the first match decides.
_TWO_PIN = {
    "Device": (
        (r"Thermistor.*", "thermistor"), (r"(LED|D)(_.*)?", "diode"), (r"Ferrite.*", "ferrite"),
        (r"L(_.*)?", "inductor"), (r"R(_Small|_US|_Small_US)?", "resistor"),
        (r"C(_Small|_US|_Small_US|_Polarized.*|_Feedthrough)?", "capacitor"), (r"NetTie_2.*", "net_tie"),
        (r"(Crystal|Resonator)(_Small)?", "crystal"), (r"(Fuse|Polyfuse).*", "fuse"),
        (r"Battery.*", "battery"), (r"(Buzzer|Speaker).*", "sounder")),
    "Jumper": ((r".*_(Bridged|NC).*", "jumper_closed"), (r".*", "jumper_open")),
    "Switch": ((r".*", "switch"),), "Diode": ((r".*", "diode"),), "LED": ((r".*", "diode"),),
}
_MANY_PINS = {
    "Device": ((r"(R|C|L|D|LED|Crystal|Resonator|Varistor|NetTie|Filter|Transformer)(_.*)?",
                "passive_network"), (r"Q_.*", "active")),
    "Jumper": ((r".*", "passive_network"),), "Switch": ((r".*", "passive_network"),),
    "Diode": ((r".*", "passive_network"),), "LED": ((r".*", "active"),),
    "Transistor_BJT": ((r".*", "active"),), "Transistor_FET": ((r".*", "active"),),
}
_GROUND_PIN = re.compile(r"(A|D|P|E)?(GND|VSS)(A|D|P|IO)?([_/ -]?\d+)?", re.IGNORECASE)
_NO_DIRECTION = frozenset({"passive", "unspecified", "free"})


@dataclass(frozen=True)
class Part:
    key: str
    reference: str
    lib_id: str
    value: str
    footprint: str
    fitted: bool
    pin_names: dict[str, str]
    fields: dict[str, str] = field(default_factory=dict)

    @property
    def symbol(self) -> str:
        return self.lib_id.partition(":")[2]


@dataclass(frozen=True)
class PinUse:
    """One pin of one part on a net."""

    part: str
    pin: str
    name: str
    electrical_type: str


@dataclass(frozen=True)
class Circuit:
    parts: dict[str, Part]
    nets: list[tuple[str, list[PinUse]]]


def circuit_of(projection: dict[str, Any]) -> Circuit:
    """The parts and nets of one ``schematic_projection.v1``."""
    tables = projection["parts"]
    parts = {}
    for key, record in tables["components"].items():
        lib_id = component_libpart(record)
        parts[key] = Part(
            key, str(record.get("ref") or ""), lib_id, _text(record.get("value")),
            _text(record.get("footprint")), "property:dnp" not in record,
            _library_pins(tables["libparts"].get(lib_id, [])),
            {name.removeprefix("field:"): _text(value) for name, value in record.items()
             if name.startswith("field:")})
    nets = []
    for net in projection["net_naming"]:
        uses = []
        for pin in net["pins"]:
            key, _, number = pin.partition(":")
            attributes = tables["pin_attributes"].get(pin, {})
            function = _text(attributes.get("pinfunction"))
            uses.append(PinUse(key, number, function.removesuffix(f"_{number}"),
                               _text(attributes.get("pintype")).removesuffix("+no_connect")))
        nets.append((net["name"], uses))
    return Circuit(parts, nets)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _library_pins(libpart: list[Any]) -> dict[str, str]:
    pins = next((row[1:] for row in libpart if row[0] == "pins"), [])
    names = {}
    for pin in pins:
        attributes = {item[0]: item[1] if len(item) > 1 else "" for item in pin[1:]}
        names[attributes["num"]] = attributes.get("name", "")
    return names


def standard_class(part: Part, pin_count: int) -> str | None:
    """The element class an exact KiCad library symbol states, else ``None``."""
    library = part.lib_id.partition(":")[0]
    if library == "Connector" or library.startswith("Connector_"):
        return "connector"
    table = _TWO_PIN if pin_count == 2 else _MANY_PINS
    return next((name for pattern, name in table.get(library, ())
                 if re.fullmatch(pattern, part.symbol)), None)


class Board:
    """The circuit as nodes, with each part's class and value and each node's stated level."""

    def __init__(self, circuit: Circuit, recorded_classes: dict[str, str] | None = None):
        self.parts, self.nets = circuit.parts, circuit.nets
        self.pins: dict[str, list[tuple[str, int, PinUse]]] = {}
        for index, (_, uses) in enumerate(self.nets):
            for use in uses:
                self.pins.setdefault(use.part, []).append((use.pin, index, use))
        self.classes: dict[str, str] = {}
        self.values: dict[str, Fraction] = {}
        for key, part in self.parts.items():
            count = len(self.pin_numbers(key) | set(part.pin_names))
            name = standard_class(part, count) or (recorded_classes or {}).get(part.lib_id)
            if name:
                self.classes[key] = name
            quantity = {"resistor": "resistance", "capacitor": "capacitance"}.get(name or "")
            value = parse_si_value(part.value, quantity) if quantity else None
            if value is not None:
                self.values[key] = value
        self._up = list(range(len(self.nets)))
        for key, pins in self.pins.items():
            if self.fitted(key) and len(self.pin_numbers(key)) == 2 and self._conducts(key):
                self._up[self.node(pins[0][1])] = self.node(pins[1][1])
        self.members: dict[int, list[int]] = {}
        self.levels: dict[int, set[Fraction]] = {}
        for index, (name, _) in enumerate(self.nets):
            node = self.node(index)
            self.members.setdefault(node, []).append(index)
            level = net_voltage(name)
            self.levels.setdefault(node, set()).update(() if level is None else (level,))

    def pin_numbers(self, key: str) -> set[str]:
        return {pin for pin, _, _ in self.pins.get(key, [])}

    def fitted(self, key: str) -> bool:
        return self.parts[key].fitted

    def _conducts(self, key: str) -> bool:
        name = self.classes.get(key)
        return name in CONDUCTING or name == "resistor" and self.values.get(key) == 0

    def node(self, index: int) -> int:
        while self._up[index] != index:
            index = self._up[index]
        return index

    def uses(self, node: int) -> Iterator[PinUse]:
        for index in self.members[node]:
            yield from self.nets[index][1]

    def names(self, node: int) -> list[str]:
        return sorted(self.nets[index][0] for index in self.members[node])

    def label(self, node: int) -> str:
        return "/".join(self.names(node))

    def _grounded_parts(self, node: int) -> int:
        return len({use.part for use in self.uses(node) if _GROUND_PIN.fullmatch(use.name)})

    def _resembles_ground(self, node: int) -> bool:
        return any(is_ground_net_name(name) for name in self.names(node))

    def ground(self, node: int) -> bool:
        """Named so, or a net whose name says neither a supply nor a voltage and where the ground
        pins of parts meet: two if the name resembles ground (GND_ISO), else three (Earth, a net
        that took its name from a connector pin)."""
        if self.levels[node]:
            return 0 in self.levels[node]
        if self._resembles_ground(node):
            return self._grounded_parts(node) >= 2
        return (not any(resembles_supply_net(name) for name in self.names(node))
                and self._grounded_parts(node) >= 3)

    def unsettled(self, node: int) -> bool:
        """The name resembles a rail's, but nothing on the net bears it out."""
        return not self.ground(node) and not self.supply(node) and (
            self._resembles_ground(node)
            or any(resembles_supply_net(name) for name in self.names(node)))

    def shorted(self, node: int) -> bool:
        """The names on the node say both ground and a voltage."""
        return 0 in self.levels[node] and len(self.levels[node]) > 1

    def supply(self, node: int) -> bool:
        """A net plainly named as a rail, one a power output drives, or one whose name resembles a
        rail's and that feeds a power pin."""
        if self.ground(node):
            return False
        types = {use.electrical_type for use in self.uses(node)}
        return (bool(self.levels[node]) or "power_out" in types
                or any(names_supply_net(name) or "power_in" in types and resembles_supply_net(name)
                       for name in self.names(node)) and not self._resembles_ground(node))

    def others(self, node: int, part: str, pin: str) -> Iterator[tuple[str, set[int]]]:
        """Every other fitted part on the node that is not itself wire, with the nodes at its
        remaining pins."""
        for use in self.uses(node):
            if (use.part, use.pin) == (part, pin) or not self.fitted(use.part) \
                    or self._conducts(use.part):
                continue
            yield use.part, {self.node(index) for number, index, _ in self.pins[use.part]
                             if number != use.pin}

    def two_pin(self, key: str) -> bool:
        return len(self.pin_numbers(key)) == 2

    def opaque(self, key: str) -> bool:
        """Whether the part may join its pins in a way the drawing does not say."""
        name = self.classes.get(key)
        if name is None:
            return len(self.pin_numbers(key)) > 1 and (self.two_pin(key) or all(
                use.electrical_type in _NO_DIRECTION for _, _, use in self.pins[key]))
        return name in OPAQUE

    def signature(self, node: int) -> list[str]:
        """What identifies the node in a recorded answer: a rail by its names, any other node by
        the pins it joins and the values of the parts there, so an answer lapses when what it was
        given for changes."""
        if self.ground(node) or self.supply(node):
            return self.names(node)
        return sorted(f"{use.part}:{use.pin}:{self.classes.get(use.part)}:{self.parts[use.part].value}"
                      for use in self.uses(node))

