#!/usr/bin/env python3
"""Build net-inventory.json and placement-summary.json for a routing-test template.

Usage: build_inventory.py <template_dir>

Reads inputs/placed-pcb-graph.json (pcb_graph.v1) + inputs/pad-distance-report.json and writes
the two derived routing inputs. The semantic handoff directory and hash are taken from
inputs/semantic-handoff-closure.json; a stale or missing closure fails closed.

This is the generic version of the script used to build routing-test-c06r-controlboard.
"""
import hashlib, json, sys, collections, os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import is_rail_net_name  # noqa: E402

DST = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()

graph = json.load(open(f"{DST}/inputs/placed-pcb-graph.json"))
pad_dist = json.load(open(f"{DST}/inputs/pad-distance-report.json"))

fps = graph["objects"]["footprints"]
pads = graph["objects"]["pads"]
nets = {n["code"]: n for n in graph["objects"]["nets"]}
board_sha = graph["source"]["sha256"]

# Resolve one exact semantic handoff from the build-routing-test closure receipt.  Picking the
# first directory would let a stale analysis win after a rebuild and silently lose decoupling or
# power-tree semantics.
closure_path = f"{DST}/inputs/semantic-handoff-closure.json"
if not os.path.isfile(closure_path):
    sys.exit("missing inputs/semantic-handoff-closure.json; run build_semantic.py after sch-semantic-analysis")
with open(closure_path) as stream:
    closure = json.load(stream)
sem_dir = closure.get("analysis_id")
if not isinstance(sem_dir, str) or not sem_dir:
    sys.exit("semantic-handoff-closure.json has no analysis_id")
sems = f"{DST}/.kicad-auto/design-data/semantics"
handoff_path = f"{sems}/{sem_dir}/handoff.json"
if not os.path.isfile(handoff_path):
    sys.exit(f"semantic handoff for analysis_id {sem_dir!r} is missing")
with open(handoff_path, "rb") as stream:
    handoff_hash = "sha256:" + hashlib.sha256(stream.read()).hexdigest()
if closure.get("semantic_handoff_sha256") != handoff_hash:
    sys.exit("semantic handoff hash differs from inputs/semantic-handoff-closure.json")

net_pads = collections.defaultdict(list)
for p in pads:
    net_pads[p["net"]].append(p)

def net_role(name, code):
    return "plane_candidate" if is_rail_net_name(name) else "signal"

def distinct_fps(pads_of_net):
    return sorted({p["reference"] for p in pads_of_net})

pad_dist_by_net = {}
for bn in pad_dist.get("by_net", []):
    pad_dist_by_net[bn["net_name"]] = bn

nets_list = []
routable = 0
single = 0
for code in sorted(net_pads.keys()):
    name = nets[code]["name"] if code in nets else ""
    ps = net_pads[code]
    dfps = distinct_fps(ps)
    is_no_net = code in (-1, 0) or name == ""
    if len(dfps) >= 2 and not is_no_net:
        routable += 1
    elif len(ps) == 1:
        single += 1
    role = "mechanical_no_net" if is_no_net else net_role(name, code)
    nets_list.append({
        "code": code,
        "name": name,
        "object_id": f"net:{code}",
        "pad_count": len(ps),
        "distinct_footprints": dfps,
        "role": role,
        "pad_distance": pad_dist_by_net.get(name),
        "pads": [{
            "pad_id": p["object_id"],
            "pad": p["number"],
            "reference": p["reference"],
            "position_mm": [round(p["position"]["x_mm"], 6), round(p["position"]["y_mm"], 6)],
            "size_mm": [round(p["size"]["x_mm"], 6), round(p["size"]["y_mm"], 6)],
            "pad_type": p["pad_type"],
            "shape": p["shape"],
            "layers": p["layers"],
            "drill": (round(p["drill"]["x_mm"], 6) if p.get("drill") and p["drill"].get("x_mm") else None),
            "footprint_id": p["footprint_id"],
        } for p in sorted(ps, key=lambda q: (q["reference"], q["number"]))]
    })

nets_list.sort(key=lambda n: n["code"])
net_inventory = {
    "schema_version": "routing_template_net_inventory.v1",
    "derived_from": {
        "board_sha256": board_sha,
        "pcb_graph": "inputs/placed-pcb-graph.json",
        "pad_distance_report": "inputs/pad-distance-report.json",
        "semantic_handoff": (f".kicad-auto/design-data/semantics/{sem_dir}/handoff.json" if sem_dir else None)
    },
    "counts": {
        "nets_total": len(nets_list),
        "pads_total": len(pads),
        "routable_nets": routable,
        "unconnected_single_pad_nets": single,
        "collapsed_pads": pad_dist["pad_bridging"]["collapsed_pad_count"],
        "owed_bridge_groups": pad_dist["pad_bridging"]["bridged_group_count"],
    },
    "pad_distance_summary": pad_dist["summary"],
    "role_basis": "plane_candidate for power rail net names; signal for every other net with >=2 distinct footprints; differential-pair candidates are signal-tier (no sourced profile)",
    "nets": nets_list,
}
with open(f"{DST}/inputs/net-inventory.json", "w") as f:
    json.dump(net_inventory, f, ensure_ascii=False, indent=1)

fp_rows = []
for fp in sorted(fps, key=lambda x: x["reference"]):
    bb = fp["bbox"]
    bb_mm = None
    if bb:
        bb_mm = {
            "min_x_mm": round(bb["min_x_mm"], 6), "min_y_mm": round(bb["min_y_mm"], 6),
            "max_x_mm": round(bb["max_x_mm"], 6), "max_y_mm": round(bb["max_y_mm"], 6),
        }
    fp_rows.append({
        "reference": fp["reference"],
        "library_id": fp["library_id"],
        "value": fp.get("value", ""),
        "position_mm": [round(fp["position"]["x_mm"], 6), round(fp["position"]["y_mm"], 6)],
        "rotation_deg": fp["rotation_deg"],
        "layer": fp["layer"],
        "locked": fp["locked"],
        "bbox_mm": bb_mm,
        "pad_count": len([p for p in pads if p["footprint_id"] == fp["object_id"]]),
    })
placement_summary = {
    "schema_version": "routing_template_placement_summary.v1",
    "derived_from": {"board_sha256": board_sha, "pcb_graph": "inputs/placed-pcb-graph.json"},
    "footprint_count": len(fp_rows),
    "pad_count": len(pads),
    "placement_origin": "source design placement; poses not touched (copper stripped only)",
    "footprints": fp_rows,
}
with open(f"{DST}/inputs/placement-summary.json", "w") as f:
    json.dump(placement_summary, f, ensure_ascii=False, indent=1)

print(f"net-inventory: {len(nets_list)} nets, {routable} routable, {single} single-pad; "
      f"placement-summary: {len(fp_rows)} footprints")
