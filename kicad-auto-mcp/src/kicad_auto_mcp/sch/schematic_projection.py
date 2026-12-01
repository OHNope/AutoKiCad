"""Layered projections of a schematic, so freshness can follow what a consumer actually reads.

Fields bind each consumer by its declared read set. KiCad leaves no-connect markers
and PWR_FLAG rails out of that export, so those two are read from the schematic itself.

- connectivity: which pins are joined, which carry a no-connect marker, which nets carry a
  PWR_FLAG. No names.
- net_naming: the name, netclass and any other attribute KiCad attaches to each joined pin set.
- parts: every component, keyed by symbol UUID, so re-annotation reads as a changed reference
  rather than a removed and an added part. UUID is also what binds a board footprint to its
  symbol. Library part records and per-pin types are here too.
- presentation: symbol poses, wires, labels, junctions, no-connect positions and schematic groups.
  It is reported, but no freshness decision rests on it: a caller re-runs whatever a presentation
  change can break. Groups ride in the netlist export but join no pin and change no part; they are
  the frames presentation draws around functional blocks after semantic analysis.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from ..core.sexpr_lite import Symbol, child as _child, loads, text as _text
from ..core.cli import generate_netlist
from .connectivity import marked_no_connect_pins, power_flag_rails
from .field_reads import (
    PROJECTION_SCHEMA, component_libpart, consumer_freshness, consumer_net_names, consumer_parts,
    mechanical_components, read_fingerprint,
)
from ..core.hash_utils import canonical_json_bytes, sha256_ref
from ..core.schematic_files import schematic_snapshot_sha256
from .object_binding import object_ref_id_for_reference
from .schematic_drawing import SchematicDrawing
from .schematic import point_key


PROJECTION_FILE = "schematic_projection.json"
ELECTRICAL_LAYERS = ("connectivity", "net_naming", "parts")
LAYERS = (*ELECTRICAL_LAYERS, "presentation")

# Netlist content that records the export run rather than the circuit: the design header (source
# path, date, tool, title block, and a sheet list that is trivial in single-sheet scope), library
# file locations, the format letter, net numbering, and each component's sheet file path.
_DROPPED_SECTIONS = {"version", "design", "libraries"}
_DROPPED_COMPONENT_PROPERTIES = {"Sheetfile"}
_DIFF_LIMIT = 20


def _atom(value: Any) -> Any:
    return value.value() if isinstance(value, Symbol) else value


def _head(node: Any) -> str:
    return str(_atom(node[0])) if isinstance(node, list) and node else ""


def _plain(node: Any) -> Any:
    """An s-expression as nested JSON lists, losslessly and in source order."""
    return [_plain(item) for item in node] if isinstance(node, list) else _atom(node)


def _flat(items: list[Any]) -> Any:
    plain = [_plain(item) for item in items]
    return plain[0] if len(plain) == 1 and not isinstance(plain[0], list) else plain


def put_unique(record: dict[str, Any], key: str, value: Any) -> None:
    """Store a value without letting a repeated key overwrite an earlier one."""
    slot, index = key, 1
    while slot in record:
        index += 1
        slot = f"{key}#{index}"
    record[slot] = value


def _component(comp: list[Any]) -> tuple[str, dict[str, Any]]:
    sheet = _text(_child(comp, "sheetpath"), "tstamps")
    stamps = sorted(str(_atom(item)) for item in (_child(comp, "tstamps") or [None])[1:])
    record: dict[str, Any] = {}
    for child in comp[1:]:
        head = _head(child)
        if head in {"tstamps", "sheetpath"}:
            continue
        if head == "fields":
            for field in child[1:]:
                if _head(field) == "field":
                    put_unique(record, f"field:{_text(field, 'name')}",
                         _flat([item for item in field[1:] if _head(item) != "name"]))
        elif head == "property":
            name = _text(child, "name")
            if name not in _DROPPED_COMPONENT_PROPERTIES:
                put_unique(record, f"property:{name}", _text(child, "value"))
        else:
            put_unique(record, head, _flat(child[1:]))
    return sheet + "+".join(stamps), record


def _canonical_sorted(values: list[Any]) -> list[Any]:
    return sorted(values, key=canonical_json_bytes)


def _group(group: Any) -> Any:
    """A group with its members as a set: kicad-cli writes them in an order that changes between
    exports of the same file."""
    return [["members", *_canonical_sorted(item[1:])] if _head(item) == "members" else item
            for item in _plain(group)]


def _fingerprint(value: Any) -> str:
    return sha256_ref(canonical_json_bytes(value))


def project_netlist(raw: str, graph: dict[str, Any], pins: list[dict[str, Any]]) -> dict[str, Any]:
    """Project one schematic snapshot from its netlist export, parsed graph and pin locations."""
    root = loads(raw)
    components: dict[str, dict[str, Any]] = {}
    libparts: dict[str, Any] = {}
    sections: dict[str, Any] = {}
    groups: list[Any] = []
    nets_node: list[Any] = []
    for section in root[1:]:
        head = _head(section)
        if head in _DROPPED_SECTIONS:
            continue
        if head == "components":
            for comp in section[1:]:
                if _head(comp) == "comp":
                    key, record = _component(comp)
                    components[key] = record
        elif head == "libparts":
            for part in section[1:]:
                if _head(part) == "libpart":
                    put_unique(libparts, f"{_text(part, 'lib')}:{_text(part, 'part')}", _plain(part[1:]))
        elif head == "nets":
            nets_node = section
        elif head == "groups":
            groups.extend(_group(group) for group in section[1:])
        else:
            put_unique(sections, head, _plain(section[1:]))
    identity = {str(record.get("ref", "")): key for key, record in components.items()}

    def pin_key(reference: str, number: str) -> str:
        # A node naming a reference the components section lacks keeps the reference, marked so it
        # cannot collide with a UUID key.
        return f"{identity.get(reference, '?' + reference)}:{number}"

    nets: list[dict[str, Any]] = []
    pin_attributes: dict[str, Any] = {}
    nets_by_pin = {}
    for net in nets_node[1:]:
        if _head(net) != "net":
            continue
        members: list[str] = []
        attributes: dict[str, Any] = {}
        for child in net[1:]:
            head = _head(child)
            if head in {"code", "name"}:
                continue
            if head == "node":
                reference, number = _text(child, "ref"), _text(child, "pin")
                key = pin_key(reference, number)
                nets_by_pin[reference, number] = _text(net, "name")
                members.append(key)
                extra = {_head(item): _flat(item[1:]) for item in child[1:]
                         if _head(item) not in {"ref", "pin"}}
                if extra:
                    pin_attributes[key] = extra
            else:
                put_unique(attributes, head, _flat(child[1:]))
        nets.append({"pins": sorted(members), "name": _text(net, "name"), "attributes": attributes})
    nets.sort(key=lambda item: item["pins"])

    no_connect = sorted(pin_key(ref, number) for ref, number in marked_no_connect_pins(graph, pins)
                        if ref in identity)
    nets_by_name: dict[str, list[dict[str, Any]]] = {}
    for net in nets:
        nets_by_name.setdefault(net["name"].lstrip("/"), []).append(net)
    power_flags = []
    for rail in power_flag_rails(graph, pins, nets_by_pin).values():
        matches = nets_by_name.get(rail.lstrip("/")) if rail else None
        power_flags.append(matches[0]["pins"] if matches and len(matches) == 1
                           else f"unresolved:{rail}")

    layers = {
        "connectivity": {"nets": [net["pins"] for net in nets], "no_connect_pins": no_connect,
                         "power_flags": _canonical_sorted(power_flags)},
        "net_naming": nets,
        "parts": {"components": components, "libparts": libparts,
                  "pin_attributes": pin_attributes, "sections": sections},
        "presentation": _presentation(graph),
    }
    if groups:
        # Absent when there are none, so a group-free schematic projects as it always has.
        layers["presentation"]["groups"] = _canonical_sorted(groups)
    fingerprints = {layer: _fingerprint(value) for layer, value in layers.items()}
    fingerprints["electrical"] = read_fingerprint(
        {"schema_version": PROJECTION_SCHEMA, **layers}, "semantic_handoff")
    design = next((item for item in root[1:] if _head(item) == "design"), None)
    return {
        "schema_version": PROJECTION_SCHEMA,
        "fingerprints": fingerprints,
        # Display only: the reference each UUID key had in this snapshot.
        "references": {key: str(record.get("ref", "")) for key, record in components.items()},
        "source": {"tool": _text(design, "tool")},
        **layers,
    }


def _presentation(graph: dict[str, Any]) -> dict[str, Any]:
    def position(item: dict[str, Any]) -> list[float] | None:
        return list(point_key(item["position"])) if item.get("position") else None

    def identity(row: dict) -> str:
        scope = row.get("sheet_path", "/")
        stamp = str(row.get("uuid"))
        return scope + "/" + stamp if scope != "/" else stamp

    def coordinates(key, geometry):
        rows = sorted((item.get("sheet_path", "/"), geometry(item)) for item in graph.get(key, []))
        return [value if scope == "/" else [scope, value] for scope, value in rows]

    presentation = {
        "symbols": {
            identity(symbol): {
                "reference": symbol.get("reference"), "position": position(symbol),
                "angle": symbol.get("angle"),
                "properties": [[item.get("name"), position(item), item.get("visible")]
                               for item in symbol.get("properties", [])],
            }
            for symbol in graph.get("symbols", [])
        },
        "labels": {identity(label): [label.get("label_type"), label.get("text"), position(label)]
                   for label in graph.get("labels", [])},
        "wires": coordinates("wires", lambda row: sorted(list(point_key(row[key])) for key in ("start", "end"))),
        "junctions": coordinates("junctions", position),
        "no_connects": coordinates("no_connects", position),
    }
    fields = {"sheets": ("name", "file", "position", "size"), "sheet_pins": ("name", "direction", "position"),
              "buses": ("start", "end"), "bus_entries": ("start", "end"), "bus_aliases": ("name", "members")}
    for key, properties in fields.items():
        if graph.get(key):
            presentation[key] = _canonical_sorted([[row["sheet_path"], *[row[prop] for prop in properties]]
                                                    for row in graph[key]])
    return presentation


def schematic_projection(schematic: Path) -> dict[str, Any]:
    """Project the schematic on disk; KiCad's netlist export is the electrical authority."""
    drawing = SchematicDrawing.read(schematic)
    netlist = generate_netlist(schematic)
    if drawing.graph["snapshot_ref"] != schematic_snapshot_sha256(schematic):
        raise ValueError("schematic changed during projection")
    return project_netlist(netlist["raw"], drawing.graph, drawing.pins)


