"""Point-to-point tests for the condition-keyed component fact store.

Covers the boundaries that make incremental accumulation safe rather than the
full predicate vocabulary: condition scoping, per-predicate freshness, source
revision holds, conflict handling, single-fact revocation, and the
evidence-eligibility gate.
"""

import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_global_library(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global-library"))


SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import component_facts as cf  # noqa: E402

MPN = "ESP32-S3-WROOM-1"
HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64


# Keys every fact of a predicate must carry. Filled in here so each test can state
# only the part it is actually about.
_OBJECT_DEFAULTS = {
    "pull": {"net": "3V3"},
    "decoupling": {"return_net": "GND"},
}


def _fact(ref, obj, *, predicate="pull", conditions=(), kind="pin",
          status="known", fact_type="datasheet_fact", provenance=None):
    if provenance is None and fact_type == "datasheet_fact":
        provenance = {"source_hash": HASH_A, "pdf_page": 12, "evidence": "datasheet text"}
    if status == "known":
        obj = {**_OBJECT_DEFAULTS.get(predicate, {}), **obj}
    return cf.make_fact(MPN, kind, ref, predicate, obj, conditions=conditions,
                        guidance_strength="must", status=status, confidence="high",
                        fact_type=fact_type, provenance=provenance or {})


def _network(**overrides):
    """A feedback divider: the canonical multi-terminal structure."""
    obj = {
        "nodes": [
            {"id": "VOUT", "kind": "device_pin", "ref": "VOUT"},
            {"id": "FB", "kind": "device_pin", "ref": "FB"},
            {"id": "GND", "kind": "rail", "ref": "GND"},
        ],
        "edges": [
            {"from": "VOUT", "to": "FB", "element": "resistor",
             "role": "divider_top", "value_source": "design_calculated"},
            {"from": "FB", "to": "GND", "element": "resistor",
             "role": "divider_bottom", "value_source": "design_calculated"},
        ],
        "formula": "Vout = 0.595 * (1 + R_top / R_bottom)",
    }
    obj.update(overrides)
    return _fact("FB", obj, predicate="network")


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def test_datasheet_fact_without_traceable_source_is_rejected():
    fact = _fact("IO0", {"direction": "up"}, provenance={"pdf_page": 3, "evidence": "x"})
    issues = cf.validate_fact(fact)
    assert any("source_hash" in issue for issue in issues)

    no_text = _fact("IO0", {"direction": "up"}, provenance={"source_hash": HASH_A})
    assert any("evidence" in issue for issue in cf.validate_fact(no_text))


def test_user_fact_may_omit_datasheet_provenance():
    fact = _fact("IO0", {"direction": "up"}, fact_type="user_fact", provenance={})
    assert cf.validate_fact(fact) == []


def test_unknown_predicate_is_rejected():
    fact = _fact("IO0", {"direction": "up"})
    fact["predicate"] = "invented_predicate"
    assert any("predicate" in issue for issue in cf.validate_fact(fact))


def test_known_status_requires_a_payload():
    assert any("object" in issue for issue in cf.validate_fact(_fact("IO0", {})))


# ---------------------------------------------------------------------------
# Required payload keys: the far end of the connection is never implicit
# ---------------------------------------------------------------------------

def test_a_pull_must_say_which_rail_it_pulls_to():
    fact = cf.make_fact(MPN, "pin", "IO0", "pull", {"direction": "up", "value_ohm": 10000},
                        guidance_strength="must", status="known", confidence="high",
                        provenance={"source_hash": HASH_A, "pdf_page": 12, "evidence": "e"})
    assert any("object.net" in issue for issue in cf.validate_fact(fact))
    with pytest.raises(ValueError):
        cf.record_facts(MPN, [fact], actor="test")


def test_decoupling_must_say_where_the_return_path_goes():
    fact = cf.make_fact(MPN, "pin_group", "VDD3P3", "decoupling", {"value": "100nF"},
                        guidance_strength="must", status="known", confidence="high",
                        provenance={"source_hash": HASH_A, "pdf_page": 8, "evidence": "e"})
    assert any("object.return_net" in issue for issue in cf.validate_fact(fact))


def test_a_pull_with_its_rail_is_accepted():
    fact = _fact("IO0", {"direction": "up", "net": "1V8", "value_ohm": 10000})
    assert cf.validate_fact(fact) == []
    cf.record_facts(MPN, [fact], actor="test")
    assert cf.load_store(MPN)["facts"][0]["object"]["net"] == "1V8"


def test_two_rails_on_one_part_stay_distinguishable():
    cf.record_facts(MPN, [
        _fact("SDA", {"direction": "up", "net": "1V8"}),
        _fact("IO0", {"direction": "up", "net": "3V3"}),
    ], actor="test")
    nets = {item["subject"]["ref"]: item["object"]["net"]
            for item in cf.query_facts(MPN, current_source_hash=HASH_A)["facts"]}
    assert nets == {"SDA": "1V8", "IO0": "3V3"}


# ---------------------------------------------------------------------------
# `network`: multi-terminal structure without one design's numbers
# ---------------------------------------------------------------------------

def test_a_wellformed_network_is_accepted():
    assert cf.validate_fact(_network()) == []
    cf.record_facts(MPN, [_network()], actor="test")
    stored = cf.load_store(MPN)["facts"][0]["object"]
    assert len(stored["nodes"]) == 3 and len(stored["edges"]) == 2


def test_a_network_edge_cannot_reference_a_missing_node():
    broken = _network(edges=[{"from": "VOUT", "to": "NOWHERE", "element": "resistor",
                              "value_source": "design_calculated"}])
    assert any("unknown node" in issue for issue in cf.validate_fact(broken))


def test_duplicate_node_ids_are_rejected():
    duplicated = _network(nodes=[
        {"id": "FB", "kind": "device_pin", "ref": "FB"},
        {"id": "FB", "kind": "rail", "ref": "GND"},
    ])
    assert any("duplicate" in issue for issue in cf.validate_fact(duplicated))


def test_an_unconditional_calculated_value_is_rejected():
    # 1M/845k is correct at 5 V out and wrong at 3.3 V; unconditional it would
    # hand the next design a value that is simply incorrect.
    templated = _network(edges=[
        {"from": "VOUT", "to": "FB", "element": "resistor",
         "value_source": "design_calculated", "value": "1M"},
        {"from": "FB", "to": "GND", "element": "resistor",
         "value_source": "design_calculated", "value": "845k"},
    ])
    issues = cf.validate_fact(templated)
    assert any("one operating point" in issue for issue in issues)
    with pytest.raises(ValueError):
        cf.record_facts(MPN, [templated], actor="test")


def test_a_calculated_value_is_storable_once_its_operating_point_is_declared():
    sized = _network(edges=[
        {"from": "VOUT", "to": "FB", "element": "resistor",
         "value_source": "design_calculated", "value": "1M"},
        {"from": "FB", "to": "GND", "element": "resistor",
         "value_source": "design_calculated", "value": "845k"},
    ])
    sized["conditions"] = ["vout_5v0"]
    assert cf.validate_fact(sized) == []
    cf.record_facts(MPN, [sized], actor="test")
    stored = cf.query_facts(MPN, conditions=["vout_5v0"],
                            current_source_hash=HASH_A)["facts"][0]
    assert [edge["value"] for edge in stored["object"]["edges"]] == ["1M", "845k"]


def test_the_same_divider_at_two_output_voltages_coexists():
    def sized(top, bottom, condition):
        fact = _network(edges=[
            {"from": "VOUT", "to": "FB", "element": "resistor",
             "value_source": "design_calculated", "value": top},
            {"from": "FB", "to": "GND", "element": "resistor",
             "value_source": "design_calculated", "value": bottom},
        ])
        fact["conditions"] = [condition]
        return fact

    cf.record_facts(MPN, [sized("1M", "845k", "vout_5v0"),
                          sized("1M", "220k", "vout_3v3")], actor="test")
    at_3v3 = cf.query_facts(MPN, conditions=["vout_3v3"],
                            current_source_hash=HASH_A)["facts"]
    assert [edge["value"] for edge in at_3v3[0]["object"]["edges"]] == ["1M", "220k"]


def test_a_valueless_calculated_element_still_needs_its_sizing_formula():
    assert any("formula" in issue for issue in cf.validate_fact(_network(formula="")))


def test_a_datasheet_fixed_element_stores_its_value():
    crystal = _network(
        nodes=[{"id": "XIN", "kind": "device_pin", "ref": "XIN"},
               {"id": "GND", "kind": "rail", "ref": "GND"}],
        edges=[{"from": "XIN", "to": "GND", "element": "capacitor", "role": "load",
                "value_source": "datasheet_fixed", "value": "12pF"}],
        formula=None)
    assert cf.validate_fact(crystal) == []


def test_a_datasheet_fixed_element_without_a_value_is_rejected():
    crystal = _network(
        nodes=[{"id": "XIN", "kind": "device_pin", "ref": "XIN"},
               {"id": "GND", "kind": "rail", "ref": "GND"}],
        edges=[{"from": "XIN", "to": "GND", "element": "capacitor",
                "value_source": "datasheet_fixed"}])
    assert any("object.edges[0].value" in issue for issue in cf.validate_fact(crystal))


def test_a_network_needs_an_unknown_value_source_rejected():
    bad = _network(edges=[{"from": "VOUT", "to": "FB", "element": "resistor",
                           "value_source": "vibes"}])
    assert any("value_source" in issue for issue in cf.validate_fact(bad))


def test_record_rejects_the_whole_batch_when_one_fact_is_invalid():
    good = _fact("IO0", {"direction": "up"})
    bad = _fact("IO1", {"direction": "up"}, provenance={"source_hash": "not-a-hash"})
    with pytest.raises(ValueError):
        cf.record_facts(MPN, [good, bad], actor="test")
    assert cf.load_store(MPN)["facts"] == []


# ---------------------------------------------------------------------------
# Identity and conditions
# ---------------------------------------------------------------------------

def test_conditions_are_part_of_fact_identity():
    unconditional = _fact("IO0", {"direction": "down"})
    conditional = _fact("IO0", {"direction": "up"}, conditions=["manual_boot_control"])
    assert unconditional["fact_id"] != conditional["fact_id"]
    cf.record_facts(MPN, [unconditional, conditional], actor="test")
    assert len(cf.load_store(MPN)["facts"]) == 2


def test_condition_order_does_not_change_identity():
    first = _fact("IO0", {"direction": "up"}, conditions=["b", "a"])
    second = _fact("IO0", {"direction": "up"}, conditions=["a", "b"])
    assert first["fact_id"] == second["fact_id"]


def test_a_supplied_fact_id_is_never_trusted():
    fact = _fact("IO0", {"direction": "up"})
    hijacked = dict(fact, fact_id="fact.0000000000000000")
    cf.record_facts(MPN, [hijacked], actor="test")
    stored = cf.load_store(MPN)["facts"][0]
    assert stored["fact_id"] == fact["fact_id"]

    # A fact without an id is recorded under its derived id too.
    handwritten = {key: value for key, value in fact.items() if key != "fact_id"}
    cf.record_facts(MPN, [handwritten], actor="test")
    assert {item["fact_id"] for item in cf.load_store(MPN)["facts"]} == {fact["fact_id"]}


def test_duplicate_conditions_cannot_inflate_specificity():
    cf.record_facts(MPN, [
        _fact("IO46", {"direction": "up"}, conditions=["jtag_used"]),
        dict(_fact("IO46", {"direction": "down"}), conditions=["a", "a", "a"]),
    ], actor="test")
    result = cf.query_facts(MPN, conditions=["jtag_used", "a"], current_source_hash=HASH_A)
    assert result["conflicts"], "equally specific facts must contest, not rank by duplicates"


def test_a_future_field_version_is_rejected():
    fact = dict(_fact("IO0", {"direction": "up"}), field_version=99)
    assert any("field_version" in issue for issue in cf.validate_fact(fact))
    with pytest.raises(ValueError):
        cf.record_facts(MPN, [fact], actor="test")


def test_conditional_fact_is_withheld_until_its_condition_is_declared():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"}, conditions=["usb_native_used"])],
                    actor="test")
    without = cf.query_facts(MPN, conditions=[], current_source_hash=HASH_A)
    assert without["facts"] == []
    assert without["unlocked_by_conditions"] == ["usb_native_used"]

    with_condition = cf.query_facts(MPN, conditions=["usb_native_used"],
                                    current_source_hash=HASH_A)
    assert [item["subject"]["ref"] for item in with_condition["facts"]] == ["IO0"]


