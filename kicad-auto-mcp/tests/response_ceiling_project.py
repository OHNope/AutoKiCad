"""A placed resistor-pair array built from the matching KiCad parity fixture."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from board_fixtures import fixture_uuid
from test_match_group_tuning import GROUP, _path as signal_path
from test_schematic_reflow_contract import _add_symbol, _pins
from kicad_auto_mcp.sch.authoring import create_schematic_file
from generation_workflow_support import _artifact, _begin_workflow
from semantic_fixtures import functional_block
from test_semantic_block_layout import _fixture as local_routing_project
from test_pcb_generation import sch_review, semantic_handoff

from kicad_auto_mcp.app.sch_workflow import REQUIRED_OUTPUT_KINDS, complete_phase
from kicad_auto_mcp.sch.schematic import dumps as dump_schematic
from kicad_auto_mcp.sch.confirmation_projection import confirmation_state_sha256
from kicad_auto_mcp.sch.semantic_presentation import semantic_block_rigid_scope
from kicad_auto_mcp.core.cli import generate_netlist
from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.core.sexpr_lite import child, children, dumps, loads

SEED = Path(__file__).resolve().parents[2] / "skills/pcb-review/tests/fixtures/parity"


def build_project(root: Path) -> dict:
    """Sixteen footprints on sixteen two-pad nets. Leave the first pair open for plan/apply."""
    sch = loads((SEED / "parity.kicad_sch").read_text())
    pcb = loads((SEED / "parity.kicad_pcb").read_text())
    child(pcb, "setup").append(loads('''(stackup
        (layer "F.Cu" (type "copper") (thickness 0.035))
        (layer "dielectric 1" (type "core") (thickness 1.53) (material "FR4") (epsilon_r 4.4))
        (layer "B.Cu" (type "copper") (thickness 0.035)))'''))
    symbol = child(sch, "symbol")
    labels = children(sch, "label")
    footprint = child(pcb, "footprint")
    for node in [symbol, *labels]:
        sch.remove(node)
    pcb.remove(footprint)
    for node in list(children(pcb, "net"))[1:]:
        pcb.remove(node)
    edge = child(pcb, "gr_rect")
    child(edge, "start")[1:] = [0, 0]
    child(edge, "end")[1:] = [90, 30]
    for pair in range(8):
        x = 8 + 10 * pair
        for pin, name in enumerate(("A", "B"), 1):
            code = pair * 2 + pin
            net = f"/{name}{pair}"
            pcb.append(loads(f'(net {code} "{net}")'))
            if pair:
                pad_x = x + (0.825 if pin == 2 else -0.825)
                points = [(pad_x, 8), (pad_x, 18)]
                if pair == 2 and pin == 1:
                    points[1:1] = [(pad_x - 3, 8), (pad_x - 3, 18)]
                for i, ((x1, y1), (x2, y2)) in enumerate(zip(points, points[1:])):
                    pcb.append(loads(f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.25) '
                                     f'(layer "F.Cu") (net {code}) (uuid "{fixture_uuid(f"{net}-{i}")}"))'))
        for side in range(2):
            index = 2 * pair + side
            ref = f"R{index + 1}"
            # Rewrite this instance and its nested pin/property identities together.
            clone = dumps(symbol).replace('"R1"', json.dumps(ref))
            symbol_id = child(symbol, "uuid")[1]
            for node in [symbol, *children(symbol, "pin")]:
                uid = child(node, "uuid")[1]
                clone = clone.replace(uid, fixture_uuid(f"{ref}-{uid}"))
            instance = loads(clone)
            dx, dy = 15.24 * pair, 25.4 * side
            for node in [instance, *children(instance, "property")]:
                at = child(node, "at")
                at[1:3] = [round(at[1] + dx, 3), round(at[2] + dy, 3)]
            sch.append(instance)
            for label in labels:
                copy = loads(dumps(label))
                copy[1] += str(pair)
                at = child(copy, "at")
                at[1:3] = [round(at[1] + dx, 3), round(at[2] + dy, 3)]
                x1, y1 = at[1:3]
                at[2] = round(y1 + (-2.54 if label[1] == "A" else 2.54), 3)
                sch.append(loads(f'(wire (pts (xy {x1} {y1}) (xy {x1} {at[2]})) '
                                 f'(stroke (width 0) (type default)) '
                                 f'(uuid "{fixture_uuid(f"wire-{ref}-{copy[1]}")}"))'))
                child(copy, "uuid")[1] = fixture_uuid(f"{ref}-{copy[1]}")
                sch.append(copy)
            part = loads(dumps(footprint))
            child(part, "at")[1:3] = [x, 8 + side * 10]
            child(part, "path")[1] = "/" + fixture_uuid(f"{ref}-{symbol_id}")
            for node in [part, *children(part, "property"), *children(part, "pad")]:
                uid = child(node, "uuid")
                uid[1] = fixture_uuid(f"{ref}-{uid[1]}")
            for prop in children(part, "property"):
                if prop[1] == "Reference":
                    prop[2] = ref
            for pad in children(part, "pad"):
                net = child(pad, "net")
                net[1] += 2 * pair
                net[2] += str(pair)
            pcb.append(part)
    schematic = root / "parity.kicad_sch"
    board = root / "parity.kicad_pcb"
    schematic.write_text(dump_schematic(sch))
    board.write_text(dumps(pcb))
    board.with_suffix(".kicad_pro").write_text(json.dumps({
        "meta": {"filename": "parity.kicad_pro", "version": 1}, "board": {}, "boards": [],
        "libraries": {}, "net_settings": {"classes": [{"name": "Default", "track_width": 0.25, "clearance": 0.2}]}, "pcbnew": {}, "sheets": [], "text_variables": {}}))
    handoff = semantic_handoff(root, schematic)
    document = json.loads(handoff.read_bytes())
    document["confirmation_state_sha256"] = confirmation_state_sha256({"items": []})
    for artifact in document["artifacts"]:
        path = handoff.parent / artifact["path"]
        if artifact["kind"] == "pcb_guidance":
            data = json.loads(path.read_bytes())
            data["signal_paths"] = [signal_path("sig", "R5.1", "R6.1", GROUP["timing"]),
                                    signal_path("d0", "R5.2", "R6.2", GROUP["timing"])]
        elif artifact["kind"] == "source_refs":
            data = json.loads(path.read_bytes())
            source = handoff.parent / "timing-requirement.txt"
            source.write_text("Fixture SDIO paths must match within 1.27 mm.\n")
            data["items"].append({"source_id": "source.espressif", "local_path": source.name,
                                  "sha256": file_sha256(source)})
        else:
            continue
        path.write_text(json.dumps(data))
        artifact["sha256"] = file_sha256(path)
    handoff.write_text(json.dumps(document))
    return {"project": str(root), "schematic": str(schematic), "active": str(board),
            "handoff": str(handoff),
            "review": str(sch_review(root, schematic)), "runs": str(root / "runs")}


def editing_schematics(root: Path) -> dict:
    free = root / "unwired.kicad_sch"
    create_schematic_file(free, "Unwired layout")
    for i, point in enumerate(([25.4, 25.4], [50.8, 50.8], [88.9, 76.2]), 1):
        _add_symbol(free, "Device:R", f"R{i}", point)
    cap = root / "decoupling.kicad_sch"
    create_schematic_file(cap, "Local bypass")
    _add_symbol(cap, "Connector_Generic:Conn_01x02", "U1", [101.6, 76.2])
    pin = _pins(cap)[("U1", "1")]["position"]
    _add_symbol(cap, "Device:C", "C1", [pin[0], round(pin[1] + 3.81, 2)])
    _add_symbol(cap, "power:GND", "#PWR01", _pins(cap)[("C1", "2")]["position"])
    return {"free": str(free), "free_hash": file_sha256(free), "cap": str(cap),
            "free_pin": _pins(free)[("R1", "1")]["position"]}


def phase_context(project: dict, phase: str, *, local_routing: bool = False) -> dict:
    """Bind independent phase snapshots so a phase transition cannot stale another case."""
    root = Path(project["project"]) / "workflows" / ("local_routing" if local_routing else phase)
    root.mkdir(parents=True)
    if local_routing:
        # The preserved net label lands at the elbow of the new local wire.
        schematic, routing_handoff = local_routing_project(root, second_x=58.42)
    else:
        schematic = root / "parity.kicad_sch"
        schematic.write_bytes(Path(project["schematic"]).read_bytes())
    schematic.with_suffix(".kicad_pro").write_bytes(Path(project["active"]).with_suffix(".kicad_pro").read_bytes())
    staging = root / ".kicad-auto/staging/gen-ceiling"
    if phase == "start":
        staging.mkdir(parents=True)
        for filename, doc in {
            "handoff_manifest": {"schema_version": "sch_generation_handoff.v1",
                "project": {"project_root": "../../..", "schematic_path": schematic.name}},
            "project_spec": {"schema_version": "project_spec.v1", "items": []},
            "signal_intent": {"schema_version": "signal_intent.v1", "interfaces": []},
        }.items():
            (staging / f"{filename}.json").write_text(json.dumps({**doc, "generation_id": "gen-ceiling"}))
        return {"schematic": str(schematic), "staging": str(staging)}
    state = _begin_workflow(schematic, "gen-ceiling")
    while state["phase"] != phase:
        artifacts = []
        for kind in sorted(REQUIRED_OUTPUT_KINDS[state["phase"]]):
            if kind == "semantic_analysis_handoff" and local_routing:
                path = staging / "local" / routing_handoff.name
                shutil.copytree(routing_handoff.parent, path.parent)
                artifacts.append({"kind": kind, "path": str(path), "sha256": file_sha256(path)})
            elif kind == "semantic_analysis_handoff":
                members = [f"R{i}" for i in range(1, 17)]
                scope = semantic_block_rigid_scope(schematic, "block.usb", members,
                                                   member_source="block_intent")
                symbols = scope["movable_symbols"]
                block = functional_block("block.usb", [item["object_ref_id"] for item in symbols],
                                         kind="mcu_minimum_system", movable_symbols=symbols)
                block["rigid_scope"] = scope
                documents = {"semantic_manifest": {"schema_version": "semantic_manifest.v1",
                                                    "items": [block]},
                             "object_refs": {"schema_version": "semantic_object_refs.v1",
                                             "items": symbols}}
                bindings = []
                for name, doc in documents.items():
                    artifact = staging / f"{name}.json"
                    artifact.write_text(json.dumps({**doc, "analysis_id": "sem-ceiling"}))
                    bindings.append({"kind": name, "path": artifact.name, "sha256": file_sha256(artifact)})
                path = staging / "handoff.json"
                path.write_text(json.dumps({"schema_version": "sch_semantic_analysis_handoff.v1",
                                            "state": "ready", "artifacts": bindings}))
                artifacts.append({"kind": kind, "path": str(path), "sha256": file_sha256(path)})
            elif kind == "connectivity_contract_receipt":
                artifacts.append(_artifact(root, kind, {"status": "passed",
                    "topology_fingerprint": generate_netlist(schematic)["topology_fingerprint"]}))
            else:
                artifacts.append(_artifact(root, kind))
        state = complete_phase(schematic, state["phase_token"], artifacts)
    return {"schematic": str(schematic), "token": state["phase_token"]}
