"""The shipped design rule files, and their verdict on a real board.

Here a finished board must come out clean, say what was not judged, and break a condition it does
not meet.  Boards with defects their authors later fixed are judged by the history benchmark, which
runs this package.
"""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import pytest

from kicad_auto_mcp.sch.design_rule_report import blocking_items, design_rule_report
from kicad_auto_mcp.core.net_names import names_supply_net, net_voltage
from kicad_auto_mcp.core.si_value import parse_si_value
from kicad_auto_mcp.sch.design_rule_files import design_rule_brief, rule_file_problems
from kicad_auto_mcp.sch.design_rules import judge, rule_files
from kicad_auto_mcp.sch.rule_circuit import Board, circuit_of

TUTORIAL = Path(__file__).parent / "fixtures/design_rules/tutorial.schematic_projection.json"


@pytest.mark.parametrize("spec", rule_files(), ids=lambda spec: spec["id"])
def test_a_shipped_rule_file_is_well_formed_and_cites_every_rule(spec):
    assert rule_file_problems(spec) == []


def test_a_finished_board_passes_and_names_the_part_nobody_judged(tmp_path, monkeypatch):
    circuit = circuit_of(json.loads(TUTORIAL.read_text(encoding="utf-8")))
    report = design_rule_report(circuit, tmp_path)
    assert blocking_items(report) == [] and report["open_items"] == []
    assert {item.split(".")[1] for item in report["passed"]} == {"esp32-s3", "rt9080", "usb-c", "usblc6"}

    fewer = [spec for spec in rule_files() if spec["id"] != "usblc6"]
    monkeypatch.setattr("kicad_auto_mcp.sch.design_rule_report.rule_files", lambda: fewer)
    assert design_rule_report(circuit, tmp_path)["coverage"] == {
        "parts_with_rules": 3, "parts_without_rules": 1, "without_rules": ["U3 USBLC6-2SC6"]}


def test_a_condition_the_board_does_not_meet_is_a_violation_and_an_unread_one_is_not():
    """The board's regulator joins VIN and EN and puts out 3.3 V; nothing says what is on BYP."""
    board = Board(circuit_of(json.loads(TUTORIAL.read_text(encoding="utf-8"))))
    shipped = next(spec for spec in rule_files() if spec["id"] == "rt9080")
    checks = {"apart": {"pin": "VIN", "apart": "EN"}, "level": {"pin": "VOUT", "volts": ["1", "2"]},
              "ground": {"pin": "VOUT", "is": "ground"}, "absent": {"pin": "SNS", "same_net": "VOUT"},
              "small": {"pin": "VOUT", "part_to": "capacitor", "to": "ground", "range": [None, "1e-9"]}}
    rules = [{"id": name, "strength": "must", "says": name, "check": check}
             for name, check in checks.items()]
    outcomes = {record["rule"]: record["outcome"]
                for record in judge(board, [{**shipped, "packages": [], "rules": rules}])}
    assert outcomes == {**dict.fromkeys(checks, "violation"), "absent": "unknown"}

    # The regulator has no SNS pin, and the file may say that some variants do not.  A check about it
    # alone is dropped; it is no alternative to another condition, and what needs it cannot hold.
    broken, met = {"pin": "VOUT", "is": "ground"}, {"pin": "VOUT", "is": "supply"}
    for check, outcome in ((checks["absent"], "not_applicable"),
                           ({"any": [broken, checks["absent"]]}, "violation"),
                           ({"any": [broken, {"all": [met, checks["absent"]]}]}, "violation"),
                           ({"any": [met, checks["absent"]]}, "pass"),
                           ({"all": [broken, checks["absent"]]}, "violation")):
        rule = {"id": "r", "strength": "must", "says": "r", "check": check}
        records = judge(board, [{**shipped, "optional": ["SNS"], "packages": [], "rules": [rule]}])
        assert [record["outcome"] for record in records] == [outcome], check


def test_a_name_or_value_that_does_not_plainly_state_a_rail_or_quantity_is_not_read():
    """False alarms at must level come from reading more into a name than it says."""
    assert {name: net_voltage(name) for name in ("+3V3_LDO", "3V3_LDO_IN", "FAN_12V", "GND")} == {
        "+3V3_LDO": Fraction(33, 10), "3V3_LDO_IN": None, "FAN_12V": None, "GND": 0}
    assert all(map(names_supply_net, ("VBUS_IN", "+BATT", "+3.3VA", "VCC_3")))
    assert not any(map(names_supply_net, ("VBUS_DET", "5VEN", "5VOK", "PWR_EN", "POWER_GOOD", "CC1", "VOUT_FB")))
    assert parse_si_value("0.1uF/50V", "capacitance") == Fraction(1, 10**7)
    assert parse_si_value("104", "capacitance") is None is parse_si_value("0603", "resistance")


def test_an_answer_file_the_program_cannot_trust_is_refused(tmp_path):
    """Only the user excepts a rule, and a quoted source must contain the quote."""
    circuit = circuit_of(json.loads(TUTORIAL.read_text(encoding="utf-8")))
    entry = {"file": "rt9080", "statement": "the regulator is a spare", "components": {}}
    for section, extra, message in (
            ("exceptions", {"rule": "en-driven", "source": "ai"}, "only the user"),
            ("modes", {"mode": "output_needed", "answer": False, "source": TUTORIAL.name},
             "statement is not in"),
            ("modes", {"mode": "output_needed", "answer": False,
                       "source": "schematic-rule-answers.json"}, "nor a design document")):
        (tmp_path / TUTORIAL.name).write_bytes(TUTORIAL.read_bytes())
        (tmp_path / "schematic-rule-answers.json").write_text(json.dumps(
            {"schema_version": "schematic_rule_answers.v1", section: [{**entry, **extra}]}))
        with pytest.raises(ValueError, match=message):
            design_rule_report(circuit, tmp_path)


def test_the_brief_gives_the_variant_its_own_conditions_and_names_a_part_without_rules():
    """Modules with octal PSRAM lose IO35-IO37 and do not strap VDD_SPI; the others the reverse."""
    brief = design_rule_brief(["ESP32-S3-WROOM-1-N16R8", "ESP32-S3-WROOM-1-N8", "TPS61023DRLR"], ["usb-c"])
    rules = {part: {rule["id"] for rule in files[0]["rules"]} for part, files in brief["parts"].items()}
    octal, plain = rules["ESP32-S3-WROOM-1-N16R8"], rules["ESP32-S3-WROOM-1-N8"]
    assert octal - plain == {"octal-psram-pins-unused"} and plain - octal == {"gpio45-not-held-high"}
    assert brief["without_rules"] == ["TPS61023DRLR"]
    assert "cc-terminated" in {rule["id"] for rule in brief["interfaces"]["usb-c"]["rules"]}


def test_a_draft_with_a_slip_is_reported_not_judged():
    """The format check is all that stands between a new file and every later board."""
    spec = next(spec for spec in rule_files() if spec["id"] == "rt9080")
    assert any("quote is not on page" in problem
               for problem in rule_file_problems(spec, lambda sha256, page: "another page"))
    rule = spec["rules"][0]
    for slip in ({"pin": "VIN", "is": "power"}, {"pin": "VIN", "is": "supply", "some": True, "volts": ["3", "4"]},
                 {"pin": "VCC", "is": "supply"}, {"pin": "VIN", "pulled": "high"}):
        assert rule_file_problems({**spec, "rules": [{**rule, "check": slip}]}), slip
    assert rule_file_problems({"id": "draft"})
