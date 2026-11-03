"""Semantic read boundary: every semantic artifact is read through the one fail-closed reader.

``sch/generation_artifact_schemas.read_semantic_artifact`` (bound, hash-checked) and
``read_semantic_document`` (named by path) are the only places that turn a semantic artifact file
into a document.  A static scan is a regression guard, not a proof; the reader tests below prove
the behaviour, and ``board_semantic_documents`` is the public consumer they go through.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from semantic_fixtures import READY_COVERAGE, semantic_documents
from kicad_auto_mcp.core.errors import SemanticBindingInvalid
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.pcb.pcb_semantic_inputs import board_semantic_documents
from kicad_auto_mcp.sch.generation_artifact_schemas import (SEMANTIC_ARTIFACT_REGISTRY,
                                                            SEMANTIC_HANDOFF_ARTIFACTS,
                                                            read_semantic_document)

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


def _write(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.parametrize("kind, document", [
    pytest.param("pcb_guidance", lambda docs: {**docs["pcb_guidance"],
                                               "schema_version": "pcb_guidance.v2"},
                 id="old_version"),
    pytest.param("pcb_guidance", lambda docs: {**docs["pcb_guidance"],
                                               "schema_version": "pcb_guidance.v9"},
                 id="unknown_version"),
    pytest.param("pcb_guidance", lambda docs: docs["coverage"], id="kind_schema_mismatch"),
    pytest.param("routing_hints", lambda docs: docs["pcb_guidance"], id="unregistered_kind"),
])
def test_reader_accepts_only_the_kinds_registered_schema(tmp_path: Path, kind, document) -> None:
    documents = semantic_documents("sem", coverage=READY_COVERAGE)
    path = _write(tmp_path / "artifact.json", document(documents))
    with pytest.raises(SemanticBindingInvalid):
        read_semantic_document(kind, path)


def _workspace(root: Path, documents: dict | None) -> Path:
    """A generation workspace's board whose input closure binds ``documents`` as its semantic
    handoff; ``None`` binds none (a board-only entry)."""
    root = root.resolve()
    _write(root / "workspace.json", {"input_closure": {"path": "input_closure.json"}})
    closure: dict = {}
    if documents is not None:
        (root / "semantic").mkdir()
        artifacts = {}
        for kind, document in documents.items():
            path = _write(root / "semantic" / f"{kind}.json", document)
            artifacts[kind] = {"path": f"semantic/{kind}.json", "sha256": file_sha256(path)}
        closure["semantic_analysis_handoff"] = {"artifacts": artifacts}
    _write(root / "input_closure.json", closure)
    return root / "board.kicad_pcb"


def test_only_an_unbound_handoff_reads_as_no_semantics(tmp_path: Path) -> None:
    assert board_semantic_documents(tmp_path / "outside" / "board.kicad_pcb") == {}
    assert board_semantic_documents(_workspace(tmp_path, None)) == {}


def test_bound_current_handoff_reads_every_artifact(tmp_path: Path) -> None:
    documents = semantic_documents("sem", coverage=READY_COVERAGE)
    assert board_semantic_documents(_workspace(tmp_path, documents)) == documents
    assert set(documents) == SEMANTIC_HANDOFF_ARTIFACTS


@pytest.mark.parametrize("defect", ["old_version", "unknown_version", "hash_mismatch"])
def test_bound_invalid_handoff_raises_instead_of_reading_as_no_semantics(
        tmp_path: Path, defect: str) -> None:
    documents = semantic_documents("sem", coverage=READY_COVERAGE)
    version = {"old_version": "pcb_guidance.v2", "unknown_version": "pcb_guidance.v9"}.get(defect)
    if version is not None:
        documents["pcb_guidance"]["schema_version"] = version
    board = _workspace(tmp_path, documents)
    if defect == "hash_mismatch":
        guidance = board.parent / "semantic" / "pcb_guidance.json"
        guidance.write_text(guidance.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(SemanticBindingInvalid):
        board_semantic_documents(board)
