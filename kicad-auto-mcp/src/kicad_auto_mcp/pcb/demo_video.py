"""Render a demo recording into a replay video, and the ``demo_video`` command line.

Each shown step is one recorded frame.  A schematic step shows the root sheet whole, then moves
the camera onto the area that changed since the previous schematic step.  A board step shows the
KiCad 3D render beside the copper of the board that changed (the workspace candidate or the
project board); before the board has an outline it shows the 3D render alone.  The video closes
with every copper layer of the last board, a 3D hero shot and an end card.

Which frames are shown, their captions and section cards come from the storyboard
(``.kicad-auto/demo-recording/storyboard.json``); without one every frame is shown, captioned by
its tool.  Every render is cached under ``video/cache``, so re-composing is cheap.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
from pathlib import Path
from typing import Any

from ..core.cli import run_kicad_cli
from ..core.demo_recording import (RECORDING_DIR, frame_files, list_frames, recording_status,
                                   start_recording, stop_recording)
from ..core.errors import KicadAutoError
from ..core.fileio import read_json_object
from ..core.media import ffmpeg, magick, rasterize_svg
from .pcb_board import read_pcb_graph
from .pcb_render import render_pcb_region

W, H = 1920, 1080
CX, CY, CW, CH = 60, 200, 1800, 850          # content card
BG, INK, MUTED, ACCENT = "#14171c", "#f2f4f7", "#9aa3ae", "#4cc2ff"
FPS, FADE = 30, 0.35
SCH_PX = 8000
PAPER = "rgb(245,244,239)"
_FONT = Path("/System/Library/Fonts/Helvetica.ttc")
STORYBOARD_SCHEMA = "kicad_auto_demo_storyboard.v1"


def _font() -> list[str]:
    return ["-font", str(_FONT)] if _FONT.is_file() else []


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


class _Renderer:
    def __init__(self, root: Path, out_dir: Path) -> None:
        self.root = root
        self.stem = read_json_object(root / RECORDING_DIR / "recording.json")["project"]
        self.cache = out_dir / "cache"
        self.clips = out_dir / "clips"
        self.slides = self.cache / "slides"
        for directory in (self.cache, self.clips, self.slides):
            directory.mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------- staging

    def _stage(self, directory: Path, files: dict[str, Path]) -> None:
        """A scratch project holding ``files`` plus the live project's library tables and folders."""
        if directory.exists():
            return
        directory.mkdir(parents=True)
        for key, source in files.items():
            target = directory / key
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        for entry in self.root.iterdir():
            if entry.name.startswith(".") or (directory / entry.name).exists():
                continue
            if entry.name.endswith("-lib-table"):
                shutil.copy2(entry, directory / entry.name)
            elif entry.is_dir():
                (directory / entry.name).symlink_to(entry)

    def board(self, frame: dict[str, Any], key: str) -> Path:
        files = frame_files(frame)
        project = key[:-len(".kicad_pcb")] + ".kicad_pro"
        if project not in files:
            project = f"{self.stem}.kicad_pro"
        directory = self.cache / "boards" / frame["name"]
        self._stage(directory, {f"{self.stem}.kicad_pcb": files[key],
                                **({f"{self.stem}.kicad_pro": files[project]}
                                   if project in files else {})})
        return directory / f"{self.stem}.kicad_pcb"

    # ----------------------------------------------------------- renders

    def render_3d(self, board: Path, out: Path, width: int, height: int, *extra: str) -> Path:
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            run_kicad_cli("pcb_render", ["pcb", "render", "--side", "top", "--preset",
                                         "follow_pcb_editor", "--quality", "high",
                                         "--background", "opaque", "-w", str(width),
                                         "-h", str(height), *extra, "-o", str(out), str(board)],
                          timeout_s=600)
        return out

    def render_copper(self, board: Path, out: Path, region: list[float],
                      layers: list[str], zones: bool = False) -> Path:
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            result = render_pcb_region(board, region_mm=region, layers=layers,
                                       annotate={"footprints": True},
                                       output_dir=out.parent / "tmp", width_px=1780,
                                       background="dark", zones=zones)
            Path(result["output"]["png"]).rename(out)
        return out

    def schematic(self, frame: dict[str, Any]) -> Path:
        out = self.cache / "sch" / f"{frame['name']}.png"
        if out.exists():
            return out
        files = {key: path for key, path in frame_files(frame).items()
                 if key.endswith((".kicad_sch", ".kicad_pro")) and not key.startswith(
                     (".kicad-auto/", "external/"))}
        directory = self.cache / "sch-src" / frame["name"]
        self._stage(directory, files)
        svg_dir = directory / "svg"
        run_kicad_cli("sch_export_svg", ["sch", "export", "svg", "-o", str(svg_dir),
                                         str(directory / f"{self.stem}.kicad_sch")])
        svg = svg_dir / f"{self.stem}.svg"
        out.parent.mkdir(parents=True, exist_ok=True)
        rasterize_svg(svg, out, SCH_PX, "--export-background=white",
                      "--export-background-opacity=1")
        magick([out, "-fuzz", "1%", "-fill", "white", "-opaque", PAPER, out])
        return out

    # ---------------------------------------------------- schematic camera

    @staticmethod
    def bbox(png: Path) -> list[int]:
        w, h, x, y = map(int, re.match(r"(\d+)x(\d+)\+(\d+)\+(\d+)",
                                       magick([png, "-fuzz", "2%", "-format", "%@", "info:"])).groups())
        return [x, y, x + w, y + h]

    @staticmethod
    def fit_aspect(box: list[float], img_w: int, img_h: int, min_w: float = 0) -> list[float]:
        """Grow box to the card aspect (and at least min_w wide), centred, kept inside the image."""
        x0, y0, x1, y1 = box
        w, h = max(x1 - x0, min_w), y1 - y0
        if w / max(h, 1) < CW / CH:
            w = h * CW / CH
        else:
            h = w * CH / CW
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        w, h = min(w, img_w), min(h, img_h)
        x0 = min(max(0, cx - w / 2), img_w - w)
        y0 = min(max(0, cy - h / 2), img_h - h)
        return [x0, y0, x0 + w, y0 + h]

    @staticmethod
    def change_box(prev_png: Path, png: Path) -> list[int] | None:
        """Box of the largest cluster of changed pixels between two schematic rasters."""
        cell = 50
        tokens = magick([prev_png, png, "-compose", "difference", "-composite", "-colorspace",
                         "gray", "-threshold", "10%", "-filter", "box", "-resize",
                         f"{100 / cell}%", "-threshold", "0", "-negate", "-compress", "none",
                         "pbm:-"]).split()
        gw, gh = int(tokens[1]), int(tokens[2])
        bits = list(map(int, tokens[3:3 + gw * gh]))
        on = {(i % gw, i // gw) for i, bit in enumerate(bits) if bit}
        seen: set[tuple[int, int]] = set()
        groups = []
        for start in on:
            if start in seen:
                continue
            stack, cells = [start], []
            seen.add(start)
            while stack:
                x, y = stack.pop()
                cells.append((x, y))
                for dx in range(-6, 7):          # changes within ~300 px join one cluster
                    for dy in range(-6, 7):
                        q = (x + dx, y + dy)
                        if q in on and q not in seen:
                            seen.add(q)
                            stack.append(q)
            groups.append(cells)
        if not groups:
            return None
        group = max(groups, key=len)
        xs, ys = [c[0] for c in group], [c[1] for c in group]
        return [min(xs) * cell, min(ys) * cell, (max(xs) + 1) * cell, (max(ys) + 1) * cell]

    @staticmethod
    def crops(src: Path, boxes: list[list[float]], outs: list[Path]) -> None:
        command: list[str | Path] = [src, "-write", "mpr:a", "+delete"]
        for box, out in zip(boxes, outs):
            x0, y0, x1, y1 = (int(round(v)) for v in box)
            command += ["(", "mpr:a", "-crop", f"{x1 - x0}x{y1 - y0}+{x0}+{y0}", "+repage",
                        "-resize", f"{CW}x{CH}!", "-write", out, "+delete", ")"]
        magick([*command, "null:"])

    # ------------------------------------------------------- composition

    def header(self, out: Path, label: str, title: str, caption: str, counter: str) -> Path:
        magick(["-size", f"{W}x{H}", f"xc:{BG}", *_font(),
                "-fill", ACCENT, "-pointsize", "26", "-annotate", "+60+62", _esc(label),
                "-fill", MUTED, "-gravity", "NorthEast", "-annotate", "+60+62", _esc(counter),
                "-gravity", "NorthWest",
                "-fill", INK, "-pointsize", "44", "-annotate", "+60+120", _esc(title),
                "-fill", MUTED, "-pointsize", "28", "-annotate", "+60+165", _esc(caption), out])
        return out

    def card(self, out: Path, big: str, title: str, sub: str) -> Path:
        magick(["-size", f"{W}x{H}", f"xc:{BG}", *_font(), "-gravity", "center",
                "-fill", ACCENT, "-pointsize", "120", "-annotate", "+0-120", _esc(big),
                "-fill", INK, "-pointsize", "72", "-annotate", "+0+20", _esc(title),
                "-fill", MUTED, "-pointsize", "34", "-annotate", "+0+110", _esc(sub), out])
        return out

    def panel(self, out: Path, image: Path, w: int, h: int, bg: str, label: str = "") -> Path:
        command: list[str | Path] = [image, "-resize", f"{w}x{h}", "-background", bg,
                                     "-gravity", "center", "-extent", f"{w}x{h}"]
        if label:
            command += [*_font(), "-gravity", "SouthWest", "-fill", MUTED, "-pointsize", "22",
                        "-annotate", "+14+10", _esc(label)]
        magick([*command, out])
        return out

    def compose(self, out: Path, head: Path, content: Path) -> Path:
        magick([head, content, "-geometry", f"+{CX}+{CY}", "-composite", out])
        return out

    def still(self, name: str, png: Path, duration: float) -> tuple[Path, float]:
        out = self.clips / f"{name}.mp4"
        ffmpeg(["-loop", "1", "-framerate", FPS, "-t", f"{duration + FADE:.3f}", "-i", png,
                "-vf", f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                       f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color={BG}",
                "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-r", FPS, out])
        return out, duration

    def move(self, name: str, head: Path, seq: Path, count: int, hold0: float,
             hold1: float) -> tuple[Path, float]:
        """The header with a content sequence of ``count`` frames overlaid, first and last held."""
        out = self.clips / f"{name}.mp4"
        duration = hold0 + count / FPS + hold1
        ffmpeg(["-loop", "1", "-framerate", FPS, "-i", head, "-framerate", FPS,
                "-i", seq / "f%03d.png", "-filter_complex",
                f"[1]tpad=start_mode=clone:start_duration={hold0}:stop_mode=clone:"
                f"stop_duration={hold1 + FADE}[c];[0][c]overlay={CX}:{CY}:shortest=1,"
                "format=yuv420p", "-t", f"{duration + FADE:.3f}", "-c:v", "libx264",
                "-crf", "18", "-r", FPS, out])
        return out, duration


def _kind(frame: dict[str, Any], previous: str) -> str:
    changed = frame["changed"]
    if any(key.endswith(".kicad_sch") for key in changed):
        return "sch"
    if any(key.endswith(".kicad_pcb") for key in changed):
        return "pcb"
    return previous


def _board_key(frame: dict[str, Any], previous: str | None) -> str | None:
    """The board a step shows: a changed candidate, else the changed project board."""
    boards = [key for key in frame["changed"] if key.endswith(".kicad_pcb")]
    boards.sort(key=lambda key: not key.endswith("candidate.kicad_pcb"))
    return boards[0] if boards else previous


def _steps(frames: list[dict[str, Any]], storyboard: dict[str, Any]) -> list[dict[str, Any]]:
    by_name = {frame["name"]: frame for frame in frames}
    if "steps" not in storyboard:
        return [{"frame": frame, "caption": frame["tool"]} for frame in frames[1:]]
    steps = []
    for step in storyboard["steps"]:
        if step["frame"] not in by_name:
            raise KicadAutoError("invalid_demo_storyboard",
                                 "a storyboard step names a frame the recording does not have",
                                 frame=step["frame"])
        steps.append({**step, "frame": by_name[step["frame"]]})
    return steps


def _region(board: Path) -> list[float] | None:
    box = read_pcb_graph(board)["board"]["outline_bbox"]
    if not box:
        return None
    return [box["min_x_mm"] - 2, box["min_y_mm"] - 2, box["max_x_mm"] + 2, box["max_y_mm"] + 2]


def render_video(project: Path, out: Path | None = None) -> dict[str, Any]:
    status = recording_status(project)
    home = Path(status["recording_dir"])
    root = home.parent.parent
    storyboard_path = home / "storyboard.json"
    storyboard = read_json_object(storyboard_path) if storyboard_path.is_file() else {}
    if storyboard and storyboard.get("schema_version") != STORYBOARD_SCHEMA:
        raise KicadAutoError("invalid_demo_storyboard", f"the storyboard must be {STORYBOARD_SCHEMA}",
                             storyboard=str(storyboard_path))
    frames = list_frames(project)
    steps = _steps(frames, storyboard)
    r = _Renderer(root, home / "video")
    # The mp4 goes beside the project, not under the hidden, git-ignored recording state where
    # the clips and render cache stay: a deliverable must survive a closed client and be found.
    out = out or root / "video" / f"{r.stem}-demo.mp4"

    # Classify every frame in order, so a step knows its kind and its board even when the
    # storyboard skipped the frame that changed it.
    kind, board_key, kinds, boards = "sch", None, {}, {}
    for frame in frames:
        kind = _kind(frame, kind)
        board_key = _board_key(frame, board_key)
        kinds[frame["name"]], boards[frame["name"]] = kind, board_key
    sch_steps = [step for step in steps if kinds[step["frame"]["name"]] == "sch"]
    pcb_steps = [step for step in steps if kinds[step["frame"]["name"]] == "pcb"
                 and boards[step["frame"]["name"]]]

    raster = {step["frame"]["name"]: r.schematic(step["frame"]) for step in sch_steps}
    overview = None
    if sch_steps:
        last = raster[sch_steps[-1]["frame"]["name"]]
        img_w, img_h = map(int, magick(["identify", "-format", "%w %h", last]).split())
        content = [r.bbox(raster[step["frame"]["name"]]) for step in sch_steps]
        overview = r.fit_aspect([min(b[0] for b in content) - 150, min(b[1] for b in content) - 150,
                                 max(b[2] for b in content) + 150, max(b[3] for b in content) + 150],
                                img_w, img_h)

    staged = {step["frame"]["name"]: r.board(step["frame"], boards[step["frame"]["name"]])
              for step in pcb_steps}
    regions = {name: _region(board) for name, board in staged.items()}

    S = r.slides
    title = storyboard.get("title", "kicad-auto")
    clips = [r.still("000-title", r.card(S / "000-title.png", title,
                                         storyboard.get("subtitle", r.stem),
                                         storyboard.get("tagline", "")), 3.5)]
    previous = None
    for index, step in enumerate(steps, 1):
        frame = step["frame"]
        name = frame["name"]
        if "section" in step:
            section = step["section"]
            clips.append(r.still(f"{name}-0", r.card(S / f"{name}-card.png", section.get("number", ""),
                                                     section["title"], section.get("subtitle", "")), 2.0))
        counter = f"{index} / {len(steps)}"
        detail = f"step {frame['frame']:04d}  |  {frame['tool']}"
        if kinds[name] == "sch":
            head = r.header(S / f"{name}-head.png", step.get("label", "SCHEMATIC"),
                            step["caption"], detail, counter)
            zoom = None
            if previous is not None and step.get("zoom", True):
                zoom = r.change_box(raster[previous], raster[name])
            if zoom:
                zoom = r.fit_aspect([zoom[0] - 300, zoom[1] - 300, zoom[2] + 300, zoom[3] + 300],
                                    img_w, img_h, min_w=2600)
                if zoom[2] - zoom[0] > 0.6 * (overview[2] - overview[0]):
                    zoom = None
            seq = r.cache / "seq" / name
            seq.mkdir(parents=True, exist_ok=True)
            if zoom:
                count = int(0.9 * FPS)
                path = [[o + (z - o) * (0.5 - 0.5 * math.cos(math.pi * t / (count - 1)))
                         for o, z in zip(overview, zoom)] for t in range(count)]
                r.crops(raster[name], path, [seq / f"f{t:03d}.png" for t in range(count)])
                clips.append(r.move(name, head, seq, count, 1.0, 2.4))
            else:
                r.crops(raster[name], [overview], [seq / "f000.png"])
                clips.append(r.still(name, r.compose(S / f"{name}.png", head, seq / "f000.png"), 2.6))
            previous = name
        elif name in staged:
            board, region = staged[name], regions[name]
            head = r.header(S / f"{name}-head.png", step.get("label", "PCB"), step["caption"],
                            detail, counter)
            if region:
                left = r.panel(S / f"{name}-l.png", r.render_3d(board, r.cache / "3d" / f"{name}.png",
                                                                1780, 1700),
                               890, CH, "#000000", "3D  (KiCad)")
                right = r.panel(S / f"{name}-r.png",
                                r.render_copper(board, r.cache / "copper" / f"{name}.png", region,
                                                ["B.Cu", "F.Cu"]),
                                890, CH, "#001523", "Copper  F.Cu / B.Cu")
                content_png = S / f"{name}-c.png"
                magick(["-size", f"{CW}x{CH}", f"xc:{BG}", left, "-geometry", "+0+0", "-composite",
                        right, "-geometry", f"+{CW - 890}+0", "-composite", content_png])
            else:
                content_png = r.panel(S / f"{name}-c.png",
                                      r.render_3d(board, r.cache / "3d" / f"{name}-wide.png", 3600, 1700),
                                      CW, CH, "#000000", "3D  (KiCad)")
            clips.append(r.still(name, r.compose(S / f"{name}.png", head, content_png), 3.0))

    if pcb_steps:
        final_name = pcb_steps[-1]["frame"]["name"]
        final, region = staged[final_name], regions[final_name]
        if region:
            layers = read_pcb_graph(final)["board"]["copper_layers"]
            ending = storyboard.get("fabrication", {})
            if ending:
                clips.append(r.still("900-card", r.card(S / "900-card.png", ending.get("number", ""),
                                                        ending.get("title", "Fabrication"),
                                                        ending.get("subtitle", "")), 2.0))
            width = (CW - 13 * (len(layers) - 1)) // len(layers)
            tiles = [r.panel(S / f"fab-{k}.png",
                             r.render_copper(final, r.cache / "fab" / f"{layer}.png", region,
                                             [layer], zones=True),
                             width, 380, "#001523", layer) for k, layer in enumerate(layers)]
            fab = S / "fab-c.png"
            magick(["-size", f"{CW}x{CH}", f"xc:{BG}",
                    *sum([[tile, "-geometry", f"+{k * (width + 13)}+235", "-composite"]
                          for k, tile in enumerate(tiles)], []), fab])
            head = r.header(S / "901-head.png", "COPPER", ending.get("caption", "Copper layers"),
                            ending.get("detail", ""), "")
            clips.append(r.still("901-fab", r.compose(S / "901.png", head, fab), 4.0))
        hero = r.render_3d(final, r.cache / "3d" / "hero.png", 1920, 1080, "--rotate", "-38,0,28",
                           "--perspective", "--floor", "--zoom", "0.95")
        clips.append(r.still("950-hero", hero, 4.0))
    end = storyboard.get("end", {})
    clips.append(r.still("999-end", r.card(S / "999-end.png", end.get("title", "Done"),
                                           end.get("subtitle", ""),
                                           end.get("detail", f"{len(steps)} recorded steps")), 4.0))

    command: list[str | Path] = []
    for clip, _ in clips:
        command += ["-i", clip]
    chain, last, offset = [], "[0:v]", 0.0
    for k in range(1, len(clips)):
        offset += clips[k - 1][1]
        chain.append(f"{last}[{k}:v]xfade=transition=fade:duration={FADE}:offset={offset:.3f}[v{k}]")
        last = f"[v{k}]"
    chain.append(f"{last}format=yuv420p[out]")
    out.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg([*command, "-filter_complex", ";".join(chain), "-map", "[out]", "-c:v", "libx264",
            "-crf", "18", "-preset", "medium", "-r", FPS, "-movflags", "+faststart", out])
    return {"video": str(out), "clips": len(clips), "steps": len(steps),
            "seconds": round(sum(duration for _, duration in clips), 1),
            "capture_errors": status["capture_errors"]}


def _frames_listing(project: Path) -> list[dict[str, Any]]:
    return [{"frame": frame["name"], "tool": frame["tool"], "changed": frame["changed"]}
            for frame in list_frames(project)]


def demo_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="demo_video.py", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("start", "start recording the project (frame 0000-start)"),
                       ("stop", "stop recording"),
                       ("status", "recording status, frame count and capture errors"),
                       ("frames", "every frame: its tool and the files it changed")):
        commands.add_parser(name, help=text).add_argument("project", type=Path,
                                                          help=".kicad_pro or project directory")
    render = commands.add_parser("render", help="render the recording to an mp4")
    render.add_argument("project", type=Path)
    render.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "render":
            result: Any = render_video(args.project, args.out)
        else:
            result = {"start": start_recording, "stop": stop_recording,
                      "status": recording_status, "frames": _frames_listing}[args.command](args.project)
    except KicadAutoError as exc:
        print(json.dumps({"ok": False, "error_code": exc.code, "message": exc.message,
                          **exc.reason}, ensure_ascii=False, default=str))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return 0


__all__ = ["render_video", "demo_main", "STORYBOARD_SCHEMA"]
