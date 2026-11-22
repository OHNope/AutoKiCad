"""The user's election of the fine via for one footprint or a list of nets.

The placement gate gives the fine via only to nets that cannot escape with the standard one.  When
the user wants it elsewhere too (a connector whose escape the gate judged feasible), and only then,
``confirm_pcb_fine_via_use`` records their words verbatim under
``<project>/.kicad-auto/confirmations/pcb-fine-via-use/``, bound to the profile's fine via and to
every affected footprint's reference, library id and pad geometry (``pcb_user_confirmations``).
An accepted election adds its nets to the gate's fine-via set with ``source: "user_elected"``;
a swapped footprint, a changed fine tier or (net scope) a vanished net invalidates it.
"""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.fileio import write_json_atomic
from ..core.hash_utils import canonical_json_sha256, file_sha256
from .pcb_board import read_pcb_graph
from .pcb_user_confirmations import FOOTPRINT_BINDING, confirmation_dir, footprint_binding
from .pcb_via_tiers import assignment_status, project_via_tiers

KIND = "pcb-fine-via-use"
SCHEMA = "pcb_fine_via_confirmation.v1"


def _board_nets(graph: dict[str, Any]) -> set[str]:
    return {net["name"] for net in graph["objects"]["nets"] if net["code"] > 0}


def record_fine_via_confirmation(board: Path, reason: str, reference: str | None,
                                 nets: list[str] | None) -> dict[str, Any]:
    if not reason.strip() or (reference is None) == (nets is None) or nets == []:
        raise ValueError("record the user's words in reason and give exactly one of reference or "
                         "a non-empty nets list")
    fine = (project_via_tiers(board.with_suffix(".kicad_pro")) or {}).get("fine")
    if fine is None:
        raise ValueError("the project declares no fine via tier (apply a fabrication profile "
                         "with kicad_project_settings.via_tiers.fine)")
    graph = read_pcb_graph(board)
    footprints = graph["objects"]["footprints"]
    if reference is not None:
        scope = {"kind": "footprint", "reference": reference}
        footprints = [fp for fp in footprints if fp["reference"] == reference]
        if len(footprints) != 1:
            raise ValueError(f"footprint {reference!r} matched {len(footprints)} footprints on the board")
    else:
        names = set(nets)
        missing = names - _board_nets(graph)
        if missing:
            raise ValueError(f"nets not on the board: {sorted(missing)}")
        scope = {"kind": "nets", "nets": sorted(names)}
        owners = {pad["footprint_id"] for pad in graph["objects"]["pads"] if pad["net_name"] in names}
        footprints = [fp for fp in footprints if fp["object_id"] in owners]
    binding = {"fine_via": fine, "footprints": [footprint_binding(graph, fp) for fp in footprints]}
    confirmation_id = f"pcb-fine-via-{uuid.uuid4().hex}"
    path = confirmation_dir(board, KIND) / f"{confirmation_id}.json"
    write_json_atomic(path, {"schema_version": SCHEMA, "confirmation_id": confirmation_id,
                             "created_at": datetime.now(timezone.utc).isoformat(),
                             "authority": {"kind": "explicit_user_instruction"},
                             "reason": reason, "scope": scope, "binding": binding})
    return {"success": True, "status": "confirmation_recorded", "confirmation_id": confirmation_id,
            "path": str(path), "sha256": file_sha256(path), "binding": binding, "scope": scope}


def fine_via_confirmations(board: Path, graph: dict[str, Any] | None = None, *,
                           store_board: Path | None = None) -> list[dict[str, Any]]:
    """Resolve project records against this board's current graph and fine tier."""
    paths = sorted(confirmation_dir(store_board or board, KIND).glob("*.json"))
    if not paths:
        return []
    if graph is None:
        graph = read_pcb_graph(board)
    fine = (project_via_tiers(board.with_suffix(".kicad_pro")) or {}).get("fine")
    footprints = {}
    for fp in graph["objects"]["footprints"]:
        footprints.setdefault(fp["reference"], []).append(fp)
    bindings = {}
    rows = []
    for path in paths:
        record = json.loads(path.read_bytes())
        if record["schema_version"] != SCHEMA:
            raise ValueError(f"Unknown fine-via confirmation schema in {path}")
        binding, scope = record["binding"], record["scope"]
        changed = [] if binding["fine_via"] == fine else ["fine_via"]
        for bound in binding["footprints"]:
            ref = bound["reference"]
            matches = footprints.get(ref, [])
            if len(matches) != 1:
                changed.append(f"{ref}.reference")
                continue
            if ref not in bindings:
                bindings[ref] = footprint_binding(graph, matches[0])
            changed.extend(f"{ref}.{key}" for key in FOOTPRINT_BINDING if bound[key] != bindings[ref][key])
        if scope["kind"] == "nets":
            names = scope["nets"]
            changed.extend(f"net:{net}" for net in sorted(set(names) - _board_nets(graph)))
        else:
            names = sorted({pad["net_name"] for pad in graph["objects"]["pads"]
                            if pad["reference"] == scope["reference"] and pad["net"] > 0})
        rows.append({"confirmation_id": record["confirmation_id"], "reason": record["reason"],
                     "scope": scope, "path": str(path), "sha256": file_sha256(path),
                     "status": "invalidated" if changed else "accepted", "nets": [] if changed else names,
                     **({"changed": changed} if changed else {})})
    return rows


def confirmations_digest(confirmations: list[dict[str, Any]]) -> str:
    return canonical_json_sha256(sorted((row["confirmation_id"], sorted(row["nets"]))
                                        for row in confirmations if row["status"] == "accepted"))


def fine_via_verdict(board: Path, graph: dict[str, Any], tiers: dict[str, Any],
                     confirmations: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge the gate and accepted elections, retaining gate evidence on overlap."""
    rows = {row["net_name"]: {**row, "source": "gate_required"} for row in tiers["fine_via_nets"]}
    invalidated = []
    elected_pads = {}
    for record in confirmations:
        if record["status"] == "invalidated":
            invalidated.append({key: record[key] for key in ("confirmation_id", "changed")})
            continue
        for net in record["nets"]:
            if net in rows:
                continue
            elected_pads[net] = set()
            cid = record["confirmation_id"]
            rows[net] = {"net_name": net, "source": "user_elected",
                         "confirmation_id": cid, "reasons": [f"user_elected {cid}"]}
    if elected_pads:
        for pad in graph["objects"]["pads"]:
            if pad["net_name"] in elected_pads:
                elected_pads[pad["net_name"]].add(f"{pad['reference']}.{pad['number']}")
        for net, aliases in elected_pads.items():
            rows[net]["pads"] = sorted(aliases)
    ordered = [rows[name] for name in sorted(rows)]
    verdict = assignment_status(ordered, tiers.get("fine"), board)
    for source in ("gate_required", "user_elected"):
        verdict[source] = [row["net_name"] for row in ordered if row["source"] == source]
    if invalidated:
        verdict["invalidated_fine_via_confirmations"] = invalidated
    return verdict
