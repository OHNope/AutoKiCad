"""Rule files as documents: what one tells a designer before anything is drawn, and whether a new
one is well formed and says what its sources say."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator

from .design_rules import applies_to, in_family, modes_of, roles_of, rule_files

BRIEF_SCHEMA = "design_rule_brief.v1"


def design_rule_brief(parts: list[str], interfaces: list[str]) -> dict[str, Any]:
    """The conditions the shipped rule files put on the named parts and interfaces.

    ``rules`` are judged on the drawing later, ``notes`` are not.  A part no file covers is listed:
    its conditions have to come from its datasheet.
    """
    specs = rule_files()
    by_interface = {spec["id"]: spec for spec in specs if "regex" not in spec["match"]}
    unknown = sorted(set(interfaces) - by_interface.keys())
    if unknown:
        raise ValueError(f"no interface rule file {unknown}; there are {sorted(by_interface)}")
    covered = {part: [_conditions(spec, part) for spec in specs if in_family(spec, part)]
               for part in parts}
    return {
        "schema_version": BRIEF_SCHEMA,
        "parts": {part: files for part, files in covered.items() if files},
        "interfaces": {name: _conditions(by_interface[name], "") for name in interfaces},
        "without_rules": [part for part, files in covered.items() if not files],
        "other_interfaces": sorted(by_interface.keys() - set(interfaces)),
    }


def _conditions(spec: dict[str, Any], text: str) -> dict[str, Any]:
    rules = [rule for rule in spec["rules"] if applies_to(rule, text)]
    notes = [note for note in spec.get("notes", []) if applies_to(note, text)]
    return {
        "file": spec["id"],
        "rules": [{**{key: rule[key] for key in ("id", "strength", "when", "check") if key in rule},
                   "broken_means": rule["says"], "cites": _cites(rule)} for rule in rules],
        "notes": [{"says": note["says"], "cites": _cites(note)} for note in notes],
        "asks": {mode: spec["modes"][mode] for mode in sorted(modes_of(rules))},
        "pins": {role: spec["pins"][role] for role in sorted(roles_of(rules))},
        "sources": {source["id"]: source["title"] for source in spec["sources"]},
    }


def _cites(item: dict[str, Any]) -> list[str]:
    return [f"{basis['source']} p.{basis['page']}" for basis in item["basis"]]


def rule_file_problems(spec: dict[str, Any],
                       page_text: Callable[[str, int], str | None] | None = None) -> list[str]:
    """What is wrong with a rule file.  ``page_text`` returns the text of a page of the document
    with a sha256; without it the quotes are not looked up."""
    schema = json.loads((files("kicad_auto_mcp") / "resources/schemas/design-rules/rules.v1.schema.json")
                        .read_text(encoding="utf-8"))
    malformed = [f"{error.json_path}: {error.message[:200]}"
                 for error in Draft202012Validator(schema).iter_errors(spec)]
    return malformed or [*_reference_problems(spec), *_quote_problems(spec, page_text)]


def _reference_problems(spec: dict[str, Any]) -> list[str]:
    """Names that lead nowhere or two ways."""
    problems = []
    roles, items = set(spec["pins"]), [*spec["rules"], *spec.get("notes", [])]
    patterns = [("match", spec["match"][key]) for key in ("regex", "exclude") if key in spec["match"]]
    patterns += [("match.without", name) for name in spec["match"].get("without", [])]
    patterns += [(f"pins.{role}", name) for role, names in spec["pins"].items() for name in names]
    patterns += [("packages", package["footprint"]) for package in spec.get("packages", [])]
    patterns += [("applies", item["applies"]) for item in items if "applies" in item]
    for where, pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as error:
            problems.append(f"{where}: {pattern!r} is not a regex: {error}")
    if problems:
        return problems
    for role, names in spec["pins"].items():
        others = [other for other in roles - {role} for name in names if re.fullmatch(
            "|".join(f"(?:{spelling})" for spelling in spec["pins"][other]), name, re.IGNORECASE)]
        if others:
            problems.append(f"pins.{role}: a name of it is also {sorted(set(others))}")
    named = {"match.needs": set(spec["match"].get("needs", [])), "optional": set(spec.get("optional", [])), "rules": roles_of(spec["rules"]),
             "packages": {role for package in spec.get("packages", []) for role in package["pins"].values()}}
    problems.extend(f"{where}: unknown roles {sorted(used - roles)}"
                    for where, used in named.items() if used - roles)
    if modes_of(spec["rules"]) != set(spec.get("modes", {})):
        problems.append("modes: one question for each mode the rules use, and no other")
    problems.extend(f"rule {name} is there {count} times" for name, count in
                    Counter(rule["id"] for rule in spec["rules"]).items() if count > 1)
    return problems


def _quote_problems(spec: dict[str, Any],
                    page_text: Callable[[str, int], str | None] | None) -> list[str]:
    problems = []
    sources = {source["id"]: source["sha256"] for source in spec["sources"]}
    groups = (("packages", spec.get("packages", [])), ("rules", spec["rules"]), ("notes", spec.get("notes", [])))
    for group, items in groups:
        for index, item in enumerate(items):
            for cited in item["basis"]:
                where = f"{group}[{index}] {item.get('id', '')}".strip()
                if cited["source"] not in sources:
                    problems.append(f"{where}: unknown source {cited['source']}")
                    continue
                if page_text is None:
                    continue
                text = page_text(sources[cited["source"]], cited["page"])
                if text is None:
                    problems.append(f"{where}: no page {cited['page']} of {cited['source']} in the global "
                                    "library; give the PDF with --pdf")
                elif _plain(cited["quote"]) not in _plain(text):
                    problems.append(f"{where}: quote is not on page {cited['page']} of "
                                    f"{cited['source']}: {cited['quote'][:60]!r}")
    return problems


def _plain(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())
