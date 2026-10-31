"""The schemas the phase gate reads ship in the package; the skills keep byte-identical copies."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.sch.generation_artifact_schemas import SCHEMA_ROOT

SKILLS = Path(__file__).resolve().parents[2] / "skills"


@pytest.mark.parametrize("skill", ["sch-generation", "sch-semantic-analysis"])
def test_skill_schema_copies_match_the_package(skill: str) -> None:
    packaged = {path.name: path.read_bytes() for path in (SCHEMA_ROOT / skill).glob("*.schema.json")}
    published = {path.name: path.read_bytes()
                 for path in (SKILLS / skill / "references" / "schemas").glob("*.schema.json")}
    assert packaged and packaged == published


def test_power_tree_copy_matches_the_pcb_generation_contract() -> None:
    """sch-generation's connectivity contract $refs power_tree.v1, so the skill ships a copy."""
    contract = SKILLS.parent / "docs" / "contracts" / "pcb-generation" / "schemas"
    name = "power_tree.v1.schema.json"
    assert (SCHEMA_ROOT / "sch-generation" / name).read_bytes() == (contract / name).read_bytes()
