from __future__ import annotations

from collections import Counter
from itertools import combinations
import json
import re
from pathlib import Path
from typing import Any, Iterable, get_args

from .. import __version__
from ..core.errors import KicadAutoError
from ..core.outcome import CheckEvidence
from ..core.cli import (generate_netlist, run_erc, schematic_format_version,
                        schematic_provider_cache_key)
from .connectivity import (CONTRACT_SCHEMA_VERSION, contract_expected_nc_pins, graph_connectivity_findings,
                           repeated_signal_pin_groups)
from .footprint_pad_roles import (grounded_hold_down_findings, load_library_manifest,
                                 manifest_footprint_library_id,
                                 pad_net_findings, shared_number_mechanical_pads)
from .pins import list_pin_locations
from .presentation import lint_schematic_presentation
from .library import footprint_info, symbol_info, validate_symbol_footprint_data
from .library_index import library_index_status
from ..core.profiling import mark_cache_hit
from .schematic import editor_lock_files, load, point_key, property_value, read_graph
from ..core.sexpr_lite import child as _first, children as _children, text as _text_of
from ..core.snapshot_refs import snapshot_matches
from ..core.hash_utils import cached_file_sha256, canonical_json_sha256, file_sha256, sha256_ref
from ..core.library_tables import exact_library_item, resolve_effective_library_tables
from ..core.geometry import point_on_segment
from ..core.models import SliceSection


_EVIDENCE_CACHE: dict[tuple[str, str, str | None, str | None], dict[str, Any]] = {}
_EVIDENCE_CACHE_LIMIT = 4


