"""Semantic read boundary: every semantic artifact is read through the one fail-closed reader.

``sch/generation_artifact_schemas.read_semantic_artifact`` (bound, hash-checked) and
``read_semantic_document`` (named by path) are the only places that turn a semantic artifact file
into a document.  A static scan is a regression guard, not a proof; the reader tests prove the
behaviour.
"""

from __future__ import annotations

import re
from pathlib import Path

from kicad_auto_mcp.sch.generation_artifact_schemas import SEMANTIC_ARTIFACT_REGISTRY

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "kicad_auto_mcp"

#: Modules allowed to spell a semantic schema id: the registry itself, and the producers or
#: in-memory checkers of one kind (they build or check a document, they never load one).
SCHEMA_ID_OWNERS = {
    "sch/generation_artifact_schemas.py",  # the registry and the reader
    "pcb/semantic_placement.py",  # produces pcb_guidance and coverage
    "sch/component_roles.py",  # closure of an in-memory component_roles document
    "sch/semantic_presentation.py",  # presentation contract of an in-memory manifest
    "sch/object_binding.py",  # produces object_binding_receipt
    "sch/source_evidence.py",  # classifies in-memory source/object rows
    "sch/global_library.py",  # source rows share their MPN field with source_refs.v1
}

_SCHEMA_ID = re.compile("|".join(re.escape(f'"{schema}"')
                                 for schema in set(SEMANTIC_ARTIFACT_REGISTRY.values())))
_SWALLOWED = re.compile(r"except[^\n]*:\s*\n\s*return \{\}")


def _modules() -> dict[str, str]:
    return {path.relative_to(PACKAGE).as_posix(): path.read_text(encoding="utf-8")
            for path in PACKAGE.rglob("*.py")}


def test_only_registry_owners_spell_semantic_schema_ids() -> None:
    offenders = sorted(name for name, text in _modules().items()
                       if _SCHEMA_ID.search(text) and name not in SCHEMA_ID_OWNERS)
    assert not offenders, offenders


def test_bound_json_reader_is_not_used_for_semantic_kinds() -> None:
    uses = [(name, label) for name, text in _modules().items()
            for label in re.findall(r'_read_bound_json\([^,]+,\s*"([^"]+)"', text)]
    assert uses and all(label == "placement_constraints" for _, label in uses), uses


def test_semantic_consumers_never_swallow_a_binding_failure() -> None:
    modules = _modules()
    for name in ("pcb/pcb_semantic_inputs.py", "pcb/pcb_placement_corridors.py",
                 "pcb/pcb_connector_underbody.py", "tools/semantic_rebind.py"):
        assert not _SWALLOWED.search(modules[name]), name
