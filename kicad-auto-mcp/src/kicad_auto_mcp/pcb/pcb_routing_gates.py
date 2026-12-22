"""Connectivity adjudication against DRC, and the fine-via assignment gate.

* **Checker-vs-DRC divergence is announced by the tool.**  The pad-aware connectivity
  traversal and KiCad's own DRC disagree in known ways (sub-0.1 mm stitch segments
  split a net into phantom components, so the checker over-reports opens).
  :func:`drc_cross_check` compares an open-connection report against the most recent
  recorded DRC ``unconnected_items`` for the same board hash and states the
  disagreement, with DRC named as the authority.

* **No via is placed before the fine-via assignment is settled.**  When the project declares
  a fine via tier, the gate combines required nets with accepted user elections. Rule writers
  settle this assignment in their transaction. Whatever adds vias checks the rule against a
  ledger bound to placement, rules and accepted elections first.

The ledgers are small JSON files under ``.kicad-auto/routing-evidence/``.  They are
evidence *about* a board, never a cache of a result: a stale or missing ledger degrades
to "no evidence" (the cross-check says so) or to a refusal (the via-tier gate), never to a
silently wrong answer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.outcome import CheckEvidence
from ..core.drc_normalization import normalize_unconnected_items, zone_fragment_count
from ..core.fileio import project_rules_document, write_bytes_atomic
from ..core.hash_utils import canonical_json_bytes, canonical_json_sha256
from ..core.net_names import is_rail_net_name
from .pcb_board import read_pcb_graph
from .pcb_design_rules import (ROUTING_BUILTIN_DEFAULTS, default_netclass_of, project_min_clearance, project_sibling,
                               read_netclasses)
from .pcb_fine_via_confirmations import confirmations_digest, fine_via_confirmations
from .pcb_via_tiers import (PROJECT_KEY, assignment_status, fine_via_assignment,
                            project_via_tiers, with_fine_via_rule)
from .pcb_workspace_helpers import candidate_workspace

_EVIDENCE_DIR = ".kicad-auto/routing-evidence"
_DRC_LEDGER = "drc-latest.json"
_VIA_TIER_LEDGER = "via-tier-gate.json"
VIA_TIER_GATE_SCHEMA = "pcb_via_tier_gate.v2"

# ---------------------------------------------------------------------------
# Ledger I/O
# ---------------------------------------------------------------------------


def _ledger_path(root: Path, name: str) -> Path:
    return Path(root).expanduser().resolve() / _EVIDENCE_DIR / name


def _read_ledger(path: Path) -> dict[str, Any]:
    """Read a ledger, treating any unreadable/corrupt file as "no evidence"."""
    try:
        with path.open("rb") as handle:
            value = json.loads(handle.read().decode())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_ledger(path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace a ledger; a write failure is never fatal to the caller."""
    try:
        write_bytes_atomic(path, canonical_json_bytes(payload) + b"\n")
    except OSError:
        return


# ---------------------------------------------------------------------------
# 1. Checker vs DRC divergence
# ---------------------------------------------------------------------------


def record_drc_evidence(root: Path, board_sha256: str,
                        unconnected_items: list[dict[str, Any]],
                        *, artifact_id: str | None = None,
                        clean: bool | None = None) -> None:
    """Record the nets KiCad's DRC reports as unconnected, keyed by board hash.

    Only the net names and the count are kept -- this is a cross-check input, not a
    second copy of the report, which stays addressable through its own artifact.
    """
    normalized = normalize_unconnected_items(unconnected_items)
    nets = sorted({str(item.get("netname")) for item in normalized
                   if isinstance(item, dict) and item.get("netname")})
    payload = {
        "schema_version": "routing_drc_evidence.v1",
        "board_sha256": str(board_sha256),
        "unconnected_count": len(normalized),
        "zone_fragment_unconnected_count": zone_fragment_count(normalized),
        "unconnected_nets": nets,
        "unresolved_net_count": sum(not item.get("netname") for item in normalized),
        "clean": clean,
    }
    if artifact_id:
        payload["drc_artifact_id"] = artifact_id
    _write_ledger(_ledger_path(root, _DRC_LEDGER), payload)