def test_extra_declared_conditions_still_match_a_narrower_fact():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"}, conditions=["usb_native_used"])],
                    actor="test")
    result = cf.query_facts(MPN, conditions=["usb_native_used", "psram_octal"],
                            current_source_hash=HASH_A)
    assert len(result["facts"]) == 1


def test_more_specific_conditions_win_over_a_general_fact():
    cf.record_facts(MPN, [
        _fact("IO46", {"direction": "down", "value_ohm": 10000}),
        _fact("IO46", {"direction": "up", "value_ohm": 4700}, conditions=["jtag_used"]),
    ], actor="test")
    result = cf.query_facts(MPN, conditions=["jtag_used"], current_source_hash=HASH_A)
    assert [item["object"]["direction"] for item in result["facts"]] == ["up"]
    assert len(result["overridden"]) == 1


# ---------------------------------------------------------------------------
# Conflicts
# ---------------------------------------------------------------------------

def test_equally_specific_disagreement_is_never_resolved_silently():
    cf.record_facts(MPN, [
        _fact("IO45", {"direction": "down"}, conditions=["profile_a"]),
        _fact("IO45", {"direction": "up"}, conditions=["profile_b"]),
    ], actor="test")
    result = cf.query_facts(MPN, conditions=["profile_a", "profile_b"],
                            current_source_hash=HASH_A)
    assert result["facts"] == []
    assert len(result["conflicts"]) == 1
    assert result["conflicts"][0]["reason"] == "equally_specific_conditions_disagree"
    assert all(item["hold_reason"] == "conflicting_facts"
               for item in result["needs_confirmation"])

    # Conflicts block trust even though the default is trust.
    assert result["evidence_eligible"] is False


