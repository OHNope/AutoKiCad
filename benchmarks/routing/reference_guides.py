"""Generate the guided arm of a routing experiment from the same placed board."""
import argparse
import json
from pathlib import Path

from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_route_guides import corridors_from_reference
from kicad_auto_mcp.pcb.pcb_routing_policy import group_net_codes, resolve_groups


def guided_proposal(board: Path, reference: Path, proposal: dict, half_width_mm: float) -> dict:
    target = read_pcb_graph(board)
    objects = read_pcb_graph(reference)["objects"]
    groups = resolve_groups(board, proposal.get("net_pad_groups"), proposal.get("nets"))
    codes = set(group_net_codes(target, groups))
    nets = {n["name"] for n in target["objects"]["nets"] if n["code"] in codes}
    corridors = corridors_from_reference(target["objects"], objects, nets, proposal.get("selected_layers"),
                                         half_width_mm)
    search = proposal.get("search") or {}
    guides = search.get("guides") or {}
    corridors = [*guides.get("corridors", []), *corridors]
    return {**proposal, "search": {**search, "guides": {**guides, "corridors": corridors}}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("proposal", type=Path, help="control arm's negotiated planner arguments")
    parser.add_argument("--half-width-mm", type=float, required=True)
    args = parser.parse_args()
    print(json.dumps(guided_proposal(args.board, args.reference, json.loads(args.proposal.read_text()),
                                    args.half_width_mm), indent=2))
