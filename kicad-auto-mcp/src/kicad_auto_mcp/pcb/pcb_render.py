"""Region renderer: crop a board region to a self-describing SVG/PNG.

The read-only visual complement to the structured diagnostic tools: where
``explain_pcb_connection_spatial_context`` / ``report_pcb_congestion_region`` /
``evaluate_pcb_acid_angles`` return numbers, this returns a picture of the
region, labelled so a decision loop needs no extra geometry in the prompt.

Pipeline (all steps verified against KiCad 10.0.5 on this machine):

1. ``kicad-cli pcb export svg --mode-multi --page-size-mode 0
   --exclude-drawing-sheet --layers <L>`` -- page-coordinate mode keeps every
   item at its TRUE board millimetre coordinate, so the region box is the
   viewBox with no offset math and no DOM walking.  The export keeps the KiCad
   theme colours (F.Cu red, B.Cu blue, ...) so a layer is identifiable by its
   colour the way it is in the PCB editor; ``black_and_white=True`` opts back
   into the flat monochrome plot.  The export is cached per
   (board, mtime, layers, theme, b/w); several regions of one board reuse it.
2. Merge the per-layer SVGs (all share the same coordinate space) into one, in
   the caller's layer order -- last layer on top, each layer as one group with
   ``layer_opacity`` so copper underneath stays visible.
3. Rewrite the root ``viewBox`` to the region, over a board-coloured background
   rect -- the renderer clips, we never locate or prune elements.
4. Shell the KiCad pcbnew python (``pcb_render_extract.py``) for the
   footprints / pads / tracks inside the region, and inject ``<text>`` labels
   (footprint reference, pad ``ref.number`` + net, optional track alias) in a
   per-kind colour with a contrasting halo so they stay readable over copper,
   plus a layer-colour legend.  Only items on a rendered copper layer are
   lettered; ``highlight`` dims the plot and redraws the named nets' copper
   and pads on top.
5. Rasterize with ``inkscape`` (``-w <px>``) when PNG output is requested.

Model-facing output only: references, ``ref.number`` aliases and net names --
never raw object ids or KiCad uuids.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ..core.cli import pcbnew_python, run_kicad_cli
from ..core.errors import ProviderUnavailable
from ..core.hash_utils import file_sha256
from ..core.sexpr_lite import Symbol, dumps, loads

SCHEMA = "pcb_render_region.v1"

#: Default copper layers when the caller does not name any.
DEFAULT_LAYERS = ("F.Cu", "B.Cu")
#: Default raster width for PNG output.
DEFAULT_WIDTH_PX = 800
#: Fixed width of a review-triage render, so every region image costs the model the same.
TRIAGE_WIDTH_PX = 1000
#: Group opacity of every plotted layer: the top layer stays readable while the
#: copper underneath it still shows through.  Group (not element) opacity, so
#: overlapping shapes *within* one layer do not darken each other.
DEFAULT_LAYER_OPACITY = 0.85
#: Layer opacity under a highlight: everything not involved fades back.
DIMMED_LAYER_OPACITY = 0.3
#: Edge drawn around highlighted copper so it reads against any layer colour.
_HIGHLIGHT_EDGE = "#FFFF00"

#: Background presets.  ``dark`` is the PCB-editor-like board background that
#: makes the KiCad layer colours read the way they do on screen.
BACKGROUNDS = {"dark": "#001523", "light": "#FFFFFF", "none": None}

#: The component boundary overlay.  A footprint's boundary is its COURTYARD,
#: not its bounding box: a T-shaped courtyard's bbox claims free area as
#: occupied.  kicad-cli plots the real polygons, in the theme's courtyard
#: colour, so the boundary is KiCad's own answer rather than ours.
COURTYARD_LAYERS = ("F.CrtYd", "B.CrtYd")

#: kicad-cli names an exported file after the layer's descriptive name, which is
#: not always the layer id with dots swapped for underscores.
_LAYER_FILE_NAMES = {"F.CrtYd": "F_Courtyard", "B.CrtYd": "B_Courtyard"}

#: Label colours per background family.  Pad and track text is lettered inside
#: the copper it names, so it is near-white with a dark halo the way the PCB
#: editor letters pad numbers -- it has to read against copper, not against the
#: board background.  ``clearance`` is the pad's clearance ring.
_LABEL_COLORS = {
    "dark": {"footprint": "#FFFFFF", "pad": "#FFFFFF", "track": "#FFFFFF",
             "halo": "#000000", "legend": "#FFFFFF", "clearance": "#FF8A65"},
    "light": {"footprint": "#000000", "pad": "#FFFFFF", "track": "#FFFFFF",
              "halo": "#000000", "legend": "#000000", "clearance": "#B0402A"},
}

#: Merged-export cache: (board, layers key, theme, b/w, opacity, zones, mtime)
#: -> (merged SVG text, layer name -> plotted colour).
_EXPORT_CACHE: dict[tuple, tuple[str, dict[str, str]]] = {}
_EXPORT_CACHE_LIMIT = 16

def _inkscape() -> str:
    path = shutil.which("inkscape")
    if not path:
        raise ProviderUnavailable(
            "inkscape", "inkscape was not found on PATH; install it or provide it (used to "
            "rasterize PNG)", reason_code="provider_missing")
    return path


def _kicad_python() -> str:
    """The KiCad python that has ``pcbnew``; the server's own interpreter does not."""
    return pcbnew_python()[0]


