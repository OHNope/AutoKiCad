"""Closure of the declared signal paths (``pcb_guidance.v3`` ``signal_paths``) against the
interface intent (``signal_intent.v1``) and the analysed netlist.

Programs never classify a signal or a part here.  The AI declares every path, every series part
and every non-series passive; this module checks only that nothing is left undeclared and that
every declaration resolves on the netlist.  Closure has two sides:

* required-interface-path coverage: every member signal of every declared interface has a
  signal path (a direct path declares ``series_elements: []``);
* suspect-passive coverage: every two-pin passive (``component_roles`` ``role = passive``)
  between two different non-power nets is a series element or branch of some path, or is listed
  in ``non_series_passives``.

A missing declaration is ``unknown``, never a pass; a declaration that does not resolve (unknown
pin, broken driver -> series chain -> receiver connection, a part from another circuit) is an
error.  When the declared paths disagree with the intent, the finding names the step to go back
to: ``stage_4_topology`` when the netlist does not realise the intent, ``requirements`` when the
intent itself disagrees with the declared path.  Owners are never changed silently.
"""

from __future__ import annotations

from typing import Any

from .component_roles import role_records

#: Where a conflict sends the workflow back to.
RETURN_TO_TOPOLOGY = "stage_4_topology"
RETURN_TO_REQUIREMENTS = "requirements"


def _finding(code: str, subject: str, message: str, return_to: str | None = None
             ) -> dict[str, Any]:
    finding = {"code": code, "subject": subject, "message": message}
    if return_to is not None:
        finding["return_to"] = return_to
    return finding


def _net_key(name: Any) -> str:
    return str(name or "").lstrip("/")


def projection_pin_nets(projection: dict[str, Any]) -> list[dict[str, Any]]:
    """The nets of a ``schematic_projection`` with pins spelled as ``<reference>.<pin>`` aliases."""
    references = projection.get("references") or {}
    nets = []
    for net in projection.get("net_naming") or []:
        pins = []
        for key in net.get("pins") or []:
            identity, _, number = str(key).rpartition(":")
            reference = references.get(identity) or identity.lstrip("?")
            pins.append(f"{reference}.{number}")
        nets.append({"name": _net_key(net.get("name")), "pins": sorted(pins)})
    return nets


def power_tree_nets(power_tree: dict[str, Any] | None) -> set[str] | None:
    """Power and ground nets the semantic ``power_tree`` names; ``None`` without a tree."""
    if not isinstance(power_tree, dict):
        return None
    nets = {_net_key(rail.get("net")) for rail in power_tree.get("rails") or []
            if isinstance(rail, dict) and rail.get("net")}
    if power_tree.get("ground_net"):
        nets.add(_net_key(power_tree["ground_net"]))
    return nets


class _Netlist:
    def __init__(self, nets: list[dict[str, Any]]) -> None:
        self.net_of: dict[str, str] = {}
        self.duplicate: set[str] = set()
        self.pins_of_ref: dict[str, list[str]] = {}
        for net in nets:
            for pin in net.get("pins") or []:
                if pin in self.net_of:
                    self.duplicate.add(pin)
                self.net_of[pin] = _net_key(net.get("name"))
                reference, _, number = pin.rpartition(".")
                self.pins_of_ref.setdefault(reference, []).append(number)

    def resolve(self, alias: Any) -> str | None:
        if not isinstance(alias, str) or alias in self.duplicate:
            return None
        return self.net_of.get(alias)


