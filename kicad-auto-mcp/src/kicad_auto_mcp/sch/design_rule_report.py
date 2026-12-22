"""What the shipped design rules say about one schematic, with the project's recorded answers.

``schematic-rule-answers.json`` sits in the project root and is committed with the design.  It holds
what the drawing cannot say: how the designer uses a part (``modes``), the user's exceptions to
``must`` rules (``exceptions``) and what a non-standard symbol is (``parts``).  An answer about a
component carries the binding the report printed for it; when the part, the rule or the nets at its
pins change, the binding no longer matches and the question is open again.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..core.cli import generate_netlist
from ..core.hash_utils import canonical_json_sha256, file_sha256
from .design_rules import (
    BOARD_FILE, RULE_FORMAT, answer_binding, judge, modes_of, rule_files, rule_set_sha256,
)
from .rule_circuit import ELEMENT_CLASSES, Board, Circuit, circuit_of
from .schematic_drawing import SchematicDrawing
from .schematic_projection import project_netlist

REPORT_SCHEMA = "design_rule_report.v1"
ANSWERS_SCHEMA = "schematic_rule_answers.v1"
ANSWERS_FILE = "schematic-rule-answers.json"
_ANSWER_FIELDS = {
    "modes": {"file", "mode", "answer", "source", "statement", "components"},
    "exceptions": {"file", "rule", "source", "statement", "components"},
    "parts": {"lib_id", "class", "basis"},
}


def load_rule_answers(project_root: Path) -> tuple[dict[str, Any], str | None]:
    """The project's answers and the file's digest; empty when the project has none."""
    path = project_root / ANSWERS_FILE
    if not path.is_file():
        return {section: [] for section in _ANSWER_FIELDS}, None
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema_version") != ANSWERS_SCHEMA:
        raise ValueError(f"{ANSWERS_FILE}: schema_version must be {ANSWERS_SCHEMA}")
    if document.keys() - {"schema_version", *_ANSWER_FIELDS}:
        raise ValueError(f"{ANSWERS_FILE}: unknown sections "
                         f"{sorted(document.keys() - {'schema_version', *_ANSWER_FIELDS})}")
    answers = {section: document.get(section, []) for section in _ANSWER_FIELDS}
    for section, entries in answers.items():
        for index, entry in enumerate(entries):
            problem = _entry_problem(section, entry, project_root)
            if problem:
                raise ValueError(f"{ANSWERS_FILE}: {section}[{index}]: {problem}")
    return answers, file_sha256(path)


def _entry_problem(section: str, entry: dict[str, Any], project_root: Path) -> str | None:
    if entry.keys() != _ANSWER_FIELDS[section]:
        return f"fields must be {sorted(_ANSWER_FIELDS[section])}"
    if section == "parts":
        if entry["class"] not in ELEMENT_CLASSES:
            return f"class must be one of {sorted(ELEMENT_CLASSES)}"
        return None if entry["basis"].strip() else "basis must say what shows the class"
    if not isinstance(entry["components"], dict):
        return "components must map each component key to its binding"
    if not entry["statement"].strip():
        return "statement must quote the user or the source verbatim"
    if section == "modes" and not isinstance(entry["answer"], bool):
        return "answer must be true or false"
    if entry["source"] == "user":
        return None
    if section == "exceptions":
        return "only the user can except a must rule: source must be 'user'"
    root = project_root.resolve()
    source = (root / entry["source"]).resolve()
    if (not source.is_file() or not source.is_relative_to(root) or source.name == ANSWERS_FILE
            or ".kicad-auto" in source.relative_to(root).parts):
        return f"source is neither 'user' nor a design document of the project: {entry['source']}"
    text = " ".join(source.read_text(encoding="utf-8").split())
    return (None if " ".join(entry["statement"].split()) in text
            else f"statement is not in {entry['source']}")


def schematic_design_rules(path: Path, drawing: SchematicDrawing | None = None,
                           netlist: dict[str, Any] | None = None) -> dict[str, Any]:
    """The report for one schematic file, with the answers of the project it lies in."""
    drawing, netlist = drawing or SchematicDrawing.read(path), netlist or generate_netlist(path)
    return design_rule_report(
        circuit_of(project_netlist(netlist["raw"], drawing.graph, drawing.pins)), path.parent)


def design_rule_report(circuit: Circuit, project_root: Path) -> dict[str, Any]:
    """Judge one circuit by every shipped rule file.

    ``violations`` and ``questions`` block until the drawing is fixed, the user excepts the rule or
    the question is answered.  ``open_items`` are ``must`` rules the program could not judge: the
    semantic review answers each, and the user can except one it wrongly fails.  Parts without rules are listed, never counted as passed.
    """
    specs = {spec["id"]: spec for spec in rule_files()}
    answers, answers_sha256 = load_rule_answers(project_root)
    board = Board(circuit, {entry["lib_id"]: entry["class"] for entry in answers["parts"]})

    def binding(file: str, component: str, rule_ids: set[str], nets: list[str] = ()) -> str:
        if file == BOARD_FILE:
            return canonical_json_sha256(list(nets))
        return answer_binding(board, specs[file], board.parts[component], rule_ids)

    def mode_binding(file: str, component: str, mode: str) -> str:
        return binding(file, component, {rule["id"] for rule in specs[file]["rules"]
                                         if mode in modes_of(rule)})

    stale: list[dict[str, Any]] = []
    modes: dict[tuple[str, str], dict[str, bool]] = defaultdict(dict)
    for entry in answers["modes"]:
        spec = specs.get(entry["file"], {})
        for component, recorded in entry["components"].items():
            current = (component in board.parts and entry["mode"] in spec.get("modes", {})
                       and mode_binding(entry["file"], component, entry["mode"]) == recorded)
            if current:
                modes[entry["file"], component][entry["mode"]] = entry["answer"]
            else:
                stale.append({"section": "modes", "file": entry["file"], "mode": entry["mode"],
                              "component": component})
    exceptions = {(entry["file"], entry["rule"], component): (recorded, entry["statement"])
                  for entry in answers["exceptions"]
                  for component, recorded in entry["components"].items()}

    records = judge(board, list(specs.values()), modes)
    sections: dict[str, list[dict[str, Any]]] = {
        name: [] for name in ("violations", "excepted", "open_items", "recommendations")}
    counts: dict[str, int] = defaultdict(int)
    questions: dict[tuple[str, str], dict[str, Any]] = {}
    passed, no_such_pin = [], {}
    for record in records:
        outcome, must = record.pop("outcome"), record["strength"] == "must"
        counts[f"{record['strength']}_{outcome}"] += 1
        item_id = ".".join(filter(None, ("design_rules", record["file"], record["rule"],
                                         record["reference"])))
        item = {"item_id": item_id, **record}
        if outcome == "pass":
            passed.append(item_id)
        elif must and "no_such_pin" in record:
            no_such_pin[item_id] = record["no_such_pin"]
        elif must and (outcome == "violation" or outcome == "unknown" and record["kind"] != "mode"):
            digest = binding(record["file"], record["component"], {record["rule"]},
                             record.get("nets", ()))
            recorded, statement = exceptions.pop(
                (record["file"], record["rule"], record["component"]), (None, None))
            if recorded == digest:
                sections["excepted"].append({**item, "statement": statement})
            else:
                sections["violations" if outcome == "violation" else "open_items"].append(
                    {**item, "binding": digest})
                if recorded:
                    stale.append(_stale_exception(record["file"], record["rule"], record["component"]))
        elif outcome == "violation":
            sections["recommendations"].append(item)
        elif outcome == "unknown" and must:
            mode = record["subject"]
            question = questions.setdefault((record["file"], mode), {
                "item_id": f"design_rules.{record['file']}.mode.{mode}", "file": record["file"],
                "mode": mode, "question": record["why"], "components": {}, "if_yes": []})
            question["components"][record["component"]] = {
                "reference": record["reference"],
                "binding": mode_binding(record["file"], record["component"], mode)}
            question["if_yes"].append({"rule": record["rule"], "reference": record["reference"],
                                       "says": record["says"]})
    stale.extend(_stale_exception(*key) for key in exceptions)

    judged = {record["component"] for record in records}
    read = {record["component"] for record in records if record["rule"] != "*"}
    without_rules = [part for key, part in board.parts.items()
                     if key not in judged and part.fitted and len(board.pin_numbers(key)) > 2
                     and board.classes.get(key) in (None, "active")]
    unclassified: dict[str, list[str]] = defaultdict(list)
    for item in sections["open_items"]:
        if item["kind"] == "symbol":
            unclassified[item["subject"]].append(item["item_id"])
    return {
        "schema_version": REPORT_SCHEMA, "rule_format": RULE_FORMAT,
        "rule_set_sha256": rule_set_sha256(list(specs.values())),
        "answers": {"file": ANSWERS_FILE, "sha256": answers_sha256, "stale": stale},
        "coverage": {
            "parts_with_rules": len(read - {""}),
            "parts_without_rules": len(without_rules),
            "without_rules": sorted({f"{part.reference} {part.value or part.symbol}"
                                     for part in without_rules}),
        },
        "counts": dict(sorted(counts.items())),
        **sections,
        "questions": [questions[key] for key in sorted(questions)],
        "unclassified_symbols": dict(sorted(unclassified.items())),
        "classified_by_project": answers["parts"],
        "no_such_pin": no_such_pin,
        "passed": passed,
    }


def _stale_exception(file: str, rule: str, component: str) -> dict[str, Any]:
    return {"section": "exceptions", "file": file, "rule": rule, "component": component}


def blocking_items(report: dict[str, Any]) -> list[str]:
    """The items of a report that no semantic review can settle."""
    return [item["item_id"] for section in ("violations", "questions") for item in report[section]]


def design_rule_summary(report: dict[str, Any]) -> dict[str, Any]:
    """Counts for a conversation: coverage first, so a clean result is not read as a judged board."""
    return {
        "parts_with_rules": report["coverage"]["parts_with_rules"],
        "parts_without_rules": report["coverage"]["parts_without_rules"],
        **{section: len(report[section]) for section in
           ("violations", "questions", "open_items", "excepted", "recommendations", "passed")},
        "stale_answers": len(report["answers"]["stale"]),
        "rule_set_sha256": report["rule_set_sha256"],
    }