def test_equally_specific_agreement_is_not_a_conflict():
    cf.record_facts(MPN, [
        _fact("IO45", {"direction": "up"}, conditions=["profile_a"]),
        _fact("IO45", {"direction": "up"}, conditions=["profile_b"]),
    ], actor="test")
    result = cf.query_facts(MPN, conditions=["profile_a", "profile_b"],
                            current_source_hash=HASH_A)
    assert result["conflicts"] == []
    assert len(result["facts"]) == 1


# ---------------------------------------------------------------------------
# Freshness: per predicate, not per store
# ---------------------------------------------------------------------------

def test_bumping_one_predicate_leaves_other_predicates_fresh(monkeypatch):
    cf.record_facts(MPN, [
        _fact("IO0", {"direction": "up"}, predicate="pull"),
        _fact("VDD3P3", {"value": "100nF"}, predicate="decoupling", kind="pin_group"),
    ], actor="test")
    monkeypatch.setitem(cf.PREDICATE_VERSIONS, "pull", cf.PREDICATE_VERSIONS["pull"] + 1)

    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    assert {item["predicate"] for item in result["stale"]} == {"pull"}
    assert {item["predicate"] for item in result["facts"]} == {"decoupling"}


def test_stale_facts_are_not_served_as_facts(monkeypatch):
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    monkeypatch.setitem(cf.PREDICATE_VERSIONS, "pull", 99)
    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    assert result["facts"] == []
    assert "predicate_schema_upgrade" in result["stale"][0]["stale_reason"]


