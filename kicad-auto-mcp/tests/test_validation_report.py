"""The validation report is built from the policy, never from whichever evidence came back."""

from __future__ import annotations

from kicad_auto_mcp.core.drc_normalization import (footprint_intrinsic_reference,
                                                   footprint_item_owners)
from kicad_auto_mcp.core.outcome import CheckEvidence, CheckRequirement, ValidationPolicy

POLICY = ValidationPolicy("test", required=(CheckRequirement("drc"), CheckRequirement("connectivity")),
                          advisory=(CheckRequirement("quality"),))
STATE = {"board": "sha256:a"}


def _verified(check: str) -> CheckEvidence:
    return CheckEvidence(check=check, status="verified", subject=STATE)


def test_a_missing_required_check_is_unavailable_not_verified() -> None:
    report = POLICY.report({"drc": _verified("drc")}, STATE, None)
    assert report.entries["connectivity"].status == "unavailable"
    assert report.entries["connectivity"].reason_code == "not_run"
    assert report.verdict == "unavailable"


def test_unavailable_advisory_never_reads_as_verified_and_never_decides() -> None:
    failed = CheckEvidence(check="quality", status="unavailable", reason_code="provider_failed")
    report = POLICY.report({"drc": _verified("drc"), "connectivity": _verified("connectivity"),
                            "quality": failed}, STATE, None)
    assert report.entries["quality"].status == "unavailable"
    assert report.verdict == "verified"


def test_rejected_wins_over_unavailable_and_stale_evidence_is_unavailable() -> None:
    rejected = CheckEvidence(check="drc", status="rejected", subject=STATE)
    stale = CheckEvidence(check="connectivity", status="verified", subject={"board": "sha256:old"})
    report = POLICY.report({"drc": rejected, "connectivity": stale}, STATE, None)
    assert report.entries["connectivity"].reason_code == "evidence_stale"
    assert report.verdict == "rejected" and report.first("rejected") == "drc"


_BOARD = """(kicad_pcb (version 20240108)
  (footprint "R" (uuid "fp-r1")
    (property "Reference" "R1")
    (pad "1" smd rect (uuid "pad-r1-1"))
    (pad "2" smd rect (uuid "pad-r1-2")))
  (footprint "R" (uuid "fp-r2")
    (property "Reference" "R2")
    (pad "1" smd rect (uuid "pad-r2-1"))))"""


def test_footprint_intrinsic_is_decided_by_uuid_ownership() -> None:
    owners = footprint_item_owners(_BOARD)
    inside = {"type": "clearance", "items": [{"uuid": "pad-r1-1"}, {"uuid": "pad-r1-2"}]}
    across = {"type": "clearance", "items": [{"uuid": "pad-r1-1"}, {"uuid": "pad-r2-1"}]}
    unknown = {"type": "clearance", "items": [{"uuid": "pad-r1-1"}, {"uuid": "nowhere"}]}
    assert footprint_intrinsic_reference(inside, owners) == "R1"
    assert footprint_intrinsic_reference(across, owners) is None
    # A cited uuid the index does not know is never excused: the finding keeps blocking.
    assert footprint_intrinsic_reference(unknown, owners) is None
