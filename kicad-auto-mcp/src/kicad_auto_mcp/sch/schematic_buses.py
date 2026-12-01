"""KiCad NET_SETTINGS bus label syntax and the geometry of one drawn bus.

Member names here are declarations. The project's exported netlist supplies electrical membership.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from ..core.geometry import DisjointSet, point_on_segment
from ..core.sexpr_lite import child, children

# NET_SETTINGS::ParseBusVector / ParseBusGroup, common/project/net_settings.cpp.
# Quoted text and escaped separators are literal. A formatting brace is part of the net name.
_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\\.|[~^_]\{|.', re.DOTALL)
_RANGE = re.compile(r"\[([0-9]+)\.\.([0-9]+)\]([PN+}\-]*)")
_ESCAPE = re.compile(r'\\(.)|"')


def _name(token: str) -> str:
    return _ESCAPE.sub(lambda match: match[1] or "", token)


def _group_tokens(body: str) -> list[str] | None:
    members: list[str] = []
    current: list[str] = []
    depth = 0
    for match in _TOKEN.finditer(body):
        token = match[0]
        if token in ("~{", "^{", "_{"):
            depth += 1
        elif token == "}":
            if depth == 0:
                if match.end() != len(body):
                    return None
                return members + (["".join(current)] if current else [])
            depth -= 1
        elif token in ('"', "{"):
            return None
        elif token in (" ", ","):
            if current:
                members.append("".join(current))
                current.clear()
            continue
        current.append(token)
    return None


def _declaration(label: str) -> tuple[str | None, list[str]] | None:
    depth = 0
    for match in _TOKEN.finditer(label):
        token = match[0]
        if token in ("~{", "^{", "_{"):
            depth += 1
        elif token == "}" and depth:
            depth -= 1
        elif token == "[":
            vector = _RANGE.fullmatch(label, match.start())
            if not vector or vector[3].count("}") != depth:
                return None
            first, last = sorted(map(int, vector.group(1, 2)))
            if first == last:
                return None
            prefix, suffix = _name(label[:match.start()]), vector[3]
            if depth and prefix.endswith(("_{", "^{", "~{")):
                # D_{[1..2]} decorates the indices, whereas ~{BE[0..3]} decorates the name.
                prefix, suffix = prefix[:-2], suffix.replace("}", "")
            return None, [f"{prefix}{i}{suffix}" for i in range(first, last + 1)]
        elif token == "{":
            prefix = _name(label[:match.start()])
            if depth or prefix.endswith("$"):
                return None
            members = _group_tokens(label[match.end():])
            return (prefix + "." if prefix else "", members) if members is not None else None
        elif token in (']', '}', ' ', '"'):
            return None
    return None


# KiCad reports conflicting definitions through ERC. Keep their raw sheet declarations
# readable and leave the derived member list unresolved until the conflict is fixed.
AliasDefinitions = dict[str, list[str] | None]


class _UnresolvedAlias(ValueError):
    pass


def bus_aliases(roots: Iterable[list]) -> AliasDefinitions:
    aliases: AliasDefinitions = {}
    for root in roots:
        for alias in children(root, "bus_alias"):
            name = str(alias[1])
            members = [str(value) for value in (child(alias, "members") or [])[1:]]
            if name not in aliases:
                aliases[name] = members
            elif aliases[name] is not None and set(aliases[name]) != set(members):
                aliases[name] = None
    return aliases


def _declared_members(label: str, aliases: AliasDefinitions, active: tuple[str, ...]) -> list[str] | None:
    if "[" not in label and "{" not in label:
        return None
    label = label.replace("{slash}", "/")
    declaration = _declaration(label)
    if declaration is None:
        return None
    prefix, tokens = declaration
    # Vector members are already scalar names. Only a group member can reference a bus alias.
    if prefix is None:
        return tokens
    members = []
    for token in tokens:
        name = _name(token)
        if name in aliases:
            entries = aliases[name]
            if entries is None or name in active:
                raise _UnresolvedAlias(name)
            names = [value for entry in entries
                     for value in (_declared_members(entry, aliases, (*active, name)) or [_name(entry)])]
        else:
            names = _declared_members(token, aliases, active) or [name]
        members.extend(prefix + member for member in names)
    return members


def bus_declaration(label: str, aliases: AliasDefinitions) -> dict:
    try:
        members = _declared_members(label, aliases, ())
    except _UnresolvedAlias as exc:
        return {"bus_members": None, "unresolved_bus_alias": str(exc)}
    return {"bus_members": members} if members is not None else {}


def bind_bus_geometry(graph: dict[str, list]) -> None:
    """Bind declarations to bus segments and identify each entry's physical contacts on this sheet."""
    buses = graph["buses"]
    if not buses and not graph["bus_entries"]:
        return
    groups = DisjointSet(range(len(buses)))

    def touching(point):
        return [i for i, bus in enumerate(buses) if point_on_segment(point, bus["start"], bus["end"])]

    joins = {tuple(p) for bus in buses for p in (bus["start"], bus["end"])}
    joins.update(tuple(junction["position"]) for junction in graph["junctions"])
    for point in joins:
        hits = touching(point)
        for other in hits[1:]:
            groups.union(hits[0], other)
    declarations: dict[int, list[str]] = {}
    for item in [*graph["labels"], *graph["sheet_pins"]]:
        if "bus_members" in item:
            for group in {groups.find(i) for i in touching(item["position"])}:
                declarations.setdefault(group, []).append(item["uuid"])
    for i, bus in enumerate(buses):
        bus["declaration_uuids"] = declarations.get(groups.find(i), [])
    for entry in graph["bus_entries"]:
        ends = (entry["start"], entry["end"])
        contacts = [(p, touching(p)) for p in ends]
        entry["bus_ends"] = [p for p, hits in contacts if hits]
        entry["bus_uuids"] = [buses[i]["uuid"] for _, hits in contacts for i in hits]
        entry["wire_uuids"] = [wire["uuid"] for wire in graph["wires"]
                                if any(point_on_segment(p, wire["start"], wire["end"])
                                       for p, hits in contacts if not hits)]
