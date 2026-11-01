"""Synthetic KiCad boards shared by the PCB tests.

Builders for the common shapes live here so a new test does not paste another board header,
Edge.Cuts rectangle or pad footprint.  This module is not collected (no ``test_`` prefix).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from kicad_auto_mcp.app.context import new_context
from kicad_auto_mcp.app.pcb_board_edits import apply_edit
from kicad_auto_mcp.core.outcome import ApplyOutcome
from kicad_auto_mcp.pcb.pcb_board_outline_intent import record_intent
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.pcb_lifecycle import confirm_active_publication
from kicad_auto_mcp.pcb.pcb_layer_roles import default_four_layer_board_text
from kicad_auto_mcp.pcb.pcb_patch_macros import prepare_patch
from kicad_auto_mcp.pcb.pcb_workspace_operations import prepare_zones

HEADER = """(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))"""


def edge_cuts_rectangle(width: float, height: float) -> str:
    """A closed Edge.Cuts rectangle from the origin, as four gr_line segments."""
    corners = [(0, 0), (width, 0), (width, height), (0, height)]
    return "\n".join(
        f'  (gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type default)) '
        f'(layer "Edge.Cuts") (uuid "e{index}"))'
        for index, (a, b) in enumerate(zip(corners, corners[1:] + corners[:1]), start=1))


def pad_footprint(uuid: str, ref: str, x: float, y: float, net: int, name: str, *,
                  size: float = 1.0, layers: str = "F.Cu", pad_type: str = "smd",
                  number: str = "1", pintype: str | None = None) -> str:
    """A one-pad footprint at ``(x, y)`` whose pad object id is ``pad:<uuid>``."""
    pin = f' (pintype "{pintype}")' if pintype else ""
    return (f'(footprint "T:P" (layer "F.Cu") (uuid "fp-{uuid}") (at {x} {y})'
            f' (property "Reference" "{ref}")'
            f' (pad "{number}" {pad_type} rect (at 0 0) (size {size} {size}) '
            f'(layers "{layers}") (net {net} "{name}"){pin} (uuid "{uuid}")))')


def track(net: int, layer: str, start: tuple[float, float], end: tuple[float, float], *,
          width: float = 0.25, tag: str = "t") -> str:
    return (f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) '
            f'(width {width}) (layer "{layer}") (net {net}) '
            f'(uuid "{tag}-{net}-{start[0]}-{start[1]}"))')


def board_text(nets: dict[int, str], body: str, *, width: float = 20, height: float = 10) -> str:
    """A two-layer board declaring ``nets``, containing ``body``, inside a rectangular outline."""
    declared = " ".join(f'(net {code} "{name}")' for code, name in sorted(nets.items()))
    return f"{HEADER}\n  {declared}\n  {body}\n{edge_cuts_rectangle(width, height)})"


def record_board_outline(board: Path) -> None:
    """Record a generous user board-size decision so the publication gate admits the board."""
    record_intent(board, "max_envelope", 1000, 1000, "user_specified")


def write_board(tmp_path: Path, nets: dict[int, str], body: str, *,
                name: str = "candidate.kicad_pcb", width: float = 20, height: float = 10) -> Path:
    path = tmp_path / name
    path.write_text(board_text(nets, body, width=width, height=height), encoding="utf-8")
    return path


CLEAN_DRC = {"success": True, "clean": True, "report": {"violations": [], "unconnected_items": []}}


def apply_patch(workspace: Path | str, operations: list[dict], *, dry_run: bool = True,
                run_drc: bool = True) -> ApplyOutcome:
    """A workspace patch (macro ops expanded) through the edit service; refusals raise."""
    return apply_edit(new_context(), Path(workspace), "apply_pcb_workspace_patch",
                      prepare_patch(operations), dry_run=dry_run, run_drc=run_drc)


def create_zones(workspace: Path | str, zones: list[dict], *, fill: bool = True,
                 dry_run: bool = True, run_drc: bool = True) -> ApplyOutcome:
    """Net zones through the edit service (``detail.zones``, ``detail.zone_fill``); refusals
    raise."""
    return apply_edit(new_context(), Path(workspace), "create_pcb_workspace_zones",
                      prepare_zones(zones, fill), dry_run=dry_run, run_drc=run_drc)


def clean_drc():
    """Patch the candidate DRC run with a clean report (workspace transactions call it)."""
    return patch("kicad_auto_mcp.pcb.pcb_workspace_tx.run_pcb_drc", return_value=CLEAN_DRC)


def confirm_publication(workspace: Path, review: Path, include_project_rules: bool = False) -> str:
    """A stored user confirmation for publishing this workspace's candidate under ``review``."""
    return confirm_active_publication(workspace, review, "user approved the publication",
                                      include_project_rules)["confirmation_id"]