TOPOLOGY_SPEC_SCHEMA = "topology_spec.v1"
#: Part fields that carry a manufacturer part number, in the order KiCad projects spell them.
_MPN_FIELDS = ("MPN", "Manufacturer_Part_Number", "Manufacturer Part Number", "MFR_PN")


def _field_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def topology_spec_items(projection: dict[str, Any]) -> list[dict[str, Any]]:
    """The as-built topology of one projection, keyed by reference: ``topology_spec.v1`` items.

    Components, then every KiCad net with its pins, then no-connect pins, then PWR_FLAG nets.
    """
    references = projection["references"]
    components = projection["parts"]["components"]
    attributes = projection["parts"]["pin_attributes"]

    def pin_of(pin: str) -> dict[str, Any]:
        key, _, number = pin.rpartition(":")
        return {"reference": references.get(key, key.lstrip("?")), "pin": number}

    def node(pin: str) -> dict[str, Any]:
        row = pin_of(pin)
        extra = attributes.get(pin) or {}
        if _field_text(extra.get("pinfunction")):
            row["pin_function"] = extra["pinfunction"]
        if _field_text(extra.get("pintype")):
            row["pin_type"] = extra["pintype"]
        return row

    def by_reference(row: dict[str, Any]) -> tuple[str, str]:
        return row["reference"], row.get("pin", "")

    items: list[dict[str, Any]] = []
    for key in sorted(components, key=lambda item: references.get(item, item)):
        record = components[key]
        reference = str(record.get("ref") or "")
        items.append({
            "kind": "component", "object_ref_id": object_ref_id_for_reference(reference),
            "reference": reference, "lib_id": component_libpart(record),
            "value": str(record.get("value") or ""),
            "footprint": _field_text(record.get("footprint")),
            "mpn": next((_field_text(record.get(f"field:{name}")) for name in _MPN_FIELDS
                         if _field_text(record.get(f"field:{name}"))), None),
        })
    name_of_pins: dict[tuple[str, ...], str] = {}
    for net in sorted(projection["net_naming"], key=lambda item: item["name"]):
        name_of_pins[tuple(net["pins"])] = net["name"]
        items.append({"kind": "net", "name": net["name"],
                      "nodes": sorted((node(pin) for pin in net["pins"]), key=by_reference)})
    items.extend(sorted(({"kind": "no_connect", **pin_of(pin)}
                         for pin in projection["connectivity"]["no_connect_pins"]),
                        key=by_reference))
    flagged = {name_of_pins.get(tuple(flag), "") if isinstance(flag, list)
               else str(flag).removeprefix("unresolved:")
               for flag in projection["connectivity"]["power_flags"]}
    items.extend({"kind": "power_flag", "net": name} for name in sorted(flagged) if name)
    return items


