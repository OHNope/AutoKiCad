"""Measure a ColdFire candidate under the pinned board's rules and placement."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from kicad_auto_mcp.core.cli import run_pcb_drc
from kicad_auto_mcp.core.drc_normalization import is_blocking_violation, normalize_unconnected_items
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_design_rules import design_rules_fingerprint
from kicad_auto_mcp.pcb.pcb_route_guides import routing_pad_layout
from kicad_auto_mcp.pcb.pcb_routing_review import board_style_gate


def off_angle(track: dict) -> bool:
    # Compare integer nanometres at the KiCad file's native coordinate precision.
    dx, dy = (abs(round(track["end"][a] * 1e6) - round(track["start"][a] * 1e6))
              for a in ("x_mm", "y_mm"))
    return bool(dx and dy and dx != dy)


def copper_metrics(graph: dict, *, check_junctions: bool) -> dict:
    objects = graph["objects"]
    tracks, arcs = objects["tracks"], objects["arcs"]
    metrics = {
        "segments": len(tracks), "arcs": len(arcs), "vias": len(objects["vias"]),
        "off_angle_segments": sum(map(off_angle, tracks)),
        "layers_used_by_tracks_and_arcs": dict(Counter(t["layer"] for t in tracks + arcs)),
    }
    if check_junctions:
        metrics["routing_style_gate"] = board_style_gate(graph)
    return metrics


def score(inputs: Path, board: Path, *, check_junctions: bool = False) -> dict:
    card = json.loads(Path(__file__).with_name("coldfire_weave.json").read_text())
    for name, expected in card["input_sha256"].items():
        if hashlib.sha256((inputs / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"wrong ColdFire benchmark input: {name}")
    source = inputs / "coldfire.kicad_pcb"
    if design_rules_fingerprint(source) != design_rules_fingerprint(board):
        raise ValueError("candidate rules differ from the pinned input")
    graph = read_pcb_graph(board)
    if routing_pad_layout(read_pcb_graph(source)["objects"]) != routing_pad_layout(graph["objects"]):
        raise ValueError("candidate changed ColdFire pad identities, nets or placement")
    report = run_pcb_drc(board, refill_zones=True)["report"]
    opens = normalize_unconnected_items(report["unconnected_items"])
    by_net = Counter(o.get("netname") or "<unknown>" for o in opens)
    violations = report["violations"]
    return {
        "board_sha256": hashlib.sha256(board.read_bytes()).hexdigest(),
        "kicad_version": report["kicad_version"],
        "unconnected": len(opens), "opens_by_net": dict(sorted(by_net.items())),
        "opens_outside_gnd_and_3v3": len(opens) - by_net["GND"] - by_net["+3.3V"] - by_net["<unknown>"],
        "blocking_violations": sum(is_blocking_violation(v) for v in violations),
        "violations_by_type": dict(Counter(v["type"] for v in violations)),
        **copper_metrics(graph, check_junctions=check_junctions),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="directory containing the pinned DSN, board and project")
    parser.add_argument("board", type=Path, help="routed PCB beside its project and custom rules")
    parser.add_argument("--check-junctions", action="store_true",
                        help="include the routing-review angle gate and the copper objects at each failing corner")
    args = parser.parse_args()
    print(json.dumps(score(args.inputs.resolve(), args.board.resolve(),
                           check_junctions=args.check_junctions), indent=2, ensure_ascii=False))