# ---------------------------------------------------------------------------
# Source revision safety
# ---------------------------------------------------------------------------

def test_a_different_datasheet_revision_downgrades_rather_than_drops():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    result = cf.query_facts(MPN, current_source_hash=HASH_B)
    assert result["facts"] == []
    assert [item["hold_reason"] for item in result["needs_confirmation"]] == \
        ["source_hash_mismatch"]
    assert result["reuse_mode"] == "partial"

    assert result["evidence_eligible"] is False


def test_needs_confirmation_status_survives_a_source_match():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"}, status="needs_confirmation")],
                    actor="test")
    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    assert [item["hold_reason"] for item in result["needs_confirmation"]] == \
        ["recorded_as_needs_confirmation"]


# ---------------------------------------------------------------------------
# Gaps: the store must be able to say a clear "no"
# ---------------------------------------------------------------------------

def test_unknown_part_is_a_clean_miss():
    result = cf.query_facts("NOT-A-REAL-PART", predicates=["pull"])
    assert result["reuse_mode"] == "miss"
    assert result["gaps"] == ["pull"]
    assert result["facts"] == []


def test_requested_predicate_without_a_fact_is_reported_as_a_gap():
    cf.record_facts(MPN, [_fact("VDD3P3", {"value": "100nF"}, predicate="decoupling",
                                kind="pin_group")], actor="test")
    result = cf.query_facts(MPN, predicates=["decoupling", "strap_state"],
                            current_source_hash=HASH_A)
    assert result["gaps"] == ["strap_state"]
    assert result["reuse_mode"] == "partial"