def topology_spec_document(schematic: Path, generation_id: str) -> dict[str, Any]:
    """``topology_spec.v1`` for the schematic on disk, bound to its bytes and electrical layers."""
    projection = schematic_projection(schematic)
    return {
        "schema_version": TOPOLOGY_SPEC_SCHEMA, "generation_id": generation_id,
        "source": {"producer": "build_topology_write_receipt",
                   "schematic_sha256": schematic_snapshot_sha256(schematic),
                   "electrical_fingerprint": projection["fingerprints"]["electrical"]},
        "items": topology_spec_items(projection),
    }


def projection_bytes(projection: dict[str, Any]) -> bytes:
    """The exact bytes a projection artifact is written and hashed as."""
    return canonical_json_bytes(projection)


def component_uuids(key: str) -> list[str]:
    """The symbol UUIDs a component key was built from (one per unit)."""
    return key.rsplit("/", 1)[-1].split("+")


def _component_of(pin: str) -> str:
    return pin.partition(":")[0]


def capped_items(items: list[Any], limit: int) -> dict[str, Any]:
    return {"count": len(items), "items": items[:limit]}


def diff_schematic_projections(before: dict[str, Any], after: dict[str, Any],
                               consumer: str, limit: int = _DIFF_LIMIT) -> dict[str, Any]:
    """Say which layers differ and, for each, what changed in terms a reviewer can act on."""
    changed = [layer for layer in LAYERS
               if before["fingerprints"].get(layer) != after["fingerprints"].get(layer)]
    references = {**before.get("references", {}), **after.get("references", {})}

    def label(pin: str) -> str:
        component, _, number = pin.partition(":")
        return f"{references.get(component, component)}.{number}"

    result: dict[str, Any] = {
        **consumer_freshness(before, after, consumer),
        "changed_layers": changed,
    }
    # Component keys an electrical change touches, so a consumer bound to symbol UUIDs can tell
    # which of its objects are affected. A net that only gained or lost a member marks that member,
    # not every component already on the net.
    affected: set[str] = set()
    if "parts" in changed:
        result["parts"] = drop_empty_categories(_parts_diff(before["parts"], after["parts"], limit, affected))
    if "connectivity" in changed:
        result["connectivity"] = drop_empty_categories(_connectivity_diff(before, after, label, limit,
                                                             affected))
    if "net_naming" in changed:
        result["net_naming"] = drop_empty_categories(_naming_diff(before["net_naming"], after["net_naming"],
                                                     limit, affected))
    if "presentation" in changed:
        result["presentation"] = drop_empty_categories(_presentation_diff(before["presentation"],
                                                             after["presentation"], limit))
    if affected:
        result["affected_components"] = {key: references.get(key, key)
                                          for key in sorted(affected)}
    if not result["fresh"]:
        added = mechanical_additions(before, after, consumer)
        if added is not None:
            result["mechanical_additions"] = added
    return result