def _resolve_path(path: dict[str, Any], netlist: _Netlist, label: str
                  ) -> tuple[list[str], list[dict[str, Any]]]:
    """The nets a path traverses, driver side first, and its resolution errors."""
    errors: list[dict[str, Any]] = []
    origin = path.get("driver") if path.get("direction") == "unidirectional" else path.get("host")
    current = netlist.resolve(origin)
    if current is None:
        errors.append(_finding("unresolved_pin", label,
                               f"{origin!r} does not resolve to exactly one schematic pin"))
        return [], errors
    traversed = [current]
    for index, element in enumerate(path.get("series_elements") or []):
        reference, pin = str(element.get("ref")), str(element.get("driver_side_pin"))
        pins = netlist.pins_of_ref.get(reference)
        where = f"{label}.series_elements[{index}]"
        if not pins:
            errors.append(_finding("unknown_part", where, f"{reference} is not on the netlist"))
            return traversed, errors
        if len(pins) != 2:
            errors.append(_finding("series_part_not_two_pin", where,
                                   f"{reference} has {len(pins)} connected pins, not 2"))
            return traversed, errors
        if netlist.resolve(f"{reference}.{pin}") != current:
            errors.append(_finding(
                "series_chain_broken", where,
                f"{reference}.{pin} is not on net {current!r} reached from the driver side; the "
                "part belongs to another circuit or the chain order is wrong"))
            return traversed, errors
        other = next(number for number in pins if number != pin)
        current = netlist.resolve(f"{reference}.{other}")
        if current is None:
            errors.append(_finding("unresolved_pin", where, f"{reference}.{other} does not resolve"))
            return traversed, errors
        traversed.append(current)
    for receiver in path.get("receivers") or []:
        net = netlist.resolve(receiver)
        if net is None:
            errors.append(_finding("unresolved_pin", label,
                                   f"receiver {receiver!r} does not resolve to a schematic pin"))
        elif net != current:
            errors.append(_finding("receiver_not_connected", label,
                                   f"receiver {receiver} is on {net!r}, not on {current!r} where "
                                   "the series chain ends"))
    return traversed, errors


