from kicad_auto_mcp.sch.sch_write_checks import milestone_check_delta


def _erc(flag_pin_uuid: str) -> dict:
    return {"report": {"sheets": [{"path": "/", "violations": [{
        "type": "pin_to_pin", "severity": "warning",
        "description": "Pins of type Bidirectional and Power output are connected",
        "items": [
            {"description": "Symbol U1 Pin 101", "pos": {"x": 0.9144, "y": 0.5969},
             "uuid": "f2c5da04-b3b8-4f95-a43d-1d62e5af221a"},
            {"description": "Symbol #FLG02 Pin 1", "pos": {"x": 1.6383, "y": 3.3782},
             "uuid": flag_pin_uuid},
        ],
    }]}]}}


def _static(schematic_path: str) -> dict:
    return {"findings": [{"code": "floating_label", "blocking": True, "position": [10.16, 10.16],
                          "object_refs": [{"kind": "label", "schematic_path": schematic_path,
                                           "fingerprint": "sha256:" + schematic_path[-1] * 64,
                                           "uuid": "a"}]}]}


def _checks(flag_pin_uuid: str, schematic_path: str) -> dict:
    return {"erc": _erc(flag_pin_uuid), "static_checks": _static(schematic_path),
            "presentation_lint": {"findings": []}}


def test_unchanged_findings_on_a_candidate_copy_are_not_new() -> None:
    # KiCad re-randomises virtual-symbol pin UUIDs per ERC run, and candidate checks read a
    # temporary copy: neither may turn an unchanged finding into a "new" one.
    delta = milestone_check_delta(_checks("uuid-run-1", "/p/board.kicad_sch"),
                         _checks("uuid-run-2", "/p/.board.candidate-x1.kicad_sch"))

    assert delta["new_erc_violations"] == 0 and delta["unchanged_erc_violations"] == 1
    assert delta["new_static_findings"] == 0 and delta["unchanged_static_findings"] == 1
    assert delta["acceptable"] is True