def _export_svg(board: Path, layers: list[str], workdir: Path, *,
                theme: str | None = None,
                black_and_white: bool = False) -> list[Path]:
    """Run the kicad-cli SVG export and return the per-layer SVG file paths."""
    arguments = ["pcb", "export", "svg", "--mode-multi", "--page-size-mode", "0",
                 "--exclude-drawing-sheet", "--layers", ",".join(layers)]
    if black_and_white:
        arguments.append("--black-and-white")
    if theme:
        arguments += ["--theme", theme]
    run_kicad_cli("pcb_export_svg", [*arguments, "-o", str(workdir), str(board)])
    files = sorted(workdir.glob("*.svg"))
    if not files:
        raise ProviderUnavailable("kicad-cli", "kicad-cli svg export produced no layer files",
                                  reason_code="provider_failed")
    return files


def _strip_zones(board: Path, target: Path) -> Path:
    """Write a plot-only copy of the board with its copper zones removed.

    A filled ground pour covers the whole region in one flat colour and hides
    exactly what a local render is for -- the tracks, pads and gaps.  kicad-cli
    has no "skip zones" switch, so the zones are dropped from a throwaway copy;
    the real board is never touched.
    """
    root = loads(board.read_text(encoding="utf-8"))
    root[:] = [item for item in root
               if not (isinstance(item, list) and item
                       and isinstance(item[0], Symbol)
                       and item[0].value() == "zone")]
    target.write_text(dumps(root) + "\n", encoding="utf-8")
    return target


def _order_files(layers: list[str], files: list[Path]) -> list[tuple[str, Path]]:
    """Pair each requested layer with its exported file, in the caller's order.

    kicad-cli names the per-layer files ``<board>-<Layer_With_Underscores>.svg``.
    Ordering by the caller's layer list (not by filename) is what makes the last
    named layer the one drawn on top.
    """
    remaining = list(files)
    paired: list[tuple[str, Path]] = []
    for layer in layers:
        suffix = f"-{_LAYER_FILE_NAMES.get(layer, layer.replace('.', '_'))}.svg"
        match = next((f for f in remaining if f.name.endswith(suffix)), None)
        if match is None:
            continue
        remaining.remove(match)
        paired.append((layer, match))
    # Any file we could not attribute to a requested layer still gets drawn --
    # never silently lose plotted copper because of a naming surprise.
    paired.extend((f.stem, f) for f in remaining)
    return paired


def _layer_color(body: str) -> str | None:
    """The plotted colour of a layer body: its first non-black/white paint.

    Both fill and stroke are probed: copper is plotted as filled shapes, but an
    outline-only layer such as the courtyard is stroked, and looking at fill
    alone reports it as colourless and drops it from the legend.
    """
    for match in re.finditer(r"(?:fill|stroke):#([0-9A-Fa-f]{6})", body):
        value = match.group(1).upper()
        if value not in ("000000", "FFFFFF"):
            return f"#{value}"
    return None


def _merge_svgs(paired: list[tuple[str, Path]], *,
                opacity: float) -> tuple[str, dict[str, str]]:
    """Compose the per-layer SVG bodies into one document.

    Every layer file shares the same coordinate space (page-coordinate mode), so
    the merge is body concatenation under the first file's root -- one ``<g>``
    per layer so ``opacity`` applies to the layer as a whole.  The background is
    added by the crop, which is where the region rectangle is known.
    """
    root: str | None = None
    inners: list[str] = []
    colors: dict[str, str] = {}
    for layer, path in paired:
        text = path.read_text(encoding="utf-8")
        start = text.index("<svg")
        open_end = text.index(">", start) + 1
        close = text.rindex("</svg>")
        if root is None:
            root = text[:open_end]
        body = text[open_end:close]
        color = _layer_color(body)
        if color:
            colors[layer] = color
        inners.append(f'<g id="layer-{layer}" opacity="{opacity:.3f}">{body}</g>')
    return root + "\n".join(inners) + "\n</svg>\n", colors


def _merged_export(board: Path, layers: list[str], *, theme: str | None = None,
                   black_and_white: bool = False,
                   opacity: float = DEFAULT_LAYER_OPACITY,
                   zones: bool = False,
                   ) -> tuple[str, dict[str, str]]:
    """The merged, uncropped board SVG plus per-layer colours, cached."""
    key = (str(board), ",".join(layers), theme or "", black_and_white,
           round(opacity, 3), zones, board.stat().st_mtime_ns)
    cached = _EXPORT_CACHE.get(key)
    if cached is not None:
        return cached
    with tempfile.TemporaryDirectory(prefix="kicad-auto-render-") as tmp:
        source = board if zones else _strip_zones(board, Path(tmp) / "plot.kicad_pcb")
        files = _export_svg(source, layers, Path(tmp), theme=theme,
                            black_and_white=black_and_white)
        merged = _merge_svgs(_order_files(layers, files), opacity=opacity)
    if len(_EXPORT_CACHE) >= _EXPORT_CACHE_LIMIT:
        _EXPORT_CACHE.clear()
    _EXPORT_CACHE[key] = merged
    return merged