# ---------------------------------------------------------------------------
# Supersede and revoke
# ---------------------------------------------------------------------------

def test_rerecording_the_same_fact_supersedes_and_keeps_history():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up", "value_ohm": 10000})], actor="test")
    summary = cf.record_facts(MPN, [_fact("IO0", {"direction": "up", "value_ohm": 4700})],
                              actor="test")
    assert summary["superseded"] == 1
    store = cf.load_store(MPN)
    assert len(store["facts"]) == 1
    assert store["facts"][0]["object"]["value_ohm"] == 4700
    assert store["history"][-1]["object"]["value_ohm"] == 10000


def test_identical_rerecord_is_a_no_op():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    summary = cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    assert (summary["unchanged"], summary["superseded"], summary["recorded"]) == (1, 0, 0)


def test_revoking_one_fact_leaves_the_rest_of_the_part_intact():
    cf.record_facts(MPN, [
        _fact("IO0", {"direction": "up"}),
        _fact("VDD3P3", {"value": "100nF"}, predicate="decoupling", kind="pin_group"),
    ], actor="test")
    target = next(item for item in cf.load_store(MPN)["facts"]
                  if item["subject"]["ref"] == "IO0")
    cf.revoke_fact(MPN, target["fact_id"], reason="misread page 12", actor="test")

    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    assert [item["subject"]["ref"] for item in result["facts"]] == ["VDD3P3"]
    history = cf.load_store(MPN)["history"]
    assert history[-1]["revoked"] is True
    assert history[-1]["revoked_reason"] == "misread page 12"


def test_revoking_requires_a_reason():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    target = cf.load_store(MPN)["facts"][0]
    with pytest.raises(ValueError):
        cf.revoke_fact(MPN, target["fact_id"], reason="   ", actor="test")


def test_revoking_an_unknown_fact_fails_loudly():
    with pytest.raises(ValueError):
        cf.revoke_fact(MPN, "fact.deadbeefdeadbeef", reason="x", actor="test")


# ---------------------------------------------------------------------------
# Page hints are acceleration only
# ---------------------------------------------------------------------------

def test_page_hints_are_scoped_to_one_source_pdf():
    cf.record_page_hints(MPN, HASH_A, [{"topic": "strapping", "pages": [12, 13]}])
    assert [item["pages"] for item in
            cf.query_facts(MPN, current_source_hash=HASH_A)["page_hints"]] == [[12, 13]]
    assert cf.query_facts(MPN, current_source_hash=HASH_B)["page_hints"] == []

    # A page hint is navigation, never evidence.
    hint = cf.query_facts(MPN, current_source_hash=HASH_A)["page_hints"][0]
    assert "guidance_strength" not in hint
    assert "provenance" not in hint


def test_repeated_hints_accumulate_a_hit_count():
    cf.record_page_hints(MPN, HASH_A, [{"topic": "pin_table", "pages": [5]}])
    cf.record_page_hints(MPN, HASH_A, [{"topic": "pin_table", "pages": [5, 6]}])
    hints = cf.query_facts(MPN, current_source_hash=HASH_A)["page_hints"]
    assert len(hints) == 1
    assert hints[0]["pages"] == [5, 6]
    assert hints[0]["hit_count"] == 2


def test_page_hints_reject_an_unknown_topic():
    with pytest.raises(ValueError):
        cf.record_page_hints(MPN, HASH_A, [{"topic": "made_up", "pages": [1]}])


def test_page_hints_reject_a_malformed_source_hash():
    with pytest.raises(ValueError):
        cf.record_page_hints(MPN, "sha256:short", [{"topic": "pin_table", "pages": [1]}])


# ---------------------------------------------------------------------------
# The evidence gate
# ---------------------------------------------------------------------------

