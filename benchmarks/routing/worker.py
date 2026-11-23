"""Benchmark steps for one case, run inside a kicad-auto checkout's environment.

    worker.py plan    CASE_DIR OUT_JSON   # the revision under test: call the planning tool
    worker.py measure CASE_DIR PLAN_JSON OUT_JSON   # the fixed ruler: apply, DRC, evaluate
    worker.py serve   # one JSON request per stdin line ({"argv": [...]}), one reply line each

``serve`` keeps one process (and one import of the tool registry) across many cases.
``bench.py`` sets ``PYTHONPATH`` to the checkout's ``kicad-auto-mcp/src`` (and, for a checkout
before R8, ``KICAD_AUTO_ROUTER_SIDECAR`` to its sidecar).  Every repo call goes through
``kicad_auto_mcp.tool_cli.run_call`` -- the same dispatch path as ``kicad-auto-mcp call`` -- so
only the public tool surface is exercised and a reimplemented router is measured unchanged.
DRC is ``kicad-cli pcb drc`` on a scratch copy; the corpus files are never written.
``interference_parallel_mm`` reads the board and the routing roles directly
(``pcb_routing_roles``): the run of new track alongside existing track of an interfering role.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.tool_cli import run_call

SIDE_FILES = (".kicad_pro", ".kicad_dru")


def _call(tool: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    _, envelope = run_call(tool, arguments)
    if envelope.get("is_error"):
        return False, envelope.get("error")
    result = envelope.get("result")
    if isinstance(result, dict) and result.get("success") is False and "error" in result \
            and "operations" not in result:
        return False, result
    return True, result


def _by_net_name(board: Path, operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``operations`` with each net code turned into the net's name on ``board`` (the board the
    plan was solved on).  The measuring workspace's copy is re-saved by KiCad, whose net order is
    its own, so a code would name another net there."""
    names = {int(row["code"]): str(row["name"]) for row in read_pcb_graph(board)["objects"]["nets"]}
    out = []
    for operation in operations:
        arguments = operation.get("arguments")
        net = arguments.get("net") if isinstance(arguments, dict) else None
        if isinstance(net, int) and not isinstance(net, bool):
            arguments = {**{k: v for k, v in arguments.items() if k != "net"}, "net_name": names[net]}
            operation = {**operation, "arguments": arguments}
        out.append(operation)
    return out


def _copy_case(case_dir: Path, case: dict[str, Any], into: Path) -> Path:
    board = into / case["board"]
    shutil.copyfile(case_dir / case["board"], board)
    for path in case_dir.iterdir():
        if path.suffix in SIDE_FILES or path.name == "fp-lib-table":
            shutil.copyfile(path, into / path.name)
    return board


def _error_text(error: Any) -> str:
    if isinstance(error, dict):
        for key in ("message", "error", "failure_reason", "reason"):
            if isinstance(error.get(key), str):
                return error[key][:400]
    return str(error)[:400]


# --- plan ----------------------------------------------------------------------------------------


def _parameters(tool: str) -> set[str]:
    """The top-level arguments ``tool`` takes: dispatch refuses any other (since e301fbc)."""
    ok, result = _call("get_tool_input_schema", {"api_id": tool})
    if not ok:
        raise RuntimeError(f"get_tool_input_schema({tool}): {_error_text(result)}")
    return set(result["input_schema"].get("properties") or {})


def _artifact_operations(root: Path, result: dict[str, Any]) -> list[dict[str, Any]]:
    """The operations a plan keeps only in its ``plan_artifact`` (plane fan-out, stitching)."""
    ref = result.get("plan_artifact")
    artifact_id = ref.get("artifact_id") if isinstance(ref, dict) else None
    if not isinstance(artifact_id, str) or not artifact_id.startswith("artifact:"):
        return []
    path = root / artifact_id.removeprefix("artifact:")
    return json.loads(path.read_text(encoding="utf-8")).get("operations") or []