def latest_drc_evidence(root: Path) -> dict[str, Any]:
    """The most recently recorded DRC unconnected-net evidence, or ``{}``."""
    return _read_ledger(_ledger_path(root, _DRC_LEDGER))


def drc_cross_check(root: Path, board_sha256: str,
                    open_nets: list[str], *,
                    scope_nets: list[str] | None = None) -> dict[str, Any]:
    """Compare a connectivity verdict against the recorded DRC and state any divergence.

    ``open_nets`` is the set of net names this report calls open.  The result always
    carries a ``status``:

    * ``no_drc_evidence`` -- no DRC has been recorded for this board directory.
    * ``stale_drc_evidence`` -- the recorded DRC ran against a different board hash, so
      it cannot adjudicate; the recorded hash is named so the caller can decide.
    * ``agree`` -- both name the same nets.
    * ``disagree`` -- they do not, and ``checker_only_nets`` / ``drc_only_nets`` say
      which way.  ``warning`` states the direction and names DRC as the authority,
      because the known failure mode is the traversal splitting a net into phantom
      components over sub-0.1 mm segments.

    ``scope_nets`` restricts the comparison to those net names (a filtered report): DRC
    opens on nets outside the scope are neither a miss nor a disagreement.

    The check never runs DRC itself: a 4-5 s shell-out inside a read-only report would
    make the cheap tool expensive.  It only reads what a previous DRC already recorded.
    """
    evidence = latest_drc_evidence(root)
    if not evidence:
        return {"status": "no_drc_evidence",
                "note": ("no DRC has been recorded for this board directory; run "
                         "read_pcb_drc_report to make this report adjudicable")}
    recorded_hash = str(evidence.get("board_sha256") or "")
    base = {"drc_unconnected_count": evidence.get("unconnected_count"),
            "drc_board_sha256_matches": recorded_hash == str(board_sha256)}
    if evidence.get("drc_artifact_id"):
        base["drc_artifact_id"] = evidence["drc_artifact_id"]
    if recorded_hash != str(board_sha256):
        return {**base, "status": "stale_drc_evidence",
                "note": ("the recorded DRC ran against a different board hash, so it cannot "
                         "adjudicate this report; re-run read_pcb_drc_report on this board "
                         "before treating either verdict as connectivity truth")}
    if evidence.get("unresolved_net_count"):
        return {**base, "status": "no_drc_evidence",
                "note": "DRC contains opens whose net identities could not be resolved"}
    drc_nets = {str(name) for name in evidence.get("unconnected_nets") or []}
    checker_nets = {str(name) for name in open_nets}
    if scope_nets is not None:
        scope = {str(name).lstrip("/") for name in scope_nets}
        drc_nets = {name for name in drc_nets if name.lstrip("/") in scope}
        checker_nets = {name for name in checker_nets if name.lstrip("/") in scope}
        base["scope_nets"] = sorted(str(name) for name in scope_nets)
    checker_only = sorted(checker_nets - drc_nets)
    drc_only = sorted(drc_nets - checker_nets)
    if not checker_only and not drc_only:
        return {**base, "status": "agree"}
    parts: list[str] = []
    if checker_only:
        parts.append(
            f"this report calls {', '.join(checker_only)} open while DRC does not list "
            f"{'them' if len(checker_only) > 1 else 'it'} as unconnected -- the known cause is "
            "this traversal splitting a net into phantom components over sub-0.1 mm segments, "
            "so treat the open as unproven until explain_pcb_obstacle or the board geometry "
            "confirms it")
    if drc_only:
        parts.append(
            f"DRC reports {', '.join(drc_only)} unconnected while this report does not -- "
            "this report missed a real open")
    return {**base, "status": "disagree",
            "checker_only_nets": checker_only, "drc_only_nets": drc_only,
            "authority": "drc",
            "warning": ("connectivity verdict disagrees with the recorded KiCad DRC; DRC's "
                        "unconnected_items is the authority. " + "; ".join(parts))}


