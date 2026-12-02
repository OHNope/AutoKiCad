"""JSON bridge to the routing engine (``routing-engine``).

Every routing method runs here: one connection, one net, a negotiated batch of nets and pairs
(PathFinder), one differential pair (lane fan-outs plus a coupled body) and the coarse planner
(``plan_global_routes``).  :mod:`pcb_routing` is the entry point the tools call.  Binary
resolution: see :func:`locate_binary`.

The engine takes the complete rule block (every scalar rule is required) and the cost block:
every net's routing role (:mod:`pcb_routing_roles`) plus the project's optional
``kicad_auto.routing_cost`` (``overrides`` per role, ``layer_directions``).  It answers in integer
nanometres internally; this module turns its answer into the plan shapes the plan/apply tools
persist.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from .pcb_board_constraints import project_edge_clearance_floor
from .pcb_connector_underbody import routing_connector_body_term
from .pcb_copper_text import plotted_copper_text
from .pcb_design_rules import project_min_clearance, project_sibling
from ..core.errors import KicadAutoError, ProviderUnavailable, provider_error
from ..core.geometry import pad_world_half_extents
from ..core.fileio import load_project_document
from .pcb_layer_roles import board_stackup
from .pcb_reference_plane import routing_reference_term
from .pcb_routing_roles import PROJECT_KEY, resolve_routing_roles, signal_path_trunks
from .pcb_routing_rules import RoutingRules

PROTOCOL_VERSION = 1
BINARY_ENV = "KICAD_AUTO_ROUTING_ENGINE_BIN"
COST_ENV = "KICAD_AUTO_ROUTING_COST"
BUILD_HINT = "cargo build --release   (in the repository root)"
#: KiCad's ``min_resolved_spokes`` when Board Setup states none.
KICAD_DEFAULT_MIN_SPOKES = 2
#: Environment override for the per-request transport timeout of both routing binaries, seconds.
TIMEOUT_ENV = "KICAD_AUTO_ROUTING_TIMEOUT_S"
#: Headroom kept between the solve budget and the transport timeout.
TIME_BUDGET_TRANSPORT_MARGIN_MS = 10_000


def routing_timeout_s() -> float:
    """The per-request transport timeout: ``$KICAD_AUTO_ROUTING_TIMEOUT_S`` or 120 s."""
    configured = os.environ.get(TIMEOUT_ENV)
    return float(configured) if configured else 120.0


def max_time_budget_ms() -> int:
    """The largest ``time_budget_ms`` the current transport timeout can carry."""
    return int(routing_timeout_s() * 1000) - TIME_BUDGET_TRANSPORT_MARGIN_MS


def locate_binary(name: str, env: str) -> Path | None:
    """One of the routing binaries: ``$env`` (explicit path), else ``target/{release,debug}`` of
    the Cargo workspace that owns this checkout (the package may be installed elsewhere, or the
    repo be a worktree, so no depth is hard-coded)."""
    explicit = os.environ.get(env)
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None
    executable = name + (".exe" if sys.platform == "win32" else "")
    for ancestor in Path(__file__).resolve().parents:
        for build in ("release", "debug"):
            candidate = ancestor / "target" / build / executable
            if candidate.is_file():
                return candidate
    return None


def binary_path() -> Path | None:
    return locate_binary("routing-engine", BINARY_ENV)


def require_engine(context: str) -> Path:
    binary = binary_path()
    if binary is None:
        raise ProviderUnavailable(
            "routing-engine",
            f"{context} uses the routing engine, which is not built. Build it with:  {BUILD_HINT}"
            f"   (or point {BINARY_ENV} at a binary)", reason_code="provider_missing")
    require_current("routing-engine", binary, context)
    return binary


def cargo_workspace() -> Path | None:
    """The Cargo workspace whose sources this package belongs to (the nearest ancestor holding
    ``build-support/source_digest.rs``), or None for an install without them."""
    for ancestor in Path(__file__).resolve().parents:
        if (ancestor / "build-support" / "source_digest.rs").is_file():
            return ancestor
    return None


def workspace_source_digest(root: Path, crate: str) -> str:
    """The digest ``build-support/source_digest.rs`` embeds in ``crate``'s binary, over the
    sources in ``root`` now."""
    crate_dir = root / crate
    files = [root / "Cargo.toml", root / "Cargo.lock", root / "build-support" / "source_digest.rs",
             crate_dir / "Cargo.toml", crate_dir / "build.rs", *(crate_dir / "src").rglob("*.rs")]
    digest = hashlib.sha256()
    for key, path in sorted((path.relative_to(root).as_posix(), path) for path in files):
        digest.update(f"{key}\n{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return "sha256:" + digest.hexdigest()


_PINGS: dict[tuple[str, int], dict[str, Any]] = {}


def ping_binary(name: str, binary: Path) -> dict[str, Any]:
    """What ``binary``'s ``ping`` reports (one ping per binary file)."""
    key = (str(binary), binary.stat().st_mtime_ns)
    if key not in _PINGS:
        replies = _exchange(binary, [
            {"id": 1, "method": "ping", "params": {"protocol_version": PROTOCOL_VERSION}},
            {"id": 2, "method": "shutdown", "params": {}}], "ping", 30, provider=name)
        _PINGS[key] = replies[1]["result"]
    return _PINGS[key]