def test_a_clean_hit_is_trusted_by_default():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    assert result["reuse_mode"] == "hit"
    assert result["evidence_eligible"] is True
    assert result["advisory_only_reason"] is None

    assert [item["subject"]["ref"] for item in result["facts"]] == ["IO0"]


def test_shipped_config_trusts_the_store():
    from kicad_auto_mcp.api import component_facts_evidence_eligible
    assert component_facts_evidence_eligible() is True


def _config(tmp_path, **settings):
    import json as _json
    path = tmp_path / "global-library.json"
    path.write_text(_json.dumps({
        "schema_version": "kicad_auto_global_library_config.v1", "enabled": True,
        "root": str(tmp_path / "library"), "component_facts": settings,
    }))
    return str(path)


def test_trust_can_be_switched_off(tmp_path, monkeypatch):
    config = _config(tmp_path, evidence_eligible=False)
    monkeypatch.delenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", raising=False)
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test",
                    config_path=config)
    result = cf.query_facts(MPN, current_source_hash=HASH_A, config_path=config)
    assert result["evidence_eligible"] is False
    assert "evidence_eligible is disabled" in result["advisory_only_reason"]


# ---------------------------------------------------------------------------
# Re-verification: the audit loop that makes default trust defensible
# ---------------------------------------------------------------------------

def test_a_supplied_verification_count_is_discarded():
    forged = dict(_fact("IO0", {"direction": "up"}),
                  verification={"count": 999, "last_verified_at": "2026-07-28T00:00:00+00:00",
                                "last_verified_source_hash": HASH_A})
    cf.record_facts(MPN, [forged], actor="test")
    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    assert result["facts"][0]["verification"]["count"] == 0
    assert result["unverified"] == [result["facts"][0]["fact_id"]]


def test_a_supplied_revoked_flag_cannot_park_a_ghost_in_the_active_list():
    cf.record_facts(MPN, [dict(_fact("IO0", {"direction": "up"}), revoked=True,
                               revoked_reason="pretend")], actor="test")
    stored = cf.load_store(MPN)["facts"]
    assert [item["revoked"] for item in stored] == [False]
    assert len(cf.query_facts(MPN, current_source_hash=HASH_A)["facts"]) == 1


def test_omitting_the_source_hash_does_not_certify_anything():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    result = cf.query_facts(MPN)
    assert result["facts"], "facts are still useful as reading hints"
    assert result["evidence_eligible"] is False
    assert "no current_source_hash" in result["advisory_only_reason"]


def test_confirming_a_fact_stamps_it_and_clears_the_unverified_flag():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    target = cf.load_store(MPN)["facts"][0]["fact_id"]
    summary = cf.verify_facts(MPN, source_hash=HASH_A, confirmed=[target], actor="reader")
    assert summary["confirmed"] == 1

    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    verification = result["facts"][0]["verification"]
    assert verification["count"] == 1
    assert verification["last_verified_source_hash"] == HASH_A
    assert verification["last_verified_at"]
    assert result["unverified"] == []

    # Repeated confirmation accumulates.
    cf.verify_facts(MPN, source_hash=HASH_A, confirmed=[target], actor="reader-2")
    assert cf.load_store(MPN)["facts"][0]["verification"]["count"] == 2


def test_a_contradiction_revokes_the_fact_and_keeps_the_contradicting_evidence():
    cf.record_facts(MPN, [
        _fact("IO0", {"direction": "up"}),
        _fact("VDD3P3", {"value": "100nF"}, predicate="decoupling", kind="pin_group"),
    ], actor="test")
    target = next(item for item in cf.load_store(MPN)["facts"]
                  if item["subject"]["ref"] == "IO0")["fact_id"]

    summary = cf.verify_facts(MPN, source_hash=HASH_A, actor="reader", contradicted=[
        {"fact_id": target, "reason": "page 12 says pull-down",
         "evidence": "IO0 is internally pulled down."}])
    assert summary["contradicted"] == [target]

    result = cf.query_facts(MPN, current_source_hash=HASH_A)
    assert [item["subject"]["ref"] for item in result["facts"]] == ["VDD3P3"]
    retired = cf.load_store(MPN)["history"][-1]
    assert retired["revoked"] is True
    assert "contradicted_on_reread" in retired["revoked_reason"]
    assert retired["contradicting_evidence"] == "IO0 is internally pulled down."
    assert retired["contradicting_source_hash"] == HASH_A