def mechanical_additions(before: dict[str, Any], after: dict[str, Any], consumer: str) -> dict[str, Any] | None:
    """The added components, when adding them is the only electrical change; otherwise None.

    A mechanical part such as a pinless mounting hole joins no net, so the circuit a review or a
    semantic analysis read is still the circuit on disk. The test is strict: connectivity and net
    naming are unchanged (KiCad exports every pin, connected or not, as a net node, so an added
    part with any pin fails here), every existing component is unchanged, and a library part that
    appeared serves only the added components and declares no pins.
    """
    if (before["connectivity"] != after["connectivity"] or
            consumer_net_names(before, consumer) != consumer_net_names(after, consumer)):
        return None
    old, new = consumer_parts(before, consumer), consumer_parts(after, consumer)
    if old["pin_attributes"] != new["pin_attributes"] or old["sections"] != new["sections"]:
        return None
    components_before, components_after = old["components"], new["components"]
    added = sorted(components_after.keys() - components_before.keys())
    if not added or any(components_before[key] != components_after.get(key)
                        for key in components_before):
        return None
    mechanical = mechanical_components(after)
    if not set(added) <= mechanical.keys():
        return None
    added_libparts = {mechanical[key] for key in added}
    if any(new["libparts"].get(name) != part for name, part in old["libparts"].items()):
        return None
    if new["libparts"].keys() - old["libparts"].keys() - added_libparts:
        return None
    return {"component_keys": added,
            "references": sorted(str(components_after[key].get("ref", "")) for key in added)}


