"""Read-only per-artifact schema validation for ``bundle.py validate-artifact``.

Every stage writes staging artifacts by hand or through producers; this checks each one against
the same public schema ``bundle.py schema --artifact <kind>`` prints, before a phase completes,
so a wrong shape fails at the stage that wrote it instead of at attach/finalize/publish.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from bundle_contract import SCHEMA_DIR, load_schema

# Every public schema a staging artifact may $ref, so validation never reaches the network: this
# skill's own (power_tree.v1 included) and the sibling sch-semantic-analysis skill's.
SCHEMA_ROOTS = (
    SCHEMA_DIR,
    SCHEMA_DIR.parents[2] / "sch-semantic-analysis" / "references" / "schemas",
)

# Staging artifacts that are not bundle artifacts but still have a public schema.
EXTRA_SCHEMAS = {
    "connectivity_contract": "connectivity_contract.v1.schema.json",
    "signal_intent": "signal_intent.v1.schema.json",
}
MAX_ERRORS_PER_ARTIFACT = 20


def artifact_kinds(artifact_versions: dict[str, str]) -> list[str]:
    return ["handoff_manifest", *sorted(artifact_versions), *sorted(EXTRA_SCHEMAS)]


def _schema_for(kind: str, artifact_versions: dict[str, str]) -> dict:
    if kind in EXTRA_SCHEMAS:
        path = next(root / EXTRA_SCHEMAS[kind] for root in SCHEMA_ROOTS
                    if (root / EXTRA_SCHEMAS[kind]).is_file())
        return json.loads(path.read_text(encoding="utf-8"))
    return load_schema(kind, artifact_versions)


@lru_cache(maxsize=1)
def _registry():
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT202012

    resources = []
    for root in SCHEMA_ROOTS:
        for path in sorted(root.glob("*.schema.json")):
            contents = json.loads(path.read_text(encoding="utf-8"))
            resource = Resource.from_contents(contents, default_specification=DRAFT202012)
            resources.append((path.name, resource))
            if isinstance(contents.get("$id"), str):
                resources.append((contents["$id"], resource))

    def unknown(uri: str):
        raise LookupError(f"schema {uri!r} is not a bundled public schema")

    return Registry(retrieve=unknown).with_resources(resources)


def _content_rule_errors(kind: str, document: object) -> list[str]:
    """Rules the phase gate applies beyond the JSON schema, for the kinds that have them."""
    if kind != "footprint_assignment":
        return []
    from kicad_auto_mcp.api import footprint_assignment_content_errors

    return footprint_assignment_content_errors(document)


def _pointer(parts) -> str:
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def validate_one(kind: str, path: Path, staging: Path,
                 artifact_versions: dict[str, str]) -> dict:
    import jsonschema

    schema = _schema_for(kind, artifact_versions)
    result = {"artifact": kind, "path": str(path), "schema": schema.get("$id"), "ok": False,
              "errors": []}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        result["errors"].append({"pointer": "", "message": f"unreadable JSON: {exc}"})
        return result
    validator = jsonschema.Draft202012Validator(schema, registry=_registry())
    errors = sorted(validator.iter_errors(document),
                    key=lambda e: [str(part) for part in e.absolute_path])
    for error in errors[:MAX_ERRORS_PER_ARTIFACT]:
        result["errors"].append({
            "pointer": _pointer(error.absolute_path),
            "message": error.message if len(error.message) <= 300 else error.message[:297] + "...",
        })
    if len(errors) > MAX_ERRORS_PER_ARTIFACT:
        result["errors_truncated"] = len(errors) - MAX_ERRORS_PER_ARTIFACT
    if not errors:
        for message in _content_rule_errors(kind, document)[:MAX_ERRORS_PER_ARTIFACT]:
            result["errors"].append({"pointer": "", "message": message})
    generation_id = document.get("generation_id") if isinstance(document, dict) else None
    if (generation_id is not None and staging.name.startswith("gen-")
            and generation_id != staging.name):
        result["errors"].append({
            "pointer": "/generation_id",
            "message": f"{generation_id!r} does not match staging directory {staging.name!r}",
        })
    result["ok"] = not result["errors"]
    return result


def validate_artifacts(staging: Path, kinds: list[str] | None, path: Path | None,
                       artifact_versions: dict[str, str]) -> dict:
    """Validate the requested (or every present) staging artifact; never writes."""
    known = artifact_kinds(artifact_versions)
    if path is not None and (not kinds or len(kinds) != 1):
        raise ValueError("--path needs exactly one --artifact")
    for kind in kinds or []:
        if kind not in known:
            raise ValueError(f"unknown artifact {kind!r}; supported artifacts: {', '.join(known)}")
    results, missing = [], []
    for kind in kinds or known:
        target = path if path is not None else staging / f"{kind}.json"
        if not target.is_file():
            if kinds:
                missing.append(str(target))
            continue
        results.append(validate_one(kind, target, staging, artifact_versions))
    return {
        "ok": bool(results) and not missing and all(item["ok"] for item in results),
        "staging": str(staging),
        "validated": len(results),
        "missing": missing,
        "results": results,
        "scope": (
            "JSON Schema shape, generation_id, and the phase gate's footprint_assignment content "
            "rules; cross-artifact closure (object/source refs, receipts, hashes) is checked by "
            "explain/attach-semantic/finalize."
        ),
    }