def plan(case_dir: Path, out: Path) -> None:
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="routing-bench-plan-") as tmp:
        board = _copy_case(case_dir, case, Path(tmp))
        arguments = {**case["arguments"], "board_path": str(board),
                     **({"response_profile": "full"} if "response_profile" in _parameters(case["tool"]) else {})}
        if case.get("pilot_groups"):
            # A negotiated solve over more than three nets needs a recorded pilot on the same
            # parameters first; run it the way an agent would, outside the measured time.
            _call(case["tool"], {**arguments, "net_pad_groups": case["pilot_groups"]})
        started = time.perf_counter()
        ok, result = _call(case["tool"], arguments)
        elapsed = time.perf_counter() - started
        if ok and "operations" not in result:
            result = {**result, "operations": _artifact_operations(Path(tmp), result)}
    record: dict[str, Any] = {"elapsed_s": round(elapsed, 3), "tool_error": not ok}
    if not ok:
        record.update(success=False, status="tool_error", failure_reason=_error_text(result),
                      error_code=result.get("error_code") if isinstance(result, dict) else None,
                      operations=[])
    else:
        routing = result.get("routing") if isinstance(result.get("routing"), dict) else {}
        context = routing.get("context") if isinstance(routing.get("context"), dict) else {}
        record.update(
            success=bool(result.get("success")), status=result.get("status"),
            kind=routing.get("kind") or result.get("kind"),
            failure_reason=(result.get("failure_reason") or routing.get("failure_reason")
                            or result.get("reason")
                            or (f"{result['failure_kind']} ({result.get('status')})"
                                if result.get("failure_kind") else None)),
            metrics=result.get("metrics"), routing_metrics=routing.get("metrics"),
            routing_style_gate=context.get("routing_style_gate"),
            constraint_checks=result.get("constraint_checks"),
            operations=result.get("operations") or [])
    out.write_text(json.dumps(record), encoding="utf-8")


# --- measure ---------------------------------------------------------------------------------------


def _drc_project(board: Path, rules: dict[str, Any]) -> None:
    """Write the case's stated rules as a minimal project, for boards that carry none."""
    c = rules["clearance_mm"]
    project = {
        "board": {"design_settings": {"rules": {
            "min_clearance": 0.0, "min_copper_edge_clearance": c, "min_track_width": 0.05,
            "min_via_diameter": 0.2, "min_via_annular_width": 0.05,
            "min_through_hole_diameter": 0.1, "min_hole_clearance": c, "min_hole_to_hole": 0.2,
            "min_microvia_diameter": 0.1, "min_microvia_drill": 0.1}}},
        "net_settings": {"classes": [{
            "name": "Default", "clearance": c, "track_width": rules["track_width_mm"],
            "via_diameter": 0.6, "via_drill": 0.3, "diff_pair_gap": rules["diff_pair_gap_mm"],
            "diff_pair_width": rules["track_width_mm"], "diff_pair_via_gap": 0.25,
            "microvia_diameter": 0.3, "microvia_drill": 0.1, "priority": 2147483647}],
            "meta": {"version": 5}, "netclass_patterns": []},
        "meta": {"filename": board.with_suffix(".kicad_pro").name, "version": 3}}
    board.with_suffix(".kicad_pro").write_text(json.dumps(project, indent=1), encoding="utf-8")


def _drc(board: Path, refill: bool) -> dict[str, Any]:
    report = board.with_name(board.stem + ".drc.json")
    command = ["kicad-cli", "pcb", "drc", "--format", "json", "--severity-all",
               *(["--refill-zones"] if refill else []), "-o", str(report), str(board)]
    subprocess.run(command, capture_output=True, text=True, timeout=600, check=False)
    return json.loads(report.read_text(encoding="utf-8"))


def _item_key(item: dict[str, Any]) -> tuple:
    pos = item.get("pos") or {}
    return (item.get("description", ""), round(float(pos.get("x", 0)), 2), round(float(pos.get("y", 0)), 2))


