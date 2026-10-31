#!/usr/bin/env python3
"""Validate one JSON document against a bundled sch-generation schema."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path

def main():
    p = argparse.ArgumentParser(); p.add_argument("document"); p.add_argument("schema"); args = p.parse_args()
    try:
        import jsonschema
    except ImportError:
        # A system python3 lacks the kicad-auto environment; importing the public API re-runs this
        # script under it, as every sibling script does.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _kicad_auto_env  # noqa: F401
        from kicad_auto_mcp.api import file_sha256  # noqa: F401
        import jsonschema
    base = Path(__file__).resolve().parent.parent / "references/schemas"
    schema_path = Path(args.schema)
    if not schema_path.is_absolute():
        schema_path = base / schema_path
        if not schema_path.exists() and schema_path.name == "semantic_manifest.v1.schema.json":
            schema_path = (base.parents[2] / "sch-semantic-analysis" / "references/schemas" /
                           schema_path.name)
    with Path(args.document).open(encoding="utf-8") as f: document = json.load(f)
    with schema_path.open(encoding="utf-8") as f: schema = json.load(f)
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT202012
    resources = []
    candidates = list(base.glob("*.schema.json"))
    candidates += list((base.parents[2] / "sch-semantic-analysis" / "references/schemas").glob("*.schema.json"))
    for candidate in candidates:
        with candidate.open(encoding="utf-8") as f: value = json.load(f)
        resource = Resource.from_contents(value, default_specification=DRAFT202012)
        resources += [(candidate.name, resource), (value.get("$id", candidate.name), resource)]
    # A registry keeps each schema's own base URI, so a local "#/$defs/..." still resolves after
    # validation has followed a $ref into another file (the old RefResolver leaked that scope).
    registry = Registry().with_resources(resources)
    jsonschema.Draft202012Validator(schema, registry=registry).validate(document)
    print(json.dumps({"ok": True, "schema": schema.get("$id"), "document": str(args.document)})); return 0
if __name__ == "__main__":
    try: raise SystemExit(main())
    except Exception as exc: print(f"error: {exc}", file=sys.stderr); raise SystemExit(2)
