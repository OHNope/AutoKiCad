"""The shipped design rule files, and their verdict on a real board.

Here a finished board must come out clean, say what was not judged, and break a condition it does
not meet.  Boards with defects their authors later fixed are judged by the history benchmark, which
runs this package.
"""

from __future__ import annotations

import json
import re
from fractions import Fraction
from pathlib import Path

import pytest

from kicad_auto_mcp.sch.design_rule_report import blocking_items, design_rule_report
from kicad_auto_mcp.core.net_names import names_supply_net, net_voltage
from kicad_auto_mcp.core.si_value import parse_si_value
from kicad_auto_mcp.sch.design_rules import CHECKS, judge, modes_of, roles_of, rule_files
from kicad_auto_mcp.sch.rule_circuit import ELEMENT_CLASSES, Board, circuit_of

TUTORIAL = Path(__file__).parent / "fixtures/design_rules/tutorial.schematic_projection.json"


def _checks(expression):
    for key in ("all", "any"):
        if key in expression:
            return [leaf for item in expression[key] for leaf in _checks(item)]
    return _checks(expression["not"]) if "not" in expression else [expression]


@pytest.mark.parametrize("spec", rule_files(), ids=lambda spec: spec["id"])
def test_a_rule_file_says_only_what_the_evaluator_reads_and_cites_every_rule(spec):
    sources = {source["id"] for source in spec["sources"]}
    roles = set(spec["pins"])
    assert all(source["title"] and source["sha256"] for source in spec["sources"])
    assert set(spec["match"].get("needs", [])) <= roles
    assert modes_of(spec["rules"]) == set(spec.get("modes", {}))
    assert roles_of(spec["rules"]) <= roles
    assert len({rule["id"] for rule in spec["rules"]}) == len(spec["rules"])
    for package in spec.get("packages", []):
        re.compile(package["footprint"])
        assert set(package["pins"].values()) <= roles
    for item in [*spec["rules"], *spec.get("packages", [])]:
        assert item["basis"] and all(basis["source"] in sources and basis["page"] and basis["quote"]
                                     for basis in item["basis"])
    for rule in spec["rules"]:
        assert rule["strength"] in {"must", "recommended"} and rule["says"]
        re.compile(rule.get("applies", ""))
        for leaf in _checks({"all": [rule["check"], *rule.get("when", [])]}):
            assert sum(name in leaf for name in (*CHECKS, "mode")) == 1, leaf
            assert leaf.get("part_to") in {None, *ELEMENT_CLASSES}


def test_a_finished_board_passes_and_names_the_part_nobody_judged(tmp_path):
    projection = json.loads(TUTORIAL.read_text(encoding="utf-8"))
    report = design_rule_report(circuit_of(projection), tmp_path)
    assert blocking_items(report) == [] and report["open_items"] == []
    assert report["coverage"] == {"parts_with_rules": 3, "parts_without_rules": 1,
                                  "without_rules": ["U3 USBLC6-2SC6"]}
    assert {item.split(".")[1] for item in report["passed"]} == {"esp32-s3", "rt9080", "usb-c"}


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


def test_a_name_or_value_that_does_not_plainly_state_a_rail_or_quantity_is_not_read():
    """False alarms at must level come from reading more into a name than it says."""
    assert {name: net_voltage(name) for name in ("+3V3_LDO", "3V3_LDO_IN", "FAN_12V", "GND")} == {
        "+3V3_LDO": Fraction(33, 10), "3V3_LDO_IN": None, "FAN_12V": None, "GND": 0}
    assert all(map(names_supply_net, ("VBUS_IN", "+BATT", "+3.3VA", "VCC_3")))
    assert not any(map(names_supply_net, ("VBUS_DET", "PWR_EN", "POWER_GOOD", "CC1", "VOUT_FB")))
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
