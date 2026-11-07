"""Point tests for four-layer roles, via span legality, routing layer policy and migration."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_auto_mcp.tools import pcb_fabrication_tools
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph
from kicad_auto_mcp.pcb.pcb_layer_roles import (
    PlaneLayerReservedError, board_layer_roles, classify_via_span, resolve_routing_layers,
    validate_via_span,
)
from board_fixtures import FOUR_LAYER_COPPER, role_graph
from kicad_auto_mcp.core.hash_utils import file_sha256


def _four() -> dict:
    return role_graph(FOUR_LAYER_COPPER, {"F.Cu": "signal", "In1.Cu": "power", "In2.Cu": "power",
                                          "B.Cu": "signal"})


def test_layer_roles_default_convention_zone_evidence_and_legacy() -> None:
    assert board_layer_roles(_four()) == {
        "F.Cu": "signal", "In1.Cu": "ground_plane", "In2.Cu": "power_plane", "B.Cu": "signal"}
    swapped = role_graph(FOUR_LAYER_COPPER, _four()["board"]["copper_layer_types"],
                     zones=[{"layers": ["In1.Cu"], "net_name": "+3V3"},
                            {"layers": ["In2.Cu"], "net_name": "GND"}])
    assert board_layer_roles(swapped)["In1.Cu"] == "power_plane"
    assert board_layer_roles(swapped)["In2.Cu"] == "ground_plane"
    # Mixed zones on one plane layer never fall back to the default role.
    mixed = role_graph(FOUR_LAYER_COPPER, _four()["board"]["copper_layer_types"],
                       zones=[{"layers": ["In2.Cu"], "net_name": "GND"},
                              {"layers": ["In2.Cu"], "net_name": "+5V"}])
    assert board_layer_roles(mixed)["In2.Cu"] == "plane"
    signal_inner = role_graph(FOUR_LAYER_COPPER, {name: "signal" for name in FOUR_LAYER_COPPER})
    assert set(board_layer_roles(signal_inner).values()) == {"signal"}


def test_routing_layer_policy_reserves_planes_and_targets_them_automatically() -> None:
    graph = _four()
    sig, gnd, pwr = (["pad:SIG.1", "pad:SIG.2"], ["pad:GND.1", "pad:GND.2"],
                     ["pad:+3V3.1", "pad:+3V3.2"])
    assert resolve_routing_layers(graph, sig, None)["selected_layers"] == ["F.Cu", "B.Cu"]
    assert resolve_routing_layers(graph, gnd, None)["selected_layers"] == ["F.Cu", "In1.Cu", "B.Cu"]
    assert resolve_routing_layers(graph, pwr, None)["selected_layers"] == ["F.Cu", "In2.Cu", "B.Cu"]
    assert resolve_routing_layers(graph, sig + gnd, None)["selected_layers"] == ["F.Cu", "B.Cu"]
    with pytest.raises(PlaneLayerReservedError, match="plane_layer_reserved"):
        resolve_routing_layers(graph, sig, ["F.Cu", "In1.Cu"])
    with pytest.raises(PlaneLayerReservedError):
        resolve_routing_layers(graph, gnd, ["F.Cu", "In2.Cu"])
    assert resolve_routing_layers(graph, sig, ["F.Cu", "In1.Cu"], special=True)["mode"] == "explicit"
    legacy = role_graph(["F.Cu", "B.Cu"], {"F.Cu": "signal", "B.Cu": "signal"})
    assert resolve_routing_layers(legacy, sig, None) == {
        "layer_roles": {"F.Cu": "signal", "B.Cu": "signal"}, "mode": "legacy",
        "selected_layers": None}


def test_via_span_legality_matches_four_layer_physics() -> None:
    assert classify_via_span(FOUR_LAYER_COPPER, "F.Cu", "B.Cu") == "through"
    assert classify_via_span(FOUR_LAYER_COPPER, "In1.Cu", "F.Cu") == "microvia"
    assert classify_via_span(FOUR_LAYER_COPPER, "B.Cu", "In2.Cu") == "microvia"
    assert classify_via_span(FOUR_LAYER_COPPER, "F.Cu", "In2.Cu") == "blind_buried"
    assert classify_via_span(FOUR_LAYER_COPPER, "In1.Cu", "In2.Cu") == "blind_buried"
    with pytest.raises(ValueError, match="microvia"):
        validate_via_span(FOUR_LAYER_COPPER, ["In1.Cu", "In2.Cu"], "microvia")
    with pytest.raises(ValueError, match="microvia"):
        validate_via_span(FOUR_LAYER_COPPER, ["F.Cu", "In2.Cu"], "microvia")
    validate_via_span(FOUR_LAYER_COPPER, ["F.Cu", "In2.Cu"], "blind_buried")


TWO_LAYER = '''(kicad_pcb
  (version 20240108)
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (35 "F.Paste" user)
    (37 "F.SilkS" user "F.Silkscreen")
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4"))
      (layer "B.Cu" (type "copper") (thickness 0.035))
      (copper_finish "HASL")
      (dielectric_constraints no)
    )
  )
  (footprint "test:kept" (layer "F.Cu") (at 10 10))
)
'''


def test_migration_is_explicit_hash_guarded_and_idempotent(tmp_path: Path) -> None:
    board = tmp_path / "old.kicad_pcb"
    board.write_text(TWO_LAYER, encoding="utf-8")
    before = file_sha256(board)

    preview = pcb_fabrication_tools.migrate_pcb_to_default_four_layer(str(board))
    assert preview["status"] == "previewed" and board.read_text() == TWO_LAYER
    refused = pcb_fabrication_tools.migrate_pcb_to_default_four_layer(str(board), dry_run=False)
    assert refused["success"] is False and board.read_text() == TWO_LAYER

    written = pcb_fabrication_tools.migrate_pcb_to_default_four_layer(
        str(board), before, dry_run=False)
    assert written["status"] == "committed"
    graph = read_pcb_graph(board)
    assert graph["board"]["copper_layers"] == FOUR_LAYER_COPPER
    assert board_layer_roles(graph)["In1.Cu"] == "ground_plane"
    text = board.read_text(encoding="utf-8")
    assert '(1 "In1.Cu" power)' in text and '"test:kept"' in text
    assert '(copper_finish "HASL")' in text
    # Process layers absent from the layer table stay out of the stackup.
    assert '"B.Paste"' not in text and '"F.Paste" (type' in text

    again = pcb_fabrication_tools.migrate_pcb_to_default_four_layer(str(board))
    assert again["status"] == "no_change" and again["detail"]["reason"] == "already_four_layer"
