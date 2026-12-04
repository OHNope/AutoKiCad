"""Evaluate independently declared functional requirements on a KiCad root netlist."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from ..core.hash_utils import cached_file_sha256
from ..core.library_tables import exact_library_item, resolve_effective_library_tables
from .schematic_projection import topology_spec_items
from .source_evidence import source_id_of_ref


def functional_erc_context(schematic: Path, projection: dict) -> dict:
    """Bind both the rule settings and the files behind the candidates' referenced library IDs."""
    resources = {}
    tables = resolve_effective_library_tables(schematic)["tables"]
    for row in topology_spec_items(projection):
        if row["kind"] != "component":
            continue
        for kind, field in (("symbol", "lib_id"), ("footprint", "footprint")):
            lib_id = row[field]
            if not lib_id or (key := f"{kind}:{lib_id}") in resources:
                continue
            item = exact_library_item(kind, lib_id, tables[kind])
            resources[key] = cached_file_sha256(Path(item["path"])) if item else None
    settings = {"project": schematic.with_suffix(".kicad_pro"),
                "symbols": schematic.parent / "sym-lib-table",
                "footprints": schematic.parent / "fp-lib-table"}
    return {"settings": {role: cached_file_sha256(path) if path.is_file() else None
                         for role, path in settings.items()}, "resources": resources}


def _all(states: list[str]) -> str:
    return "fail" if "fail" in states else "unknown" if "unknown" in states else "pass"


def _any(states: list[str]) -> str:
    return "pass" if "pass" in states else "unknown" if "unknown" in states else "fail"


class _Circuit:
    def __init__(self, projection: dict) -> None:
        self.parts: dict[str, list[dict]] = defaultdict(list)
        self.nets: dict[str, list[int]] = defaultdict(list)
        items = topology_spec_items(projection)
        self.rows = [row for row in items if row["kind"] == "net"]
        mpns = {row["reference"]: row["mpn"] for row in items if row["kind"] == "component"}
        for part in projection["parts"]["components"].values():
            self.parts[part["ref"]].append({
                "value": part["value"], "mpn": mpns[part["ref"]], "populated": "property:dnp" not in part,
            })
        for index, net in enumerate(self.rows):
            for node in net["nodes"]:
                self.nets[f"{node['reference']}.{node['pin']}"].append(index)

    def observe(self, term: dict) -> dict:
        if "component" in term:
            ref = term["component"]
            parts = self.parts.get(ref, [])
            state = "unknown"
            if len(parts) == 1 and not ref.endswith("?"):
                fields = [key for key in ("value", "mpn", "populated") if key in term]
                if all(parts[0][key] is not None for key in fields):
                    state = "pass" if all(parts[0][key] == term[key] for key in fields) else "fail"
            return {"expected": term, "observed": parts, "status": state}
        pins = [term["isolated_pin"]] if "isolated_pin" in term else term["pins"]
        observed = {}
        indices = []
        dnp = []
        for pin in pins:
            hits = self.nets.get(pin, [])
            observed[pin] = [self.rows[i]["name"] for i in hits]
            ref = pin.rsplit(".", 1)[0]
            if len(self.parts.get(ref, [])) == 1 and not ref.endswith("?") and len(hits) == 1:
                indices.append(hits[0])
                if not self.parts[ref][0]["populated"]:
                    dnp.append(ref)
        if dnp:
            return {"status": "fail", "expected": term, "observed": observed, "not_populated": sorted(set(dnp))}
        if len(indices) != len(pins):
            state = "unknown"
        elif "isolated_pin" in term:
            state = "pass" if len(self.rows[indices[0]]["nodes"]) == 1 else "fail"
        else:
            net = self.rows[indices[0]]
            matches = len(set(indices)) == 1 and ("net" not in term or net["name"] == term["net"])
            state = "pass" if matches else "fail"
        return {"expected": term, "observed": observed, "status": state}

    def conjunction(self, terms: list[dict]) -> dict:
        checks = [self.observe(term) for term in terms]
        return {"status": _all([check["status"] for check in checks]), "observations": checks}


def _i2c_separation(circuit: _Circuit, endpoint: dict) -> dict:
    """Check two physical roles by resolved net identity, retaining the actual net witness."""
    pins = [endpoint["sda"], endpoint["scl"]]
    if pins[0] == pins[1]:
        return {"status": "unknown", "endpoint": endpoint, "reason": "ambiguous I2C pin binding"}
    same = circuit.observe({"pins": pins})
    if same.get("not_populated") or same["status"] == "unknown":
        return {"status": "unknown", "endpoint": endpoint, "observed": same["observed"]}
    if same["status"] == "pass":
        return {"status": "fail", "endpoint": endpoint, "observed": same["observed"],
                "reason": "SDA and SCL are shorted"}
    return {"status": "pass", "endpoint": endpoint, "observed": same["observed"]}


def _i2c_bus(circuit: _Circuit, endpoints: list[dict]) -> dict:
    roles = {role: [endpoint[role] for endpoint in endpoints] for role in ("sda", "scl")}
    if set(roles["sda"]).intersection(roles["scl"]):
        return {"status": "unknown", "reason": "one physical pin is bound to both I2C roles"}
    continuity = {role: circuit.observe({"pins": pins}) for role, pins in roles.items()}
    separation = [_i2c_separation(circuit, endpoint) for endpoint in endpoints]
    return {"status": _all([term["status"] for term in [*continuity.values(), *separation]]),
            "continuity": continuity, "separation": separation}