def _crop(svg: str, region: list[float], background: str | None = None) -> str:
    """Rewrite the root viewBox to the region (board mm == SVG units here).

    The background rect is added here rather than at merge time: it has to be
    placed in absolute board millimetres over the region, because an SVG
    percentage length resolves against the viewport size, not the viewBox
    origin, and would land off-screen for a board-coordinate crop.
    """
    x0, y0, x1, y1 = (float(v) for v in region)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        raise ValueError("region must satisfy min_x < max_x and min_y < max_y")
    view = f'width="{w:.4f}mm" height="{h:.4f}mm" ' \
           f'viewBox="{x0:.4f} {y0:.4f} {w:.4f} {h:.4f}"'
    cropped = re.sub(r'width="[^"]*" height="[^"]*" viewBox="[^"]*"',
                     view, svg, count=1)
    if not background:
        return cropped
    rect = (f'<rect x="{x0:.4f}" y="{y0:.4f}" width="{w:.4f}" height="{h:.4f}" '
            f'fill="{background}" />')
    head = cropped.index(">", cropped.index("<svg")) + 1
    return cropped[:head] + "\n" + rect + cropped[head:]


def _extract(board: Path, region: list[float]) -> dict[str, Any]:
    """Dump the board items inside ``region`` via the KiCad pcbnew python."""
    script = Path(__file__).with_name("pcb_render_extract.py")
    command = [str(_kicad_python()), str(script), str(board),
               *(f"{float(v):.6f}" for v in region)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise ProviderUnavailable("pcbnew", "pcbnew region extraction timed out",
                                  reason_code="provider_timeout") from exc
    if result.returncode != 0:
        raise ProviderUnavailable("pcbnew", "pcbnew region extraction failed: "
                                  f"{(result.stderr or result.stdout).strip()[:300]}",
                                  reason_code="provider_failed")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ProviderUnavailable("pcbnew", f"pcbnew extraction returned invalid JSON: {exc}",
                                  reason_code="provider_failed") from exc


def _default_font_mm(region: list[float]) -> float:
    size = min(region[2] - region[0], region[3] - region[1])
    return max(0.25, min(1.0, size / 22.0))


def _on_layers(item: dict[str, Any], layers: set[str] | None) -> bool:
    """Whether a pad or track occupies a rendered copper layer (``None``: no filter)."""
    if layers is None:
        return True
    occupied = item.get("layers") or ([item["layer"]] if item.get("layer") else [])
    return bool(set(occupied) & layers)


def _build_labels(extract: dict[str, Any], annotate: dict[str, Any] | None,
                  region: list[float],
                  reserved: list[tuple[float, float, float, float]] | None = None,
                  layers: list[str] | None = None,
                  ) -> list[dict[str, Any]]:
    """Turn the region dump + annotate spec into drawable annotations.

    Pad and track text is lettered INSIDE the copper it names -- centred in the
    pad, and rotated along the track -- the way the PCB editor letters them.
    That is not cosmetic: a label that sits beside its item has to be given free
    space, which in a dense region either overprints a neighbour or gets thinned
    away, and it makes the reader match text to shape by eye.  Text inside its
    own shape cannot collide with anything, so nothing has to be dropped, and it
    reads unambiguously.  A pad or track too small to letter is simply left
    unlettered rather than pushed outside.

    Only footprint reference designators float free (a footprint's centre may
    hold no copper at all), so they alone keep the overlap-thinning pass.

    ``layers`` filters by copper: a pad or track on no rendered copper layer is
    not lettered (a back-side pad has no label on an F.Cu render), and a
    footprint is named only when its side is rendered or one of its pads is.
    """
    annotate = annotate or {}
    copper = {layer for layer in layers or [] if layer.endswith(".Cu")} or None
    font = float(annotate.get("font_size_mm") or _default_font_mm(region))
    halo = max(0.08, font * 0.25)
    labels: list[dict[str, Any]] = []
    # ``reserved`` seeds the occupied areas (the legend), so no floating label
    # is drawn underneath it.
    boxes: list[tuple[float, float, float, float]] = list(reserved or [])

    def place_floating(x: float, y: float, text: str, kind: str,
                       dx: float, dy: float) -> None:
        """Place a free-floating label, nudging it clear of what is drawn.

        A component whose envelope intrudes but whose origin sits outside the
        region still gets a label -- clamped onto the region so it names the
        intruding neighbour (often a blocker).
        """
        x = min(max(x, region[0]), region[2])
        y = min(max(y, region[1]), region[3])
        width = _text_width(text, font)
        for offset_x, offset_y in ((dx, dy), (dx, dy + 1.1), (dx, dy - 1.1),
                                   (dx, dy + 2.2), (dx, dy - 2.2)):
            bx = min(max(x + offset_x * font, region[0]),
                     max(region[0], region[2] - width))
            by = min(max(y + offset_y * font, region[1] + 0.5 * font),
                     region[3] - 0.1 * font)
            box = (bx, by - 0.75 * font, bx + width, by + 0.25 * font)
            if any(not (box[2] <= o[0] or box[0] >= o[2] or
                        box[3] <= o[1] or box[1] >= o[3]) for o in boxes):
                continue
            boxes.append(box)
            labels.append({"x": bx, "y": by, "text": text, "font": font,
                           "halo": halo, "kind": kind})
            return

    pads_spec = annotate.get("pads")
    # ``pads: true`` letters every pad in the region -- the common case when the
    # picture has to stand on its own and the caller does not yet know which pad
    # matters.  The net name is added as a second line for the pads the caller
    # named and for the nets it asked about, exactly as the editor does.
    all_pads = pads_spec is True
    pad_refs = set() if all_pads else set(str(r) for r in (pads_spec or []))
    nets = set(str(n) for n in (annotate.get("nets") or []))
    clearance_spec = annotate.get("pad_clearance", True)
    pad_rows: list[tuple[dict[str, Any], list[str]]] = []
    for pad in extract.get("pads") or []:
        if not _on_layers(pad, copper):
            continue
        named = pad["alias"] in pad_refs or pad["net"] in nets
        wanted = all_pads or named
        # An unnumbered pad (a mechanical/thermal land) has no alias to act on;
        # lettering "U1." only adds noise.
        if wanted and not (all_pads and not named and pad["alias"].endswith(".")):
            lines = [pad["alias"]]
            if named and pad["net"]:
                lines.append(pad["net"])
            pad_rows.append((pad, lines))
        elif clearance_spec:
            pad_rows.append((pad, []))

    for pad, lines in pad_rows:
        show_clearance = clearance_spec is True or (
            clearance_spec and pad["alias"] in set(str(r) for r in clearance_spec or []))
        if show_clearance and pad.get("clearance"):
            labels.append({"kind": "clearance", "pad": pad})
        if lines:
            labels.append({"kind": "pad", "pad": pad, "lines": lines,
                           "halo_ratio": 0.22})

    tracks = annotate.get("tracks")
    # A net the caller named is worth seeing on the copper that carries it, not
    # only on the pads at its ends -- this is what the editor shows along a
    # track.  It fires whenever ``nets`` is given, independent of ``tracks``;
    # pass ``tracks: false`` to suppress it if only the pad labels are wanted.
    label_net_tracks = bool(nets) and tracks is not False
    if tracks or label_net_tracks:
        wanted_aliases = None if tracks in (True, None) else set(str(t) for t in tracks)
        for track in extract.get("tracks") or []:
            if track.get("via") or not _on_layers(track, copper):
                continue
            net = track["net"] or "no-net"
            alias = (f"track:{net}:{track['layer']}:"
                     f"{track['start'][0]:.3f},{track['start'][1]:.3f}"
                     f"->{track['end'][0]:.3f},{track['end'][1]:.3f}")
            explicit = isinstance(wanted_aliases, set) and alias in wanted_aliases
            by_net = label_net_tracks and net in nets
            if not explicit and not by_net and not (tracks is True and wanted_aliases is None):
                continue
            # An explicitly requested alias keeps the full descriptor (the
            # caller already knows which segment); every other case shows the
            # clean net name, the way the editor letters a track.
            text = alias if explicit and wanted_aliases is not None else net
            labels.append({"kind": "track", "track": track, "text": text})

    footprints = annotate.get("footprints", True)
    if footprints:
        refs = None if footprints is True else set(str(r) for r in footprints)
        lettered = {lb["pad"]["alias"].split(".", 1)[0] for lb in labels if lb["kind"] == "pad"}
        sides = None if copper is None else {
            "front" if layer.startswith("F.") else "back" if layer.startswith("B.") else ""
            for layer in copper}
        for fp in extract.get("footprints") or []:
            if refs is not None and fp["ref"] not in refs:
                continue
            if sides is not None and fp["side"] not in sides and fp["ref"] not in lettered:
                continue
            place_floating(fp["x"], fp["y"], fp["ref"], "footprint", 0.5, -0.5)
    return labels


def _text_width(text: str, font: float) -> float:
    """Estimated drawn width of a label -- enough for overlap and edge tests.

    Deliberately generous (bold sans, mm per character): under-estimating is
    what lets a label overlap its neighbour or run off the region edge.
    """
    return 0.66 * font * len(str(text))


def _escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _pad_geometry(pad: dict[str, Any], grow: float = 0.0) -> str:
    """SVG for the pad's own outline, optionally grown by ``grow`` mm.

    Growing a shape by a uniform distance rounds its corners by exactly that
    distance (a Minkowski sum with a disc), which is why a grown rectangle is
    drawn with a ``grow``-radius corner and not as a bigger sharp rectangle --
    that is the shape a clearance ring actually has.
    """
    w, h = pad["size"]
    w, h = w + 2 * grow, h + 2 * grow
    x, y = pad["x"] - w / 2.0, pad["y"] - h / 2.0
    shape = pad.get("shape", "rect")
    if shape == "circle":
        return (f'<circle cx="{pad["x"]:.4f}" cy="{pad["y"]:.4f}" '
                f'r="{w / 2.0:.4f}"')
    if shape == "oval":
        radius = min(w, h) / 2.0
    elif shape == "roundrect":
        radius = pad.get("corner_radius", 0.0) + grow
    else:
        radius = grow
    return (f'<rect x="{x:.4f}" y="{y:.4f}" width="{w:.4f}" height="{h:.4f}" '
            f'rx="{radius:.4f}" ry="{radius:.4f}"')


def _rotation(pad: dict[str, Any]) -> str:
    """A transform turning the pad's shape to its WORLD orientation."""
    angle = float(pad.get("rotation_deg") or 0.0) % 360.0
    if abs(angle) < 0.01:
        return ""
    # KiCad measures pad orientation counter-clockwise; SVG y grows downward, so
    # the drawn angle is negated.
    return f' transform="rotate({-angle:.3f} {pad["x"]:.4f} {pad["y"]:.4f})"'


def _pad_text(pad: dict[str, Any], lines: list[str], *,
              colors: dict[str, str]) -> str:
    """Letter the pad's alias (and net) centred inside the pad.

    The font is sized to the pad so the text stays within the copper it names:
    limited by the pad height (shared between the lines) and by the pad width
    against the longest line.  A pad too small to letter legibly is skipped
    rather than shouted over its neighbours -- the render is not the only
    surface, and an unreadable smear helps nobody.
    """
    w, h = pad["size"]
    # The fit is done in the pad's own frame (``size`` is unrotated) and the
    # text is then turned with the pad.  Lettering follows the pad's long axis,
    # so a tall pad reads bottom-up the way the editor turns its text rather
    # than overflowing sideways.
    turned = h > w * 1.4
    across, along = (h, w) if not turned else (w, h)
    per_line = across / (len(lines) + 0.35)
    longest = max(len(line) for line in lines)
    font = min(per_line * 0.95, along / (0.62 * longest))
    if font < 0.12:
        return ""
    total = font * len(lines)
    start_y = pad["y"] - total / 2.0 + font * 0.82
    # KiCad turns a pad counter-clockwise and SVG y grows downward, so the
    # drawn angle is negated; the result is kept upright and vertical text
    # reads bottom-up (a centred block turned by 180 degrees still fills the
    # same pad).
    angle = -float(pad.get("rotation_deg") or 0.0) - (90.0 if turned else 0.0)
    angle = (angle + 180.0) % 360.0 - 180.0
    if angle >= 90.0:
        angle -= 180.0
    elif angle < -90.0:
        angle += 180.0
    transform = (f' transform="rotate({angle:.3f} {pad["x"]:.4f} {pad["y"]:.4f})"'
                 if abs(angle) >= 0.01 else "")
    rows = "".join(
        f'<tspan x="{pad["x"]:.4f}" y="{start_y + i * font:.4f}">{_escape(line)}</tspan>'
        for i, line in enumerate(lines))
    return (f'<text text-anchor="middle" font-size="{font:.4f}" '
            f'font-family="sans-serif" font-weight="bold" '
            f'fill="{colors["pad"]}" stroke="{colors["halo"]}" '
            f'stroke-width="{font * 0.22:.4f}" paint-order="stroke"'
            f'{transform}>{rows}</text>')


def _track_text(track: dict[str, Any], text: str, *,
                colors: dict[str, str], region: list[float]) -> str:
    """Letter the net name along the track, centred on its midpoint.

    Sized to the track width and only drawn when the run is long enough to hold
    it, which is what keeps a net name on the copper carrying it instead of
    floating in the gap between two other tracks.
    """
    (x0, y0), (x1, y1) = track["start"], track["end"]
    mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    length = math.hypot(x1 - x0, y1 - y0)
    font = max(track.get("width", 0.2) * 1.15, 0.25)
    width = _text_width(text, font)
    if width > length * 0.95 or font < 0.12 or length <= 0:
        return ""
    # Both ends of the lettering must land inside the crop.  Testing only the
    # midpoint lets a long name on a track that leaves the region get cut in
    # half by the frame, and half a net name names nothing.
    ux, uy = (x1 - x0) / length, (y1 - y0) / length
    for end in (-1, 1):
        ex, ey = mx + end * ux * width / 2.0, my + end * uy * width / 2.0
        if not (region[0] <= ex <= region[2] and region[1] <= ey <= region[3]):
            return ""
    angle = math.degrees(math.atan2(y1 - y0, x1 - x0))
    # Keep the text upright: a run heading left would otherwise read upside down.
    if angle > 90 or angle < -90:
        angle += 180
    return (f'<text x="{mx:.4f}" y="{my + font * 0.35:.4f}" text-anchor="middle" '
            f'font-size="{font:.4f}" font-family="sans-serif" font-weight="bold" '
            f'fill="{colors["track"]}" stroke="{colors["halo"]}" '
            f'stroke-width="{font * 0.22:.4f}" paint-order="stroke" '
            f'transform="rotate({angle:.3f} {mx:.4f} {my:.4f})">'
            f'{_escape(text)}</text>')


def _inject_labels(svg: str, labels: list[dict[str, Any]], *,
                   colors: dict[str, str], region: list[float]) -> str:
    """Insert the annotations as SVG elements before ``</svg>``.

    Clearance rings are drawn first so pad and track lettering sits on top of
    them; the free-floating footprint references come last.
    """
    if not labels:
        return svg
    order = {"clearance": 0, "pad": 1, "track": 1, "footprint": 2}
    parts: list[str] = []
    for lb in sorted(labels, key=lambda l: order.get(l["kind"], 1)):
        kind = lb["kind"]
        if kind == "clearance":
            pad = lb["pad"]
            parts.append(
                f'{_pad_geometry(pad, pad["clearance"])} fill="none" '
                f'stroke="{colors["clearance"]}" stroke-width="0.035" '
                f'opacity="0.75"{_rotation(pad)} />')
            continue
        if kind == "pad":
            pad = lb["pad"]
            emitted = _pad_text(pad, lb["lines"], colors=colors)
            if emitted:
                parts.append(emitted)
            continue
        if kind == "track":
            emitted = _track_text(lb["track"], lb["text"], colors=colors,
                                  region=region)
            if emitted:
                parts.append(emitted)
            continue
        font = lb["font"]
        parts.append(
            f'<text x="{lb["x"]:.4f}" y="{lb["y"]:.4f}" font-size="{font:.4f}" '
            f'font-family="sans-serif" font-weight="bold" '
            f'fill="{colors["footprint"]}" stroke="{colors["halo"]}" '
            f'stroke-width="{lb["halo"]:.4f}" paint-order="stroke">'
            f'{_escape(lb["text"])}</text>')
    return svg.replace("</svg>", "\n" + "\n".join(parts) + "\n</svg>\n")


def _highlight_overlay(extract: dict[str, Any], annotate: dict[str, Any],
                       layers: list[str], layer_colors: dict[str, str]) -> str:
    """The involved copper redrawn at full strength over the dimmed plot.

    Involved means a pad named in ``annotate["pads"]`` or any pad, track or via
    of a net in ``annotate["nets"]``, on a rendered copper layer.  Each item is
    drawn in its layer's colour with a thin bright edge, bottom layer first.
    """
    named = annotate.get("pads")
    pads = set(str(r) for r in named) if isinstance(named, list) else set()
    nets = set(str(n) for n in (annotate.get("nets") or []))
    copper = [layer for layer in layers if layer.endswith(".Cu")]
    order = {layer: index for index, layer in enumerate(copper)}
    parts: list[tuple[int, str]] = []

    def color(item_layers: list[str]) -> tuple[int, str]:
        drawn = [layer for layer in item_layers if layer in order]
        top = max(drawn, key=order.__getitem__)
        return order[top], layer_colors.get(top, _HIGHLIGHT_EDGE)

    for track in extract.get("tracks") or []:
        if track["net"] not in nets or not _on_layers(track, set(copper)):
            continue
        rank, fill = color(track.get("layers") or [track["layer"]])
        if track.get("via"):
            (x, y), r = track["start"], track["width"] / 2.0
            parts.append((len(order), f'<circle cx="{x:.4f}" cy="{y:.4f}" r="{r:.4f}" '
                                      f'fill="{fill}" stroke="{_HIGHLIGHT_EDGE}" '
                                      f'stroke-width="{max(r * 0.15, 0.03):.4f}" />'))
            continue
        points = [track["start"], *([track["mid"]] if track.get("mid") else []), track["end"]]
        path = " ".join(f"{x:.4f},{y:.4f}" for x, y in points)
        width = track["width"]
        parts.append((rank, f'<polyline points="{path}" fill="none" stroke="{_HIGHLIGHT_EDGE}" '
                            f'stroke-width="{width * 1.35:.4f}" stroke-linecap="round" '
                            f'stroke-linejoin="round" />'
                            f'<polyline points="{path}" fill="none" stroke="{fill}" '
                            f'stroke-width="{width:.4f}" stroke-linecap="round" '
                            f'stroke-linejoin="round" />'))
    for pad in extract.get("pads") or []:
        if not (pad["alias"] in pads or pad["net"] in nets) or not _on_layers(pad, set(copper)):
            continue
        rank, fill = color(pad.get("layers") or copper)
        parts.append((rank, f'{_pad_geometry(pad)} fill="{fill}" stroke="{_HIGHLIGHT_EDGE}" '
                            f'stroke-width="0.04"{_rotation(pad)} />'))
    return "\n".join(text for _, text in sorted(parts, key=lambda part: part[0]))


def _region_boxes(regions: list[dict[str, Any]], *, colors: dict[str, str],
                  font: float) -> str:
    """Labelled frames for ``annotate["regions"]`` (``[{label, bbox_mm}]``)."""
    parts = []
    for region in regions:
        x0, y0, x1, y1 = (float(v) for v in region["bbox_mm"])
        parts.append(f'<rect x="{x0:.4f}" y="{y0:.4f}" width="{x1 - x0:.4f}" '
                     f'height="{y1 - y0:.4f}" fill="none" stroke="{_HIGHLIGHT_EDGE}" '
                     f'stroke-width="{font * 0.15:.4f}" />')
        parts.append(f'<text x="{x0:.4f}" y="{y0 - font * 0.2:.4f}" font-size="{font:.4f}" '
                     f'font-family="sans-serif" font-weight="bold" fill="{_HIGHLIGHT_EDGE}" '
                     f'stroke="{colors["halo"]}" stroke-width="{font * 0.22:.4f}" '
                     f'paint-order="stroke">{_escape(region["label"])}</text>')
    return "\n".join(parts)


def _legend_box(layer_colors: dict[str, str], region: list[float],
                font: float, notes: list[str] | None = None,
                ) -> tuple[float, float, float, float] | None:
    """The area the legend will occupy, reserved before labels are placed."""
    if not layer_colors and not notes:
        return None
    x = region[0] + 0.4 * font
    y = region[1] + 0.4 * font
    width = max([1.35 * font + _text_width(layer, font) for layer in layer_colors]
                + [_text_width(note, font) for note in notes or []])
    return (x, y, x + width, y + 1.35 * font * (len(layer_colors) + len(notes or [])))


def _inject_legend(svg: str, layer_colors: dict[str, str], *,
                   colors: dict[str, str], region: list[float],
                   font: float, notes: list[str] | None = None) -> str:
    """Draw a layer-colour key in the region's top-left corner.

    Without it a colour render is only readable by someone who already knows the
    KiCad theme; with it the image says which colour is which copper layer.
    ``notes`` are text lines under the key (a highlight names its nets there).
    """
    if not layer_colors and not notes:
        return svg
    parts: list[str] = []
    x = region[0] + 0.4 * font
    y = region[1] + 0.4 * font
    for layer, color in layer_colors.items():
        parts.append(
            f'<rect x="{x:.4f}" y="{y:.4f}" width="{font:.4f}" '
            f'height="{font:.4f}" fill="{color}" stroke="{colors["halo"]}" '
            f'stroke-width="{0.08 * font:.4f}" />')
        parts.append(
            f'<text x="{x + 1.35 * font:.4f}" y="{y + 0.85 * font:.4f}" '
            f'font-size="{font:.4f}" font-family="sans-serif" '
            f'fill="{colors["legend"]}" stroke="{colors["halo"]}" '
            f'stroke-width="{0.25 * font:.4f}" paint-order="stroke">'
            f'{_escape(layer)}</text>')
        y += 1.35 * font
    for note in notes or []:
        parts.append(
            f'<text x="{x:.4f}" y="{y + 0.85 * font:.4f}" '
            f'font-size="{font:.4f}" font-family="sans-serif" '
            f'fill="{colors["legend"]}" stroke="{colors["halo"]}" '
            f'stroke-width="{0.25 * font:.4f}" paint-order="stroke">'
            f'{_escape(note)}</text>')
        y += 1.35 * font
    return svg.replace("</svg>", "\n" + "\n".join(parts) + "\n</svg>\n")


def _rasterize(svg_path: Path, png_path: Path, width_px: int) -> None:
    command = [_inkscape(), str(svg_path), "-o", str(png_path), "-w", str(width_px)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise ProviderUnavailable("inkscape", "inkscape rasterize timed out",
                                  reason_code="provider_timeout") from exc
    if result.returncode != 0:
        raise ProviderUnavailable("inkscape", "inkscape rasterize failed: "
                                  f"{(result.stderr or result.stdout).strip()[:300]}",
                                  reason_code="provider_failed")


def render_pcb_region(
    board: Path,
    *,
    region_mm: list[float],
    layers: list[str] | None = None,
    annotate: dict[str, Any] | None = None,
    output_dir: Path | None = None,
    output_format: str = "png",
    width_px: int = DEFAULT_WIDTH_PX,
    theme: str | None = None,
    background: str = "dark",
    black_and_white: bool = False,
    layer_opacity: float = DEFAULT_LAYER_OPACITY,
    legend: bool = True,
    zones: bool = False,
    courtyard: bool = True,
) -> dict[str, Any]:
    """Render a cropped board region to SVG/PNG with model-facing labels.

    Read-only.  ``region_mm`` is ``[min_x, min_y, max_x, max_y]`` in board
    millimetres.  ``layers`` default to the copper pair, drawn in the given
    order with the last on top.  ``annotate`` selects the labels:
    ``{"footprints": true | [refs], "pads": true | [aliases],
    "nets": [net names], "tracks": true | [aliases],
    "pad_clearance": true | [aliases] | false, "font_size_mm": float,
    "highlight": bool, "regions": [{"label", "bbox_mm"}]}``.  Only items on a
    rendered copper layer are lettered.  ``highlight`` dims the plot and
    redraws the named pads and every pad, track and via of the named nets on
    top, naming those nets in the legend; ``regions`` frames labelled boxes.

    Pad and track text is lettered inside the copper it names (centred in the
    pad, rotated along the track), so it never occupies space of its own or has
    to be thinned away.  ``pad_clearance`` (default on) traces each pad's
    clearance ring -- a distinct thing from ``courtyard`` (default on), which
    plots the real F.CrtYd/B.CrtYd polygons as the component boundary.  A
    footprint's bounding box is deliberately never drawn: it is not the
    component's envelope.

    Colour: the plot keeps the KiCad theme's layer colours over a ``background``
    (``"dark"`` / ``"light"`` / ``"none"`` / an explicit ``#RRGGBB``), with a
    layer-colour ``legend``.  ``theme`` names a KiCad colour theme;
    ``black_and_white=True`` restores the flat monochrome plot.  Filled copper
    zones are omitted unless ``zones=True`` -- a pour otherwise floods the
    region in one colour and hides the tracks and gaps being inspected.

    Returns a compact receipt naming the produced ``svg`` / ``png`` paths.
    """
    if output_format not in ("png", "svg"):
        raise ValueError("output_format must be 'png' or 'svg'")
    if width_px <= 0:
        raise ValueError("width_px must be positive")
    if not 0.0 < layer_opacity <= 1.0:
        raise ValueError("layer_opacity must be in (0, 1]")
    layers = list(layers) if layers else list(DEFAULT_LAYERS)
    if not layers:
        raise ValueError("layers must not be empty")
    if background in BACKGROUNDS:
        bg = BACKGROUNDS[background]
        family = "light" if background == "light" else "dark"
    elif re.fullmatch(r"#[0-9A-Fa-f]{6}", str(background)):
        bg = str(background)
        # Pick the label palette from the background's luminance so text never
        # lands dark-on-dark for a custom colour.
        r, g, b = (int(bg[i:i + 2], 16) for i in (1, 3, 5))
        family = "light" if (0.299 * r + 0.587 * g + 0.114 * b) > 140 else "dark"
    else:
        raise ValueError(
            f"background must be one of {sorted(BACKGROUNDS)} or a #RRGGBB colour")
    label_colors = _LABEL_COLORS[family]
    # The courtyard rides along as the last plotted layer, so the component
    # boundary is drawn on top of the copper it encloses.
    plot_layers = layers + [layer for layer in COURTYARD_LAYERS
                            if courtyard and layer not in layers]

    spec = annotate or {}
    highlight = bool(spec.get("highlight"))
    merged, plotted_colors = _merged_export(
        board, plot_layers, theme=theme, black_and_white=black_and_white,
        opacity=min(layer_opacity, DIMMED_LAYER_OPACITY) if highlight else layer_opacity,
        zones=zones)
    cropped = _crop(merged, region_mm, bg)
    extract = _extract(board, region_mm)
    font = float((annotate or {}).get("font_size_mm") or _default_font_mm(region_mm))
    # The legend is chrome, not content: it is sized from the region rather than
    # from the caller's label font, so a caller that asks for large labels on a
    # small region does not get a key that swallows the picture.
    legend_font = min(font, min(region_mm[2] - region_mm[0],
                                region_mm[3] - region_mm[1]) / 20.0)
    # The legend keys the copper layers plus, when it is on, the courtyard --
    # a magenta box is only self-explanatory to someone who already knows it.
    layer_colors = {layer: color for layer, color in plotted_colors.items()
                    if layer in layers}
    legend_colors = dict(plotted_colors)
    notes = ([f"highlight: {', '.join(sorted(str(n) for n in spec.get('nets') or []))}"]
             if highlight and spec.get("nets") else [])
    box = _legend_box(legend_colors, region_mm, legend_font, notes) if legend else None
    labels = _build_labels(extract, annotate, region_mm,
                           reserved=[box] if box else None, layers=layers)
    if highlight:
        cropped = cropped.replace("</svg>", "\n" + _highlight_overlay(
            extract, spec, layers, plotted_colors) + "\n</svg>\n")
    annotated = _inject_labels(cropped, labels, colors=label_colors,
                               region=region_mm)
    if spec.get("regions"):
        annotated = annotated.replace("</svg>", "\n" + _region_boxes(
            spec["regions"], colors=label_colors, font=font) + "\n</svg>\n")
    if legend:
        annotated = _inject_legend(annotated, legend_colors, colors=label_colors,
                                   region=region_mm, font=legend_font, notes=notes)

    out_dir = Path(output_dir) if output_dir else (
        Path(tempfile.gettempdir()) / "kicad-auto-render")
    out_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(
        f"{board}:{layers}:{region_mm}:{theme}:{background}:"
        f"{black_and_white}:{layer_opacity}:{legend}:{zones}:{courtyard}:"
        f"{annotate}".encode()).hexdigest()[:10]
    svg_path = out_dir / f"{board.stem}-{digest}.svg"
    svg_path.write_text(annotated, encoding="utf-8")

    board_hash = file_sha256(board)
    warnings: list[str] = []
    board_bbox = extract.get("board_bbox_mm")
    if board_bbox:
        bx0, by0, bx1, by1 = (float(v) for v in board_bbox)
        x0, y0, x1, y1 = (float(v) for v in region_mm)
        if x1 < bx0 or x0 > bx1 or y1 < by0 or y0 > by1:
            warnings.append(
                "region does not overlap the board content bbox "
                f"{[round(bx0, 2), round(by0, 2), round(bx1, 2), round(by1, 2)]}; "
                "the image may be empty")

    output: dict[str, Any] = {"svg": str(svg_path)}
    if output_format == "png":
        png_path = out_dir / f"{board.stem}-{digest}.png"
        _rasterize(svg_path, png_path, width_px)
        output["png"] = str(png_path)

    return {
        "schema_version": SCHEMA,
        "success": True,
        "board_hash": board_hash,
        "region_mm": [round(float(v), 4) for v in region_mm],
        "layers": layers,
        "layer_colors": layer_colors,
        "courtyard_color": plotted_colors.get("F.CrtYd") if courtyard else None,
        "background": bg,
        "annotate": annotate or {},
        "output": output,
        "labeled": {
            "footprints": sum(1 for lb in labels if lb["kind"] == "footprint"),
            "pads": sum(1 for lb in labels if lb["kind"] == "pad"),
            "tracks": sum(1 for lb in labels if lb["kind"] == "track"),
            "pad_clearances": sum(1 for lb in labels if lb["kind"] == "clearance"),
        },
        "warnings": warnings,
    }


__all__ = [
    "SCHEMA",
    "DEFAULT_LAYERS",
    "DEFAULT_WIDTH_PX",
    "TRIAGE_WIDTH_PX",
    "render_pcb_region",
    "_kicad_python",
    "_inkscape",
    "_merged_export",
    "_crop",
    "_build_labels",
]