def test_a_contradiction_requires_a_reason():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    target = cf.load_store(MPN)["facts"][0]["fact_id"]
    with pytest.raises(ValueError):
        cf.verify_facts(MPN, source_hash=HASH_A,
                        contradicted=[{"fact_id": target, "reason": "  "}], actor="r")


def test_verifying_an_unknown_fact_fails_loudly():
    with pytest.raises(ValueError):
        cf.verify_facts(MPN, source_hash=HASH_A, confirmed=["fact.deadbeefdeadbeef"],
                        actor="r")


def test_verification_requires_a_wellformed_source_hash():
    with pytest.raises(ValueError):
        cf.verify_facts(MPN, source_hash="nope", confirmed=[], actor="r")


def test_reverification_targets_put_the_least_audited_first():
    cf.record_facts(MPN, [
        _fact("IO0", {"direction": "up"}),
        _fact("VDD3P3", {"value": "100nF"}, predicate="decoupling", kind="pin_group"),
    ], actor="test")
    audited = next(item for item in cf.load_store(MPN)["facts"]
                   if item["subject"]["ref"] == "IO0")["fact_id"]
    cf.verify_facts(MPN, source_hash=HASH_A, confirmed=[audited], actor="r")

    targets = cf.query_facts(MPN, current_source_hash=HASH_A)["reverification_targets"]
    assert [item["verification_count"] for item in targets] == [0, 1]
    assert targets[0]["fact_id"] != audited
    assert targets[0]["pdf_page"] == 12


def test_superseding_a_fact_resets_its_verification():
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up", "value_ohm": 10000})], actor="test")
    target = cf.load_store(MPN)["facts"][0]["fact_id"]
    cf.verify_facts(MPN, source_hash=HASH_A, confirmed=[target], actor="r")
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up", "value_ohm": 4700})], actor="test")
    # The claim changed, so the audit that confirmed the old claim proves nothing.
    assert cf.load_store(MPN)["facts"][0]["verification"]["count"] == 0


# ---------------------------------------------------------------------------
# Global library integration
# ---------------------------------------------------------------------------

def test_the_store_is_owned_by_the_global_library():
    from kicad_auto_mcp.api import find_component_facts, global_library_root as library_root
    cf.record_facts(MPN, [_fact("IO0", {"direction": "up"})], actor="test")
    assert find_component_facts(MPN)["facts"][0]["subject"]["ref"] == "IO0"
    view = library_root() / "components" / MPN / "semantics" / "component_facts.json"
    assert view.is_file()


def test_the_manifest_indexes_a_summary_not_the_payload():
    import json as _json
    from kicad_auto_mcp.api import global_library_root as library_root
    cf.record_facts(MPN, [
        _fact("IO0", {"direction": "up"}, conditions=["manual_boot_control"]),
    ], actor="test")
    manifest = _json.loads((library_root() / "manifest.json").read_text())
    summary = manifest["component_facts"][MPN.casefold()]
    assert summary["active_facts"] == 1
    assert summary["condition_vocabulary"] == ["manual_boot_control"]
    assert summary["predicates"] == ["pull"]
    assert "facts" not in summary


def test_every_predicate_has_a_version_and_a_required_key_set():
    assert set(cf.PREDICATE_VERSIONS) == set(cf.PREDICATE_REQUIRED_KEYS)

    assert set(cf.APPLICATION_CIRCUIT_OVERLAP).issubset(cf.PREDICATE_VERSIONS)


def test_the_overlap_map_matches_the_extraction_schema_fields():
    # Both layers can express these; the map is what keeps the precedence rule
    # from drifting apart in two separate prose descriptions.
    schema = (Path(__file__).resolve().parents[1] / "references" /
              "extraction-schema.md").read_text()
    for fields in cf.APPLICATION_CIRCUIT_OVERLAP.values():
        for field in fields:
            assert f"`{field}`" in schema, f"{field} is not an application_circuit field"


def test_recording_requires_an_exact_mpn():
    with pytest.raises(ValueError):
        cf.record_facts("   ", [_fact("IO0", {"direction": "up"})], actor="test")
