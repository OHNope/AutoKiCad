"""Mechanical lands that reuse a contact's pin number (sc035hgs J1 hold-down regression)."""

from kicad_auto_mcp.sch.footprint_pad_roles import (
    grounded_hold_down_findings, is_ground_or_no_net, pad_net_findings,
    shared_number_mechanical_pads,
)

FOOTPRINT = "Adapter_Local:HDGC_1.0K-GT-15PB_1x15_P1.00mm_Vertical"


def _connector(hold_down_numbers: tuple[str, str]) -> list[dict]:
    """1x15 1.00 mm row plus two 2.6x3 mm hold-down lands, as in the sc035hgs J1 footprint."""
    pads = [{"number": str(n), "position": [n - 8.0, -0.9], "size": [0.6, 1.8]}
            for n in range(1, 16)]
    pads.append({"number": hold_down_numbers[0], "position": [-9.35, 1.27], "size": [2.6, 3.0]})
    pads.append({"number": hold_down_numbers[1], "position": [9.35, 1.227], "size": [2.6, 3.0]})
    return pads


def test_hold_down_on_supply_pin_is_blocking_and_ground_pin_is_not() -> None:
    pads = _connector(("6", "9"))
    candidates = shared_number_mechanical_pads(pads, footprint_name=FOOTPRINT)
    assert {item["number"] for item in candidates} == {"6", "9"}
    assert all(not item["within_contact_envelope"] for item in candidates)
    assert all({"area_ratio", "outside_contact_row"} <= set(item["reasons"]) for item in candidates)

    findings = pad_net_findings(pads, reference="J1", footprint=FOOTPRINT,
                                net_for_pin={"6": "+3V3", "9": "GND"})
    assert [(item["pin"], item["net"], item["blocking"], item["level"]) for item in findings] == [
        ("6", "+3V3", True, "must")]

    fixed = pad_net_findings(_connector(("1", "15")), reference="J1", footprint=FOOTPRINT,
                             net_for_pin={"1": "GND", "15": "GND", "6": "+3V3"})
    assert fixed == []


def test_ordinary_duplicate_pad_patterns_are_not_flagged() -> None:
    switch = [{"number": number, "position": position, "size": [1.5, 1.5]}
              for number, position in (("1", [0, 0]), ("1", [6.5, 0]),
                                       ("2", [0, 4.5]), ("2", [6.5, 4.5]))]
    assert shared_number_mechanical_pads(switch) == []

    thermal_vias = [{"number": str(n), "position": [n * 0.5 - 1.25, 1.5], "size": [0.3, 0.8]}
                    for n in range(1, 5)]
    thermal_vias += [{"number": "5", "position": [0, 0], "size": [1.6, 1.6]}]
    thermal_vias += [{"number": "5", "position": [x, 0], "size": [0.3, 0.3]} for x in (-0.5, 0.5)]
    assert shared_number_mechanical_pads(thermal_vias) == []

    sot223 = [{"number": str(n), "position": [(n - 2) * 2.3, 3.15], "size": [1.5, 2.0]}
              for n in range(1, 4)]
    sot223.append({"number": "2", "position": [0, -3.15], "size": [3.5, 2.0]})
    assert shared_number_mechanical_pads(sot223, footprint_name="Package_TO_SOT_SMD:SOT-223-3_TabPin2") == []
    assert [item["number"] for item in shared_number_mechanical_pads(sot223)] == ["2"]


def test_exposed_pad_inside_contact_envelope_is_non_blocking() -> None:
    pads = [{"number": str(n), "position": [-1.9 if n <= 4 else 1.9, (n - 1) % 4 * 1.27 - 1.9],
             "size": [0.6, 1.5]} for n in range(1, 9)]
    pads.append({"number": "5", "position": [0, 0], "size": [3.0, 4.0]})
    [finding] = pad_net_findings(pads, reference="Q1", footprint="Package_SO:PowerPAK_SO-8_Single",
                                 net_for_pin={"5": "SW"})
    assert finding["pad"]["within_contact_envelope"] is True
    assert (finding["blocking"], finding["level"], finding["severity"]) == (False, "should", "warning")


def test_no_net_and_ground_names() -> None:
    assert is_ground_or_no_net("")
    assert is_ground_or_no_net("unconnected-(J1-Pad6)")
    assert is_ground_or_no_net("/Power/GND")
    assert not is_ground_or_no_net("+3V3")


def test_grounded_hold_down_manifest_is_checked_against_footprint_and_schematic() -> None:
    manifest = {"schema_version": "project_library_manifest.v1", "footprints": [{
        "lib_id": FOOTPRINT,
        "grounded_hold_down_lands": [
            {"local_position_mm": [-9.35, 1.27], "size_mm": [2.6, 3.0], "mapped_schematic_gnd_pin": "6"},
            {"local_position_mm": [9.35, 1.227], "size_mm": [2.6, 3.0], "mapped_schematic_gnd_pin": "15"},
        ],
    }]}
    nets = {("J1", "6"): "+3V3", ("J1", "15"): "GND"}
    findings = grounded_hold_down_findings(
        manifest, manifest_ref="libraries/manifest.json",
        footprint_pads={FOOTPRINT: _connector(("6", "9"))},
        references_by_footprint={FOOTPRINT: ["J1"]}, nets_by_pin=nets)
    assert sorted((item["code"], item["pin"]) for item in findings) == [
        # The footprint still numbers the right-hand land 9, not the manifest's 15.
        ("grounded_hold_down_footprint_mismatch", "15"),
        ("grounded_hold_down_pin_not_ground", "6"),
    ]

    manifest["footprints"][0]["grounded_hold_down_lands"][0]["mapped_schematic_gnd_pin"] = "1"
    assert grounded_hold_down_findings(
        manifest, manifest_ref="libraries/manifest.json",
        footprint_pads={FOOTPRINT: _connector(("1", "15"))},
        references_by_footprint={FOOTPRINT: ["J1"]},
        nets_by_pin={**nets, ("J1", "1"): "GND"}) == []
