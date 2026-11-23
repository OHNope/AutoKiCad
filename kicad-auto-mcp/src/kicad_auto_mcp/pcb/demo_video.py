"""Render a demo recording into a replay video, and the ``demo_video`` command line.

Each shown step is one recorded frame.  Schematic steps share one camera over the sheet (dark
theme): it pushes into what changed, spotlights it and wipes the new ink in
(``demo_sch_view``).  Board steps share one drawn board: the diff between recorded states is
played out -- outline, parts popping in with the ratsnest and netlist, placement gliding,
pours sweeping in, nets drawn on from their pins -- with the KiCad 3D render where a step ends
in a finished look (``demo_board_view``).  The video opens on a title card, puts a card before
each section, and closes with the copper layers pulled apart, a 3D hero shot and an end card.

Which frames are shown, their captions and section cards come from the storyboard
(``.kicad-auto/demo-recording/storyboard.json``); without one every frame is shown, captioned by
its tool.  KiCad renders are cached under ``video/cache``; frames are drawn with Pillow and
streamed into one ffmpeg encode.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from ..core.cli import run_kicad_cli
from ..core.demo_recording import (
    RECORDING_DIR,
    frame_files,
    list_frames,
    recording_status,
    start_recording,
    stop_recording,
)
from ..core.errors import KicadAutoError
from ..core.fileio import read_json_object
from ..core.media import FfmpegPipe, ffmpeg, magick, rasterize_svg, svg_drawing_box
from .demo_board_model import BoardState
from .demo_board_view import BoardStory, layer_stack
from .demo_canvas import (
    CH,
    CW,
    FPS,
    H,
    Header,
    W,
    canvas,
    draw_header,
    draw_progress,
    end_card,
    ken_burns,
    place_card,
    reading_time,
    section_card,
    smooth,
    title_card,
    vignette,
)
from .demo_sch_model import diff as sheet_diff
from .demo_sch_model import items as sheet_objects
from .demo_sch_view import Box, SchematicStory, Sheet, darken

SCH_SCALE = 3.5           # raster px per SVG document px (an A2 sheet is about 7900 px wide)
SCH_MARGIN = 20.0         # document px of air around everything drawn
SVG_PX_PER_MM = 96 / 25.4  # kicad-cli SVG document px per sheet millimetre
PAPER = "rgb(245,244,239)"
FADE = 0.45
STORYBOARD_SCHEMA = "kicad_auto_demo_storyboard.v1"


class _Renderer:
    """Stages recorded files as scratch projects and caches the KiCad renders of them."""

    def __init__(self, root: Path, out_dir: Path) -> None:
        self.root = root
        self.stem = read_json_object(root / RECORDING_DIR / "recording.json")["project"]
        self.cache = out_dir / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)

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

    def render_3d(self, board: Path, out: Path, width: int, height: int, *extra: str) -> Path:
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            run_kicad_cli("pcb_render", ["pcb", "render", "--side", "top", "--preset",
                                         "follow_pcb_editor", "--quality", "high",
                                         "--background", "opaque", "-w", str(width),
                                         "-h", str(height), *extra, "-o", str(out), str(board)],
                          timeout_s=600)
        return out

    def _schematic_svgs(self, frame: dict[str, Any]) -> tuple[Path, Path]:
        """The root sheet of ``frame`` exported as drawn, and its content alone (no drawing
        sheet, no background) for measuring what is drawn."""
        files = {key: path for key, path in frame_files(frame).items()
                 if key.endswith((".kicad_sch", ".kicad_pro")) and not key.startswith(
                     (".kicad-auto/", "external/"))}
        directory = self.cache / "sch-src" / frame["name"]
        self._stage(directory, files)
        sheet = str(directory / f"{self.stem}.kicad_sch")
        drawn, content = directory / "svg", directory / "svg-content"
        if not (drawn / f"{self.stem}.svg").exists():
            run_kicad_cli("sch_export_svg", ["sch", "export", "svg", "-o", str(drawn), sheet])
        if not (content / f"{self.stem}.svg").exists():
            run_kicad_cli("sch_export_svg", ["sch", "export", "svg", "-e", "--no-background-color",
                                             "-o", str(content), sheet])
        return drawn / f"{self.stem}.svg", content / f"{self.stem}.svg"

    def sheet_source(self, frame: dict[str, Any]) -> Path:
        """The staged root sheet of ``frame``."""
        self._schematic_svgs(frame)
        return self.cache / "sch-src" / frame["name"] / f"{self.stem}.kicad_sch"

    def schematics(self, frames: list[dict[str, Any]]
                   ) -> tuple[dict[str, tuple[Path, Box | None, Box]], Callable[[Box], Box]]:
        """Each frame's root sheet as a dark raster, with its content box and its sheet box.

        Every raster covers one shared area, the union of all that any frame draws (content
        placed beyond the sheet included), at one scale, so frames line up whatever their paper
        size.  Boxes are in raster pixels; the content box is None for a sheet with nothing on it.
        Also returns the map from sheet millimetres to raster pixels.
        """
        svgs = {frame["name"]: self._schematic_svgs(frame) for frame in frames}
        drawn = {name: svg_drawing_box(pair[0]) for name, pair in svgs.items()}
        content = {name: svg_drawing_box(pair[1]) for name, pair in svgs.items()}
        boxes = [box for box in drawn.values() if box]
        x0, y0 = min(b[0] for b in boxes) - SCH_MARGIN, min(b[1] for b in boxes) - SCH_MARGIN
        x1, y1 = max(b[2] for b in boxes) + SCH_MARGIN, max(b[3] for b in boxes) + SCH_MARGIN
        area = f"{x0:.2f}:{y0:.2f}:{x1:.2f}:{y1:.2f}"
        key = hashlib.sha256(area.encode()).hexdigest()[:12]

        def px(box: tuple[float, float, float, float] | None) -> Box | None:
            return None if box is None else tuple((v - o) * SCH_SCALE for v, o in
                                                  zip(box, (x0, y0, x0, y0)))  # type: ignore[return-value]

        out = {}
        for name, (svg, _) in svgs.items():
            light = self.cache / "sch" / key / f"{name}.png"
            if not light.exists():
                light.parent.mkdir(parents=True, exist_ok=True)
                rasterize_svg(svg, light, round((x1 - x0) * SCH_SCALE), f"--export-area={area}",
                              "--export-background=white", "--export-background-opacity=1")
                magick([light, "-fuzz", "1%", "-fill", "white", "-opaque", PAPER, light])
            out[name] = (darken(light, self.cache / "sch-dark" / key / f"{name}.png"),
                         px(content[name]), px(drawn[name]))  # type: ignore[arg-type]

        def from_mm(box: Box) -> Box:
            return px(tuple(v * SVG_PX_PER_MM for v in box))  # type: ignore[arg-type,return-value]

        return out, from_mm


@dataclass
class _Shot:
    duration: float
    draw: Callable[[float, Image.Image | None], Image.Image]   # (t, last frame before) -> image
    header: Header | None = None
    content: bool = True        # ``draw`` gives the card's content, not a whole frame
    fade_in: bool = False
    section: bool = False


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


def render_video(project: Path, out: Path | None = None) -> dict[str, Any]:
    status = recording_status(project)
    home = Path(status["recording_dir"])
    root = home.parent.parent
    storyboard_path = home / "storyboard.json"
    storyboard = read_json_object(storyboard_path) if storyboard_path.is_file() else {}
    if storyboard and storyboard.get("schema_version") != STORYBOARD_SCHEMA:
        raise KicadAutoError("invalid_demo_storyboard", f"the storyboard must be {STORYBOARD_SCHEMA}",
                             storyboard=str(storyboard_path))
    frames_ = list_frames(project)
    steps = _steps(frames_, storyboard)
    r = _Renderer(root, home / "video")
    # The mp4 goes beside the project, not under the hidden, git-ignored recording state where
    # the render cache stays: a deliverable must survive a closed client and be found.
    out = out or root / "video" / f"{r.stem}-demo.mp4"

    # Classify every frame in order, so a step knows its kind and its board even when the
    # storyboard skipped the frame that changed it.
    kind, board_key, kinds, boards = "sch", None, {}, {}
    for frame in frames_:
        kind = _kind(frame, kind)
        board_key = _board_key(frame, board_key)
        kinds[frame["name"]], boards[frame["name"]] = kind, board_key
    sch_steps = [step for step in steps if kinds[step["frame"]["name"]] == "sch"]
    pcb_steps = [step for step in steps if kinds[step["frame"]["name"]] == "pcb"
                 and boards[step["frame"]["name"]]]

    sch_story = None
    sheets: dict[str, Sheet] = {}
    layout: dict[str, tuple[Path, Box | None, Box]] = {}
    if sch_steps:
        first = next(frame for frame in frames_
                     if any(key.endswith(".kicad_sch") for key in frame_files(frame)))
        layout, from_mm = r.schematics([first, *(step["frame"] for step in sch_steps
                                                 if step["frame"]["name"] != first["name"])])
        sheets = {name: Sheet(path) for name, (path, _, _) in layout.items()}
        sch_story = SchematicStory(sheets[first["name"]], layout[first["name"]][2], from_mm,
                                   SCH_SCALE * SVG_PX_PER_MM)
        sheet_items = sheet_objects(r.sheet_source(first))
    board_story = BoardStory()
    staged = {step["frame"]["name"]: r.board(step["frame"], boards[step["frame"]["name"]])
              for step in pcb_steps}

    title = storyboard.get("title", "kicad-auto")
    subtitle, tagline = storyboard.get("subtitle", r.stem), storyboard.get("tagline", "")
    shots = [_Shot(3.6, lambda t, _: title_card(t, 3.6, title, subtitle, tagline), content=False)]

    def card(duration: float, spec: dict[str, Any], default: str) -> _Shot:
        return _Shot(duration, lambda t, back: section_card(t, duration, back if back is not None else canvas(),
                                                           spec.get("number", ""), spec.get("title", default),
                                                           spec.get("subtitle", "")),
                     content=False, section=True)

    shown_kind = None
    for index, step in enumerate(steps, 1):
        frame = step["frame"]
        name = frame["name"]
        if "section" in step:
            shots.append(card(2.6, step["section"], ""))
            shown_kind = None
        hold = reading_time(step["caption"])
        detail = f"step {frame['frame']:04d}  ·  {frame['tool']}"
        counter = f"{index:02d} / {len(steps):02d}"
        if kinds[name] == "sch" and sch_story is not None:
            _, content, page = layout[name]
            current = sheet_objects(r.sheet_source(frame))
            duration, draw = sch_story.step(sheets[name], sheet_diff(sheet_items, current), content, page,
                                            step.get("zoom", True), hold)
            sheet_items = current
            label = step.get("label", "Schematic")
        elif name in staged:
            board = staged[name]
            state = BoardState.read(board)
            duration, draw = board_story.step(
                state, hold, lambda board=board, name=name: r.render_3d(board, r.cache / "3d" / f"{name}-top.png", CW, CH))
            label = step.get("label", "PCB")
        else:
            continue
        shots.append(_Shot(duration, lambda t, _, draw=draw: draw(t),
                           Header(label, step["caption"], detail, counter),
                           fade_in=shown_kind != kinds[name]))
        shown_kind = kinds[name]

    if pcb_steps:
        final = staged[pcb_steps[-1]["frame"]["name"]]
        state = BoardState.read(final)
        if state.outline:
            ending = storyboard.get("fabrication", {})
            if ending:
                shots.append(card(2.6, ending, "Fabrication"))
            stack = layer_stack(state, 6.0)
            shots.append(_Shot(6.0, lambda t, _: stack(t),
                               Header("Copper", ending.get("caption", "Copper layers"),
                                      ending.get("detail", ""), ""), content=False, fade_in=True))
        hero = Image.open(r.render_3d(final, r.cache / "3d" / "hero.png", W, H, "--rotate", "-38,0,28",
                                      "--perspective", "--floor", "--zoom", "0.95")).convert("RGBA")
        shade = vignette()

        def hero_frame(t: float, _: Image.Image | None) -> Image.Image:
            image = ken_burns(hero, t, 4.5)
            image.alpha_composite(shade)
            return image

        shots.append(_Shot(4.5, hero_frame, content=False, fade_in=True))
    end = storyboard.get("end", {})
    end_title, end_sub = end.get("title", "Done"), end.get("subtitle", "")
    end_detail = end.get("detail", f"{len(steps)} recorded steps")
    shots.append(_Shot(4.5, lambda t, _: end_card(t, 4.5, end_title, end_sub, end_detail),
                       content=False, fade_in=True))

    seconds = _encode(shots, out, r.cache / "segments")
    return {"video": str(out), "shots": len(shots), "steps": len(steps), "seconds": round(seconds, 1),
            "capture_errors": status["capture_errors"]}


class _Timeline:
    """Frames of the whole video, composed shot by shot (card, chrome, progress, fades)."""

    def __init__(self, shots: list[_Shot]) -> None:
        self.shots = shots
        self.counts = [max(1, round(shot.duration * FPS)) for shot in shots]
        self.starts = [sum(self.counts[:i]) for i in range(len(shots))]
        self.total = sum(self.counts)
        self.marks = [self.starts[i] / self.total for i, shot in enumerate(shots) if shot.section]
        self._final: dict[int, Image.Image] = {}

    def final(self, i: int) -> Image.Image:
        if i not in self._final:
            self._final[i] = self.frame(i, self.counts[i] - 1)
        return self._final[i]

    def frame(self, i: int, k: int) -> Image.Image:
        shot, t = self.shots[i], k / FPS
        before = self.final(i - 1) if i > 0 and (shot.fade_in or not shot.content) else None
        image = shot.draw(t, before)
        if shot.content:
            image = place_card(canvas(), image)
        if shot.header is not None:
            previous = self.shots[i - 1].header if i > 0 and self.shots[i - 1].content else None
            draw_header(image, shot.header, t, previous)
        if shot.content:
            draw_progress(image, (self.starts[i] + k) / self.total, self.marks)
        if shot.fade_in and before is not None and t < FADE:
            image = Image.blend(before, image, smooth(t / FADE))
        return image

    def encode(self, i: int, path: Path) -> None:
        pipe = FfmpegPipe(["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", FPS, "-i", "-",
                           "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p", path])
        try:
            for k in range(self.counts[i]):
                pipe.write(self.frame(i, k).convert("RGB").tobytes())
        finally:
            pipe.close()


_TIMELINE: _Timeline | None = None        # handed to forked workers


def _encode_segment(job: tuple[int, str]) -> None:
    assert _TIMELINE is not None
    _TIMELINE.encode(job[0], Path(job[1]))


def _encode(shots: list[_Shot], out: Path, work: Path) -> float:
    """Encode each shot in a forked worker, then join the segments; returns seconds."""
    global _TIMELINE
    timeline = _Timeline(shots)
    work.mkdir(parents=True, exist_ok=True)
    jobs = [(i, str(work / f"shot-{i:03d}.mp4")) for i in range(len(shots))]
    _TIMELINE = timeline
    try:
        workers = max(1, min(len(jobs), (os.cpu_count() or 2) - 1))
        order = sorted(jobs, key=lambda job: -timeline.counts[job[0]])
        with multiprocessing.get_context("fork").Pool(workers) as pool:
            for _ in pool.imap_unordered(_encode_segment, order):
                pass
    finally:
        _TIMELINE = None
    listing = work / "segments.txt"
    listing.write_text("".join(f"file '{path}'\n" for _, path in jobs), encoding="utf-8")
    out.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg(["-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", "-movflags", "+faststart", out])
    return timeline.total / FPS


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
