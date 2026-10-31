#!/usr/bin/env python3
"""Inspect and manage resumable schematic revision workspaces."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    parse_sexpr, children, sha256_ref as sha256_bytes, file_sha256 as sha256_file,
    read_json_object as load, write_json_atomic as write_json, is_within as under,
)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def first(node: list, name: str, default: str = "") -> str:
    items = children(node, name)
    return str(items[0][1]) if items and len(items[0]) > 1 else default


def topology_from_netlist(path: Path) -> dict:
    roots = parse_sexpr(path.read_text(encoding="utf-8", errors="strict"))
    export = next((x for x in roots if isinstance(x, list) and x and x[0] == "export"), None)
    if export is None:
        raise ValueError("netlist does not contain an export root")
    components: list[dict] = []
    comps_nodes = children(export, "components")
    if comps_nodes:
        for comp in children(comps_nodes[0], "comp"):
            source = children(comp, "libsource")
            components.append({
                "ref": first(comp, "ref"),
                "value": first(comp, "value"),
                "footprint": first(comp, "footprint"),
                "lib": first(source[0], "lib") if source else "",
                "part": first(source[0], "part") if source else "",
            })
    nets: list[dict] = []
    nets_nodes = children(export, "nets")
    if nets_nodes:
        for net in children(nets_nodes[0], "net"):
            pins = sorted(
                {f"{first(n, 'ref')}:{first(n, 'pin')}" for n in children(net, "node")}
            )
            nets.append({"name": first(net, "name"), "pins": pins})
    normalized = {
        "schema_version": "schematic_topology.v1",
        "components": sorted(components, key=lambda x: x["ref"]),
        "nets": sorted(nets, key=lambda x: (x["name"], x["pins"])),
    }
    if not normalized["components"] or not normalized["nets"]:
        raise ValueError("netlist has no components or nets")
    return normalized


def topology_hash(path: Path) -> tuple[str, dict]:
    value = topology_from_netlist(path)
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return sha256_bytes(canonical), value


def project_context(root: Path) -> tuple[dict, dict | None, Path | None]:
    state_path = root / ".kicad-auto" / "state.json"
    state = load(state_path) if state_path.exists() else {"schema_version": "kicad_auto_state.v1"}
    active = state.get("active_generation")
    handoff_path = None
    handoff = None
    if isinstance(active, dict) and active.get("handoff_path"):
        handoff_path = (root / active["handoff_path"]).resolve()
        if not under(handoff_path, root) or not handoff_path.is_file():
            raise ValueError("active generation handoff path is invalid")
        handoff = load(handoff_path)
    return state, handoff, handoff_path


def workspace_paths(root: Path) -> list[Path]:
    return sorted((root / ".kicad-auto" / "workspaces").glob("revision-*/resume.json"))


def resolve_workspace(root: Path, value: str | None) -> Path:
    paths = workspace_paths(root)
    if value:
        path = Path(value)
        if not path.is_absolute():
            candidate = root / ".kicad-auto" / "workspaces" / value / "resume.json"
            path = candidate if candidate.exists() else root / value
        path = path.resolve()
        if path.is_dir():
            path = path / "resume.json"
        if not under(path, root) or not path.is_file():
            raise ValueError("workspace is missing or outside project root")
        return path
    active = [p for p in paths if load(p).get("status") in {"in_progress", "verified", "blocked"}]
    if len(active) != 1:
        raise ValueError(f"expected exactly one active workspace, found {len(active)}")
    return active[0]


def inspect_cmd(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    state, handoff, handoff_path = project_context(root)
    schematic = None
    if handoff:
        schematic = (root / handoff["project"]["schematic_path"]).resolve()
    workspaces = [(p, load(p)) for p in workspace_paths(root)]
    active_ws = [d for _, d in workspaces if d.get("status") in {"in_progress", "verified", "blocked"}]
    staging = sorted((root / ".kicad-auto" / "staging").glob("gen-*"))
    current_hash = sha256_file(schematic) if schematic and schematic.is_file() else None
    base_hash = handoff.get("project", {}).get("schematic_sha256") if handoff else None
    topology = topology_hash(Path(args.netlist).resolve())[0] if args.netlist else None
    if len(active_ws) > 1 or (staging and not active_ws):
        recommendation, safe = "ambiguous", False
    elif active_ws:
        recommendation = "resume"
        safe = active_ws[0].get("status") != "blocked"
    elif handoff and current_hash == base_hash:
        recommendation, safe = "revise", True
    elif handoff:
        recommendation, safe = "external_changes_detected", False
    else:
        recommendation, safe = "new", True
    result = {
        "schema_version": "resume_inspect.v1",
        "recommended_mode": recommendation,
        "safe_to_continue": safe,
        "active_generation_id": state.get("active_generation", {}).get("generation_id"),
        "handoff_path": str(handoff_path) if handoff_path else None,
        "schematic_path": str(schematic) if schematic else None,
        "schematic_fresh": bool(current_hash and base_hash and current_hash == base_hash),
        "current_schematic_sha256": current_hash,
        "base_schematic_sha256": base_hash,
        "current_topology_sha256": topology,
        "active_workspaces": active_ws,
        "unfinished_staging": [str(p) for p in staging],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if safe else 2


def start_cmd(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    state, handoff, _ = project_context(root)
    if args.mode in {"resume", "revise"} and not handoff:
        raise ValueError(f"{args.mode} requires an active generation")
    active = [p for p in workspace_paths(root) if load(p).get("status") in {"in_progress", "verified", "blocked"}]
    if active:
        raise ValueError("an active revision workspace already exists")
    schematic = (root / handoff["project"]["schematic_path"]).resolve() if handoff else Path(args.schematic).resolve()
    if not under(schematic, root) or not schematic.is_file():
        raise ValueError("schematic is missing or outside project root")
    topo, _ = topology_hash(Path(args.netlist).resolve())
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    workspace_id = f"revision-{stamp}-{uuid.uuid4().hex[:6]}"
    data = {
        "schema_version": "revision_workspace.v1",
        "workspace_id": workspace_id,
        "mode": args.mode,
        "objective": args.objective,
        "status": "in_progress",
        "project_root": "../../..",
        "schematic_path": str(schematic.relative_to(root)),
        "base_generation_id": state.get("active_generation", {}).get("generation_id"),
        "input_schematic_sha256": sha256_file(schematic),
        "expected_topology_sha256": topo,
        "created_at": now(),
        "updated_at": now(),
        "last_completed_step": "workspace_started",
        "pending_steps": ["edit", "topology_verify", "round_trip", "publish", "sch_review"],
        "checkpoints": [],
        "closed_generation_id": None,
        "closed_review_id": None,
    }
    path = root / ".kicad-auto" / "workspaces" / workspace_id / "resume.json"
    write_json(path, data)
    print(path)
    return 0


def verify_cmd(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    path = resolve_workspace(root, args.workspace)
    data = load(path)
    current, _ = topology_hash(Path(args.netlist).resolve())
    match = current == data["expected_topology_sha256"]
    data["status"] = "verified" if match else "blocked"
    data["updated_at"] = now()
    data["last_completed_step"] = "topology_verified" if match else "topology_mismatch"
    data["checkpoints"].append({"step": data["last_completed_step"], "at": now(), "topology_sha256": current})
    write_json(path, data)
    print(json.dumps({"workspace_id": data["workspace_id"], "topology_match": match, "expected": data["expected_topology_sha256"], "current": current}, indent=2))
    return 0 if match else 2


def checkpoint_cmd(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    path = resolve_workspace(root, args.workspace)
    data = load(path)
    schematic = root / data["schematic_path"]
    item = {"step": args.step, "at": now(), "schematic_sha256": sha256_file(schematic)}
    if args.netlist:
        item["topology_sha256"] = topology_hash(Path(args.netlist).resolve())[0]
    data["checkpoints"].append(item)
    data["last_completed_step"] = args.step
    data["updated_at"] = now()
    write_json(path, data)
    print(path)
    return 0


def close_cmd(args: argparse.Namespace) -> int:
    root = Path(args.project_root).expanduser().resolve()
    path = resolve_workspace(root, args.workspace)
    data = load(path)
    if data.get("status") != "verified":
        raise ValueError("workspace must be topology-verified before close")
    state, _, _ = project_context(root)
    if state.get("active_generation", {}).get("generation_id") != args.generation_id:
        raise ValueError("closed generation is not the active published generation")
    data.update({"status": "closed", "updated_at": now(), "last_completed_step": "closed", "pending_steps": [], "closed_generation_id": args.generation_id, "closed_review_id": args.review_id})
    write_json(path, data)
    print(path)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("inspect"); p.add_argument("--project-root", required=True); p.add_argument("--netlist"); p.set_defaults(func=inspect_cmd)
    p = sub.add_parser("start"); p.add_argument("--project-root", required=True); p.add_argument("--mode", choices=("resume", "revise", "regenerate"), required=True); p.add_argument("--objective", required=True); p.add_argument("--netlist", required=True); p.add_argument("--schematic"); p.set_defaults(func=start_cmd)
    p = sub.add_parser("verify"); p.add_argument("--project-root", required=True); p.add_argument("--workspace"); p.add_argument("--netlist", required=True); p.set_defaults(func=verify_cmd)
    p = sub.add_parser("checkpoint"); p.add_argument("--project-root", required=True); p.add_argument("--workspace"); p.add_argument("--step", required=True); p.add_argument("--netlist"); p.set_defaults(func=checkpoint_cmd)
    p = sub.add_parser("close"); p.add_argument("--project-root", required=True); p.add_argument("--workspace"); p.add_argument("--generation-id", required=True); p.add_argument("--review-id", required=True); p.set_defaults(func=close_cmd)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