def adjudicate_connectivity(
    open_connections: list[dict[str, Any]], *,
    scope: str = "signal", nets: list[str] | None = None,
    drc_unconnected_nets: list[str] | None = None,
    drc_available: bool = False, plane_nets: list[str] | None = None,
) -> dict[str, Any]:
    """Judge checker and DRC opens for one requested scope.

    A whole-board DRC result is not allowed to turn a signal-only acceptance into a
    false failure merely because a deferred plane is open.  Conversely, a checker
    open that DRC does not confirm is named as a possible checker false positive,
    rather than being collapsed into the old ambiguous ``disagree`` status.
    """
    if scope not in {"signal", "power", "all"}:
        raise ValueError("scope must be signal, power or all")
    requested_names = {str(item).lstrip("/") for item in (nets or []) if str(item).strip()}
    plane_names = {str(item).lstrip("/").upper() for item in (plane_nets or [])
                   if str(item).strip()}

    def is_plane_name(name: str) -> bool:
        return (name.lstrip("/").upper() in plane_names if plane_names
                else is_rail_net_name(name))

    def is_plane(entry: dict[str, Any]) -> bool:
        return (str(entry.get("net_role") or "") == "plane_candidate"
                or is_plane_name(str(entry.get("net_name") or "")))

    def selected(entry: dict[str, Any]) -> bool:
        name = str(entry.get("net_name") or "").lstrip("/")
        if requested_names:
            return name in requested_names
        return scope == "all" or (scope == "power" and is_plane(entry)) \
            or (scope == "signal" and not is_plane(entry))

    selected_items = [item for item in open_connections if isinstance(item, dict) and selected(item)]
    out_of_scope = [item for item in open_connections if isinstance(item, dict) and not selected(item)]
    checker_names = {str(item.get("net_name") or "").lstrip("/") for item in selected_items}
    drc_names = {str(item).lstrip("/").lstrip("/") for item in (drc_unconnected_nets or [])}
    selected_drc_names = (drc_names & requested_names if requested_names else
                           ({name for name in drc_names if is_plane_name(name)}
                           if scope == "power" else
                           ({name for name in drc_names if not is_plane_name(name)}
                            if scope == "signal" else drc_names)))
    false_positive_names = sorted(checker_names - selected_drc_names) if drc_available else []
    drc_only_names = sorted(selected_drc_names - checker_names) if drc_available else []
    false_positive = [item for item in selected_items
                      if str(item.get("net_name") or "").lstrip("/") in false_positive_names]
    out_of_scope_plane_open = [item for item in out_of_scope if is_plane(item)]
    if drc_available and scope == "signal" and not requested_names:
        known_checker_names = {str(item.get("net_name") or "").lstrip("/")
                               for item in open_connections if isinstance(item, dict)}
        out_of_scope_plane_open.extend(
            {"net_name": name, "source": "drc", "net_role": "plane_candidate"}
            for name in sorted(drc_names - known_checker_names)
            if is_plane_name(name)
        )
    confirmed_open_names = sorted((checker_names & selected_drc_names) | set(drc_only_names)) \
        if drc_available else sorted(checker_names)
    connectivity = CheckEvidence(
        check="connectivity", status="rejected" if selected_items else "verified",
        provider="routing-review", scope={"scope": scope, "nets": sorted(requested_names)},
        counts={"open": len(selected_items)})
    cross_check = (CheckEvidence(check="drc_cross_check", status="unavailable",
                                 reason_code="not_run", provider="kicad-cli drc")
                   if not drc_available else CheckEvidence(
                       check="drc_cross_check",
                       status="rejected" if confirmed_open_names else "verified",
                       provider="kicad-cli drc",
                       scope={"scope": scope, "nets": sorted(requested_names)},
                       counts={"confirmed_open": len(confirmed_open_names),
                               "checker_only": len(false_positive_names),
                               "drc_only": len(drc_only_names)}))
    return {
        "schema_version": "pcb_connectivity_adjudication.v2",
        "scope": scope, "requested_nets": sorted(requested_names),
        "plane_nets": sorted(plane_names),
        "evidence": {"connectivity": connectivity, "drc_cross_check": cross_check},
        "selected_scope_open": selected_items,
        "selected_scope_open_count": len(selected_items),
        "out_of_scope_plane_open": out_of_scope_plane_open,
        "out_of_scope_opens": out_of_scope,
        "out_of_scope_open_count": len(out_of_scope),
        "checker_false_positive": false_positive,
        "checker_false_positive_nets": false_positive_names,
        "drc_only_selected_scope_open_nets": drc_only_names,
        "confirmed_selected_scope_open_nets": confirmed_open_names,
        "interpretation": (
            "requested scope is closed; plane opens are out of scope"
            if cross_check.status == "verified" and out_of_scope_plane_open else
            "requested scope has confirmed opens"
            if cross_check.status == "rejected" else
            "checker opens are not confirmed by DRC; geometry review is required"
            if false_positive_names else
            "DRC evidence is missing or stale for this board"
        ),
    }


