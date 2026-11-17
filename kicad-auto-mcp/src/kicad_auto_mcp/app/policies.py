"""Validation policies: which checks each operation requires, and which only advise.

The report is built from the policy, never from the evidence that happened to come back
(``core.outcome.ValidationPolicy``); these instances are the decisions.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.errors import as_typed
from ..core.outcome import CheckEvidence, CheckRequirement, ValidationPolicy

#: Adjudication requires both the exact connectivity judgement and KiCad's confirmation.
ADJUDICATION = ValidationPolicy(
    "pcb.connectivity.adjudication",
    required=(CheckRequirement("connectivity"), CheckRequirement("drc_cross_check")))

#: A target-pad connectivity check requires the exact judgement only.
TARGET_CONNECTIVITY = ValidationPolicy("pcb.connectivity.target_pads",
                                       required=(CheckRequirement("connectivity"),))

#: Route quality: the informative blocks advise and never decide.
ROUTE_QUALITY = ValidationPolicy(
    "pcb.route_quality",
    advisory=(CheckRequirement("footprint_wraps"), CheckRequirement("connector_underbody")))


def advisory_unavailable(check: str, exc: BaseException) -> CheckEvidence:
    """An advisory check that could not run: unavailable, never read as verified."""
    typed = as_typed(exc)
    return CheckEvidence(check=check, status="unavailable", reason_code="provider_failed",
                         detail={"error_code": typed.code, "message": typed.message})

_ROUNDTRIP_CHECKS = ("parse", "netlist", "static_checks", "presentation_lint")

#: A schematic round trip: re-read, netlist, ERC and the blocking static/presentation findings.
SCHEMATIC_ROUNDTRIP = ValidationPolicy(
    "sch.roundtrip", required=tuple(CheckRequirement(check)
                                    for check in (*_ROUNDTRIP_CHECKS, "erc")))

#: The same round trip with ERC turned off by the caller: ERC is reported as not requested.
SCHEMATIC_ROUNDTRIP_WITHOUT_ERC = ValidationPolicy(
    "sch.roundtrip_without_erc",
    required=tuple(CheckRequirement(check) for check in _ROUNDTRIP_CHECKS),
    advisory=(CheckRequirement("erc"),))

#: ERC alone: the KiCad ERC run on one snapshot.
SCHEMATIC_ERC = ValidationPolicy("sch.erc", required=(CheckRequirement("erc"),))

#: The deterministic static findings alone.
SCHEMATIC_STATIC = ValidationPolicy("sch.static_checks",
                                    required=(CheckRequirement("static_checks"),))

#: A milestone: netlist, ERC and the blocking static and presentation findings.
SCHEMATIC_MILESTONE = ValidationPolicy(
    "sch.milestone", required=tuple(CheckRequirement(check) for check in
                                    ("netlist", "erc", "static_checks", "presentation_lint")))


def boolean_policy(policy_id: str, checks: dict[str, bool]) -> tuple[ValidationPolicy,
                                                                     dict[str, CheckEvidence]]:
    """A policy requiring every named closure check, with each judged true or false.

    For a gate whose checks are closure facts computed in one pass (finalize): there is no
    provider that can be missing, so each check is verified or rejected.
    """
    policy = ValidationPolicy(policy_id, required=tuple(CheckRequirement(name) for name in checks))
    evidence = {name: CheckEvidence(check=name, status="verified" if passed else "rejected")
                for name, passed in checks.items()}
    return policy, evidence

#: The whole-board KiCad DRC, footprint-intrinsic findings excused (``drc_severity_summary``).
PCB_DRC = ValidationPolicy("pcb.drc", required=(CheckRequirement("drc"),))

#: The exact placement gate (envelopes, keepouts, containment, hard constraints, escapes).
PCB_PLACEMENT = ValidationPolicy("pcb.placement", required=(CheckRequirement("placement"),))

#: The board against its component role records.
PCB_COMPONENT_ROLES = ValidationPolicy("pcb.component_roles",
                                       required=(CheckRequirement("component_roles"),))

#: Each identified differential pair's geometry; a pair without a known target is unavailable.
PCB_DIFFERENTIAL_PAIRS = ValidationPolicy("pcb.differential_pairs",
                                          required=(CheckRequirement("differential_pairs"),))

#: Persisted fill: islands, necks below requirement and sampled return-path gaps.
PCB_POSTFILL = ValidationPolicy("pcb.postfill", required=(CheckRequirement("postfill"),))


def found(check: str, rejected: bool, subject: dict[str, str], **counts: int) -> CheckEvidence:
    """A producer's own verdict on one snapshot, as evidence."""
    return CheckEvidence(check=check, status="rejected" if rejected else "verified",
                         subject=subject, counts=counts)


# --- apply policies -------------------------------------------------------------------------

@dataclass(frozen=True)
class ApplyPolicy:
    """What an apply family requires before its staged board may be committed."""

    validation: ValidationPolicy


#: Routing copper: KiCad DRC and the family's own connectivity judgement both required.
ROUTING_APPLY = ApplyPolicy(ValidationPolicy(
    "pcb.apply.routing", required=(CheckRequirement("drc"), CheckRequirement("connectivity"))))

#: Length tuning: DRC, the staged lengths measured as the plan predicted them, and the tuned
#: (or rerouted) pads still joined.
TUNING_APPLY = ApplyPolicy(ValidationPolicy(
    "pcb.apply.length_tuning", required=(CheckRequirement("drc"), CheckRequirement("match_group"),
                                         CheckRequirement("connectivity"))))

#: Copper with no connection target (stitching, plane fan-out): DRC required.
COPPER_APPLY = ApplyPolicy(ValidationPolicy("pcb.apply.copper",
                                            required=(CheckRequirement("drc"),)))

#: Hand-drawn copper under a justification: DRC, and no justified net loses a joined pad pair.
MANUAL_COPPER_APPLY = ApplyPolicy(ValidationPolicy(
    "pcb.apply.manual_copper",
    required=(CheckRequirement("drc"), CheckRequirement("connectivity"))))

#: Direct edits, placement and rules: DRC advises, and only when the caller asks for it.
EDIT_APPLY = ApplyPolicy(ValidationPolicy("pcb.apply.edit", advisory=(CheckRequirement("drc"),)))


def drc_requested(run_drc: bool) -> set[str]:
    """The advisory checks an edit caller turned off."""
    return set() if run_drc else {"drc"}