def drop_empty_categories(value: Any) -> Any:
    """Drop empty categories so a diff names only what changed."""
    if not isinstance(value, dict):
        return value
    if set(value) == {"count", "items"}:
        return value if value["count"] else None
    kept = {key: drop_empty_categories(item) for key, item in value.items()}
    return {key: item for key, item in kept.items() if item not in (None, 0, {}, [])}


def _parts_diff(before: dict[str, Any], after: dict[str, Any], limit: int,
                affected: set[str]) -> dict[str, Any]:
    old, new = before["components"], after["components"]
    affected.update(old.keys() ^ new.keys())
    changes = []
    for key in sorted(old.keys() & new.keys()):
        if old[key] == new[key]:
            continue
        affected.add(key)
        fields: dict[str, Any] = {}
        for name in sorted(old[key].keys() | new[key].keys()):
            was, now = old[key].get(name), new[key].get(name)
            if was == now:
                continue
            # Short scalar values are shown; anything structural is named only.
            small = all(value is None or (isinstance(value, str) and len(value) <= 80)
                        for value in (was, now))
            fields[name] = [was, now] if small else "changed"
        changes.append({"reference": new[key].get("ref") or old[key].get("ref"),
                        "fields": fields})
    result = {
        "added": capped_items(sorted(str(new[key].get("ref")) for key in new.keys() - old.keys()),
                         limit),
        "removed": capped_items(sorted(str(old[key].get("ref")) for key in old.keys() - new.keys()),
                           limit),
        "changed": capped_items(changes, limit),
    }
    for section in ("libparts", "pin_attributes", "sections"):
        keys = sorted(name for name in before[section].keys() | after[section].keys()
                      if before[section].get(name) != after[section].get(name))
        if keys:
            result[section] = capped_items(keys, limit)
        if section == "libparts":
            affected.update(key for components in (old, new) for key, record in components.items()
                            if component_libpart(record) in keys)
        elif section == "pin_attributes":
            affected.update(_component_of(pin) for pin in keys)
    return result


