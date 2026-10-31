from __future__ import annotations

import json
from pathlib import Path

from kicad_auto_mcp.pcb import pcb_escape_guard


def test_coarse_deficits_never_send_the_planner_corridor_cache_to_the_engine(
        tmp_path: Path, monkeypatch) -> None:
    # 2026-10-31 runs: plan_pcb_pad_distance_refinement always failed with "keys must be str ...
    # not tuple": the baseline graph's routing_corridors carry a pose-keyed shape cache.
    sent = {}

    def engine(graph, groups, **_):
        sent["request"] = json.dumps({"board_graph": graph, "net_pad_groups": groups})
        return {}

    monkeypatch.setattr(pcb_escape_guard, "plan_global_routes_engine", engine)
    monkeypatch.setattr(pcb_escape_guard, "resolve_routing_rules", lambda *a, **k: {})
    monkeypatch.setattr(pcb_escape_guard, "engine_rules", lambda *a: {})
    graph = {"objects": {"pads": [{"object_id": "pad:a", "net": 1},
                                  {"object_id": "pad:b", "net": 1}]},
             "routing_corridors": [{"placed_cache": {((1.0, 2.0, 0.0),): []}}]}
    assert pcb_escape_guard._coarse_deficits(tmp_path / "b.kicad_pcb", graph, 0.2, {1}) == {}
    assert "routing_corridors" not in json.loads(sent["request"])["board_graph"]
