from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from kicad_auto_mcp.api import confirmation_partition_dependencies


MODULE = Path(__file__).parents[1] / "scripts" / "confirmation.py"
SPEC = importlib.util.spec_from_file_location("confirmation", MODULE)
confirmation = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(confirmation)


def _item(identifier: str, *, option: str | None = None, partitions=None) -> dict:
    return {
        "confirmation_id": identifier,
        "objects": ["object.U1"],
        "input_hash": f"sha256:{identifier}-input",
        "decision": ({"option_id": option, "reason": "old", "decided_at": "old"}
                     if option else None),
        **({"semantic_partitions": partitions} if partitions is not None else {}),
    }


def test_projection_ignores_audit_history_but_tracks_decision_and_scope() -> None:
    queue = {"items": [_item("conf.a", option="keep") ]}
    original = confirmation.confirmation_state_sha256(queue)
    queue["items"][0]["decision"].update({"reason": "new wording", "decided_at": "later"})
    queue["items"][0]["history"] = [{"reason": "audit-only", "decided_at": "later"}]
    assert confirmation.confirmation_state_sha256(queue) == original

    queue["items"][0]["decision"]["option_id"] = "reject"
    assert confirmation.confirmation_state_sha256(queue) != original
    queue["items"][0]["decision"]["option_id"] = "keep"
    queue["items"][0]["objects"].append("object.U2")
    assert confirmation.confirmation_state_sha256(queue) != original