def _violation_key(violation: dict[str, Any]) -> tuple:
    return (violation.get("type"), tuple(sorted(_item_key(i) for i in violation.get("items", []))))


def _errors(report: dict[str, Any]) -> Counter:
    return Counter(_violation_key(v) for v in report.get("violations", [])
                   if v.get("severity") == "error")


def _unconnected_on(report: dict[str, Any], nets: list[str]) -> int:
    tags = [f"[{net}]" for net in nets]
    return sum(1 for v in report.get("unconnected_items", [])
               if any(tag in item.get("description", "") for item in v.get("items", []) for tag in tags))


def _pair_metrics(board: Path, case: dict[str, Any]) -> dict[str, Any]:
    if not case.get("pairs"):
        return {}
    ok, result = _call("evaluate_pcb_differential_pairs", {
        "board_path": str(board), "declared_pairs": case["pairs"],
        "response_profile": "full", "artifact_backed": False})
    if not ok:
        return {"pair_eval_error": _error_text(result)}
    declared = {tuple(p["nets"]) for p in case["pairs"]}
    rows = []
    for pair in result.get("pairs") or []:
        nets = pair.get("nets") or {}
        names = ((nets.get("positive") or {}).get("net_name"), (nets.get("negative") or {}).get("net_name"))
        if names not in declared:
            continue  # another pair on a real board (found by naming) is not this case's result
        geometry = pair.get("geometry") or {}
        routed = geometry.get("routed") or {}
        lengths = [routed.get("positive_length_mm") or 0.0, routed.get("negative_length_mm") or 0.0]
        mean = sum(lengths) / 2 if any(lengths) else 0.0
        rows.append({"pair_id": pair.get("pair_id"), "status": pair.get("status"),
                     "skew_mm": geometry.get("length_mismatch_mm"),
                     "coupled_ratio": (geometry.get("coupled_length_mm") or 0.0) / mean if mean else None,
                     "longest_uncoupled_mm": geometry.get("longest_uncoupled_span_mm"),
                     "gap_min_mm": (geometry.get("gap_mm") or {}).get("min"),
                     "gap_max_mm": (geometry.get("gap_mm") or {}).get("max")})
    present = [r for r in rows if r["skew_mm"] is not None]
    if not present:
        return {"pairs": rows}
    ratios = [r["coupled_ratio"] for r in present if r["coupled_ratio"] is not None]
    return {"pairs": rows,
            "skew_mm": max(r["skew_mm"] for r in present),
            "coupled_ratio": min(ratios) if ratios else None,
            "longest_uncoupled_mm": max(r["longest_uncoupled_mm"] or 0.0 for r in present)}


def _graph(board: Path) -> dict[str, Any]:
    # The fixed ruler's parser: names the nets to score and locates the requested pads.
    from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph

    return read_pcb_graph(board)


def _manhattan_lower_bound(graph: dict[str, Any], groups: list[list[str]]) -> float | None:
    """Sum over requested groups of the Manhattan minimum spanning tree of their pad centres."""
    where = {}
    for pad in graph["objects"]["pads"]:
        point = (pad["position"]["x_mm"], pad["position"]["y_mm"])
        where[pad["object_id"]] = point
        where[f"{pad.get('reference')}.{pad.get('number')}"] = point
    total = 0.0
    for group in groups:
        points = [where.get(pad) for pad in group]
        if None in points:
            return None
        tree, rest = [points[0]], points[1:]
        while rest:
            cost, best = min((abs(a[0] - b[0]) + abs(a[1] - b[1]), b) for a in tree for b in rest)
            total += cost
            tree.append(best)
            rest.remove(best)
    return round(total, 4)


