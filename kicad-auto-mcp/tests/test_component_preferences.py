"""Component preference tables: tier and specificity ranking, conflicts, avoids, write discipline."""

from __future__ import annotations

import json

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError

from kicad_auto_mcp.sch import component_preferences as cp
from kicad_auto_mcp.tools.library_authoring import record_component_preferences


def _entry(parts=("AMS1117-3.3",), *, category="ldo", match=None, tags=(), level="prefer"):
    return {"level": level, "category": category, "match": match or {}, "tags": list(tags),
            "parts": [{"mpn": mpn} for mpn in parts], "source": "user_request",
            "statement": "use these parts"}


def _table(scope, *entries):
    table, _, _ = cp.apply_operations(cp.empty_document(scope), scope,
                                      [{"op": "add", "entry": entry} for entry in entries],
                                      user_confirmed=True)
    return table


def _need(category="ldo", attributes=None, tags=(), proposed=None):
    return cp._need({"category": category, "attributes": attributes or {}, "tags": list(tags),
                     "proposed_mpn": proposed}, 0)


def _ids(table):
    return [entry["id"] for entry in table["entries"]]


def test_project_prefer_beats_a_global_must_and_reports_the_override():
    project = _table("project", _entry(["AP2112K-3.3"]))
    global_ = _table("global", _entry(["AMS1117-3.3"], level="must"))
    result = cp.resolve_need(_need(proposed="AP2112K-3.3"), [("project", project), ("global", global_)])
    assert result["status"] == "hit"
    assert [(row["tier"], row["parts"][0]["mpn"]) for row in result["candidates"]] == [
        ("project", "AP2112K-3.3"), ("global", "AMS1117-3.3")]
    assert [row["id"] for row in result["overrides"]] == _ids(global_)
    assert result["proposed_status"] == "preferred"
    assert result["lock_candidates"] == []      # the winner is a prefer, not a must


def test_more_specific_wins_and_equally_specific_different_parts_conflict():
    project = _table("project", _entry(["A"]), _entry(["B"], match={"vout_v": 3.3}),
                     _entry(["C"], match={"iout_min_a": 0.5}),
                     _entry(["D"], match={"vout_v": 3.3}, tags=["low_noise"]))
    plain = cp.resolve_need(_need(attributes={"vout_v": 3.3}), [("project", project)])
    assert plain["status"] == "hit" and plain["candidates"][0]["parts"][0]["mpn"] == "B"
    tagged = cp.resolve_need(_need(attributes={"vout_v": 3.3}, tags=["low_noise"]), [("project", project)])
    assert tagged["candidates"][0]["parts"][0]["mpn"] == "D"
    both = cp.resolve_need(_need(attributes={"vout_v": 3.3, "iout_min_a": 0.5}), [("project", project)])
    assert both["status"] == "conflict" and len(both["conflicts"]) == 2


def test_avoid_filters_candidates_and_proposed_mpn_has_four_states():
    project = _table("project", _entry(["AMS1117-3.3", "AP2112K-3.3"]),
                     _entry(["AMS1117-3.3"], level="avoid"),
                     _entry(["TLV75533"], match={"vout_v": 3.3}, level="must"))
    tiers = [("project", project)]
    result = cp.resolve_need(_need(proposed="AMS1117-3.3"), tiers)
    assert result["candidates"][0]["parts"] == [{"mpn": "AP2112K-3.3"}]
    assert result["avoided"][0]["part"] == {"mpn": "AMS1117-3.3"}
    assert result["avoided"][0]["avoided_by"] == _ids(project)[1]
    assert result["proposed_status"] == "avoided"
    assert cp.resolve_need(_need(proposed="XC6206"), tiers)["proposed_status"] == "allowed"
    must = cp.resolve_need(_need(attributes={"vout_v": 3.3}, proposed="XC6206"), tiers)
    assert must["proposed_status"] == "conflicts_with_must"
    assert [(lock["kind"], lock["value"]) for lock in must["lock_candidates"]] == [("part", "TLV75533")]
    unrelated = cp.resolve_need(_need("buck", proposed="TPS62130"), tiers)
    assert (unrelated["status"], unrelated["proposed_status"]) == ("miss", "allowed")


def test_unknown_category_is_an_explicit_miss_and_is_refused_on_record():
    result = cp.resolve_need(_need("ldo_regulator"), [("project", _table("project", _entry()))])
    assert result["status"] == "unknown_category"
    with pytest.raises(cp.PreferenceError) as refused:
        _table("project", _entry(category="ldo_regulator"))
    assert refused.value.code == "unknown_category"
    with pytest.raises(cp.PreferenceError) as unregistered:
        _table("project", _entry(category="capacitor", match={"capacitance": 1e-7}))
    assert unregistered.value.code == "unregistered_attribute"