def test_hash_command_reports_projection(tmp_path: Path, capsys) -> None:
    path = tmp_path / ".kicad-auto/confirmations/items.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": "confirmation_queue.v1", "items": [
        _item("conf.cli", option="keep"),
    ]}), encoding="utf-8")
    assert confirmation.hash_state(type("Args", (), {"project_root": str(tmp_path)})()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == "confirmation_state_projection.v1"
    assert result["confirmation_state_sha256"].startswith("sha256:")
    assert result["projection"]["items"][0]["confirmation_id"] == "conf.cli"


def test_projection_rejects_items_without_creation_hash() -> None:
    with pytest.raises(ValueError, match="input_hash"):
        confirmation.confirmation_state_sha256({
            "items": [{"confirmation_id": "conf.invalid", "decision": None}],
        })


# --- supersession and transcription (sc035hgs J1 regression) -----------------------------------

WRONG_MAP = "1 GND; 2 SDA; 3 SCL; 4 GND; 5 RESET; 6 3V3; 7/8 CLK P/N; 9 GND"
OFFICIAL_MAP = "1 3V3; 2 SDA; 3 SCL; 4 NC; 5 RESET; 6 GND; 7/8 CLK P/N; 9 GND"


def _args(root: Path, **values):
    return type("Args", (), {"project_root": str(root), **values})()


def _add(root: Path, item: dict) -> None:
    path = root / f"{item['confirmation_id']}.json"
    path.write_text(json.dumps(item), encoding="utf-8")
    assert confirmation.add(_args(root, item=str(path))) == 0


def _j1_item(identifier: str, table_key: str, table: str) -> dict:
    return {
        "confirmation_id": identifier, "type": "source_conflict", "blocking_level": "blocks_generation",
        "risk_level": "high", "source_module": "test", "summary": "J1 map", "objects": ["J1"],
        "default_if_unanswered": "defer", "semantic_partitions": [],
        "options": [{"option_id": "use_official_camera_subboard_map", "label": "Use official map"},
                    {"option_id": "defer", "label": "Defer"}],
        "evidence": {table_key: table, "official_source": "https://example.invalid/subboard.pdf"},
    }


def _decide(root: Path, identifier: str, supersedes=()) -> int:
    return confirmation.decide(_args(root, id=identifier, option="use_official_camera_subboard_map",
                                     actor="user", reason="ok", supersedes=list(supersedes)))


def _queue(root: Path) -> dict:
    return confirmation.read(confirmation.store_path(root))


def test_source_adopting_item_marks_transcribed_table_unverified(tmp_path: Path) -> None:
    _add(tmp_path, _j1_item("conf.j1", "candidate_map", WRONG_MAP))
    assert _decide(tmp_path, "conf.j1") == 0
    queue = _queue(tmp_path)
    assert queue["items"][0]["transcription_checks"]["candidate_map"]["status"] == "unverified"
    projected = confirmation.confirmation_state_projection(queue)["items"][0]
    assert projected["unverified_transcriptions"] == {"candidate_map": "unverified"}
    view = confirmation.confirmation_decision_view(queue)
    assert view["active"][0]["unverified_transcriptions"] == {"candidate_map": "unverified"}


def test_decide_supersedes_retires_old_item_everywhere(tmp_path: Path) -> None:
    _add(tmp_path, _j1_item("conf.j1", "candidate_map", WRONG_MAP))
    _decide(tmp_path, "conf.j1")
    before = confirmation.confirmation_state_sha256(_queue(tmp_path))
    _add(tmp_path, {**_j1_item("conf.j1-fix", "corrected_map", OFFICIAL_MAP), "semantic_partitions": None})
    assert _decide(tmp_path, "conf.j1-fix", supersedes=["conf.j1"]) == 0

    queue = _queue(tmp_path)
    old, new = queue["items"]
    assert (old["status"], old["superseded_by"], new["supersedes"]) == ("superseded", "conf.j1-fix", ["conf.j1"])
    assert old["decision"]["option_id"] == "use_official_camera_subboard_map"  # audit kept
    assert confirmation.confirmation_state_sha256(queue) != before
    assert confirmation.confirmation_state_projection(queue)["items"][0]["superseded_by"] == "conf.j1-fix"
    dependencies = confirmation_partition_dependencies(
        queue, ["power_and_decoupling"])
    assert dependencies["superseded_confirmation_ids"] == {"conf.j1": "conf.j1-fix"}
    assert dependencies["partitions"]["power_and_decoupling"]["confirmation_ids"] == ["conf.j1-fix"]
    view = confirmation.confirmation_decision_view(queue)
    assert [item["confirmation_id"] for item in view["active"]] == ["conf.j1-fix"]
    assert view["superseded"]["conf.j1"]["effective_confirmation_id"] == "conf.j1-fix"
    with pytest.raises(ValueError, match="superseded by conf.j1-fix"):
        _decide(tmp_path, "conf.j1")


def test_supersede_requires_decided_successor_and_rejects_cycles(tmp_path: Path) -> None:
    _add(tmp_path, _j1_item("conf.a", "candidate_map", WRONG_MAP))
    _add(tmp_path, _j1_item("conf.b", "corrected_map", OFFICIAL_MAP))
    _decide(tmp_path, "conf.a")
    supersede = lambda new, old: confirmation.supersede(  # noqa: E731
        _args(tmp_path, id=new, supersedes=[old], actor="user", reason="fix"))
    with pytest.raises(ValueError, match="must be decided"):
        supersede("conf.b", "conf.a")
    _decide(tmp_path, "conf.b")
    assert supersede("conf.b", "conf.a") == 0
    with pytest.raises(ValueError, match="itself superseded"):
        supersede("conf.a", "conf.b")


def test_hand_written_one_sided_supersession_fails_closed() -> None:
    queue = {"items": [{**_item("conf.old", option="x"), "superseded_by": "conf.new"},
                       _item("conf.new", option="y")]}
    with pytest.raises(ValueError, match="supersedes does not list"):
        confirmation.confirmation_state_sha256(queue)
    queue["items"][1]["supersedes"] = ["conf.old"]
    assert confirmation.confirmation_state_sha256(queue).startswith("sha256:")


def test_verify_transcription_binds_table_to_hashed_source(tmp_path: Path, capsys) -> None:
    _add(tmp_path, _j1_item("conf.j1", "candidate_map", WRONG_MAP))
    source = tmp_path / "sources" / "subboard.d356"
    source.parent.mkdir()
    source.write_bytes(b"official netlist")
    extraction = tmp_path / "extraction.json"
    capsys.readouterr()

    def verify(table: str, sha: str | None = None) -> int:
        extraction.write_text(json.dumps({
            "source_ref": "source.reference_design.x", "source_path": "sources/subboard.d356",
            "source_sha256": sha or "sha256:" + confirmation.hashlib.sha256(b"official netlist").hexdigest(),
            "locator": "J1 FPC_15P_R", "table": table,
        }), encoding="utf-8")
        return confirmation.verify_transcription(
            _args(tmp_path, id="conf.j1", key="candidate_map", extraction=str(extraction), actor="agent"))

    with pytest.raises(ValueError, match="source_sha256"):
        verify(OFFICIAL_MAP, sha="sha256:" + "0" * 64)
    assert verify(OFFICIAL_MAP) == 2
    rows = {m["row"] for m in json.loads(capsys.readouterr().out)["mismatches"]}
    assert rows == {"1", "4", "6"}
    item = _queue(tmp_path)["items"][0]
    assert confirmation.unverified_transcriptions(item) == {"candidate_map": "mismatch"}

    queue = _queue(tmp_path)
    queue["items"][0]["evidence"]["candidate_map"] = OFFICIAL_MAP
    confirmation.write(confirmation.store_path(tmp_path), queue)
    assert confirmation.unverified_transcriptions(_queue(tmp_path)["items"][0]) == {
        "candidate_map": "unverified"}  # edited table is not covered by the old check
    assert verify(OFFICIAL_MAP) == 0
    assert confirmation.unverified_transcriptions(_queue(tmp_path)["items"][0]) == {}