# ---------------------------------------------------------------------------
# 2. Fine vias settled before any via is placed
# ---------------------------------------------------------------------------


class FineViaAssignmentRequired(KicadAutoError, ValueError):
    """A via was placed or planned on a candidate whose fine-via assignment is not settled.

    The user decided the fine via is applied automatically, so the reason carries the patch
    operation that settles it.
    """

    def __init__(self, error_code: str, message: str, workspace: Path,
                 assignment: dict[str, Any], apply_op: dict[str, Any]) -> None:
        super().__init__(error_code, message, fine_via_assignment=assignment,
                         workspace_path=str(workspace), apply_operation=apply_op)


def _canonical_key(row: list[Any]) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"), default=str)


def placement_fingerprint(graph: dict[str, Any]) -> str:
    """Digest of what the via-tier verdict reads besides copper: footprints, pads and outline.

    Routed tracks and vias are left out on purpose, so routing never invalidates the gate's
    record; any footprint move, swap or net change does.
    """
    objects = graph.get("objects") or {}
    footprints = sorted((
        [str(item.get("object_id")), item.get("reference"), item.get("library_id"),
         item.get("layer"), item.get("position"), item.get("rotation_deg")]
        for item in objects.get("footprints") or []), key=_canonical_key)
    pads = sorted((
        [str(pad.get("reference")), str(pad.get("number")), pad.get("net_name"),
         pad.get("position"), pad.get("size"), pad.get("shape"), pad.get("rotation_deg"),
         pad.get("layers"), pad.get("drill"), pad.get("pad_type")]
        for pad in objects.get("pads") or []), key=_canonical_key)
    return canonical_json_sha256({
        "footprints": footprints, "pads": pads,
        "outline": (graph.get("board") or {}).get("outline_geometry"),
        "keepouts": objects.get("keepouts")})


def via_tier_rules_fingerprint(board: Path) -> str:
    """Digest of the rules the via-tier verdict runs under, the fine-via rule itself excluded.

    ``assign_fine_vias`` writing its rule must not make the verdict it wrote look stale.
    """
    project = project_sibling(Path(board), ".kicad_pro")
    document = (project_rules_document(project) if project is not None else None) or {}
    dru = project_sibling(Path(board), ".kicad_dru")
    text = dru.read_text(encoding="utf-8") if dru is not None and dru.is_file() else ""
    try:
        text = with_fine_via_rule(text, None)
    except ValueError:
        pass
    owned = document.get(PROJECT_KEY) if isinstance(document.get(PROJECT_KEY), dict) else {}
    return canonical_json_sha256({
        "net_settings": document.get("net_settings"),
        "design_settings": (document.get("board") or {}).get("design_settings"),
        "via_tiers": owned.get("via_tiers"),
        "kicad_dru": " ".join(re.sub(r"\(version\s+\d+\)", "", text).split())})


def via_tier_ledger_path(root: Path) -> Path:
    return _ledger_path(root, _VIA_TIER_LEDGER)


def via_tier_gate_bytes(board: Path, graph: dict[str, Any], assignment: dict[str, Any],
                        fine_via: dict | None, apply_op: dict) -> bytes:
    return canonical_json_bytes({
        "schema_version": VIA_TIER_GATE_SCHEMA, "board": board.name,
        "placement_sha256": placement_fingerprint(graph),
        "rules_sha256": via_tier_rules_fingerprint(board),
        "fine_via_confirmations_sha256": assignment["fine_via_confirmations_sha256"],
        "fine_via": fine_via, "fine_via_nets": assignment["fine_via_nets"], "apply_op": apply_op,
    }) + b"\n"