def binary_freshness(name: str, binary: Path) -> dict[str, Any]:
    """Whether ``binary`` was built from the workspace's current ``name`` sources: ``current``,
    ``stale`` (other sources, or a build from before binaries reported a source digest) or
    ``sources_not_found`` (an install without the Rust sources; nothing to compare)."""
    built = ping_binary(name, binary).get("source_digest")
    report: dict[str, Any] = {"binary": str(binary), "source_digest": built}
    root = cargo_workspace()
    if root is None:
        return {**report, "state": "sources_not_found"}
    workspace = workspace_source_digest(root, name)
    return {**report, "state": "current" if built == workspace else "stale",
            "workspace": str(root), "workspace_source_digest": workspace}


#: How long a rebuild of a stale routing binary may take before the call gives up.
REBUILD_TIMEOUT_S = 900


def require_current(name: str, binary: Path, context: str) -> None:
    """Rebuild a routing binary built from other sources than its workspace's; refuse it when
    it is not that workspace's build or the rebuild does not make it current.

    A stale binary used to be refused at its first call and waited for someone to run cargo;
    the sources it must match are right there, so the adapter builds them (cargo serializes
    concurrent builds of one target directory).
    """
    freshness = binary_freshness(name, binary)
    if freshness["state"] != "stale":
        return
    root = Path(freshness["workspace"])
    build = None
    if binary.resolve().is_relative_to((root / "target").resolve()):
        try:
            build = subprocess.run(["cargo", "build", "--release", "-p", name], cwd=root,
                                   capture_output=True, text=True, timeout=REBUILD_TIMEOUT_S,
                                   check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            build = subprocess.CompletedProcess(exc.args, -1, "", str(exc))
        if build.returncode == 0:
            freshness = binary_freshness(name, binary)
            if freshness["state"] != "stale":
                return
    built = freshness["source_digest"] or "a build that predates source digests"
    raise KicadAutoError(
        "routing_binary_stale",
        f"{context} uses {binary}, which was built from other sources ({built}) than "
        f"{freshness['workspace']}/{name} has now ({freshness['workspace_source_digest']})"
        + ("; it is not this workspace's build, so it was not rebuilt" if build is None else
           f"; the rebuild did not make it current: {build.stderr.strip()[-600:]}")
        + f". Rebuild it with:  {BUILD_HINT}",
        provider=name, binary=str(binary), workspace=freshness["workspace"],
        source_digest=freshness["source_digest"],
        workspace_source_digest=freshness["workspace_source_digest"])


def _exchange(binary: Path, lines: list[dict[str, Any]], method: str,
              timeout_s: float, *, provider: str = "routing-engine") -> dict[int, dict[str, Any]]:
    try:
        proc = subprocess.run([str(binary)],
                              input="".join(json.dumps(line) + "\n" for line in lines),
                              capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ProviderUnavailable(provider, f"{provider} {method} timed out after "
                                  f"{timeout_s:g}s", reason_code="provider_failed") from exc
    replies = {reply.get("id"): reply for reply in map(json.loads, proc.stdout.splitlines())}
    for key, line in enumerate(lines[:-1], start=1):
        reply = replies.get(key)
        if reply is None:
            raise ProviderUnavailable(
                provider, f"{provider} gave no answer to {line['method']} "
                f"(exit {proc.returncode}): {proc.stderr.strip()[-400:]}",
                reason_code="provider_failed")
        if "error" in reply:
            error = reply["error"]
            raise provider_error(provider,
                                 str((error.get("data") or {}).get("error_code") or "invalid_request"),
                                 f"{provider} {line['method']}: {error.get('message')}")
    return replies


def call(method: str, params: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
    """One request in a fresh engine process, after the protocol handshake."""
    binary = require_engine(method)
    graph = params.get("board_graph")
    if graph and graph["board"].get("copper_text_layers"):
        if "copper_text" not in ping_binary("routing-engine", binary)["capabilities"]:
            raise KicadAutoError("engine_capability_missing", "This routing engine cannot check copper text")
        objects = {**graph["objects"], "copper_text": plotted_copper_text(graph)}
        params = {**params, "board_graph": {**graph, "objects": objects}}
    replies = _exchange(binary, [
        {"id": 1, "method": "ping", "params": {"protocol_version": PROTOCOL_VERSION}},
        {"id": 2, "method": method, "params": params},
        {"id": 3, "method": "shutdown", "params": {}}], method, timeout_s)
    return replies[2]["result"]


def engine_identity() -> dict[str, Any]:
    """What ``ping`` reports: protocol version, build revision, source digest and
    capabilities."""
    return ping_binary("routing-engine", require_engine("engine identity"))


def engine_rules(rules: RoutingRules, board: Path, graph: dict[str, Any]) -> dict[str, Any]:
    """The complete rule block: the router's rules plus the scalars the engine requires."""
    block = rules.request(graph)["rules"]
    block.setdefault("min_hole_to_hole_mm", 0.0)
    block.setdefault("min_hole_clearance_mm", 0.0)
    if block.get("edge_clearance_mm") is None:
        block["edge_clearance_mm"] = project_edge_clearance_floor(board)[0]
    block["min_clearance_mm"] = project_min_clearance(board) or 0.0
    if block.get("thermal_min_spokes") is None:
        block["thermal_min_spokes"] = KICAD_DEFAULT_MIN_SPOKES
    return block


def _search(grid_mm: float, max_expansions: int | None, allow_diagonal: bool,
            deadline_ms: int) -> dict[str, Any]:
    """The engine's ``search`` block; without ``max_expansions`` the engine scales each
    connection's budget with its straight-line length over the grid."""
    return {"grid_mm": grid_mm, "deadline_ms": deadline_ms, "allow_diagonal": allow_diagonal,
            **({"max_expansions": max_expansions} if max_expansions is not None else {})}


def require_engine_capability(capability: str) -> None:
    """Refuse a request term the engine binary does not declare in ``ping``."""
    if capability not in engine_identity().get("capabilities", []):
        raise KicadAutoError("engine_capability_missing",
                             f"the routing engine does not implement {capability}; rebuild it",
                             capability=capability)


#: Roles whose copper prefers a ground reference (``cost.references``).
REFERENCE_ROLES = frozenset({"clock", "high_speed", "high_speed_pair"})


def engine_cost(board: Path, graph: dict[str, Any],
                terms: dict[str, Any] | None = None) -> dict[str, Any]:
    """The cost block: every net's role, the project's ``kicad_auto.routing_cost``, then
    ``$KICAD_AUTO_ROUTING_COST`` (the same JSON shape; for tuning runs), then ``terms``
    (``guides``/``planes`` from the request, sent only when the engine declares them), then the
    reference-plane term for every clock and high-speed net (:func:`routing_reference_term`,
    the review's reference definition over the board's filled copper) and the connector-body
    term for the bound connectors (:func:`routing_connector_body_term`, the underbody check's
    bodies and cases)."""
    roles = resolve_routing_roles(board, graph)["roles"]
    references = routing_reference_term(
        graph, board_stackup(Path(board)),
        [int(code) for code, role in roles.items() if role in REFERENCE_ROLES])
    bodies = routing_connector_body_term(Path(board), graph)
    terms = {**(terms or {}), **({"references": references} if references else {}),
             **({"connector_bodies": bodies} if bodies else {})}
    if (terms.get("guides") or {}).get("try_waypoints"):
        require_engine_capability("ordered_channel_waypoints")
    for key in terms:
        require_engine_capability(f"cost_{key}")
    project = project_sibling(Path(board), ".kicad_pro")
    owned = load_project_document(project).get(PROJECT_KEY) if project and project.is_file() else None
    configured = owned.get("routing_cost") if isinstance(owned, dict) else None
    tuning = json.loads(os.environ.get(COST_ENV) or "{}")
    for name, block in (("routing_cost", configured), (COST_ENV, tuning)):
        if block is not None and not isinstance(block, dict):
            raise ValueError(f"{name} must be an object")
    return {**(configured or {}), **tuning, **terms, "roles": roles}


def _context(graph: dict[str, Any], layers: list[str], allow_diagonal: bool,
             shape: str | None, via_type: str = "through") -> dict[str, Any]:
    return {"board_hash": (graph.get("source") or {}).get("sha256"), "selected_layers": layers,
            "allow_diagonal": allow_diagonal, "via_type": via_type,
            "move_geometry": "octilinear_45_degree" if allow_diagonal else "cardinal",
            "pattern_routed": shape not in (None, "lattice"),
            "pattern_candidate": shape if shape != "lattice" else None}


def _style_gate(result: dict[str, Any], allow_diagonal: bool) -> dict[str, Any] | None:
    if result.get("success") or result.get("partial"):
        return {"status": "pass", "right_angle_count": (result.get("metrics") or {}).get("right_angles", 0),
                "right_angle_policy": "chamfer" if allow_diagonal else "allowed",
                "allow_diagonal": allow_diagonal}
    if result.get("failure_kind") == "style":
        return {"status": "fail", "reason": result.get("failure_reason")}
    return None


def route_two_pad(board: Path, graph: dict[str, Any], start_pad_id: str, end_pad_id: str, *,
                  rules: RoutingRules, layers: list[str], allow_vias: bool, grid_mm: float,
                  max_expansions: int | None, allow_diagonal: bool,
                  deadline_ms: int, timeout_s: float, via_type: str = "through") -> dict[str, Any]:
    """One two-pad connection through the engine, in the two-pad plan shape."""
    result = call("route", {
        "board_graph": graph, "rules": engine_rules(rules, board, graph),
        "nets": [{"pad_ids": [start_pad_id, end_pad_id]}], "layers": layers,
        "allow_vias": allow_vias, "via_type": via_type,
        "search": _search(grid_mm, max_expansions, allow_diagonal, deadline_ms),
        "cost": engine_cost(board, graph),
    }, timeout_s=timeout_s)
    plan = {**result, "engine": "routing-engine", "start_pad_id": start_pad_id,
            "end_pad_id": end_pad_id, "layers": layers,
            "context": _context(graph, layers, allow_diagonal,
                                (result.get("metrics") or {}).get("shape"), via_type)}
    gate = _style_gate(result, allow_diagonal)
    if gate:
        plan["routing_style_gate"] = gate
    return plan


def _topology(strategy: str, source_pad_ids: list[str] | None,
              options: dict[str, Any] | None) -> dict[str, Any]:
    topology: dict[str, Any] = {"strategy": strategy}
    if source_pad_ids:
        topology["source_pad_ids"] = source_pad_ids
    if options and options.get("branch_width_mm"):
        topology["branch_width_mm"] = options["branch_width_mm"]
        topology["sinks"] = sorted(options.get("sinks") or {})
    return topology


def engine_nets(board: Path, graph: dict[str, Any],
                groups: list[list[str]]) -> list[dict[str, Any]]:
    """The request's ``nets`` for ``board``'s bound signal paths (:func:`net_entries`)."""
    return net_entries(graph, groups, signal_path_trunks(board, graph))


def net_entries(graph: dict[str, Any], groups: list[list[str]],
                trunks: dict[int, set[str]]) -> list[dict[str, Any]]:
    """Each group's pads, and for a group on a declared signal path that also holds other pads
    (pull-ups, test points) the trunk pads the engine joins first (``trunk_pad_ids``;
    ``trunks`` as :func:`pcb_routing_roles.signal_path_trunks` gives them)."""
    net_of = {str(pad["object_id"]): int(pad.get("net") or 0) for pad in graph["objects"]["pads"]}
    out = []
    for group in groups:
        trunk = [pad for pad in group if pad in trunks.get(net_of.get(str(pad), 0), set())]
        entry: dict[str, Any] = {"pad_ids": group}
        if 2 <= len(trunk) < len(group):
            require_engine_capability("signal_path_trunk")
            entry["trunk_pad_ids"] = trunk
        out.append(entry)
    return out


def _routes(connections: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(edges, routes)``: the engine's connections in the plan shapes (``end_pad_id``: a pad of
    the copper the connection joined)."""
    edges = [{"start_pad_id": c["start_pad_id"], "end_pad_id": c["end_pad_id"],
              "attach_to": c["target"]} for c in connections]
    routes = [{"success": True, "status": "found", "net": c.get("net"), **edge, "paths": c["paths"],
               "via_count": c["via_count"], "width_mm": c["width_mm"]}
              for edge, c in zip(edges, connections)]
    return edges, routes


def route_multi_pad(board: Path, graph: dict[str, Any], pad_ids: list[str], *,
                    rules: RoutingRules, layers: list[str], allow_vias: bool, grid_mm: float,
                    max_expansions: int | None, allow_diagonal: bool,
                    deadline_ms: int, timeout_s: float, topology_strategy: str,
                    source_pad_ids: list[str] | None, topology_options: dict[str, Any] | None,
                    copper_mode: str | None, partial_ok: bool,
                    via_type: str = "through") -> dict[str, Any]:
    """One net's tree through the engine, in the multi-pad plan shape."""
    topology = _topology(topology_strategy, source_pad_ids, topology_options)
    result = call("route", {
        "board_graph": graph, "rules": engine_rules(rules, board, graph),
        "nets": engine_nets(board, graph, [pad_ids]), "layers": layers, "allow_vias": allow_vias,
        "via_type": via_type,
        "search": _search(grid_mm, max_expansions, allow_diagonal, deadline_ms),
        "cost": engine_cost(board, graph), "topology": topology, "mode": copper_mode or "incremental", "partial_ok": partial_ok,
    }, timeout_s=timeout_s)
    edges, routes = _routes(result.get("connections") or [])
    plan = {**result, "engine": "routing-engine", "pad_ids": pad_ids, "layers": layers,
            "failure_kind": result.get("failure_kind") or "none",
            "topology": edges, "routed_connections": edges, "routes": routes,
            "context": _context(graph, layers, allow_diagonal,
                                (result.get("metrics") or {}).get("shape"), via_type)}
    gate = _style_gate(result, allow_diagonal)
    if gate:
        plan["routing_style_gate"] = gate
    if not plan.get("unrouted_connections"):
        plan.pop("unrouted_connections", None)
    return plan


def _net_route(net: dict[str, Any]) -> dict[str, Any]:
    """One net of a batch in the negotiated plan's per-net envelope: its pads, the pad pairs
    it joined and each connection's route with its routed and straight lengths."""
    connections = net.get("connections") or []
    edges, routes = _routes(connections)
    for route, connection in zip(routes, connections):
        route["metrics"] = {"length_mm": connection["length_mm"],
                            "straight_line_mm": connection["straight_line_mm"]}
    unrouted = net.get("unrouted_connections") or []
    return {key: net.get(key) for key in ("net", "net_name", "pad_ids", "topology_kind",
                                          "routing_role", "metrics", "design_issues")} | {
        "success": not unrouted, "status": "found" if not unrouted else "not_found",
        "routed_connections": edges, "routes": routes, "unrouted_connections": unrouted}


#: The engine's batch stop reasons in the words the pilot gate reads.
_STOP_REASONS = {"deadline": "time_budget_exhausted"}


def route_negotiated(board: Path, graph: dict[str, Any], net_pad_groups: list[list[str]], *,
                     rules: RoutingRules, layers: list[str], allow_vias: bool, grid_mm: float,
                     max_expansions: int | None, allow_diagonal: bool, deadline_ms: int, timeout_s: float,
                     topology_strategy: str, source_pad_ids: list[str] | None,
                     topology_options: dict[str, Any] | None, copper_mode: str | None,
                     partial_ok: bool, ripup_object_ids: list[str] | None = None,
                     ripup_nets: list[int] | None = None,
                     route_order: list[int] | None = None, neck: bool = True,
                     neck_width_mm: float | None = None,
                     net_neck_widths_mm: dict[str, float] | None = None,
                     pairs: list[dict[str, Any]] | None = None,
                     via_type: str = "through",
                     cost_terms: dict[str, Any] | None = None) -> dict[str, Any]:
    """A batch of nets negotiated in the engine, in the negotiated plan shape.

    ``pairs`` (engine ``route`` pair entries) negotiate with the nets, each as one unit; a pair's
    report sits under ``nets`` with its ``differential_pair`` answer.

    ``metrics`` carries the batch counts the completion gate reads
    (``requested/routed/unrouted_connection_count``) and ``negotiation_stop_reason``
    (``converged``, ``max_rounds``, ``repeated_state`` or ``time_budget_exhausted``);
    ``congestion_hotspots`` lists the long-contested regions when the negotiation did not converge.
    With ``neck`` a pad that cannot be left at the nominal width is left by a neck stub at the
    widest width that fits (at most ``neck_width_mm``, per net ``net_neck_widths_mm``).
    """
    request: dict[str, Any] = {
        "board_graph": graph, "rules": engine_rules(rules, board, graph),
        "nets": engine_nets(board, graph, net_pad_groups), "layers": layers,
        "allow_vias": allow_vias, "via_type": via_type,
        "search": _search(grid_mm, max_expansions, allow_diagonal, deadline_ms),
        "cost": engine_cost(board, graph, cost_terms),
        "topology": _topology(topology_strategy, source_pad_ids, topology_options),
        "mode": copper_mode or "incremental", "partial_ok": partial_ok,
    }
    if ripup_object_ids or ripup_nets:
        request["ripup"] = {"object_ids": ripup_object_ids or [], "nets": ripup_nets or []}
    if route_order:
        request["order"] = route_order
    if pairs:
        request["pairs"] = pairs
    if neck:
        request["escape"] = {"neck": True, "neck_width_mm": neck_width_mm,
                             "net_neck_widths_mm": net_neck_widths_mm or {}}
    result = call("route", request, timeout_s=timeout_s)
    if "nets" not in result:
        # One net is not negotiated: the engine answers with that net's report.
        metrics = result.get("metrics") or {}
        result = {**result, "nets": [{k: v for k, v in result.items() if k != "operations"}],
                  "metrics": {**metrics, "net_count": 1,
                              "requested_connection_count": metrics.get("edge_count", 0),
                              "routed_connection_count": metrics.get("routed_edge_count", 0),
                              "unrouted_connection_count": metrics.get("unrouted_edge_count", 0),
                              "negotiation_rounds": 1, "negotiation_stop_reason": "converged",
                              "ripup_object_count": metrics.get("ripup_object_count", 0)}}
    metrics = dict(result.get("metrics") or {})
    stop = metrics.get("negotiation_stop_reason")
    metrics["negotiation_stop_reason"] = _STOP_REASONS.get(stop, stop)
    nets = result.get("nets") or []
    metrics["copper_mode"] = copper_mode or "incremental"
    metrics["detailed_iterations"] = metrics.get("negotiation_rounds")
    metrics["thermal_spoke_reservation"] = {
        "enabled": True, "reserved_spoke_count": metrics.pop("thermal_spokes_reserved", 0)}
    for key in ("preserved_connection_count", "tree_attach_count", "branch_edge_count"):
        metrics[key] = sum(int((net.get("metrics") or {}).get(key) or 0) for net in nets)
    edges, _ = _routes(result.get("connections") or [])
    plan = {**result, "engine": "routing-engine", "planner": "routing-engine.negotiate",
            "layers": layers, "metrics": metrics,
            "failure_kind": result.get("failure_kind") or "none",
            "routed_connections": edges, "routes": [_net_route(net) for net in nets],
            "context": _context(graph, layers, allow_diagonal, None, via_type)}
    gate = _style_gate(result, allow_diagonal)
    if gate:
        plan["routing_style_gate"] = gate
    if not plan.get("unrouted_connections"):
        plan.pop("unrouted_connections", None)
    return plan


def seal_check(board: Path, graph: dict[str, Any], groups: list[list[dict[str, Any]]], *,
               rules: RoutingRules, mode: str, timeout_s: float) -> list[dict[str, Any]]:
    """The ``groups`` (one net's operations each, in commit order) that would seal another net's
    pad, each with that pad and ``by``; a sealing group is left out of what the later groups are
    checked against.  ``mode`` ``enclosure`` judges as the router's enclosure check (necks
    allowed, as routing defaults); ``pin_access`` also counts copper in another pad's pin-access
    corridor, the way out the router would take from it (copper placed before the signals)."""
    return call("seal_check", {"board_graph": graph, "rules": engine_rules(rules, board, graph),
                               "groups": groups, "mode": mode, "escape": {"neck": True}},
                timeout_s=timeout_s)["sealing"]


def check_copper(board: Path, graph: dict[str, Any], operations: list[dict[str, Any]], *,
                 rules: RoutingRules, removed_object_ids: list[str] | None = None,
                 timeout_s: float) -> dict[str, Any]:
    """The engine's verdict on ``operations`` together (each item against the board minus
    ``removed_object_ids`` and against the others): ``clear`` and the ``findings``."""
    return call("check_copper", {"board_graph": graph, "rules": engine_rules(rules, board, graph),
                                 "operations": operations,
                                 "removed_object_ids": list(removed_object_ids or [])},
                timeout_s=timeout_s)


def required_clearances(board: Path, graph: dict[str, Any], pairs: list[dict[str, Any]], *,
                         rules: RoutingRules, timeout_s: float) -> list[float]:
    """The clearance the rules model requires between each pair of items (``{"a", "b"}``, each
    ``{"net", "layers", "box": [x0, y0, x1, y1]}``), for the Python models that need a number."""
    if not pairs:
        return []
    return call("required_clearances", {"board_graph": graph,
                                        "rules": engine_rules(rules, board, graph), "pairs": pairs},
                timeout_s=timeout_s)["required_mm"]


def pad_item(pad: dict[str, Any], copper_layers: list[str]) -> dict[str, Any]:
    """A pad as a ``required_clearances`` item: its net, copper layers and bounding box."""
    hw, hh = pad_world_half_extents(pad)
    x, y = float(pad["position"]["x_mm"]), float(pad["position"]["y_mm"])
    layers = [layer for layer in pad.get("layers") or [] if layer in copper_layers]
    if any(str(layer) in {"*.Cu", "F&B.Cu"} for layer in pad.get("layers") or []):
        layers = list(copper_layers)
    return {"net": int(pad.get("net") or 0), "layers": layers, "box": [x - hw, y - hh, x + hw, y + hh]}


def route_fanout_stub(board: Path, graph: dict[str, Any], *, rules: RoutingRules, pad_id: str,
                      layer: str, width_mm: float, reach_mm: float, grid_mm: float,
                      sites: list[tuple[float, float]]) -> dict[str, Any]:
    """Search from a pad to the planner's legal via sites, with the ordinary octilinear router."""
    return call("route_fanout_stub", {"board_graph": graph, "rules": engine_rules(rules, board, graph),
                "pad_id": pad_id, "layer": layer, "width_mm": width_mm, "reach_mm": reach_mm,
                "grid_mm": grid_mm, "sites": sites, "deadline_ms": 1500}, timeout_s=routing_timeout_s())


def judge_candidates(board: Path, graph: dict[str, Any], candidates: list[list[dict[str, Any]]], *,
                     rules: RoutingRules, extra_copper: list[dict[str, Any]] | None = None,
                     timeout_s: float) -> list[dict[str, Any] | None]:
    """Each candidate (copper operations) judged on its own against the board plus
    ``extra_copper``: ``None`` when legal, else the first rule it breaks.  One request per pass:
    the Python planners never compute a clearance themselves."""
    if not candidates:
        return []
    return call("judge_candidates", {"board_graph": graph, "rules": engine_rules(rules, board, graph),
                                     "candidates": candidates,
                                     "extra_copper": list(extra_copper or [])},
                timeout_s=timeout_s)["verdicts"]


def local_channels(board: Path, graph: dict[str, Any], pads: list[str], layers: list[str],
                   rules: RoutingRules, margin_mm: float, pitch_mm: float, deadline_ms: int,
                   removed_ids: list[str], removed_nets: list[int], *,
                   use_connected_copper: bool = False) -> dict[str, Any]:
    """Sample layer-specific soft channels with the same rule block used by detailed routing."""
    return call("local_channels", {"board_graph": graph, "rules": engine_rules(rules, board, graph),
                "start_pad_id": pads[0], "end_pad_id": pads[1], "layers": layers,
                "use_connected_copper": use_connected_copper,
                "margin_mm": margin_mm, "pitch_mm": pitch_mm, "deadline_ms": deadline_ms,
                "ripup": {"object_ids": removed_ids, "nets": removed_nets}}, timeout_s=routing_timeout_s())


def explain_obstacle(board: Path, graph: dict[str, Any], object_id: str, *, rules: RoutingRules,
                     net: int, layers: list[str] | None, width_mm: float | None,
                     timeout_s: float) -> dict[str, Any]:
    """The keep-out regions ``object_id`` casts for a track of net ``net`` (``width_mm``, else
    the net's width), one row per item it owns, layer and rule, under the rules
    ``check_copper`` applies."""
    request: dict[str, Any] = {"board_graph": graph, "rules": engine_rules(rules, board, graph),
                               "object_id": object_id, "net": net}
    if layers:
        request["layers"] = layers
    if width_mm is not None:
        request["width_mm"] = width_mm
    return call("explain_obstacle", request, timeout_s=timeout_s)


def explain_connection(board: Path, graph: dict[str, Any], start_pad_id: str, end_pad_id: str, *,
                       rules: RoutingRules, width_mm: float | None, margin_mm: float,
                       max_objects: int, timeout_s: float) -> dict[str, Any]:
    """The corridor between two pads: the keep-outs in it and whether a straight track of the
    net fits (``width_mm``, else the net's width)."""
    request: dict[str, Any] = {"board_graph": graph, "rules": engine_rules(rules, board, graph),
                               "start_pad_id": start_pad_id, "end_pad_id": end_pad_id,
                               "margin_mm": margin_mm, "max_objects": max_objects}
    if width_mm is not None:
        request["width_mm"] = width_mm
    return call("explain_connection", request, timeout_s=timeout_s)


def route_pair(board: Path, graph: dict[str, Any], net_pad_groups: list[list[str]], *,
               rules: RoutingRules, layers: list[str], allow_vias: bool, grid_mm: float,
               max_expansions: int | None, deadline_ms: int, timeout_s: float, pitch_mm: float,
               skew_limit_mm: float, escape_radius_mm: float,
               neck_width_mm: float | None,
               length_target_mm: tuple[float, float] | None = None,
               length_bump_height_mm: float | None = None,
               length_headroom_mm: float = 0.0) -> dict[str, Any]:
    """One differential pair through the engine (``[[positive pads], [negative pads]]``).

    With ``length_target_mm`` (``[lo, hi]``, the lanes' mean) the body is lengthened with coupled
    bumps no taller than ``length_bump_height_mm``, each keeping ``length_headroom_mm`` clear past
    it; ``length_tuning`` reports the result.

    The answer is the pair-router candidate shape ``plan_special_routes`` checks: ``routes``
    (positive, negative) with ``length_mm`` / ``via_count``, ``spacing``, ``skew_mm`` and
    ``skew_sources``, ``inversion`` and ``operations``.
    """
    request: dict[str, Any] = {
        "board_graph": graph, "rules": engine_rules(rules, board, graph),
        "net_pad_groups": net_pad_groups, "layers": layers, "allow_vias": allow_vias,
        "search": {"grid_mm": grid_mm, "deadline_ms": deadline_ms,
                   **({"max_expansions": max_expansions} if max_expansions is not None else {})},
        "cost": engine_cost(board, graph), "pitch_mm": pitch_mm, "skew_limit_mm": skew_limit_mm,
        "escape_radius_mm": escape_radius_mm,
    }
    if neck_width_mm:
        request["neck_width_mm"] = neck_width_mm
    if length_target_mm is not None:
        request["length_target_mm"] = list(length_target_mm)
        request["length_bump_height_mm"] = length_bump_height_mm
        request["length_headroom_mm"] = length_headroom_mm
    result = call("route_pair", request, timeout_s=timeout_s)
    context = {**(result.get("context") or {}), "board_hash": (graph.get("source") or {}).get("sha256")}
    return {**result, "engine": "routing-engine", "layers": layers, "context": context}


def plan_global_routes(graph: dict[str, Any], net_pad_groups: list[list[str]], *,
                       rules: dict[str, Any], layers: list[str] | None, allow_vias: bool,
                       coarse_grid_mm: float, max_iterations: int, timeout_s: float,
                       capacity: int | None = None, via_cost: int = 4, present_penalty: int = 4,
                       history_penalty: int = 2, resource_feedback: dict[str, int] | None = None,
                       max_expansions_per_connection: int = 100_000,
                       deadline_ms: int | None = None,
                       trunks: dict[int, set[str]] | None = None) -> dict[str, Any]:
    """The engine's coarse planner (``coarse``) over ``graph`` under the complete rule block
    ``rules`` (:func:`engine_rules`): per-net corridors, ``layout_feedback`` and the overflowing
    resources (``overflow_resource_feedback``, fed back as ``resource_feedback``).  With
    ``trunks`` a declared signal path's branch is one connection onto its trunk."""
    request: dict[str, Any] = {
        "board_graph": graph, "rules": rules, "nets": net_entries(graph, net_pad_groups, trunks or {}),
        "allow_vias": allow_vias, "coarse_grid_mm": coarse_grid_mm,
        "max_iterations": max_iterations, "via_cost": via_cost,
        "present_penalty": present_penalty, "history_penalty": history_penalty,
        "max_expansions_per_connection": max_expansions_per_connection,
    }
    for key, value in (("layers", layers), ("capacity", capacity),
                       ("resource_feedback", resource_feedback), ("deadline_ms", deadline_ms)):
        if value is not None:
            request[key] = value
    return call("plan_global_routes", request, timeout_s=timeout_s)
