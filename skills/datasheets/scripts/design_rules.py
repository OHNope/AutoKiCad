#!/usr/bin/env python3
"""Reusable design rules: read them before drawing, judge a schematic by them, check a new file."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    cache_pdf_assets, design_rule_brief, design_rule_summary, pdf_page_text, rule_file_problems,
    schematic_design_rules,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    brief = commands.add_parser(
        "brief", help="the conditions the rule files put on chosen parts and interfaces")
    brief.add_argument("--part", action="append", default=[], help="exact MPN; repeatable")
    brief.add_argument("--interface", action="append", default=[],
                       help="interface rule file, such as usb-c; repeatable")
    check = commands.add_parser(
        "check", help="judge a schematic; exits 1 while a violation or question blocks it")
    check.add_argument("--schematic", required=True, help="root .kicad_sch")
    validate = commands.add_parser(
        "validate", help="check the form of a rule file and every quote against the global library")
    validate.add_argument("--file", required=True)
    validate.add_argument("--pdf", action="append", default=[],
                          help="a cited PDF whose pages the global library lacks; caches them; repeatable")
    args = parser.parse_args()

    if args.command == "brief":
        result, status = design_rule_brief(args.part, args.interface), 0
    elif args.command == "check":
        report = schematic_design_rules(Path(args.schematic).expanduser().resolve())
        result = {"summary": design_rule_summary(report),
                  **{key: report[key] for key in (
                      "violations", "questions", "open_items", "recommendations", "excepted",
                      "unclassified_symbols", "coverage", "answers")}}
        status = int(bool(report["violations"] or report["questions"]))
    else:
        for pdf in args.pdf:
            cache_pdf_assets(pdf)
        problems = rule_file_problems(json.loads(Path(args.file).read_text(encoding="utf-8")),
                                      pdf_page_text)
        result, status = {"valid": not problems, "problems": problems}, int(bool(problems))
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