def _quality_metrics(board: Path, case: dict[str, Any]) -> dict[str, Any]:
    graph = _graph(board)
    names = set(case["nets"])
    codes = sorted({int(n["code"]) for n in graph["objects"]["nets"] if n.get("name") in names})
    ok, result = _call("evaluate_pcb_route_quality", {
        "board_path": str(board), "nets": codes, "include_footprint_wraps": False,
        "response_profile": "full", "artifact_backed": False})
    if not ok:
        return {"quality_eval_error": _error_text(result)}
    metrics = result.get("metrics") or {}
    bends = metrics.get("bends_by_angle") or {}
    length = metrics.get("length_mm")
    lower = _manhattan_lower_bound(graph, case["groups"])
    return {"length_mm": length, "manhattan_lb_mm": lower,
            "length_ratio": round(length / lower, 4) if length and lower else None,
            "via_count": metrics.get("via_count"), "bends_45": bends.get("45"),
            "bends_90": bends.get("90"), "bends_135": bends.get("135"),
            "right_angles": metrics.get("right_angle_count"),
            "non_octilinear": metrics.get("non_octilinear_segment_count")}


def _connectivity(board: Path, groups: list[list[str]]) -> list[list[str]]:
    open_pairs = []
    for group in groups:
        for pad in group[1:]:
            ok, result = _call("check_pcb_target_pad_connectivity", {
                "board_path": str(board), "start_pad_id": group[0], "end_pad_id": pad})
            if not ok or not result.get("connected"):
                open_pairs.append([group[0], pad])
    return open_pairs


#: Aggressor and victim routing roles whose closeness the cost model prices.
_AGGRESSORS = {"power_trunk", "switching"}
_VICTIMS = {"high_speed_pair", "clock", "analog_sensitive"}


def _overlap(a: tuple, b: tuple, c: tuple, d: tuple) -> tuple[float, float] | None:
    """``(overlap length, lateral distance)`` of two parallel segments, else ``None``."""
    ux, uy = b[0] - a[0], b[1] - a[1]
    vx, vy = d[0] - c[0], d[1] - c[1]
    lu, lv = (ux * ux + uy * uy) ** 0.5, (vx * vx + vy * vy) ** 0.5
    if lu == 0 or lv == 0 or abs(ux * vy - uy * vx) / (lu * lv) > 1e-3:
        return None
    ux, uy = ux / lu, uy / lu
    t0, t1 = sorted(((p[0] - a[0]) * ux + (p[1] - a[1]) * uy) for p in (c, d))
    run = min(t1, lu) - max(t0, 0.0)
    return (run, abs((c[0] - a[0]) * uy - (c[1] - a[1]) * ux)) if run > 0 else None


def _interference_parallel(board: Path, operations: list[dict[str, Any]]) -> float:
    """mm of new track running beside existing track of an interfering role: same layer within
    1 mm, or a physically adjacent signal layer with the copper overlapping in projection.
    Measuring runs in the ruler's checkout; planning imports this file under the revision under
    test, which may predate the roles module, hence the local imports."""
    from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
    from kicad_auto_mcp.pcb.pcb_layer_roles import board_layer_roles
    from kicad_auto_mcp.pcb.pcb_routing_roles import resolve_routing_roles

    graph = read_pcb_graph(board)
    roles = resolve_routing_roles(board, graph)["roles"]
    layers = list(graph["board"]["copper_layers"])
    kinds = board_layer_roles(graph)
    xy = lambda p: (p["x_mm"], p["y_mm"]) if isinstance(p, dict) else (p[0], p[1])  # noqa: E731
    existing = [(t["layer"], xy(t["start"]), xy(t["end"]), t["width_mm"], t["net"])
                for t in graph["objects"]["tracks"]]
    total = 0.0
    for op in operations:
        if op.get("op") != "add_track":
            continue
        new = op["arguments"]
        role = roles.get(str(new["net"]), "signal_default")
        for layer, c, d, width, net in existing:
            other = roles.get(str(net), "signal_default")
            if net == new["net"] or not ((role in _AGGRESSORS and other in _VICTIMS)
                                         or (role in _VICTIMS and other in _AGGRESSORS)):
                continue
            hit = _overlap(xy(new["start"]), xy(new["end"]), c, d)
            if hit is None:
                continue
            run, lateral = hit
            if layer == new["layer"] and lateral <= 1.0:
                total += run
            elif layer != new["layer"] and abs(layers.index(layer) - layers.index(new["layer"])) == 1 \
                    and kinds.get(layer) == kinds.get(new["layer"]) == "signal" \
                    and lateral <= (width + new["width_mm"]) / 2:
                total += run
    return round(total, 3)