def workspace_candidate(workspace: Path) -> Path:
    """The candidate board a workspace manifest points at."""
    manifest = json.loads((workspace / "workspace.json").read_text(encoding="utf-8"))
    return workspace / manifest["candidate_board"]["path"]


def project_document(classes: list[dict], assignments: dict | None = None,
                     patterns: list[dict] | None = None) -> dict:
    """A ``.kicad_pro`` document whose net_settings carry the given netclass state."""
    net_settings: dict = {"classes": classes}
    if assignments is not None:
        net_settings["netclass_assignments"] = assignments
    if patterns is not None:
        net_settings["netclass_patterns"] = patterns
    return {"net_settings": net_settings}


def with_project(board: Path, project: dict) -> Path:
    """Write ``project`` as the board's sibling ``.kicad_pro``; returns the board."""
    (board.parent / f"{board.stem}.kicad_pro").write_text(json.dumps(project), encoding="utf-8")
    return board


def routing_board() -> str:
    return '''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SIG") (net 2 "BLOCK")
      (footprint "Test:P1" (layer "F.Cu") (uuid "fp-a") (at 2 5)
        (property "Reference" "J1") (property "Value" "P1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-a")))
      (footprint "Test:P2" (layer "F.Cu") (uuid "fp-b") (at 18 5)
        (property "Reference" "J2") (property "Value" "P2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-b")))
      (footprint "Test:Obstacle" (layer "F.Cu") (uuid "fp-o") (at 10 5)
        (property "Reference" "U1") (property "Value" "Obstacle")
        (pad "1" smd rect (at 0 0) (size 4 4) (layers "F.Cu") (net 2 "BLOCK") (uuid "pad-o")))
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def crossing_board() -> str:
    return routing_board().replace(
        '(net 0 "") (net 1 "SIG") (net 2 "BLOCK")',
        '(net 0 "") (net 1 "HORIZONTAL") (net 2 "VERTICAL")',
    ).replace(
        '(net 1 "SIG") (uuid "pad-a")', '(net 1 "HORIZONTAL") (uuid "pad-a")',
    ).replace(
        '(net 1 "SIG") (uuid "pad-b")', '(net 1 "HORIZONTAL") (uuid "pad-b")',
    ).replace(
        '''(footprint "Test:Obstacle" (layer "F.Cu") (uuid "fp-o") (at 10 5)
        (property "Reference" "U1") (property "Value" "Obstacle")
        (pad "1" smd rect (at 0 0) (size 4 4) (layers "F.Cu") (net 2 "BLOCK") (uuid "pad-o")))''',
        '''(footprint "Test:P3" (layer "F.Cu") (uuid "fp-c") (at 10 2)
        (property "Reference" "J3") (property "Value" "P3")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "VERTICAL") (uuid "pad-c")))
      (footprint "Test:P4" (layer "F.Cu") (uuid "fp-d") (at 10 8)
        (property "Reference" "J4") (property "Value" "P4")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "VERTICAL") (uuid "pad-d")))''',
    )


def blocked_escape_board() -> str:
    blockers = "\n".join(
        f'''(footprint "Test:H" (layer "F.Cu") (uuid "fp-h-{index}") (at {x} {y})
        (property "Reference" "H{index}")
        (pad "" np_thru_hole circle (at 0 0) (size 1.5 1.5) (drill 0.8)
          (layers "*.Cu" "*.Mask") (uuid "pad-h-{index}")))'''
        for index, (x, y) in enumerate(((1, 5), (3, 5), (2, 4), (2, 6)), start=1)
    )
    return routing_board().replace(
        '(footprint "Test:Obstacle"', blockers + '\n      (footprint "Test:Obstacle"',
    )


# Sparse placement board: a USB connector, an MCU and passives with wide pitches.
PLACEMENT_BOARD = '''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "SIG") (net 2 "VBUS_5V") (net 3 "AUX")
  (footprint "Test:J" (layer "F.Cu") (uuid "fp-j") (at 6 20)
    (property "Reference" "J1") (property "Value" "USB_C")
    (fp_rect (start -3 -4) (end 3 4)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "A4" smd rect (at 0 -3) (size 0.6 0.6) (layers "F.Cu" "F.Mask")
      (net 2 "VBUS_5V") (uuid "pad-j-a4"))
    (pad "A9" smd rect (at 0 3) (size 0.6 0.6) (layers "F.Cu" "F.Mask")
      (net 2 "VBUS_5V") (uuid "pad-j-a9"))
    (pad "A6" smd rect (at 0 -1) (size 0.6 0.6) (layers "F.Cu" "F.Mask")
      (net 1 "SIG") (uuid "pad-j-a6"))
    (pad "B6" smd rect (at 0 1) (size 0.6 0.6) (layers "F.Cu" "F.Mask")
      (net 1 "SIG") (uuid "pad-j-b6")))
  (footprint "Test:U" (layer "F.Cu") (uuid "fp-u") (at 70 20)
    (property "Reference" "U1") (property "Value" "MCU")
    (fp_rect (start -2 -2) (end 2 2)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (layers "F.Cu" "F.Mask")
      (net 1 "SIG") (uuid "pad-u1"))
    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (layers "F.Cu" "F.Mask")
      (net 3 "AUX") (uuid "pad-u2")))
  (footprint "Test:R" (layer "F.Cu") (uuid "fp-r") (at 40 40)
    (property "Reference" "R1") (property "Value" "10k")
    (fp_rect (start -1 -0.5) (end 1 0.5)
      (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
    (pad "1" smd rect (at -0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask")
      (net 3 "AUX") (uuid "pad-r1"))
    (pad "2" smd rect (at 0.5 0) (size 0.8 0.6) (layers "F.Cu" "F.Mask")
      (net 0 "") (uuid "pad-r2")))
  (gr_line (start 0 0) (end 80 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
  (gr_line (start 80 0) (end 80 60) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
  (gr_line (start 80 60) (end 0 60) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
  (gr_line (start 0 60) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def partial_net_board() -> str:
    """One three-pad net whose far pad has no escape while the near pair routes.

    Spacing is chosen so the deterministic MST is J1-J2 plus J2-J3: only the edge
    into the enclosed pad can fail.
    """
    holes = "\n".join(
        f'''(footprint "Test:H" (layer "F.Cu") (uuid "fp-h-{index}") (at {x} {y})
        (property "Reference" "H{index}")
        (pad "" np_thru_hole circle (at 0 0) (size 1.5 1.5) (drill 0.8)
          (layers "*.Cu" "*.Mask") (uuid "pad-h-{index}")))'''
        for index, (x, y) in enumerate(((17, 5), (19, 5), (18, 4), (18, 6)), start=1)
    )
    return f'''(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "SIG")
      (footprint "Test:P" (layer "F.Cu") (uuid "fp-a") (at 2 5)
        (property "Reference" "J1")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-a")))
      (footprint "Test:P" (layer "F.Cu") (uuid "fp-b") (at 6 5)
        (property "Reference" "J2")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-b")))
      (footprint "Test:P" (layer "F.Cu") (uuid "fp-x") (at 18 5)
        (property "Reference" "J3")
        (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG") (uuid "pad-x")))
      {holes}
      (gr_line (start 0 0) (end 22 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e1"))
      (gr_line (start 22 0) (end 22 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e2"))
      (gr_line (start 22 10) (end 0 10) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e3"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e4")))'''


def courtyard_connector_workspace(tmp_path: Path, extra: str = "") -> Path:
    """A workspace with two SIG pads and a J2 connector whose courtyard is drawn, plus a project
    whose min_clearance (0.09 mm) sits below the default fabrication floor."""
    active_dir = tmp_path / "active"
    active_dir.mkdir()
    body = "\n  ".join([pad_footprint("a", "J1", 3, 5, 1, "SIG"), pad_footprint("b", "J3", 25, 5, 1, "SIG")])
    active = active_dir / "board.kicad_pcb"
    active.write_text(f'''(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (46 "F.CrtYd" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "SIG") (net 2 "OTHER")
  {body}
  (footprint "T:Conn" (layer "F.Cu") (uuid "fp-j") (at 15 10) (property "Reference" "J2")
    (fp_rect (start -2 -1) (end 2 1) (stroke (width 0.05) (type default)) (fill none)
      (layer "F.CrtYd") (uuid "cy"))
    (pad "1" smd rect (at 0 0) (size 0.3 1) (layers "F.Cu") (net 2 "OTHER") (uuid "pj")))
  {extra}\n{edge_cuts_rectangle(30, 20)})''', encoding="utf-8")
    active.with_suffix(".kicad_pro").write_text(json.dumps({
        "board": {"design_settings": {"rules": {"min_clearance": 0.09}}},
        "meta": {"filename": "board.kicad_pro", "version": 1}}), encoding="utf-8")
    record_board_outline(active)
    return Path(create_workspace(active, tmp_path / "runs", "retro-policy")["workspace"])


PLANE_FANOUT_RULES = dict(via_size_mm=0.6, via_drill_mm=0.3, clearance_mm=0.2, min_hole_to_hole_mm=0.25,
             min_hole_clearance_mm=0.25, edge_clearance_mm=0.5)
PLANE_FANOUT_NETS = '(net 0 "") (net 1 "GND") (net 2 "SIG1") (net 3 "SIG2") (net 4 "+3V3") (net 5 "MIPI_P")'


def pad_grid_footprint(ref: str, x: float, y: float, pads: list[tuple[str, float, float, int, str]],
        size: float = 0.6) -> str:
    body = " ".join(
        f'(pad "{n}" smd rect (at {px} {py}) (size {size} {size}) (layers "F.Cu") '
        f'(net {net} "{name}") (uuid "{ref}-{n}"))' for n, px, py, net, name in pads)
    return (f'(footprint "Test:{ref}" (layer "F.Cu") (uuid "fp-{ref}") (at {x} {y}) '
            f'(property "Reference" "{ref}") (property "Value" "X") {body})')


def gnd_plane_four_layer_board(tmp_path: Path, *items: str) -> Path:
    """A default four-layer board with GND poured on In1.Cu and ``items`` added."""
    body = "\n".join([PLANE_FANOUT_NETS, *items, '''
  (zone (net 1) (net_name "GND") (layer "In1.Cu") (uuid "z-gnd") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.25)
    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))
  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type default)) (layer "Edge.Cuts") (uuid "e"))
'''])
    text = default_four_layer_board_text().rstrip()
    board = tmp_path / "fanout.kicad_pcb"
    board.write_text(text[:-1] + body + "\n)\n", encoding="utf-8")
    return board


def outline_graph(*, outline: bool = True) -> dict:
    """A minimal pcb_graph.v1 dict for a 20x10 board, with or without its outline."""
    return {
        "schema_version": "pcb_graph.v1",
        "board": {
            "outline_geometry": {
                "status": "exact" if outline else "missing",
                "outer": ([
                    {"x_mm": 0.0, "y_mm": 0.0},
                    {"x_mm": 20.0, "y_mm": 0.0},
                    {"x_mm": 20.0, "y_mm": 10.0},
                    {"x_mm": 0.0, "y_mm": 10.0},
                ] if outline else None),
                "cutouts": [],
            }
        },
        "objects": {"pads": [], "footprints": [], "keepouts": []},
    }


FOUR_LAYER_COPPER = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]

def role_graph(layers: list[str], types: dict[str, str], zones: list[dict] | None = None) -> dict:
    """A graph with SIG, GND and +3V3 pads on ``layers`` typed by ``types``."""
    nets = [{"code": 1, "name": "SIG"}, {"code": 2, "name": "GND"}, {"code": 3, "name": "+3V3"}]
    pads = [{"object_id": f"pad:{name}.{i}", "net": code, "net_name": name}
            for code, name in ((1, "SIG"), (2, "GND"), (3, "+3V3")) for i in (1, 2)]
    return {"board": {"copper_layers": layers, "copper_layer_types": types},
            "objects": {"nets": nets, "pads": pads, "zones": zones or []}}


def power_board() -> str:
    """A board whose net 1 is a power rail and net 2 is an ordinary signal.

    Built from ``routing_board`` so the pad geometry is the same well-trodden shape:
    net 1 spans pad-a (2,5) to pad-b (18,5) past the net-2 obstacle at (10,5).
    """
    return routing_board().replace(
        '(net 0 "") (net 1 "SIG") (net 2 "BLOCK")',
        '(net 0 "") (net 1 "+3V3") (net 2 "USB_DN")',
    ).replace(
        '(net 1 "SIG") (uuid "pad-a")', '(net 1 "+3V3") (uuid "pad-a")',
    ).replace(
        '(net 1 "SIG") (uuid "pad-b")', '(net 1 "+3V3") (uuid "pad-b")',
    )
