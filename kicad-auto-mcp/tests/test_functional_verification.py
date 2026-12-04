from kicad_auto_mcp.sch.functional_verification import verify_functional_constraints
from kicad_auto_mcp.sch.schematic_projection import project_netlist


def test_shared_bus_collision_requires_two_reachable_fitted_targets_and_the_same_address_width():
    # U1 and U2 share SDA/SCL. Firmware must be able to address both in the same state.
    parts = " ".join(f'(comp (ref {ref}) (value MODULE) (tstamps "{ref}"))'
                     for ref in ("J1", "U1", "U2"))
    nets = " ".join(
        f'(net (name {name}) ' + " ".join(f'(node (ref {ref}) (pin "{pin}"))'
                                          for ref in ("J1", "U1", "U2")) + ')'
        for pin, name in ((1, "SDA"), (2, "SCL")))
    raw = f"(export (components {parts}) (nets {nets}))"
    graph = {"symbols": [], "labels": [], "wires": []}
    scope = {"kind": "board_function", "constraint_id": "sensors", "requirement": "Read both sensors",
             "basis": "inferred", "evidence_refs": ["source.brief"]}
    devices = [{"reference": ref, "sda": {"pin": "1"}, "scl": {"pin": "2"}, "address_bits": 7,
                "cases": [{"address": 80, "when": []}]} for ref in ("U1", "U2")]
    check = {"kind": "functional.i2c_addresses", "constraint_id": "addresses",
             "requirement_id": "sensors", "basis": "documented", "evidence_refs": ["source.part"],
             "bus": {"sda": "J1.1", "scl": "J1.2"}, "devices": devices}

    def evaluate(netlist, checks):
        return verify_functional_constraints(project_netlist(netlist, graph, []), {"items": checks},
                                             {"source.brief", "source.part"}, {"items": [scope]})

    conflict = evaluate(raw, [check])["results"][0]
    assert conflict["status"] == "fail" and conflict["basis"] == "inferred"
    assert conflict["collisions"][0]["references"] == ["U1", "U2"]
    devices[1]["address_bits"] = 10
    assert evaluate(raw, [check])["status"] == "pass"
    disconnected = raw.replace('(node (ref U2) (pin "2"))', '')
    assert evaluate(disconnected, [check])["status"] == "unknown"
    assert evaluate(raw, [])["coverage"]["unbound_requirements"] == ["sensors"]
    devices[1]["address_bits"] = 7
    not_fitted = raw.replace('(ref U2) (value MODULE)', '(ref U2) (value MODULE) (property (name dnp))')
    assert evaluate(not_fitted, [check])["status"] == "unknown"