def _connectivity_diff(before: dict[str, Any], after: dict[str, Any], label: Any,
                       limit: int, affected: set[str]) -> dict[str, Any]:
    names_before = {tuple(net["pins"]): net["name"] for net in before["net_naming"]}
    names_after = {tuple(net["pins"]): net["name"] for net in after["net_naming"]}
    gone = sorted(set(names_before) - set(names_after), key=len, reverse=True)
    new = set(names_after) - set(names_before)
    reshaped, removed = [], []
    for old in gone:
        match = max(new, key=lambda candidate: (len(set(candidate) & set(old)), candidate),
                    default=None)
        if match is None or not set(match) & set(old):
            affected.update(_component_of(pin) for pin in old)
            removed.append({"net": names_before[old], "pins": [label(pin) for pin in old]})
            continue
        new.discard(match)
        affected.update(_component_of(pin) for pin in set(match) ^ set(old))
        reshaped.append({"before": names_before[old], "after": names_after[match],
                         "pins_added": [label(pin) for pin in sorted(set(match) - set(old))],
                         "pins_removed": [label(pin) for pin in sorted(set(old) - set(match))]})
    added = [{"net": names_after[pins], "pins": [label(pin) for pin in pins]}
             for pins in sorted(new)]
    affected.update(_component_of(pin) for pins in new for pin in pins)
    old_marked = set(before["connectivity"]["no_connect_pins"])
    new_marked = set(after["connectivity"]["no_connect_pins"])
    affected.update(_component_of(pin) for pin in old_marked ^ new_marked)
    result = {"nets_changed": capped_items(reshaped, limit), "nets_removed": capped_items(removed, limit),
              "nets_added": capped_items(added, limit),
              "no_connect_added": capped_items([label(pin) for pin in sorted(new_marked - old_marked)],
                                          limit),
              "no_connect_removed": capped_items([label(pin)
                                             for pin in sorted(old_marked - new_marked)], limit)}
    if before["connectivity"]["power_flags"] != after["connectivity"]["power_flags"]:
        result["power_flags_changed"] = True
    return result


def _naming_diff(before: list[dict[str, Any]], after: list[dict[str, Any]],
                 limit: int, affected: set[str]) -> dict[str, Any]:
    old = {tuple(net["pins"]): net for net in before}
    renamed, reclassed = [], []
    for net in after:
        previous = old.get(tuple(net["pins"]))
        if previous is None:
            continue
        if previous == net:
            continue
        affected.update(_component_of(pin) for pin in net["pins"])
        if previous["name"] != net["name"]:
            renamed.append({"before": previous["name"], "after": net["name"]})
        if previous["attributes"] != net["attributes"]:
            reclassed.append({"net": net["name"], "before": previous["attributes"],
                              "after": net["attributes"]})
    return {"renamed": capped_items(renamed, limit), "attributes_changed": capped_items(reclassed, limit)}


def _presentation_diff(before: dict[str, Any], after: dict[str, Any],
                       limit: int) -> dict[str, Any]:
    def keyed(old: dict[str, Any], new: dict[str, Any], name: Any) -> dict[str, Any]:
        return {"added": capped_items(sorted(str(name(new[key])) for key in new.keys() - old.keys()),
                                 limit),
                "removed": capped_items(sorted(str(name(old[key]))
                                          for key in old.keys() - new.keys()), limit),
                "changed": capped_items(sorted(str(name(new[key])) for key in old.keys() & new.keys()
                                          if old[key] != new[key]), limit)}

    def multiset(old: list[Any], new: list[Any]) -> dict[str, int]:
        was, now = Counter(map(canonical_json_bytes, old)), Counter(map(canonical_json_bytes, new))
        return {"added": sum((now - was).values()), "removed": sum((was - now).values())}

    return {
        "symbols": keyed(before["symbols"], after["symbols"], lambda item: item["reference"]),
        "labels": keyed(before["labels"], after["labels"], lambda item: item[1]),
        "wires": multiset(before["wires"], after["wires"]),
        "junctions": multiset(before["junctions"], after["junctions"]),
        "no_connects": multiset(before["no_connects"], after["no_connects"]),
        **{key: multiset(before.get(key, []), after.get(key, []))
           for key in ("groups", "sheets", "sheet_pins", "buses", "bus_entries", "bus_aliases")},
    }
