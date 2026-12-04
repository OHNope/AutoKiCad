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
    # A downstream short is observable even when the connector anchors remain distinct.
    target_pins = ['(node (ref U2) (pin "1"))', '(node (ref U2) (pin "2"))']
    shorted = raw.replace(target_pins[0], "").replace(target_pins[1], " ".join(target_pins))
    witness = evaluate(shorted, [check])["results"][0]
    assert witness["status"] == "fail" and witness["devices"]["U2"]["separation"]["status"] == "fail"


def test_i2c_binding_rejects_a_short_where_both_continuity_checks_pass():
    parts = '(comp (ref U1) (value sensor) (tstamps u)) (comp (ref J1) (value header) (tstamps j))'
    groups = ['(node (ref U1) (pin 1)) (node (ref J1) (pin 1))',
              '(node (ref U1) (pin 2)) (node (ref J1) (pin 2))']
    scope = {"kind": "board_function", "constraint_id": "sensor", "requirement": "Read sensor",
             "interface": "i2c", "basis": "documented", "evidence_refs": ["spec"]}
    check = {"kind": "functional.i2c_bus", "constraint_id": "bus", "requirement_id": "sensor",
             "endpoints": [{"sda": "U1.1", "scl": "U1.2"}, {"sda": "J1.1", "scl": "J1.2"}],
             "basis": "documented", "evidence_refs": ["spec"]}

    def evaluate(nets, item):
        raw = f'(export (components {parts}) (nets {nets}))'
        projection = project_netlist(raw, {"symbols": [], "labels": [], "wires": []}, [])
        return verify_functional_constraints(projection, {"items": [item]}, {"spec"}, {"items": [scope]})

    wired = f'(net (name A) {groups[0]}) (net (name B) {groups[1]})'
    assert evaluate(wired, check)["status"] == "pass"
    short = f'(net (name A) {groups[0]} {groups[1]})'
    witness = evaluate(short, check)["results"][0]
    assert witness["status"] == "fail" and witness["separation"][0]["observed"] == {"U1.1": ["A"], "U1.2": ["A"]}
    assert evaluate(wired.replace("(node (ref U1) (pin 1))", ""), check)["status"] == "unknown"
    generic = {**check, "kind": "functional.connection", "alternatives": [[{"pins": ["J1.1", "U1.1"]}]]}
    del generic["endpoints"]
    assert evaluate(short, generic)["status"] == "unknown"
