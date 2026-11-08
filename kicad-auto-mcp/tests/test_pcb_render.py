"""Region-render tool tests.

``render_pcb_region`` crops a board region to a self-describing SVG/PNG: the
kicad-cli export (page-coordinate mode), a viewBox crop, and board-graph
footprint/pad/track labels injected as SVG ``<text>``.  The end-to-end tests
shell out to ``kicad-cli``, ``inkscape`` and the board graph, so they
are gated on all three being present; the pure-Python parts (region resolution,
crop, invalid input) always run.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.pcb_render import (_crop, _order_files,
                                       _strip_zones, render_pcb_region)
from kicad_auto_mcp.pcb.pcb_routing_policy import resolve_region

_EDGE_CUTS = (
    "(gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e1"))\n'
    "(gr_line (start 20 0) (end 20 20) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e2"))\n'
    "(gr_line (start 20 20) (end 0 20) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e3"))\n'
    "(gr_line (start 0 20) (end 0 0) (stroke (width 0.05) (type default)) "
    '(layer "Edge.Cuts") (uuid "e4"))'
)


def _render_board(tmp_path: Path) -> Path:
    path = tmp_path / "render.kicad_pcb"
    body = (
        '(footprint "Test:R" (layer "F.Cu") (uuid "19127d30-25b8-5827-a058-4a6c21a37943") (at 10 10)\n'
        '  (property "Reference" "R1") (property "Value" "R")\n'
        # A real courtyard: the component boundary the renderer must plot
        # instead of inventing a bounding box of its own.
        '  (fp_line (start -1 -1) (end 4 -1) (stroke (width 0.05) (type default)) '
        '(layer "F.CrtYd") (uuid "c1"))\n'
        '  (fp_line (start 4 -1) (end 4 1) (stroke (width 0.05) (type default)) '
        '(layer "F.CrtYd") (uuid "c2"))\n'
        '  (fp_line (start 4 1) (end -1 1) (stroke (width 0.05) (type default)) '
        '(layer "F.CrtYd") (uuid "c3"))\n'
        '  (fp_line (start -1 1) (end -1 -1) (stroke (width 0.05) (type default)) '
        '(layer "F.CrtYd") (uuid "c4"))\n'
        '  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        '(net 1 "SIG") (clearance 0.2) (uuid "p1"))\n'
        '  (pad "2" smd rect (at 3 0) (size 1 1) (layers "F.Cu") '
        '(net 2 "SIG2") (clearance 0.2) (uuid "p2")))\n'
        "(segment (start 10 10) (end 15 10) (width 0.4) (layer \"F.Cu\") "
        "(net 1) (uuid \"t1\"))\n"
        "(segment (start 13 10) (end 13 15) (width 0.4) (layer \"F.Cu\") "
        "(net 2) (uuid \"t2\"))"
    )
    path.write_text(
        "(kicad_pcb (version 20240108) (generator pcbnew)\n"
        "  (general (thickness 1.6))\n"
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)\n           (39 "F.CrtYd" user) (38 "B.CrtYd" user))\n'
        "  (setup (pad_to_mask_clearance 0))\n"
        '  (net 0 "") (net 1 "SIG") (net 2 "SIG2")\n'
        f"  {body}\n"
        f"  {_EDGE_CUTS}"
        ")",
        encoding="utf-8",
    )
    return path


def _render_available() -> bool:
    try:
        from kicad_auto_mcp.core.cli import executable
        executable()
    except Exception:
        return False
    if shutil.which("inkscape") is None:
        return False
    return True


RENDER_AVAILABLE = _render_available()


# --- Pure-Python parts (always run) ---------------------------------------


def test_region_resolution_from_center() -> None:
    assert resolve_region(None, [10.0, 10.0], 3.0) == [7.0, 7.0, 13.0, 13.0]
    assert resolve_region([1.0, 2.0, 5.0, 6.0], None, None) == [1.0, 2.0, 5.0, 6.0]

    with pytest.raises(ValueError):
        resolve_region(None, None, None)
    with pytest.raises(ValueError):
        resolve_region([1.0, 2.0], None, None)
    with pytest.raises(ValueError):
        resolve_region(None, [10.0, 10.0], 0.0)


# --- End-to-end (gated on kicad-cli + inkscape) ----------------------------


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_render_region_annotated_png(tmp_path: Path) -> None:
    board = _render_board(tmp_path)
    region = resolve_region(None, [10.0, 10.0], 3.0)
    result = render_pcb_region(
        board, region_mm=region,
        layers=["F.Cu"], annotate={"pads": ["R1.1"], "nets": ["SIG"]},
        output_format="png", width_px=400,
    )
    assert result["success"] is True
    assert result["region_mm"] == [7.0, 7.0, 13.0, 13.0]
    assert result["labeled"]["pads"] >= 1
    assert result["labeled"]["footprints"] >= 1
    svg_path, png_path = Path(result["output"]["svg"]), Path(result["output"]["png"])
    assert svg_path.is_file() and png_path.is_file()
    text = svg_path.read_text(encoding="utf-8")
    assert 'viewBox="7.0000 7.0000 6.0000 6.0000"' in text
    # The pad label carries the alias and the net name.
    assert "R1.1" in text and "SIG" in text
    # Model-facing surface only: no raw ids leak into the SVG.
    assert "kicad_uuid" not in text
    assert "pad:" not in text


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_render_region_empty_warns(tmp_path: Path) -> None:
    board = _render_board(tmp_path)
    result = render_pcb_region(
        board, region_mm=[50.0, 50.0, 55.0, 55.0],
        layers=["F.Cu"], annotate={"footprints": False},
        output_format="svg",
    )
    assert result["success"] is True
    assert result["warnings"], "a region far from the board must warn"


# --- Colour / zone / layer-order composition ------------------------------


def test_crop_adds_background_rect_in_board_coordinates() -> None:
    """The background must be placed in board mm, not viewport percent.

    An SVG percentage resolves against the viewport size and ignores the viewBox
    origin, so a percent-sized rect lands off-screen for a board-coordinate crop
    and the picture comes back with no background at all.
    """
    svg = '<svg width="297.0000mm" height="210.0000mm" viewBox="0.0000 0.0000 297.0000 210.0000">\n<g/></svg>'
    out = _crop(svg, [100.0, 90.0, 110.0, 96.0], "#001523")
    assert ('<rect x="100.0000" y="90.0000" width="10.0000" height="6.0000" '
            'fill="#001523" />') in out
    assert _crop(svg, [100.0, 90.0, 110.0, 96.0], None).count("<rect") == 0

    # The crop rewrites the viewBox and the physical size to the region.
    assert ('width="6.0000mm" height="6.0000mm" viewBox="7.0000 7.0000 6.0000 6.0000"'
            in _crop(svg, [7.0, 7.0, 13.0, 13.0]))


def test_order_files_follows_requested_layer_order() -> None:
    files = [Path("b-B_Cu.svg"), Path("b-F_Cu.svg")]
    assert [layer for layer, _ in _order_files(["B.Cu", "F.Cu"], files)] == ["B.Cu", "F.Cu"]
    assert [layer for layer, _ in _order_files(["F.Cu", "B.Cu"], files)] == ["F.Cu", "B.Cu"]
    # A file that matches no requested layer is still drawn rather than lost.
    extra = [Path("b-F_Cu.svg"), Path("b-In1_Cu.svg")]
    assert len(_order_files(["F.Cu"], extra)) == 2


def test_strip_zones_removes_only_zones(tmp_path: Path) -> None:
    source = tmp_path / "zoned.kicad_pcb"
    source.write_text(
        '(kicad_pcb (version 20240108) (generator pcbnew)\n'
        '  (net 0 "") (net 1 "GND")\n'
        '  (zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "z1")\n'
        '    (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20)))\n'
        '    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 20))))\n'
        '  (segment (start 1 1) (end 5 1) (width 0.4) (layer "F.Cu") (net 1) (uuid "t1"))\n'
        ')', encoding="utf-8")
    stripped = _strip_zones(source, tmp_path / "plot.kicad_pcb")
    text = stripped.read_text(encoding="utf-8")
    assert "zone" not in text and "filled_polygon" not in text
    assert "segment" in text
    # The real board is untouched -- the strip is for plotting only.
    assert "filled_polygon" in source.read_text(encoding="utf-8")


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_render_region_is_layer_coloured_with_legend(tmp_path: Path) -> None:
    board = _render_board(tmp_path)
    result = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["B.Cu", "F.Cu"],
        annotate={"pads": True}, output_format="svg",
    )
    assert result["success"] is True
    # F.Cu comes back with its theme colour, not a flat black plot.
    assert result["layer_colors"]["F.Cu"].upper() not in ("#000000", "#FFFFFF")
    text = Path(result["output"]["svg"]).read_text(encoding="utf-8")
    assert '<g id="layer-F.Cu"' in text and '<g id="layer-B.Cu"' in text
    # The layer whose name is last is composed last, i.e. drawn on top.
    assert text.index('id="layer-B.Cu"') < text.index('id="layer-F.Cu"')
    assert ">F.Cu</text>" in text, "the legend names the layer colours"
    # ``pads: true`` labels every pad without the caller naming any.
    assert result["labeled"]["pads"] >= 2


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_render_region_black_and_white_opt_out(tmp_path: Path) -> None:
    board = _render_board(tmp_path)
    result = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        black_and_white=True, background="none", output_format="svg",
    )
    assert result["success"] is True
    assert result["layer_colors"] == {}
    assert result["background"] is None


def test_render_region_rejects_bad_background(tmp_path: Path) -> None:
    board = _render_board(tmp_path)
    with pytest.raises(ValueError):
        render_pcb_region(board, region_mm=[7.0, 7.0, 16.0, 16.0],
                          background="chartreuse", output_format="svg")


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_render_region_boundary_is_the_courtyard_not_a_bbox(tmp_path: Path) -> None:
    """The component boundary must be the plotted courtyard.

    A footprint's bounding box is not its envelope -- a T-shaped courtyard's
    bbox claims free area as occupied -- so the render plots the real
    F.CrtYd/B.CrtYd polygons and never draws a box of its own.
    """
    board = _render_board(tmp_path)
    result = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        annotate={"footprints": True}, output_format="svg",
    )
    text = Path(result["output"]["svg"]).read_text(encoding="utf-8")
    assert '<g id="layer-F.CrtYd"' in text
    assert result["courtyard_color"], "the courtyard colour keys the legend"
    # No invented outline: the boundary is KiCad's polygon, not our rectangle.
    no_solid_style = re.sub(r"stroke-dasharray\s*:\s*none(?=\s*[;\"}])", "", text,
                            flags=re.IGNORECASE)
    no_solid_style = re.sub(r'''stroke-dasharray\s*=\s*["']none["']''', "", no_solid_style,
                            flags=re.IGNORECASE)
    assert "stroke-dasharray" not in no_solid_style
    off = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        annotate={"footprints": True}, courtyard=False, output_format="svg",
    )
    assert '<g id="layer-F.CrtYd"' not in Path(off["output"]["svg"]).read_text(encoding="utf-8")
    assert off["courtyard_color"] is None


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_pad_label_is_lettered_inside_the_pad(tmp_path: Path) -> None:
    """Pad text belongs in the pad, so it needs no space of its own."""
    board = _render_board(tmp_path)
    result = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        annotate={"footprints": False, "pads": True}, output_format="svg",
    )
    text = Path(result["output"]["svg"]).read_text(encoding="utf-8")
    assert 'text-anchor="middle"' in text
    # The alias is centred on the pad centre rather than offset beside it.
    assert '<tspan x="10.0000"' in text and ">R1.1</tspan>" in text
    # Nothing is nudged aside, so no leader lines are needed at all.
    assert "<line " not in text


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_pad_clearance_ring_is_drawn_and_separable(tmp_path: Path) -> None:
    """Clearance is a per-pad ring, distinct from the component boundary."""
    board = _render_board(tmp_path)
    result = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        annotate={"footprints": False, "pads": True}, output_format="svg",
    )
    assert result["labeled"]["pad_clearances"] >= 2
    off = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        annotate={"footprints": False, "pads": True, "pad_clearance": False},
        output_format="svg",
    )
    assert off["labeled"]["pad_clearances"] == 0
    # Turning the rings off leaves the pad lettering untouched.
    assert off["labeled"]["pads"] == result["labeled"]["pads"]


@pytest.mark.skipif(not RENDER_AVAILABLE, reason="render prerequisites missing")
def test_render_region_labels_tracks_by_named_net(tmp_path: Path) -> None:
    board = _render_board(tmp_path)
    result = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        annotate={"footprints": False, "nets": ["SIG"]}, output_format="svg",
    )
    assert result["labeled"]["tracks"] >= 1
    text = Path(result["output"]["svg"]).read_text(encoding="utf-8")
    # The clean net name is shown on the track, not the raw alias descriptor.
    assert ">SIG</text>" in text
    assert "track:SIG:" not in text
    # It is lettered ALONG the run, so it occupies the copper and not the gap.
    assert "rotate(" in text
    # ``tracks: false`` opts back out of the automatic net-track labelling.
    off = render_pcb_region(
        board, region_mm=[7.0, 7.0, 16.0, 16.0], layers=["F.Cu"],
        annotate={"footprints": False, "nets": ["SIG"], "tracks": False},
        output_format="svg",
    )
    assert off["labeled"]["tracks"] == 0
