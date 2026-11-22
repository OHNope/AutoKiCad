"""Settle gate-required and user-elected fine vias under a transaction's pending rules."""

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .pcb_board import read_pcb_graph
from .pcb_design_rules import copy_board_with_rules
from .pcb_placement_validation import validate_placement
from .pcb_routing_gates import (fine_via_apply_operation, via_tier_gate_bytes, via_tier_ledger_path,
                                via_tier_rules_fingerprint)
from .pcb_via_tiers import assignment_from_text, project_via_tiers, with_fine_via_rule
from .pcb_workspace_helpers import candidate_workspace


@dataclass
class Settlement:
    dru: bytes
    receipt: dict[str, Any]
    ledger: tuple[Path, bytes]


def settle_via_tiers(candidate: Path, pending: dict[str, bytes], arguments: dict | None, *,
                     requested: bool) -> Settlement | None:
    if candidate_workspace(candidate) is None:
        return None
    with TemporaryDirectory() as directory:
        staged = copy_board_with_rules(candidate, Path(directory) / candidate.name)
        for suffix, data in pending.items():
            staged.with_suffix(suffix).write_bytes(data)
        return settle_staged_via_tiers(candidate, staged, arguments, requested=requested)


def settle_staged_via_tiers(candidate: Path, staged: Path, arguments: dict | None, *,
                            requested: bool) -> Settlement | None:
    """Use the final staged placement and sidecars, and the candidate's project confirmations."""
    dru = staged.with_suffix(".kicad_dru")
    existing = dru.read_text(encoding="utf-8") if dru.exists() else ""
    try:
        written = assignment_from_text(existing)
    except ValueError:
        written = {}  # Replace an unreadable rule even if the tier has been withdrawn.
    if written is None and not (project_via_tiers(staged.with_suffix(".kicad_pro")) or {}).get("fine"):
        return None
    if not requested and via_tier_rules_fingerprint(staged) == via_tier_rules_fingerprint(candidate):
        return None
    op = ({"op": "assign_fine_vias", "arguments": arguments} if requested else
          fine_via_apply_operation(candidate, rules_board=staged))
    gate = validate_placement(staged, scope="auto", confirmation_board=candidate, **op["arguments"])
    fanout = gate["fanout_feasibility"]
    tiers = fanout["via_tiers"]
    assignment = gate["via_tier_assignment"]
    rows = assignment["fine_via_nets"]
    text = with_fine_via_rule(existing, {"via": tiers["fine"], "nets": rows} if rows else None)
    previous = {row["net_name"] for row in (written or {}).get("nets", [])}
    receipt = {
        "op": "assign_fine_vias", "trigger": "requested" if requested else "rules_changed",
        "standard_via": tiers["standard"], "fine_via": tiers["fine"], "kicad_dru": dru.name,
        "gate_required": [row for row in rows if row["source"] == "gate_required"],
        "user_elected": [row for row in rows if row["source"] == "user_elected"],
        "removed_nets": sorted(previous - {row["net_name"] for row in rows}),
        "user_decision_required": [
            {key: item[key] for key in ("kind", "reference", "pad_alias", "message") if key in item}
            for item in fanout["findings"] + fanout["field_findings"] if item.get("user_decision_required")],
    }
    if "invalidated_fine_via_confirmations" in assignment:
        receipt["invalidated_fine_via_confirmations"] = assignment["invalidated_fine_via_confirmations"]
    ledger = via_tier_gate_bytes(staged, read_pcb_graph(staged), assignment, tiers["fine"], op)
    return Settlement(text.encode("utf-8"), receipt, (via_tier_ledger_path(candidate.parent), ledger))