def signal_path_closure(guidance: dict[str, Any], signal_intent: dict[str, Any] | None,
                        component_roles: dict[str, Any] | None, nets: list[dict[str, Any]],
                        power_nets: set[str] | None) -> dict[str, Any]:
    """Two-sided closure of ``guidance["signal_paths"]``.

    ``nets`` are the analysed circuit's nets as ``{"name", "pins": ["U1.27", ...]}``
    (:func:`projection_pin_nets`); ``power_nets`` come from the semantic power tree
    (:func:`power_tree_nets`), ``None`` when there is none.  ``status`` is ``pass`` only with no
    error, no conflict and nothing unknown; ``fail`` with any error or conflict; else
    ``unknown``.
    """
    netlist = _Netlist(nets)
    errors: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    paths = [path for path in guidance.get("signal_paths") or [] if isinstance(path, dict)]
    by_id: dict[str, dict[str, Any]] = {}
    path_nets: dict[str, list[str]] = {}
    declared_refs: set[str] = set()
    for index, path in enumerate(paths):
        path_id = str(path.get("path_id"))
        label = f"signal_paths[{index}] ({path_id})"
        if path_id in by_id:
            errors.append(_finding("duplicate_path_id", label, f"path_id {path_id} repeats"))
            continue
        by_id[path_id] = path
        traversed, path_errors = _resolve_path(path, netlist, label)
        errors.extend(path_errors)
        path_nets[path_id] = traversed
        declared_refs.update(str(item.get("ref")) for item in path.get("series_elements") or [])
        for branch in path.get("branches") or []:
            reference = str(branch.get("ref"))
            declared_refs.add(reference)
            attached = {netlist.resolve(f"{reference}.{pin}")
                        for pin in netlist.pins_of_ref.get(reference, [])}
            if not attached & set(traversed):
                errors.append(_finding("branch_not_attached", label,
                                       f"branch {reference} has no pin on the path's nets"))
    for path_id, path in by_id.items():
        group = path.get("match_group")
        if not isinstance(group, dict):
            continue
        reference = by_id.get(str(group.get("reference_path")))
        if reference is None:
            errors.append(_finding("match_group_reference_missing", path_id,
                                   f"reference_path {group.get('reference_path')!r} is not a "
                                   "declared path"))
        elif (reference.get("match_group") or {}).get("group_id") != group.get("group_id"):
            errors.append(_finding("match_group_reference_outside_group", path_id,
                                   f"reference path {group['reference_path']} is not in group "
                                   f"{group.get('group_id')}"))

    for item in guidance.get("non_series_passives") or []:
        if isinstance(item, dict):
            if str(item.get("ref")) not in netlist.pins_of_ref:
                errors.append(_finding("unknown_part", "non_series_passives",
                                       f"{item.get('ref')} is not on the netlist"))
            declared_refs.add(str(item.get("ref")))

    # Side 1: every member signal of every declared interface has a path.
    interfaces = (signal_intent or {}).get("interfaces")
    if signal_intent is None or not isinstance(interfaces, list):
        unknown.append(_finding("signal_intent_missing", "signal_intent",
                                "no interface intent: required-path coverage cannot be checked"))
        interfaces = []
    for interface in interfaces:
        interface_id = str(interface.get("interface_id"))
        groups = {str(group.get("group_id")): group
                  for group in interface.get("match_groups") or [] if isinstance(group, dict)}
        for signal in interface.get("signals") or []:
            name = _net_key(signal.get("signal"))
            subject = f"{interface_id}.{name}"
            covering = [path_id for path_id, traversed in path_nets.items() if name in traversed]
            if not covering:
                unknown.append(_finding("interface_signal_undeclared", subject,
                                        f"interface {interface_id} signal {name} has no signal "
                                        "path (a direct path declares series_elements: [])"))
                continue
            path = by_id[covering[0]]
            for field in ("class", "direction"):
                if path.get(field) != signal.get(field):
                    conflicts.append(_finding(
                        "intent_path_mismatch", subject,
                        f"path {covering[0]} declares {field} {path.get(field)!r}, the intent "
                        f"{signal.get(field)!r}", RETURN_TO_REQUIREMENTS))
            declared = {str(item.get("ref")): item for item in path.get("series_elements") or []}
            for part in signal.get("series_parts") or []:
                reference = str(part.get("ref"))
                element = declared.get(reference)
                if element is None:
                    on_path = {netlist.resolve(f"{reference}.{pin}")
                               for pin in netlist.pins_of_ref.get(reference, [])}
                    if len(on_path & set(path_nets[covering[0]])) < 2:
                        conflicts.append(_finding(
                            "intent_series_part_not_in_topology", subject,
                            f"the intent puts {reference} in series on {name}, but the netlist "
                            "does not", RETURN_TO_TOPOLOGY))
                    else:
                        unknown.append(_finding(
                            "intent_series_part_undeclared", subject,
                            f"{reference} sits in series on {name} but path {covering[0]} does "
                            "not declare it"))
                elif element.get("placement") != part.get("placement"):
                    conflicts.append(_finding(
                        "intent_placement_mismatch", subject,
                        f"{reference}: path declares {element.get('placement')!r}, the intent "
                        f"{part.get('placement')!r}", RETURN_TO_REQUIREMENTS))
            group_id = signal.get("match_group")
            if group_id is not None:
                group = groups.get(str(group_id))
                declared_group = path.get("match_group") or {}
                if group is None:
                    errors.append(_finding("match_group_undefined", subject,
                                           f"intent names undefined match group {group_id}"))
                elif declared_group.get("group_id") != group_id:
                    unknown.append(_finding("match_group_undeclared", subject,
                                            f"path {covering[0]} does not join match group "
                                            f"{group_id}"))
                elif declared_group.get("window_mm") != group.get("window_mm"):
                    conflicts.append(_finding(
                        "intent_match_window_mismatch", subject,
                        f"path window {declared_group.get('window_mm')} mm, intent "
                        f"{group.get('window_mm')} mm", RETURN_TO_REQUIREMENTS))

    # Side 2: every suspect two-pin passive is declared.  Telling a signal net from a power net
    # needs the power tree, but only for an undeclared passive that sits between two nets.
    records = role_records(component_roles)
    candidates: list[tuple[str, set[str]]] = []
    for reference in sorted(reference for reference, record in records.items()
                            if record.get("role") == "passive"):
        pins = netlist.pins_of_ref.get(reference, [])
        if len(pins) != 2:
            continue
        pin_nets = {netlist.resolve(f"{reference}.{pin}") for pin in pins}
        if len(pin_nets) == 2 and None not in pin_nets and reference not in declared_refs:
            candidates.append((reference, pin_nets))
    if candidates and power_nets is None:
        unknown.append(_finding("power_tree_missing", "power_tree",
                                "no semantic power_tree: power nets cannot be told apart, so "
                                "suspect passives cannot be checked"))
    for reference, pin_nets in candidates if power_nets is not None else []:
        if pin_nets & power_nets:
            continue
        unknown.append(_finding(
            "suspect_passive_undeclared", reference,
            f"{reference} joins {' and '.join(sorted(pin_nets))}: declare it in a signal "
            "path or in non_series_passives"))

    status = "fail" if errors or conflicts else "unknown" if unknown else "pass"
    return {"status": status, "closed": status == "pass", "errors": errors,
            "conflicts": conflicts, "unknown": unknown, "path_count": len(by_id)}


def signal_path_gap_text(closure: dict[str, Any]) -> str:
    """One line naming every open item, for scope gaps and error messages."""
    return "; ".join(f"{item['subject']}: {item['message']}" for key in
                     ("errors", "conflicts", "unknown") for item in closure[key])