def _flow_through_same_net_findings(
    path: Path, graph: dict[str, Any], pins: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Find passive, opposite-side pin pairs that were collapsed onto one net.

    A pair with the same pin name and passive electrical type on opposite sides of a symbol is
    the library-level signature of a flow-through device (ESD arrays, common-mode chokes and
    series passives).  Once both pins land on one KiCad net, the schematic has lost the two-sided
    path needed to express the device's topology.  This is deliberately based on the native
    symbol geometry and exported netlist; names, reference prefixes and nearby graphics are not
    used as evidence.
    """
    # Repeated rail pins (for example a module's GND thermal and header pads) are
    # deliberately common-node terminals, not a two-sided series path.
    rail_pin_names = {"GND", "VSS", "VDD", "VCC", "VIN", "VOUT", "VBAT", "3V3", "5V", "+3V3", "+5V"}
    pin_by_component: dict[str, list[dict[str, Any]]] = {}
    for pin in pins:
        if pin.get("type") != "passive":
            continue
        pin_by_component.setdefault(str(pin.get("reference") or ""), []).append(pin)
    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for component_pins in pin_by_component.values():
        # Stacked common-node pins can share the endpoint of a signal pin. Keep
        # them in the position counts even though rail pins are not flow-through
        # candidates themselves; otherwise the remaining pair looks falsely
        # like a two-terminal series path.
        position_counts = Counter(point_key(pin["position"]) for pin in component_pins)
        candidate_pins = [
            pin for pin in component_pins
            if (str(pin.get("name") or "").strip()
                and str(pin.get("name") or "").strip().upper() not in rail_pin_names)
        ]
        for left, right in combinations(candidate_pins, 2):
            if str(left.get("name")) != str(right.get("name")):
                continue
            left_position = point_key(left["position"])
            right_position = point_key(right["position"])
            # A co-located pin is a stacked/duplicate declaration, not a side-to-side path.  Do
            # not pair it with a distinct opposite-side pin either: a common-node symbol may have
            # one visible pin stacked with another electrical pin at the same endpoint.
            if (left_position == right_position or position_counts[left_position] > 1
                    or position_counts[right_position] > 1):
                continue
            left_angle = int(left.get("outward_angle", 0)) % 360
            right_angle = int(right.get("outward_angle", 0)) % 360
            if (left_angle - right_angle) % 360 != 180:
                continue
            candidates.append((left, right))
    if not candidates:
        return []

    netlist = generate_netlist(path)
    if not netlist.get("success"):
        return []
    nets_by_pin: dict[tuple[str, str], str] = {}
    for net in netlist.get("topology", {}).get("nets", []):
        net_name = str(net.get("name") or "")
        for node in net.get("nodes", []):
            key = (str(node.get("reference") or ""), str(node.get("pin") or ""))
            nets_by_pin[key] = net_name
    findings: list[dict[str, Any]] = []
    for left, right in candidates:
        left_key = (str(left.get("reference") or ""), str(left.get("number") or ""))
        right_key = (str(right.get("reference") or ""), str(right.get("number") or ""))
        left_net = nets_by_pin.get(left_key)
        right_net = nets_by_pin.get(right_key)
        if not left_net or left_net != right_net:
            continue
        symbol_ref = str(left.get("reference") or "")
        symbol = next((item for item in graph.get("symbols", [])
                       if str(item.get("reference") or "") == symbol_ref), {})
        object_refs = [symbol.get("mcp_ref"), left.get("mcp_ref"), right.get("mcp_ref")]
        findings.append({
            "code": "flow_through_same_net",
            "rule_id": "schematic.flow_through.same_net",
            "severity": "error",
            "blocking": True,
            "level": "must",
            "authority": "deterministic_topology",
            "checkability": "schematic",
            "object_refs": [ref for ref in object_refs if isinstance(ref, dict)],
            "reference": symbol_ref,
            "pins": [str(left.get("number")), str(right.get("number"))],
            "pin_name": str(left.get("name")),
            "net": left_net,
            "reason": (
                "same-name passive pins on opposite sides of a symbol are on one net; "
                "a flow-through device must retain separate upstream and downstream nets"
            ),
        })
    return findings


def _repeated_signal_pin_findings(
    path: Path, graph: dict[str, Any], pins: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Advisory form of the connectivity contract's ``repeated_signal_pin`` gate.

    Review has no contract to read a ``repeated_pin_reason`` from, so it only warns; generation
    blocks on the same groups until one pin is chosen or the reason is declared.
    """
    # With every pin on one placeholder net the groups are the candidates; export the netlist
    # only when one exists.
    if not repeated_signal_pin_groups(pins, {(str(pin["reference"]), str(pin["number"])): "?"
                                             for pin in pins}):
        return []
    nets_by_pin = _nets_by_pin(path)
    if nets_by_pin is None:
        return []
    symbol_refs = {str(item.get("reference") or ""): item.get("mcp_ref") for item in graph["symbols"]}
    findings: list[dict[str, Any]] = []
    for group in repeated_signal_pin_groups(pins, nets_by_pin):
        object_refs = [symbol_refs.get(group["reference"]), *group["pin_refs"]]
        findings.append({
            "code": "repeated_signal_pin_same_net",
            "rule_id": "schematic.repeated_signal_pin.same_net",
            "severity": "warning", "blocking": False, "level": "should",
            "authority": "deterministic_topology", "checkability": "schematic",
            "object_refs": [ref for ref in object_refs if isinstance(ref, dict)],
            "reference": group["reference"], "pins": group["pins"],
            "pin_name": group["pin_name"], "net": group["net"],
            "reason": ("same-name bidirectional pins of one symbol share a net; a part that "
                       "brings one signal out twice joins them inside, so one connection is "
                       "enough unless the datasheet asks for every pin"),
            "suggested_action": ("mark all but one of these pins no-connect, or declare "
                                 "repeated_pin_reason on a required_pins item in the "
                                 "connectivity contract"),
        })
    return findings


def _nets_by_pin(path: Path) -> dict[tuple[str, str], str] | None:
    netlist = generate_netlist(path)
    if not netlist.get("success"):
        return None
    return {(str(node.get("reference") or ""), str(node.get("pin") or "")): str(net.get("name") or "")
            for net in netlist.get("topology", {}).get("nets", []) for node in net.get("nodes", [])}


def _hold_down_footprints(manifest: dict[str, Any] | None) -> tuple[str, ...]:
    return tuple(manifest_footprint_library_id(entry)
                 for entry in (manifest or {}).get("footprints", []) or []
                 if isinstance(entry, dict) and entry.get("grounded_hold_down_lands"))


def schematic_validation_cache_key(
    path: Path, *, relocating: bool = False, root_bytes: bytes | None = None,
) -> tuple[str, str]:
    """Bind full validation to the native check inputs and static library evidence."""
    path = path.resolve()
    manifest, manifest_path = load_library_manifest(path.parent)
    _, native = schematic_provider_cache_key(path, extra_footprints=_hold_down_footprints(manifest),
                                             relocating=relocating, root_bytes=root_bytes)
    dependencies = {
        "native": native,
        "manifest": cached_file_sha256(manifest_path) if manifest_path.is_file() else None,
    }
    if not relocating:
        dependencies["indexes"] = {kind: library_index_status(kind, path)["library_index_hash"]
                                   for kind in ("symbol", "footprint")}
    return str(path), canonical_json_sha256(dependencies)


def ensure_schematic_validation_inputs(path: Path, key: tuple[str, str]) -> None:
    if schematic_validation_cache_key(path) != key:
        raise KicadAutoError("stale_snapshot", "schematic validation inputs changed during checks",
                             schematic_path=str(path))


def footprint_pad_role_findings(
    path: Path, graph: dict[str, Any], footprint_pads: dict[str, list[dict[str, Any]]],
    *, table_entries: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Mechanical lands on non-ground schematic nets, plus the library manifest's hold-downs.

    ``footprint_pads`` maps each resolved footprint library ID to its parsed pads.  The netlist is
    exported only when a footprint has a candidate land or the project declares
    ``libraries/manifest.json`` grounded hold-down lands.
    """
    symbols_by_footprint: dict[str, list[dict[str, Any]]] = {}
    for symbol in graph["symbols"]:
        if symbol.get("footprint") in footprint_pads:
            symbols_by_footprint.setdefault(symbol["footprint"], []).append(symbol)
    candidate_footprints = [library_id for library_id, pads in footprint_pads.items()
                            if shared_number_mechanical_pads(pads, footprint_name=library_id)]
    manifest, manifest_path = load_library_manifest(path.parent)
    hold_down_footprints = _hold_down_footprints(manifest)
    if not candidate_footprints and not hold_down_footprints:
        return []
    nets_by_pin = _nets_by_pin(path)
    if nets_by_pin is None:
        return []
    findings: list[dict[str, Any]] = []
    for library_id in candidate_footprints:
        for symbol in symbols_by_footprint.get(library_id, []):
            reference = str(symbol.get("reference") or "")
            net_for_pin = {pin: net for (ref, pin), net in nets_by_pin.items() if ref == reference}
            findings.extend({**finding, "object_refs": [symbol["mcp_ref"]]} for finding in pad_net_findings(
                footprint_pads[library_id], reference=reference, footprint=library_id,
                net_for_pin=net_for_pin))
    if hold_down_footprints:
        pads_by_id = dict(footprint_pads)
        for library_id in hold_down_footprints:
            if library_id not in pads_by_id:
                try:
                    pads_by_id[library_id] = footprint_info(
                        library_id, path, table_entries=table_entries)["pads"]
                except Exception:
                    continue
        refs = {library_id: [str(symbol.get("reference") or "") for symbol in symbols]
                for library_id, symbols in symbols_by_footprint.items()}
        mcp_refs = {str(symbol.get("reference") or ""): symbol["mcp_ref"]
                    for symbols in symbols_by_footprint.values() for symbol in symbols}
        for finding in grounded_hold_down_findings(
                manifest, manifest_ref=str(manifest_path), footprint_pads=pads_by_id,
                references_by_footprint=refs, nets_by_pin=nets_by_pin):
            reference = finding.get("reference")
            findings.append({**finding, "object_refs": [mcp_refs[reference]] if reference in mcp_refs else []})
    return findings


def static_schematic_checks(path: Path,
                            expected_nc_pins: Iterable[tuple[str, str]] = ()) -> dict[str, Any]:
    """Deterministic static findings for one sheet.

    ``expected_nc_pins`` are ``(reference, pin)`` pairs a connectivity contract declared
    ``expected_nc``.  An NC marker on such a pin is the declared design: on a ``power_out`` pin (an
    unused module supply output) it is reported as non-blocking ``expected_nc_power_out_pin``.  A
    ``power_in`` pin marked NC stays blocking whatever the contract says.
    """
    expected_nc = {(str(reference), str(pin)) for reference, pin in expected_nc_pins}
    graph = read_graph(path)
    root = load(path)
    pins = list_pin_locations(path)
    terminal_points = {point_key(pin["position"]) for pin in pins}
    terminal_points.update(point_key(item["position"]) for item in graph["no_connects"] if item["position"])
    wire_segments = [(point_key(wire["start"]), point_key(wire["end"])) for wire in graph["wires"]]
    findings: list[dict[str, Any]] = []
    footprint_index = library_index_status("footprint", path)
    symbol_index = library_index_status("symbol", path)
    tables = resolve_effective_library_tables(path)["tables"]
    # Current content hashes of the libraries this schematic uses.  Trusted global-binding
    # footprint receipts carry resource hashes rather than a library-index hash, so review
    # freshness compares them against these.
    resource_hashes: dict[str, dict[str, str]] = {"symbol": {}, "footprint": {}}

    def record_resource_hash(kind: str, lib_id: str) -> None:
        if not lib_id or lib_id in resource_hashes[kind]:
            return
        item = exact_library_item(kind, lib_id, tables[kind])
        if item and item.get("path"):
            try:
                resource_hashes[kind][lib_id] = cached_file_sha256(item["path"])
            except OSError:
                pass

    def on_grid(point: list[float] | None, grid: float = 1.27) -> bool:
        return bool(point) and all(abs(float(value) / grid - round(float(value) / grid)) <= 1e-6 for value in point)

    version_node = _first(root, "version")
    actual_version = int(version_node[1]) if version_node and len(version_node) > 1 else 0
    expected_version = schematic_format_version()
    if actual_version != expected_version:
        findings.append({"code": "non_native_schematic_format", "severity": "warning",
                         "blocking": True, "object_refs": [],
                         "actual_version": actual_version, "expected_version": expected_version})

    symbol_refs = {item["reference"]: item["mcp_ref"] for item in graph["symbols"]}
    instances = {(property_value(node, "Reference"), _text_of(node, "uuid", None)): node for node in _children(root, "symbol")}
    footprint_pads: dict[str, list[dict[str, Any]]] = {}
    for symbol in _children(root, "symbol"):
        lib_name = _first(symbol, "lib_name")
        if not lib_name or len(lib_name) < 2 or ":" not in str(lib_name[1]):
            continue
        reference = property_value(symbol, "Reference") or ""
        findings.append({"code": "invalid_symbol_lib_name", "severity": "error",
                         "blocking": True,
                         "object_refs": [symbol_refs[reference]] if reference in symbol_refs else [],
                         "reference": reference, "lib_name": str(lib_name[1]),
                         "reason": "lib_name is an embedded symbol name, not a library ID"})

    for symbol in graph["symbols"]:
        lib_id = symbol.get("lib_id")
        resolved = None
        try:
            resolved = symbol_info(lib_id, path, table_entries=tables["symbol"]) if lib_id else None
            if not resolved or not resolved.get("table_resolvable"):
                raise ValueError("not table-resolvable")
        except Exception as exc:
            findings.append({"code": "unresolved_symbol_library", "severity": "error", "blocking": True,
                             "object_refs": [symbol["mcp_ref"]], "reference": symbol["reference"],
                             "exact_library_id": lib_id, "reason": str(exc)})
        footprint = symbol.get("footprint")
        # KiCad power/annotation symbols (for example #PWR01) are not PCB components.
        requires_footprint = not str(symbol.get("reference", "")).startswith("#") and not str(lib_id or "").startswith("power:")
        if not footprint and requires_footprint:
            findings.append({"code": "missing_footprint", "severity": "error", "blocking": True,
                             "object_refs": [symbol["mcp_ref"]], "reference": symbol["reference"],
                             "property": "Footprint",
                             "reason": "every placed schematic symbol requires a footprint before PCB handoff"})
        elif footprint:
            try:
                resolved_footprint = footprint_info(footprint, path, table_entries=tables["footprint"])
                if not resolved_footprint.get("table_resolvable"):
                    raise ValueError("not table-resolvable")
                record_resource_hash("footprint", footprint)
                record_resource_hash("symbol", str(lib_id or ""))
                expected = resolved_footprint["assembly_attributes"]
                instance = instances[symbol["reference"], symbol["uuid"]]
                actual = {key: _text_of(instance, key, "yes") == "yes"
                          for key in expected}
                if actual != expected:
                    findings.append({"code": "symbol_footprint_assembly_attribute_mismatch",
                                     "severity": "warning", "blocking": False,
                                     "object_refs": [symbol["mcp_ref"]], "reference": symbol["reference"],
                                     "symbol_attributes": actual, "footprint_attributes": expected,
                                     "category": "footprint",
                                     "reason": f"{symbol['reference']} has {actual}; {footprint} specifies {expected}.",
                                     "suggested_action": "Accept the override or use set_schematic_symbol_attributes."})
                footprint_pads[footprint] = resolved_footprint["pads"]
                if resolved and resolved.get("table_resolvable"):
                    contract = validate_symbol_footprint_data(
                        lib_id, footprint, resolved, resolved_footprint)
                else:
                    raise ValueError(f"symbol not table-resolvable: {lib_id}")
                if not contract["valid"]:
                    findings.append({"code": "invalid_footprint_contract", "severity": "error",
                                     "blocking": True, "object_refs": [symbol["mcp_ref"]],
                                     "reference": symbol["reference"], "exact_library_id": footprint,
                                     "contract": contract})
            except Exception as exc:
                findings.append({"code": "unresolved_footprint_link", "severity": "error", "blocking": True,
                                 "object_refs": [symbol["mcp_ref"]], "reference": symbol["reference"],
                                 "exact_library_id": footprint, "property": "Footprint", "reason": str(exc)})

    graph_connectivity = graph_connectivity_findings(path)
    findings.extend(graph_connectivity["findings"])
    findings.extend(_flow_through_same_net_findings(path, graph, pins))
    findings.extend(_repeated_signal_pin_findings(path, graph, pins))
    findings.extend(footprint_pad_role_findings(
        path, graph, footprint_pads, table_entries=tables["footprint"]))

    grid_objects = []
    grid_objects.extend(("symbol_origin", item["position"], item["mcp_ref"]) for item in graph["symbols"])
    grid_objects.extend(("pin_endpoint", item["position"], item["mcp_ref"]) for item in pins)
    for wire in graph["wires"]:
        grid_objects.extend((("wire_endpoint", wire["start"], wire["mcp_ref"]),
                             ("wire_endpoint", wire["end"], wire["mcp_ref"])))
    for kind in ("labels", "junctions", "no_connects"):
        grid_objects.extend((kind[:-1] + "_position", item["position"], item["mcp_ref"]) for item in graph[kind])

    def snapped(point: list[float]) -> list[float]:
        return [round(round(float(value) / 1.27) * 1.27, 4) for value in point]

    for kind, point, ref in grid_objects:
        if point and not on_grid(point):
            suggested = snapped(point)
            findings.append({"code": "off_grid_object", "severity": "error", "blocking": True,
                             "object_refs": [ref], "object_kind": kind, "position": point,
                             "suggested_position": suggested,
                             "movement": [round(suggested[i] - point[i], 4) for i in range(2)]})
    # A frame joins nothing electrically, so an off-grid corner is a presentation finding only;
    # the ``set_graphic_geometry`` patch op with ``snap_to_grid`` fixes it.
    for frame in graph["rectangles"]:
        corners = [frame["start"], frame["end"]]
        if all(point and on_grid(point) for point in corners):
            continue
        findings.append({"code": "off_grid_graphic", "severity": "warning", "blocking": False,
                         "object_refs": [frame["mcp_ref"]], "object_kind": "block_frame",
                         "start": frame["start"], "end": frame["end"],
                         "suggested_start": snapped(frame["start"]),
                         "suggested_end": snapped(frame["end"]),
                         "category": "presentation",
                         "reason": "a frame is not an electrical object; its grid only affects "
                                   "presentation",
                         "suggested_action": "apply_atomic_schematic_patch op "
                                             "set_graphic_geometry with arguments "
                                             "{snap_to_grid: true}"})

    for wire, (start, end) in zip(graph["wires"], wire_segments):
        orphaned = []
        for point in (start, end):
            touches_other_wire = any(
                other != (start, end) and point_on_segment(point, *other, 1e-6)
                for other in wire_segments
            )
            touches_label = any(item["position"] and point_key(item["position"]) == point for item in graph["labels"])
            if point not in terminal_points and not touches_other_wire and not touches_label:
                orphaned.append(list(point))
        if orphaned:
            findings.append({"code": "orphan_wire_endpoint", "severity": "error", "blocking": True,
                             "object_refs": [wire["mcp_ref"]], "positions": orphaned})

    for label in graph["labels"]:
        point = point_key(label["position"])
        if point not in terminal_points and not any(point_on_segment(point, *segment, 1e-6) for segment in wire_segments):
            findings.append({"code": "floating_label", "severity": "error", "blocking": True,
                             "object_refs": [label["mcp_ref"]], "position": list(point), "text": label["text"]})

    # Only labels explicitly grouped with a frame establish local presentation
    # scope. Geometry alone is insufficient: frames may overlap unrelated
    # labels belonging to an adjacent block.
    frames_by_uuid = {frame["uuid"]: frame for frame in graph["rectangles"]}
    labels_by_uuid = {label["uuid"]: label for label in graph["labels"]}
    for group in graph.get("groups", []):
        members = set(group.get("members", []))
        frames = [frame for uuid, frame in frames_by_uuid.items() if uuid in members]
        internal = [label for uuid, label in labels_by_uuid.items() if uuid in members]
        if not frames or not internal:
            continue
        by_text: dict[str, list[dict[str, Any]]] = {}
        for label in internal:
            by_text.setdefault(label["text"], []).append(label)
        for text, labels in by_text.items():
            if len({point_key(label["position"]) for label in labels}) > 1:
                # Advisory, not a gate: join_block_local_labels decides whether the in-block
                # islands are wired.  When it declines (no collision-free route, or a route over
                # its length budget) the same-name labels are the intended connection.
                findings.append({"code": "label_only_local_net", "severity": "warning", "blocking": False,
                                 "object_refs": [*[frame["mcp_ref"] for frame in frames],
                                                 *[label["mcp_ref"] for label in labels]],
                                 "text": text,
                                 "reason": "repeated labels grouped with one block frame; wire them "
                                           "with join_block_local_labels where it finds a route",
                                 "remediation": "join_block_local_labels"})

    pin_by_point = {point_key(pin["position"]): pin for pin in pins}
    nc_by_ref: Counter[str] = Counter()
    for marker in graph["no_connects"]:
        point = point_key(marker["position"])
        pin = pin_by_point.get(point)
        if not pin:
            continue
        nc_by_ref[pin["reference"]] += 1
        if any(point_on_segment(point, *segment, 1e-6) for segment in wire_segments) or any(
            label["position"] and point_key(label["position"]) == point for label in graph["labels"]
        ):
            findings.append({"code": "no_connect_collision", "severity": "error", "blocking": True,
                             "object_refs": [marker["mcp_ref"], pin["mcp_ref"]],
                             "reference": pin["reference"], "pin": pin["number"]})
        if pin.get("type") == "power_out" and (pin["reference"], str(pin["number"])) in expected_nc:
            findings.append({"code": "expected_nc_power_out_pin", "severity": "info", "blocking": False,
                             "object_refs": [marker["mcp_ref"], pin["mcp_ref"]],
                             "reference": pin["reference"], "pin": pin["number"],
                             "reason": "connectivity contract declares this power output expected_nc"})
        elif pin.get("type") in {"power_in", "power_out"}:
            findings.append({"code": "required_pin_marked_no_connect", "severity": "error", "blocking": True,
                             "object_refs": [marker["mcp_ref"], pin["mcp_ref"]],
                             "reference": pin["reference"], "pin": pin["number"]})
    pin_counts = Counter(pin["reference"] for pin in pins)
    symbols_by_ref = {item["reference"]: item for item in graph["symbols"]}
    for reference, count in nc_by_ref.items():
        symbol = symbols_by_ref.get(reference, {})
        lib_id = str(symbol.get("lib_id") or "")
        if count == pin_counts[reference]:
            code = "complete_passive_component_marked_no_connect" if lib_id.startswith(
                ("Device:R", "Device:C", "Device:L", "Device:Fuse", "Switch:", "Connector")
            ) else "all_component_pins_marked_no_connect"
            findings.append({"code": code, "severity": "error", "blocking": True,
                             "object_refs": [symbol.get("mcp_ref")], "reference": reference})

    # Reuse the graph parsed at the start of this immutable collection.  Presentation lint is a
    # derived view of that graph and must not silently open a second parser snapshot.
    presentation = lint_schematic_presentation(path, graph=graph)
    existing = {(item.get("code"), repr(item.get("object_refs"))) for item in findings}
    for item in presentation.get("findings", []):
        if item.get("blocking") and (item.get("code"), repr(item.get("object_refs"))) not in existing:
            findings.append({**item, "severity": item.get("severity", "error"), "blocking": True})

    return {"success": True, "schematic_path": graph["schematic_path"], "findings": findings,
            "counts": dict(Counter(item["code"] for item in findings)),
            "library_resolution_clean": not any(item["code"] in {
                "unresolved_symbol_library", "unresolved_footprint_link", "invalid_symbol_lib_name"
            } for item in findings),
            "library_index_hashes": {"symbol": symbol_index["library_index_hash"],
                                     "footprint": footprint_index["library_index_hash"]},
            "library_resource_hashes": resource_hashes,
            "grid_integrity_clean": not any(item["code"] == "off_grid_object" for item in findings),
            "graph_connectivity_clean": graph_connectivity["success"],
            "gui_editor_diagnostics_clean": None, "gui_reload_verified": False}


def map_erc_objects(path: Path, erc: dict[str, Any]) -> dict[str, Any]:
    pins = list_pin_locations(path)
    graph = read_graph(path)
    refs_by_uuid = {pin["uuid"]: pin["mcp_ref"] for pin in pins if pin.get("uuid")}
    for collection in ("symbols", "wires", "labels", "junctions", "no_connects", "texts", "rectangles"):
        refs_by_uuid.update({item["uuid"]: item["mcp_ref"] for item in graph[collection] if item.get("uuid")})
    symbols_by_reference = {item["reference"]: item for item in graph["symbols"]}
    mapped = []
    for sheet in erc.get("report", {}).get("sheets", []):
        for violation in sheet.get("violations", []):
            object_refs = [refs_by_uuid[item.get("uuid")] for item in violation.get("items", []) if item.get("uuid") in refs_by_uuid]
            description = str(violation.get("description") or "")
            if not object_refs:
                mentioned = [symbol for reference, symbol in symbols_by_reference.items()
                             if re.search(rf"(?<![A-Za-z0-9_]){re.escape(reference)}(?![A-Za-z0-9_])", description)]
                if len(mentioned) == 1:
                    symbol = mentioned[0]
                    if "footprint" in description.casefold():
                        object_refs.append({"kind": "field", "schematic_path": str(path.resolve()),
                                            "sheet_path": sheet.get("path", "/"), "uuid": None,
                                            "locator": {"reference": symbol["reference"], "property": "Footprint",
                                                        "exact_library_id": symbol.get("footprint")},
                                            "fingerprint": sha256_ref(repr((
                                                symbol["reference"], "Footprint", symbol.get("footprint"),
                                            )))})
                    else:
                        object_refs.append(symbol["mcp_ref"])
            mapped.append({"erc_code": violation.get("type"), "rule_id": violation.get("type"),
                           "sheet_path": sheet.get("path", "/"), "severity": violation.get("severity"),
                           "description": violation.get("description"), "object_refs": object_refs,
                           "raw_violation": violation, "ambiguous_target": bool(violation.get("items")) and not object_refs})
    return {"success": True, "violations": mapped, "count": len(mapped)}


def erc_violation_identity(violation: dict[str, Any]) -> dict[str, Any]:
    """The rule, message, objects and sheet a mapped ERC violation is recognised by."""
    rule = str(violation.get("erc_code") or violation.get("type") or violation.get("rule_id")
               or "violation")
    objects = violation.get("object_refs", [])
    return {"rule_id": rule,
            "message": str(violation.get("description") or violation.get("message") or rule),
            "objects": objects if isinstance(objects, list) else [],
            "sheet_path": str(violation.get("sheet_path") or violation.get("sheet") or "")}


def erc_violation_fingerprint(violation: dict[str, Any]) -> str:
    """Key one mapped ERC violation; waivers and the sch2pcb re-check both match on it."""
    return sha256_ref(json.dumps(erc_violation_identity(violation), sort_keys=True,
                                 separators=(",", ":")))


def connectivity_contract_nc_binding(contract_path: Path) -> dict[str, Any]:
    """Hash-bind a connectivity contract file and the ``expected_nc`` pins it declares.

    Review applies these to ``static_schematic_checks`` exactly as generation's gates do, so a
    schematic that passed generation is not re-blocked on its declared unused power outputs.
    """
    resolved = contract_path.expanduser().resolve()
    raw = resolved.read_bytes()
    contract = json.loads(raw)
    if not isinstance(contract, dict) or contract.get("schema_version") != CONTRACT_SCHEMA_VERSION:
        raise ValueError(f"connectivity contract must be a {CONTRACT_SCHEMA_VERSION} object")
    return {"path": str(resolved), "sha256": sha256_ref(raw),
            "expected_nc_pins": [list(item) for item in sorted(contract_expected_nc_pins(contract))]}


def collect_review_evidence(path: Path, include_raw_netlist: bool = True,
                            include_roundtrip: bool = True,
                            connectivity_contract: dict[str, Any] | None = None) -> dict[str, Any]:
    """Collect the deterministic single-sheet review evidence set in one immutable read pass.

    ``connectivity_contract`` is a :func:`connectivity_contract_nc_binding`; its pins feed the
    static NC rule and the binding is recorded in the evidence.
    """
    evidence = _collect_review_evidence(path, include_raw_netlist, include_roundtrip,
                                        connectivity_contract)
    return _with_editor_state(path, evidence)


def _with_editor_state(path: Path, evidence: dict[str, Any]) -> dict[str, Any]:
    lock_files = editor_lock_files(path)
    return {**evidence, "editor_state": {
        "disk_snapshot_sha256": evidence["snapshot"]["sha256"],
        "gui_state_not_conflicting": not lock_files,
        "lock_files": lock_files, "gui_reload_verified": False,
        "gui_editor_diagnostics_clean": None, "gui_snapshot_matches_disk": None,
    }}


def _collect_review_evidence(path: Path, include_raw_netlist: bool, include_roundtrip: bool,
                             connectivity_contract: dict[str, Any] | None) -> dict[str, Any]:
    before = path.read_bytes()
    graph = read_graph(path)
    pins = list_pin_locations(path)
    netlist = generate_netlist(path)
    erc = run_erc(path)
    mapped_erc = map_erc_objects(path, erc)
    static = static_schematic_checks(
        path, expected_nc_pins=(connectivity_contract or {}).get("expected_nc_pins", []))
    # The graph parsed above is the immutable review snapshot.  Reuse it for presentation lint so
    # one evidence collection cannot observe a second parser pass.
    presentation = lint_schematic_presentation(path, graph=graph)
    if before != path.read_bytes():
        raise KicadAutoError("stale_snapshot", "the schematic changed during review",
                             schematic_path=str(path))
    if not include_raw_netlist:
        netlist = {key: value for key, value in netlist.items() if key != "raw"}
    objects = (graph["symbols"] + graph["wires"] + graph["labels"] + graph.get("junctions", []) +
               graph["no_connects"] + graph["texts"] + graph["rectangles"])
    evidence = {
        "success": True,
        "schema_version": "kicad_auto_review_evidence.v1",
        "provider": {"name": "kicad-auto-mcp", "version": __version__},
        "snapshot": {"path": str(path), "sha256": graph["file_sha256"]},
        "graph": graph,
        "refs": {"success": True, "schematic_path": str(path),
                 "refs": [item["mcp_ref"] for item in objects], "count": len(objects)},
        "pins": {"success": True, "pins": pins, "count": len(pins), "single_sheet_only": True},
        "netlist": netlist,
        "erc": erc,
        "mapped_erc": mapped_erc,
        "static_checks": static,
        "presentation_lint": presentation,
        "diagnostic_channels": {
            "cli_erc_clean": mapped_erc["count"] == 0,
            "library_resolution_clean": static.get("library_resolution_clean", False),
            "gui_editor_diagnostics_clean": None,
            "gui_snapshot_matches_disk": None,
        },
    }
    if connectivity_contract is not None:
        evidence["connectivity_contract"] = connectivity_contract
    if include_roundtrip:
        # This is a derived view of the already-collected stages.  It intentionally does not run
        # netlist or ERC again; callers that do not consume the duplicate view may omit it.
        evidence["roundtrip"] = {
            "success": True,
            "stages": {
                "graph": {"success": True, "counts": graph["counts"]},
                "netlist": {key: value for key, value in netlist.items() if key != "raw"},
                "erc": {"success": erc.get("success", False), "mapped": mapped_erc},
                "static_checks": static,
                "presentation_lint": presentation,
            },
        }
    return evidence


def cached_review_evidence(path: Path, connectivity_contract_path: Path | None = None) -> dict[str, Any]:
    """Reuse evidence while its validation inputs and connectivity contract match."""
    resolved = path.resolve()
    validation_key = schematic_validation_cache_key(resolved)
    contract = (connectivity_contract_nc_binding(connectivity_contract_path)
                if connectivity_contract_path is not None else None)
    key = (*validation_key, contract["path"] if contract else None,
           contract["sha256"] if contract else None)
    cached = _EVIDENCE_CACHE.get(key)
    if cached is not None:
        mark_cache_hit(True)
        return _with_editor_state(resolved, cached)
    mark_cache_hit(False)
    evidence = _collect_review_evidence(resolved, True, True, contract)
    ensure_schematic_validation_inputs(resolved, validation_key)
    stale_keys = [item for item in _EVIDENCE_CACHE
                  if item[0] == str(resolved) and item[1] != validation_key[1]]
    for stale_key in stale_keys:
        _EVIDENCE_CACHE.pop(stale_key, None)
    while len(_EVIDENCE_CACHE) >= _EVIDENCE_CACHE_LIMIT:
        _EVIDENCE_CACHE.pop(next(iter(_EVIDENCE_CACHE)))
    _EVIDENCE_CACHE[key] = evidence
    return _with_editor_state(resolved, evidence)


def bind_generation_review_hint(
    evidence: dict[str, Any], verification_receipt_path: Path | None = None,
    evidence_closure_receipt_path: Path | None = None,
) -> dict[str, Any]:
    """Attach hash-bound generation evidence as a hint while keeping review checks independent."""
    if verification_receipt_path is None and evidence_closure_receipt_path is None:
        return evidence
    snapshot = evidence.get("snapshot", {})
    current_snapshot = snapshot.get("sha256")
    hint: dict[str, Any] = {
        "schema_version": "generation_review_hint.v1",
        "independent_checks_required": [
            "netlist", "erc", "static_checks", "presentation_lint", "snapshot",
        ],
        "success": True,
    }
    errors: list[str] = []

    def load_receipt(path: Path, label: str) -> tuple[dict[str, Any], dict[str, str]]:
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            raise ValueError(f"{label} is missing: {resolved}")
        binding = {"path": str(resolved), "sha256": file_sha256(resolved)}
        document = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError(f"{label} must contain a JSON object")
        return document, binding

    if verification_receipt_path is not None:
        try:
            receipt, binding = load_receipt(
                verification_receipt_path, "generation verification receipt",
            )
            if receipt.get("schema_version") != "verification_receipt.v1":
                raise ValueError("generation verification receipt schema is unsupported")
            if receipt.get("schematic_sha256") != current_snapshot:
                raise ValueError("generation verification receipt is stale for this snapshot")
            hint["verification_receipt"] = {
                **binding,
                "status": receipt.get("status"),
                "topology_fingerprint": receipt.get("topology_fingerprint"),
                "checks": receipt.get("generation_checks", {}),
            }
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(str(exc))

    if evidence_closure_receipt_path is not None:
        try:
            closure, binding = load_receipt(
                evidence_closure_receipt_path, "generation evidence closure receipt",
            )
            if closure.get("schema_version") != "evidence_closure_receipt.v1":
                raise ValueError("generation evidence closure schema is unsupported")
            if closure.get("status") != "passed" or closure.get("gate_passed") is not True:
                raise ValueError("generation evidence closure is not passed")
            if closure.get("schematic_sha256") != current_snapshot:
                raise ValueError("generation evidence closure is stale for this snapshot")
            hint["evidence_closure"] = {
                **binding,
                "status": closure.get("status"),
                "semantic_handoff": closure.get("semantic_handoff"),
                "topology_fingerprint": closure.get("topology_fingerprint"),
            }
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(str(exc))
    if errors:
        raise KicadAutoError("review_stale", "generation review receipts are not usable",
                             receipt_errors=errors)
    return {**evidence, "generation_review_hint": hint}


def review_evidence_summary(evidence: dict[str, Any]) -> dict[str, Any]:
    """Project the full immutable evidence set into a conversation-safe summary."""
    graph = evidence.get("graph", {})
    netlist = evidence.get("netlist", {})
    mapped_erc = evidence.get("mapped_erc", {})
    static = evidence.get("static_checks", {})
    presentation = evidence.get("presentation_lint", {})
    return {
        "success": bool(evidence.get("success")),
        "schema_version": "kicad_auto_review_summary.v1",
        "provider": evidence.get("provider", {}),
        "snapshot": evidence.get("snapshot", {}),
        "snapshot_ref": evidence.get("snapshot", {}).get("sha256"),
        "topology_fingerprint": netlist.get("topology_fingerprint"),
        "counts": {
            **graph.get("counts", {}),
            "pins": evidence.get("pins", {}).get("count", 0),
            "nets": len(netlist.get("topology", {}).get("nets", [])),
            "components": len(netlist.get("topology", {}).get("components", [])),
        },
        "checks": {
            "netlist": {"success": bool(netlist.get("success"))},
            "erc": {"success": bool(evidence.get("erc", {}).get("success")),
                    "violation_count": mapped_erc.get("count", 0)},
            "static": {"success": bool(static.get("success")), "counts": static.get("counts", {})},
            "presentation": {
                "success": bool(presentation.get("success")),
                "hard_constraints_ok": presentation.get("presentation_hard_constraints_ok"),
                "score": presentation.get("score"),
                "counts": presentation.get("counts", {}),
            },
        },
        "unsupported_features": graph.get("unsupported_features", []),
        "artifact_refs": [],
        "artifact_policy": "full evidence is persisted by the review runner",
        "available_scopes": ["reference", "net", "block", "violation"],
    }


def schematic_graph_summary(graph: dict[str, Any]) -> dict[str, Any]:
    """Return graph metadata without conversationally exposing object arrays."""
    return {
        "success": bool(graph.get("success")),
        "schema_version": "schematic_graph_summary.v1",
        "schematic_path": graph.get("schematic_path"),
        "snapshot_sha256": graph.get("file_sha256"),
        "counts": graph.get("counts", {}),
        "single_sheet_supported": graph.get("single_sheet_supported"),
        "unsupported_features": graph.get("unsupported_features", []),
        "full_graph_omitted": True,
        "scoped_read_tool": "read_schematic_slice",
    }


def judged_evidence(check: str, result: dict[str, Any], failed: bool, snapshot: dict[str, str],
                    **counts: int) -> CheckEvidence:
    """One stage's evidence: ``unavailable`` when its provider did not succeed."""
    if not result.get("success"):
        return CheckEvidence(check=check, status="unavailable", reason_code="provider_failed",
                             subject=snapshot)
    return CheckEvidence(check=check, status="rejected" if failed else "verified",
                         subject=snapshot, counts=counts)


def erc_evidence(erc: dict[str, Any], snapshot: dict[str, str]) -> CheckEvidence:
    """ERC evidence from a ``run_erc`` result carrying its ``mapped`` violations."""
    count = int((erc.get("mapped") or {}).get("count", 0))
    return judged_evidence("erc", erc, count > 0, snapshot, violations=count)


def static_evidence(static: dict[str, Any], snapshot: dict[str, str]) -> CheckEvidence:
    blocking = sum(1 for item in static.get("findings", []) if item.get("blocking"))
    return judged_evidence("static_checks", static, blocking > 0, snapshot, blocking=blocking)


def presentation_evidence(presentation: dict[str, Any], snapshot: dict[str, str]) -> CheckEvidence:
    return judged_evidence("presentation_lint", presentation,
                           presentation.get("presentation_hard_constraints_ok") is not True,
                           snapshot, findings=len(presentation.get("findings", [])))


def roundtrip_evidence(graph: dict[str, Any], netlist: dict[str, Any], erc: dict[str, Any] | None,
                       static: dict[str, Any], presentation: dict[str, Any]
                       ) -> dict[str, CheckEvidence]:
    """What each round-trip stage found on the schematic snapshot it read; ``erc`` None means
    it was not run."""
    snapshot = {"schematic": str(graph.get("file_sha256"))}
    evidence = {
        "parse": judged_evidence("parse", graph, False, snapshot),
        "netlist": judged_evidence("netlist", netlist, False, snapshot),
        "static_checks": static_evidence(static, snapshot),
        "presentation_lint": presentation_evidence(presentation, snapshot),
    }
    if erc is not None:
        evidence["erc"] = erc_evidence(erc, snapshot)
    return evidence


def roundtrip_check_summary(
    graph: dict[str, Any], netlist: dict[str, Any], erc: dict[str, Any],
    static: dict[str, Any], presentation: dict[str, Any], *,
    changed_refs: list[dict[str, Any]] | None = None,
    affected_nets: list[str] | None = None,
    previous_topology_fingerprint: str | None = None,
    previous_check_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Summarize a post-write verification and expose deterministic check-count deltas."""
    mapped = erc.get("mapped", {})
    current_counts = {
        "erc_violations": int(mapped.get("count", 0)),
        "static_findings": len(static.get("findings", [])),
        "presentation_findings": len(presentation.get("findings", [])),
    }
    previous = previous_check_counts or {}
    return {
        "schema_version": "schematic_roundtrip_summary.v2",
        "snapshot": {"path": graph.get("schematic_path"),
                     "sha256": graph.get("file_sha256")},
        "topology": {
            "fingerprint": netlist.get("topology_fingerprint"),
            "previous_fingerprint": previous_topology_fingerprint or None,
            "changed": (previous_topology_fingerprint != netlist.get("topology_fingerprint")
                        if previous_topology_fingerprint else None),
            "net_count": len(netlist.get("topology", {}).get("nets", [])),
            "component_count": len(netlist.get("topology", {}).get("components", [])),
        },
        "changed_refs": changed_refs or [],
        "affected_nets": affected_nets or [],
        "checks": {
            "graph": {"counts": graph.get("counts", {})},
            "erc": {"violation_count": current_counts["erc_violations"]},
            "static": {"finding_count": current_counts["static_findings"],
                       "counts": static.get("counts", {})},
            "presentation": {"finding_count": current_counts["presentation_findings"],
                             "score": presentation.get("score")},
        },
        "check_count_delta": {key: value - int(previous.get(key, value))
                              for key, value in current_counts.items()},
        "unsupported_features": graph.get("unsupported_features", []),
        "recommended_scopes": {"references": changed_refs or [], "nets": affected_nets or []},
    }


def _reference_of(item: dict[str, Any]) -> str:
    return str(item.get("reference") or item.get("mcp_ref", {}).get("locator", {}).get("reference") or "")


_SCOPE_EXAMPLES = [
    {"kind": "reference", "value": "U1"},
    {"kind": "net", "value": "VCC"},
    {"kind": "block", "value": "block.power"},
    {"kind": "violation", "value": "pin_not_connected"},
]


def _scope_error(snapshot: dict[str, Any]) -> KicadAutoError:
    """Explain the bounded-read selector instead of returning a bare sentinel."""
    return KicadAutoError(
        "scope_required", "a scoped read needs one explicit scope",
        field_path="scope",
        expected={"kind": "reference | net | block | violation", "value": "non-empty string"},
        examples=list(_SCOPE_EXAMPLES), current_snapshot=snapshot.get("sha256"),
        response_profiles={
            "summary": "metadata/counts only; no scope is required",
            "scoped": "one explicit scope is required",
            "full": "complete artifact/read result; use only when necessary",
        })


def _canonical_scope(
    *, references: list[str] | None, nets: list[str] | None,
    kinds: list[str] | None, violations: list[str] | None,
    scope: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, list[str] | None, list[str] | None,
           list[str] | None, list[str] | None]:
    if scope is not None:
        if not isinstance(scope, dict):
            raise ValueError("scope must be an object with kind and value")
        kind, value = scope.get("kind"), scope.get("value")
        if kind not in {"reference", "net", "block", "violation"}:
            raise ValueError("scope.kind must be reference, net, block or violation")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("scope.value must be a non-empty string")
        if any((references, nets, kinds, violations)):
            raise ValueError("supply scope or selector arrays, not both")
        if kind == "reference":
            references = [value]
        elif kind == "net":
            nets = [value]
        elif kind == "block":
            # Blocks are materialized as native groups; ``kinds`` is not needed for selection.
            kinds = ["functional_block"]
        else:
            violations = [value]
    elif not any((references, nets, kinds, violations)):
        return None, references, nets, kinds, violations
    if scope is None:
        if references:
            scope = {"kind": "reference", "value": str(references[0])}
        elif nets:
            scope = {"kind": "net", "value": str(nets[0]).lstrip("/")}
        elif violations:
            scope = {"kind": "violation", "value": str(violations[0])}
        elif kinds:
            scope = {"kind": "block" if "functional_block" in kinds else "reference",
                     "value": str(kinds[0])}
    return scope, references, nets, kinds, violations


def _bounded_sections(sections: dict[str, list[Any]], max_items: int) -> tuple[dict[str, list[Any]], bool]:
    remaining = max_items
    bounded: dict[str, list[Any]] = {}
    total = sum(len(items) for items in sections.values())
    for name, items in sections.items():
        bounded[name] = items[:remaining]
        remaining -= len(bounded[name])
    return bounded, total > max_items


SLICE_SECTIONS = get_args(SliceSection)


def attached_geometry(graph: dict[str, Any], pins: list[dict[str, Any]],
                      references: set[str]) -> dict[str, list[Any]]:
    """The drawn objects electrically attached to ``references``' pins on this sheet.

    Wires are followed from each pin through shared endpoints (and wire ends landing on a wire)
    to the whole drawn wire network; labels, junctions, no-connect markers and power symbols
    (``#PWR``/``#FLG``) on that network are returned with it.  Same-name label and power-net
    joins are not followed: they are netlist membership, not geometry.
    """
    frontier = [point_key(pin["position"]) for pin in pins
                if str(pin.get("reference")) in references and pin.get("position")]
    reached = set(frontier)
    remaining = {index: (wire, point_key(wire["start"]), point_key(wire["end"]))
                 for index, wire in enumerate(graph.get("wires", []))}
    wires: list[tuple[dict[str, Any], tuple[float, float], tuple[float, float]]] = []
    while frontier:
        point = frontier.pop()
        for index, entry in list(remaining.items()):
            _, start, end = entry
            if not point_on_segment(point, start, end):
                continue
            wires.append(remaining.pop(index))
            # This wire's own ends, and any other wire end landing on it (a T joint).
            landed = [candidate for _, *ends in remaining.values() for candidate in ends
                      if point_on_segment(candidate, start, end)]
            for end_point in (start, end, *landed):
                if end_point not in reached:
                    reached.add(end_point)
                    frontier.append(end_point)

    def attached(point: Any) -> bool:
        key = point_key(point)
        return key in reached or any(point_on_segment(key, start, end) for _, start, end in wires)

    power_pins = {str(pin.get("reference")) for pin in pins
                  if str(pin.get("reference") or "").startswith("#") and pin.get("position")
                  and attached(pin["position"])}
    return {
        "power_symbols": [item for item in graph.get("symbols", [])
                          if item.get("virtual_symbol") and _reference_of(item) in power_pins],
        "wires": [wire for wire, _, _ in wires],
        "labels": [item for item in graph.get("labels", []) if attached(item["position"])],
        "junctions": [item for item in graph.get("junctions", []) if attached(item["position"])],
        "no_connects": [item for item in graph.get("no_connects", [])
                        if attached(item["position"])],
    }


def review_evidence_slice(
    evidence: dict[str, Any], *, references: list[str] | None = None,
    nets: list[str] | None = None, kinds: list[str] | None = None,
    violations: list[str] | None = None, expected_snapshot_ref: str | None = None,
    max_items: int = 100, scope: dict[str, Any] | None = None,
    object_kinds: list[str] | None = None,
) -> dict[str, Any]:
    """Return a bounded ref/net/kind/violation slice without exposing the complete graph.

    Selected references also return their attached drawn geometry (wires, labels, junctions,
    no-connects, power symbols).  ``object_kinds`` limits the returned sections, so the
    ``max_items`` budget is spent only on them.
    """
    snapshot = evidence.get("snapshot", {})
    try:
        canonical, references, nets, kinds, violations = _canonical_scope(
            references=references, nets=nets, kinds=kinds, violations=violations, scope=scope,
        )
    except ValueError as exc:
        raise KicadAutoError(
            "invalid_scope", str(exc), field_path="scope",
            expected={"kind": "reference | net | block | violation", "value": "non-empty string"},
            examples=list(_SCOPE_EXAMPLES), current_snapshot=snapshot.get("sha256")) from exc
    if canonical is None:
        raise _scope_error(snapshot)
    if max_items < 1 or max_items > 500:
        raise KicadAutoError("invalid_request", "max_items must be between 1 and 500",
                             field_path="max_items", expected=[1, 500], received=max_items)
    unknown_sections = sorted(set(object_kinds or []) - set(SLICE_SECTIONS))
    if unknown_sections:
        raise KicadAutoError("invalid_object_kinds", "unknown object kinds",
                             field_path="object_kinds", received=unknown_sections,
                             expected=list(SLICE_SECTIONS))
    actual_sha256 = snapshot.get("sha256")
    try:
        snapshot_is_current = (
            not expected_snapshot_ref
            or snapshot_matches(actual_sha256, expected_snapshot_ref)
        )
    except ValueError:
        snapshot_is_current = False
    if not snapshot_is_current:
        raise KicadAutoError("stale_snapshot", "the schematic changed since the expected snapshot",
                             expected=expected_snapshot_ref, current=actual_sha256)

    wanted_refs = {str(item) for item in references or []}
    wanted_nets = {str(item).lstrip("/") for item in nets or []}
    wanted_kinds = {str(item) for item in kinds or []}
    wanted_violations = {str(item) for item in violations or []}
    block_name = str(canonical.get("value")) if canonical.get("kind") == "block" else None
    graph = evidence.get("graph", {})
    groups = graph.get("groups", [])
    selected_groups = [item for item in groups if str(item.get("name") or "") == block_name]
    block_members = {
        str(member) for group in selected_groups for member in group.get("members", [])
    }
    block_refs: set[str] = set()
    if block_name:
        block_refs = {
            str(symbol.get("reference")) for symbol in graph.get("symbols", [])
            if str(symbol.get("uuid")) in block_members
        }
    topology = evidence.get("netlist", {}).get("topology", {})
    scope_refs = wanted_refs | block_refs
    topology_nets = [item for item in topology.get("nets", [])
                     if str(item.get("name", "")).lstrip("/") in wanted_nets
                     or any(str(node.get("reference")) in scope_refs for node in item.get("nodes", []))]
    related_refs = wanted_refs | block_refs | {
        str(node.get("reference")) for net in topology_nets for node in net.get("nodes", [])
    }

    graph_sections = {
        "symbols": graph.get("symbols", []), "wires": graph.get("wires", []),
        "labels": graph.get("labels", []), "junctions": graph.get("junctions", []),
        "no_connects": graph.get("no_connects", []),
        "texts": graph.get("texts", []), "rectangles": graph.get("rectangles", []),
        "groups": selected_groups if block_name else graph.get("groups", []),
    }
    selected_graph: dict[str, list[Any]] = {}
    for name, items in graph_sections.items():
        selected_graph[name] = [item for item in items if
                                (related_refs and _reference_of(item) in related_refs)
                                or (wanted_kinds and str(item.get("kind")) in wanted_kinds)]
    all_pins = evidence.get("pins", {}).get("pins", [])
    attached = attached_geometry(graph, all_pins, wanted_refs) if wanted_refs else {}
    for name, items in attached.items():
        seen = {id(item) for item in selected_graph.get(name, [])}
        selected_graph[name] = [*selected_graph.get(name, []),
                                *(item for item in items if id(item) not in seen)]
    selected_graph.setdefault("power_symbols", [])
    selected_pins = [item for item in all_pins if str(item.get("reference")) in related_refs]
    selected_violations = [item for item in evidence.get("mapped_erc", {}).get("violations", [])
                           if str(item.get("erc_code")) in wanted_violations
                           or str(item.get("rule_id")) in wanted_violations
                           or any(_reference_of(ref) in related_refs for ref in item.get("object_refs", []))]
    sections = {**selected_graph, "pins": selected_pins, "nets": topology_nets,
                "violations": selected_violations}
    if object_kinds:
        sections = {name: items for name, items in sections.items() if name in object_kinds}
    bounded, truncated = _bounded_sections(sections, max_items)
    return {
        "success": True,
        "schema_version": "kicad_auto_review_slice.v1",
        "snapshot": snapshot,
        "snapshot_ref": snapshot.get("sha256"),
        "scope_selector": canonical,
        "scope": {"references": sorted(wanted_refs), "nets": sorted(wanted_nets),
                  "kinds": sorted(wanted_kinds), "violations": sorted(wanted_violations),
                  "object_kinds": sorted(object_kinds or [])},
        "items": bounded,
        "returned_count": sum(len(items) for items in bounded.values()),
        "truncated": truncated,
        "max_items": max_items,
    }


def review_evidence_slices(
    evidence: dict[str, Any], queries: list[dict[str, Any]], *,
    expected_snapshot_ref: str | None = None,
) -> dict[str, Any]:
    """Return several bounded slices over one already-frozen evidence snapshot.

    The batch is deliberately a projection operation: it never reparses the schematic and never
    reruns netlist/ERC/static providers.  Per-query limits and selector validation remain owned by
    ``review_evidence_slice`` so the single- and multi-slice contracts cannot drift.
    """
    if not 1 <= len(queries) <= 50:
        raise KicadAutoError("invalid_request", "queries must contain between 1 and 50 items",
                             field_path="queries", allowed=[1, 50])
    slices: list[dict[str, Any]] = []
    for index, query in enumerate(queries):
        if not isinstance(query, dict):
            raise KicadAutoError("invalid_batch_item", "each review query must be an object",
                                 field_path=f"queries[{index}]")
        result = review_evidence_slice(
            evidence,
            references=query.get("references"),
            nets=query.get("nets"),
            kinds=query.get("kinds"),
            violations=query.get("violations"),
            expected_snapshot_ref=(
                query.get("expected_snapshot_ref") or expected_snapshot_ref
            ),
            max_items=int(query.get("max_items", 100)),
            object_kinds=query.get("object_kinds"),
        )
        slices.append({"query_index": index, "scope": {
            key: query.get(key, [])
            for key in ("references", "nets", "kinds", "violations", "object_kinds")
        }, **result})
    snapshot = evidence.get("snapshot", {})
    return {
        "success": bool(evidence.get("success")) and all(item.get("success") for item in slices),
        "schema_version": "kicad_auto_review_slices.v1",
        "snapshot": snapshot,
        "snapshot_ref": snapshot.get("sha256"),
        "slices": slices,
        "query_count": len(slices),
        "provider_passes": 1,
    }