def record_via_tier_gate(board: Path, graph: dict[str, Any], assignment: dict[str, Any],
                         fine_via: dict | None, apply_op: dict) -> None:
    workspace = candidate_workspace(board)
    if workspace:
        try:
            write_bytes_atomic(via_tier_ledger_path(workspace[0]),
                               via_tier_gate_bytes(board, graph, assignment, fine_via, apply_op))
        except OSError:
            pass


def fine_via_apply_operation(board: Path, *, rules_board: Path | None = None) -> dict[str, Any]:
    workspace = candidate_workspace(board)
    if workspace:
        record = _read_ledger(via_tier_ledger_path(workspace[0]))
        if record.get("schema_version") == VIA_TIER_GATE_SCHEMA:
            return record["apply_op"]
    return _default_apply_op(rules_board or board)


def _default_apply_op(board: Path) -> dict[str, Any]:
    """``assign_fine_vias`` at the project clearance, for a candidate the gate never recorded."""
    default = default_netclass_of(read_netclasses(project_sibling(Path(board), ".kicad_pro"))) or {}
    clearance = default.get("clearance")
    if not isinstance(clearance, (int, float)) or isinstance(clearance, bool) or clearance <= 0:
        clearance = project_min_clearance(Path(board))
    return {"op": "assign_fine_vias",
            "arguments": {"clearance_mm": float(clearance or ROUTING_BUILTIN_DEFAULTS["clearance_mm"])}}


def require_fine_vias_settled(board: Path, graph: dict[str, Any] | None = None
                              ) -> dict[str, Any] | None:
    """Refuse vias on a workspace candidate whose fine-via assignment is not settled.

    Outside a workspace, and in a project without a fine via tier or a written fine-via rule,
    there is nothing to settle (``None``).  Otherwise the placement gate's recorded verdict must
    match the candidate's placement and rules -- a moved or swapped footprint makes it stale
    (``fine_via_assignment_unverified``) -- and the candidate's ``kicad_auto_fine_via`` rule
    must carry exactly its nets (``fine_via_assignment_pending``).  Either way the remedy is
    applying ``assign_fine_vias``, which re-runs the gate's via-tier check, records it and
    writes the rule.  Returns the settled status.
    """
    board = Path(board)
    workspace = candidate_workspace(board)
    if workspace is None:
        return None
    fine = (project_via_tiers(project_sibling(board, ".kicad_pro")) or {}).get("fine")
    try:
        written = fine_via_assignment(board) is not None
    except ValueError:
        written = True  # an unreadable rule is still a rule the gate must settle
    if fine is None and not written:
        return None
    record = _read_ledger(via_tier_ledger_path(workspace[0]))
    apply_op = (record["apply_op"] if record.get("schema_version") == VIA_TIER_GATE_SCHEMA
                else _default_apply_op(board))
    graph = graph if graph is not None else read_pcb_graph(board)
    digest = confirmations_digest(fine_via_confirmations(board, graph))
    if record.get("schema_version") != VIA_TIER_GATE_SCHEMA or \
            record.get("board") != board.name or \
            record.get("placement_sha256") != placement_fingerprint(graph) or \
            record.get("rules_sha256") != via_tier_rules_fingerprint(board) or \
            record.get("fine_via_confirmations_sha256") != digest:
        raise FineViaAssignmentRequired(
            "fine_via_assignment_unverified",
            "the placement gate has not settled which nets need the fine via for this placement "
            "and rules (never run on this candidate, or placement, rules or elections changed since); no via "
            "is placed until assign_fine_vias re-runs that check and writes its nets",
            workspace[0], {"status": "unverified", "recorded": bool(record)}, apply_op)
    status = assignment_status(list(record.get("fine_via_nets") or []), record.get("fine_via"),
                               board)
    if status["status"] == "pending":
        names = [row["net_name"] for row in status["pending_nets"]] + status["nets_to_remove"]
        raise FineViaAssignmentRequired(
            "fine_via_assignment_pending",
            f"the placement gate gave the fine via to nets the candidate rules do not carry yet "
            f"({', '.join(names)}); apply assign_fine_vias "
            "before placing vias",
            workspace[0], status, apply_op)
    return status