def test_record_guards_the_hash_derives_the_id_and_stores_the_compact_form(tmp_path):
    first = cp.record(str(tmp_path), "project",
                      [{"op": "add", "entry": {**_entry(["AP2112K-3.3"]), "id": "pref.forged"}}], None)
    [stored] = json.loads((tmp_path / cp.PROJECT_FILE).read_text())["entries"]
    assert stored == {"id": first["affected_ids"][0], "level": "prefer", "category": "ldo",
                      "parts": [{"mpn": "AP2112K-3.3"}], "source": "user_request",
                      "statement": "use these parts"}
    assert stored["id"] != "pref.forged"

    with pytest.raises(KicadAutoError) as stale:
        cp.record(str(tmp_path), "project", [{"op": "add", "entry": _entry(["X"])}], "sha256:" + "0" * 64)
    assert stale.value.code == "stale_snapshot" and stale.value.reason["snapshot_ref"] == first["snapshot_ref"]
    with pytest.raises(cp.PreferenceError) as duplicate:
        cp.record(str(tmp_path), "project", [{"op": "add", "entry": _entry(["X"])}], first["snapshot_ref"])
    assert duplicate.value.code == "duplicate_preference_scope"

    replaced = cp.record(str(tmp_path), "project", [{"op": "replace", "id": stored["id"], "entry": _entry(["X"])}],
                         first["snapshot_ref"])
    table, sha = cp.load_project(tmp_path)
    assert sha == replaced["snapshot_ref"] and [row["parts"] for row in table["entries"]] == [[{"mpn": "X"}]]
    cp.record(str(tmp_path), "project", [{"op": "remove", "id": table["entries"][0]["id"]}], sha)
    assert cp.resolve(str(tmp_path), [{"category": "ldo"}], "project")["needs"][0]["status"] == "miss"


def test_global_writes_need_user_confirmation_and_promote_copies_the_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))
    add = {"op": "add", "entry": _entry(["TLV75533"], match={"vout_v": 3.3})}
    refused = record_component_preferences(None, "global", [add], None)
    assert refused["error_code"] == "global_preference_requires_user_confirmation"

    project = tmp_path / "project"
    project.mkdir()
    local = cp.record(str(project), "project", [{"op": "add", "entry": _entry(["AP2112K-3.3"])}], None)
    listed = cp.resolve(str(project), None, response_profile="full")
    assert listed["tables"]["global"]["seed_version"] == cp.SEED_VERSION
    # 100 nF survives the transport's 4-decimal float rounding as a numeric string.
    assert {"value": "1e-07", "package": "0402", "tolerance_max_pct": 10.0, "voltage_min_v": 50.0} in [
        row["match"] for row in listed["tables"]["global"]["entries"]]
    promoted = record_component_preferences(str(project), "global", [{"op": "promote", "id": local["affected_ids"][0]}],
                                            listed["tables"]["global"]["snapshot_ref"], user_confirmed=True)
    assert promoted["success"] is True, promoted
    table, _, _ = cp.load_global()
    assert local["affected_ids"][0] in _ids(table)
    manifest = json.loads((tmp_path / "global-library" / "manifest.json").read_text())
    assert manifest["components"]["ap2112k-3.3"]["preferred_in"] == [local["affected_ids"][0]]


def test_a_part_without_an_mpn_is_its_symbol_and_footprint():
    hole = {"level": "must", "category": "other", "tags": ["mounting_hole"], "source": "user_request",
            "statement": "use the motor board's holes",
            "parts": [{"symbol_lib_id": "Mechanical:MountingHole",
                       "footprint_lib_id": "MountingHole:MountingHole_3mm"}]}
    result = cp.resolve_need(_need("other", tags=["mounting_hole"]), [("global", _table("global", hole))])
    assert [(lock["kind"], lock["value"]) for lock in result["lock_candidates"]] == [
        ("symbol", "Mechanical:MountingHole"), ("footprint", "MountingHole:MountingHole_3mm")]
    with pytest.raises(cp.PreferenceError, match="lib_id"):
        _table("global", {**hole, "parts": [{"manufacturer": "any"}]})


def test_replace_updates_details_that_do_not_change_the_identity():
    base = {"category": "other", "tags": ["n_channel_mosfet"], "parts": [{"mpn": "SSM3K329R"}],
            "source": "user_request", "statement": "Nch MOSFET:SSM3K329R"}
    table = _table("project", base)
    richer = {**base, "parts": [{"mpn": "SSM3K329R", "footprint_lib_id": "Package_TO_SOT_SMD:SOT-23"}]}
    table, _, _ = cp.apply_operations(table, "project", [{"op": "replace", "id": _ids(table)[0], "entry": richer}])
    assert table["entries"][0]["parts"] == richer["parts"]


def test_a_series_mpn_with_a_wildcard_prefers_every_concrete_variant():
    series = {"category": "connector", "parts": [{"mpn": "IL-G-*P-S3L2-SA"}], "source": "user_request",
              "statement": "prefer the IL-G-*P-S3L2-SA series"}
    tiers = [("global", _table("global", series))]
    assert cp.resolve_need(_need("connector", proposed="IL-G-4P-S3L2-SA"), tiers)["proposed_status"] == "preferred"
    assert cp.resolve_need(_need("connector", proposed="IL-G-4P-S3L2-SB"), tiers)["proposed_status"] == "allowed"
    # A trailing wildcard may match nothing: the bare part number is in the series too.
    vh = {**series, "parts": [{"mpn": "*P-VH*"}], "statement": "VH"}
    vh_tiers = [("global", _table("global", vh))]
    for mpn in ("B2P-VH", "S2P-VH(LF)(SN)"):
        assert cp.resolve_need(_need("connector", proposed=mpn), vh_tiers)["proposed_status"] == "preferred"
