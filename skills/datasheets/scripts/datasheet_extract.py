#!/usr/bin/env python3
"""Score, publish and locate structured datasheet extractions.

The extraction itself is written by the agent from selected PDF pages (see
references/extraction-schema.md).  This is the only supported way to persist it: ``publish``
validates the JSON, scores it, refuses anything below the minimum score, publishes it to the
global library and links it into the project's extraction cache.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from datasheet_extract_cache import (MIN_SCORE, PROJECT_EXTRACT_DIR, _load_index,
                                     _sanitize_mpn, cache_extraction, resolve_extract_dir,
                                     validate_extraction)
from datasheet_features import extraction_coverage
from datasheet_score import score_extraction

EPILOG = f"""\
commands:
  score    validate and score --extraction; writes nothing.
  publish  validate, score and stamp extraction_metadata.extraction_score/score_breakdown, then
           publish to the global library and link
           <project-root>/{PROJECT_EXTRACT_DIR}/<file> into the project manifest.
           Refused when validation fails, when the extraction's "mpn" differs from --mpn, or
           when the score is below {MIN_SCORE}.
  locate   report the project extraction file for --mpn and whether consumers accept it.
           The file name is derived from the MPN (sanitized plus a short hash); read it from
           here or from manifest.json, never construct it.

exit status: 0 on success (score: sufficient and valid), 2 otherwise.  Output is one JSON object.
"""


def _load(path: str) -> dict:
    extraction = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(extraction, dict):
        raise ValueError("extraction must be a JSON object")
    return extraction


def _assess(extraction: dict, expected_pin_count: int | None) -> dict:
    score = score_extraction(extraction, expected_pin_count)
    issues = validate_extraction(extraction)
    return {"score": score, "validation_issues": issues,
            "accepted": score["total"] >= MIN_SCORE and not issues, "min_score": MIN_SCORE}


def _locate(project_root: Path, mpn: str) -> dict:
    extract_dir = resolve_extract_dir(project_dir=project_root)
    key = _sanitize_mpn(mpn)
    entry = _load_index(extract_dir).get("extractions", {}).get(key)
    path = extract_dir / (entry["file"] if entry else f"{key}.json")
    coverage = extraction_coverage(mpn, project_dir=project_root)
    return {"mpn": mpn, "manifest_key": key, "path": str(path),
            "exists": path.is_file(), "available": coverage["available"],
            "reason": coverage["reason"], "is_skeleton": coverage["is_skeleton"],
            "present_sections": coverage["present_sections"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog=EPILOG,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("score", "publish", "locate"))
    parser.add_argument("--project-root", metavar="DIR", help="publish, locate")
    parser.add_argument("--mpn", help="exact MPN (publish, locate)")
    parser.add_argument("--extraction", metavar="JSON", help="extraction file (score, publish)")
    parser.add_argument("--source-pdf", metavar="PDF",
                        help="publish: the PDF the extraction was read from; its sha256 is "
                             "stored as extraction_metadata.source_pdf_hash")
    parser.add_argument("--expected-pin-count", type=int,
                        help="symbol/package pin count, sharpens pin-coverage scoring")
    args = parser.parse_args()
    try:
        if args.command == "locate":
            if not (args.project_root and args.mpn):
                raise ValueError("locate needs --project-root and --mpn")
            result = _locate(Path(args.project_root).expanduser().resolve(), args.mpn.strip())
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["available"] else 2
        if not args.extraction:
            raise ValueError(f"{args.command} needs --extraction")
        extraction = _load(args.extraction)
        assessment = _assess(extraction, args.expected_pin_count)
        if args.command == "score":
            print(json.dumps(assessment, ensure_ascii=False, indent=2))
            return 0 if assessment["accepted"] else 2
        if not (args.project_root and args.mpn):
            raise ValueError("publish needs --project-root and --mpn")
        mpn = args.mpn.strip()
        if str(extraction.get("mpn", "")).strip().casefold() != mpn.casefold():
            raise ValueError(f"extraction mpn {extraction.get('mpn')!r} does not match --mpn {mpn!r}")
        if not assessment["accepted"]:
            print(json.dumps({"published": False, **assessment}, ensure_ascii=False, indent=2))
            return 2
        source_pdf = Path(args.source_pdf).expanduser().resolve() if args.source_pdf else None
        if source_pdf is not None and not source_pdf.is_file():
            raise ValueError(f"source PDF not found: {source_pdf}")
        meta = extraction.setdefault("extraction_metadata", {})
        meta["extraction_score"] = assessment["score"]["total"]
        meta["score_breakdown"] = {key: value for key, value in assessment["score"].items()
                                   if key not in {"total", "issues", "sufficient"}}
        project_root = Path(args.project_root).expanduser().resolve()
        cache_extraction(resolve_extract_dir(project_dir=project_root), mpn, extraction,
                         source_pdf=str(source_pdf) if source_pdf else None)
        print(json.dumps({"published": True, **assessment, **_locate(project_root, mpn)},
                         ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