def _bus_line(circuit: _Circuit, anchor: str, ref: str, line: dict) -> dict:
    terms = []
    previous = anchor
    for pair in line.get("via", []):
        entry, exit_pin = pair
        if entry == exit_pin or entry.rsplit(".", 1)[0] != exit_pin.rsplit(".", 1)[0]:
            raise ValueError(f"bus transfer must use two separate pins on one component: {pair}")
        if previous != entry:
            terms.append({"pins": [previous, entry]})
        previous = exit_pin
    terminal = f"{ref}.{line['pin']}"
    terms.append({"pins": [previous, terminal]})
    return circuit.conjunction(terms)


def _i2c_addresses(circuit: _Circuit, bus: dict, devices: list[dict]) -> dict:
    """Decode each device's address table. A proven pair collides even if a third is unknown."""
    anchors = _i2c_separation(circuit, bus)
    decoded = {}
    owners: dict[tuple[int, int], list[str]] = defaultdict(list)
    for device in devices:
        ref = device["reference"]
        if ref in decoded:
            raise ValueError(f"duplicate device reference in address group: {ref}")
        lines = {line: _bus_line(circuit, bus[line], ref, device[line]) for line in ("sda", "scl")}
        terminal = {role: f"{ref}.{device[role]['pin']}" for role in ("sda", "scl")}
        separation = _i2c_separation(circuit, terminal)
        attached = _all([line["status"] for line in (anchors, separation, *lines.values())])
        cases = [{"address": row["address"], **circuit.conjunction(row["when"])}
                 for row in device["cases"]]
        possible = {row["address"] for row in cases if row["status"] != "fail"}
        definite = {row["address"] for row in cases if row["status"] == "pass"}
        address = None
        parts = circuit.parts.get(ref, [])
        if (attached == "pass" and len(parts) == 1 and parts[0]["populated"] and not ref.endswith("?")
                and definite == possible and len(definite) == 1):
            address = next(iter(definite))
            owners[device["address_bits"], address].append(ref)
        decoded[ref] = {"address": address, "address_bits": device["address_bits"], "cases": cases,
                        "bus_paths": lines, "separation": separation}
    collisions = [{"address_bits": bits, "address": address, "references": refs}
                  for (bits, address), refs in owners.items() if len(refs) > 1]
    complete = all(row["address"] is not None for row in decoded.values())
    shorted = any(row["separation"]["status"] == "fail" for row in decoded.values())
    status = "fail" if collisions or shorted else "pass" if complete else "unknown"
    status = _all([anchors["status"], status])
    return {"status": status, "bus_anchors": anchors, "devices": decoded, "collisions": collisions}


def verify_functional_constraints(projection: dict, constraints: dict, source_ids: set[str],
                                  brief: dict) -> dict:
    """Evaluate a schema-validated constraint_set.v1; retain premise provenance in each result."""
    circuit = _Circuit(projection)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    requirements = {}
    for req in brief["items"]:
        rid = req["constraint_id"]
        if req["kind"] != "board_function" or rid in requirements:
            raise ValueError(f"invalid or duplicate board function: {rid}")
        requirements[rid] = req
    covered = set()
    for item in constraints["items"]:
        kind = item["kind"]
        if not kind.startswith("functional."):
            continue
        cid = item["constraint_id"]
        if cid in seen:
            raise ValueError(f"duplicate functional constraint: {cid}")
        seen.add(cid)
        rid = item["requirement_id"]
        if rid not in requirements:
            raise ValueError(f"constraint {cid} refers to a function absent from the brief: {rid}")
        req = requirements[rid]
        if req.get("interface") != "i2c" or kind in {"functional.i2c_bus", "functional.i2c_addresses"}:
            covered.add(rid)
        row = {key: item[key] for key in ("constraint_id", "kind", "requirement_id")}
        row["requirement"] = req["requirement"]
        row["basis"] = "inferred" if "inferred" in {item["basis"], req["basis"]} else "documented"
        row["evidence_refs"] = sorted(set(req.get("evidence_refs", []) + item["evidence_refs"]))
        missing = sorted({source_id_of_ref(ref) for ref in row["evidence_refs"]} - source_ids)
        prerequisites = circuit.conjunction(item.get("assumptions", []))
        if kind == "functional.unresolved" or missing or not req.get("evidence_refs") or not item["evidence_refs"]:
            detail = {"status": "unknown", "reason": item.get("missing", "missing source evidence"),
                      "unresolved_sources": missing}
        elif prerequisites["status"] != "pass":
            detail = {"status": "unknown", "reason": "device, firmware or assembly assumptions do not hold",
                      "assumptions": prerequisites}
        elif kind == "functional.connection":
            alternatives = [circuit.conjunction(terms) for terms in item["alternatives"]]
            detail = {"status": _any([alt["status"] for alt in alternatives]),
                      "alternatives": alternatives}
        elif kind == "functional.i2c_bus":
            detail = _i2c_bus(circuit, item["endpoints"])
        elif kind == "functional.i2c_addresses":
            detail = _i2c_addresses(circuit, item["bus"], item["devices"])
        else:
            raise ValueError(f"unsupported functional constraint: {kind}")
        results.append({**row, **detail})
    for rid in sorted(requirements.keys() - covered):
        req = requirements[rid]
        reason = "I2C pin bindings required" if req.get("interface") == "i2c" else "no checks supplied"
        results.append({"requirement_id": rid, "requirement": req["requirement"],
                        "basis": req["basis"], "status": "unknown", "reason": reason})
    return {
        "status": _all([row["status"] for row in results]) if results else "unknown",
        "results": results,
        "coverage": {
            "requirements": len(requirements), "constraints": len(seen),
            "unbound_requirements": sorted(requirements.keys() - covered),
            "inferred": sum(row["basis"] == "inferred" for row in results),
            "unresolved": sum(row["status"] == "unknown" for row in results),
        },
    }