def measure(case_dir: Path, plan_json: Path, out: Path) -> None:
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    planned = json.loads(plan_json.read_text(encoding="utf-8"))
    record: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="routing-bench-measure-") as tmp:
        board = _copy_case(case_dir, case, Path(tmp))
        if not board.with_suffix(".kicad_pro").is_file() and case.get("drc_rules"):
            _drc_project(board, case["drc_rules"])
        refill = "(zone" in board.read_text(encoding="utf-8")
        cache = case_dir / "drc_before.json"
        if cache.is_file():
            before = json.loads(cache.read_text(encoding="utf-8"))
        else:
            before = _drc(board, refill)
            partial = cache.with_suffix(".tmp")
            partial.write_text(json.dumps(before), encoding="utf-8")
            partial.replace(cache)
        # Plans end with ``{"op": "fill_zones", "arguments": {}}``, which the public patch
        # contract rejects for its empty ``arguments``; replay it as the bare operation.
        operations = [{k: v for k, v in op.items() if not (op.get("op") == "fill_zones"
                                                           and k == "arguments")}
                      for op in planned.get("operations") or []]
        if not (planned.get("success") and operations):
            out.write_text(json.dumps({"applied": False}), encoding="utf-8")
            return
        record["interference_parallel_mm"] = _interference_parallel(board, operations)
        operations = _by_net_name(board, operations)
        # The frozen case board enters a throwaway workspace unchanged; the plan's operations are
        # replayed there as one workspace patch, and the candidate is what gets measured.
        workspace = Path(tmp) / "workspace"
        ok, result = _call("create_pcb_workspace_from_board", {
            "board_path": str(board), "workspace_root": str(workspace), "strip_copper": False})
        if ok:
            # The tool creates the workspace under ``workspace_root`` and names it.
            workspace = Path(result["workspace"])
            manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
            board = workspace / manifest["candidate_board"]["path"]
            ok, result = _call("apply_pcb_workspace_patch", {
                "workspace_path": str(workspace), "operations": operations, "dry_run": False,
                "run_drc": False})
        record["applied"] = bool(ok and result.get("applied"))
        if not record["applied"]:
            record["apply_error"] = _error_text(result)
            out.write_text(json.dumps(record), encoding="utf-8")
            return
        after = _drc(board, refill)
        new_errors = _errors(after) - _errors(before)
        record["drc_new_errors"] = sum(new_errors.values())
        record["drc_new_error_types"] = dict(Counter(key[0] for key in new_errors.elements()))
        record["drc_unconnected_on_nets"] = _unconnected_on(after, case["nets"])
        record["open_connections"] = _connectivity(board, case["groups"])
        record.update(_pair_metrics(board, case))
        record.update(_quality_metrics(board, case))
    out.write_text(json.dumps(record), encoding="utf-8")


def _dispatch(argv: list[str]) -> None:
    if argv[0] == "plan":
        plan(Path(argv[1]), Path(argv[2]))
    elif argv[0] == "measure":
        measure(Path(argv[1]), Path(argv[2]), Path(argv[3]))
    else:
        raise SystemExit(f"unknown mode {argv[0]}")


def serve() -> None:
    replies, sys.stdout = sys.stdout, sys.stderr  # tool output must not corrupt the reply stream
    for line in sys.stdin:
        try:
            _dispatch(json.loads(line)["argv"])
            reply = {"ok": True}
        except Exception as exc:  # noqa: BLE001 -- one case's crash must not end the batch
            reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]}
        replies.write(json.dumps(reply) + "\n")
        replies.flush()


if __name__ == "__main__":
    serve() if sys.argv[1] == "serve" else _dispatch(sys.argv[1:])
