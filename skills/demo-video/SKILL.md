---
name: demo-video
description: Record a kicad-auto run (requirements → schematic → PCB → Gerber) frame by frame and render it into a replay video (1080p for test renders, 4K for the release) — kicad-auto records every tool call that changed the project's schematic, board or a PCB workspace candidate, and the render step turns the chosen frames into an animated replay: the camera follows each schematic change object by object (new parts sweep in, moved parts slide, removed ones fade), the board is drawn and every change played out (parts and ratsnest with the netlist, placement gliding, pours sweeping in, nets drawn on from highlighted pins), then the copper layers pulled apart and a KiCad 3D hero shot. Use when the user wants a demo, promo or replay video of a board being designed with kicad-auto.
---

# Demo Video

kicad-auto records the frames itself: once a project is recording, every tool call that changes
the project's schematic sheets, `.kicad_pcb`, `.kicad_pro` or a PCB generation workspace
candidate leaves one frame under `<project>/.kicad-auto/demo-recording/frames/`, named
`NNNN-<tool>`. Dry runs, plans, reads and refused applies change nothing and leave no frame. The
run itself uses the ordinary skills (sch-generation, sch-review, pcb-generation, pcb-review) over
MCP or the CLI; this skill only starts the recording, writes the storyboard and renders.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

## Workflow

1. **Clean inputs.** Make a new project directory holding only the run's inputs (the
   requirements prompt, `sources/` datasheets, the fabrication profile) and commit them as its
   root commit. Nothing from an earlier run (libraries, preferences, reports) may be in it.
2. **Shakedown.** Run the whole flow once in a scratch copy, without recording, until it reaches
   Gerber. Fix every kicad-auto problem it exposes on kicad-auto `main` first.
3. **Recording run, in its own session.** From the clean root commit:
   `python3 scripts/demo_video.py start <project>.kicad_pro` (for a new project, the file the run
   will create), then run the flow straight
   through. A kicad-auto fix needed mid-run means: fix it on `main`, delete
   `.kicad-auto/demo-recording/`, reset the project to the root commit and record again, so
   every frame comes from one build. When resetting, keep files the user put in the directory.
4. **Stop and check.** `python3 scripts/demo_video.py stop <project>.kicad_pro`, then `status`:
   `capture_errors` must be 0. `frames` lists every frame with its tool and changed files.
5. **Storyboard.** Write `.kicad-auto/demo-recording/storyboard.json`
   ([storyboard.md](references/storyboard.md)): which frames are shown, a caption for each, the
   section cards and the ending. Every number in a caption comes from that step's receipt or the
   final review, never from memory.
6. **Render and deliver.** `python3 scripts/demo_video.py render <project>.kicad_pro`
   (it needs kicad-cli, inkscape, ImageMagick `magick` and `ffmpeg`; KiCad renders are cached,
   so a storyboard edit only redraws the frames). Every test render is 1080p, the default;
   only the release render takes `--resolution 4k`. The video is written to
   `<project>/video/<project>-demo-<resolution>.mp4` (`--out` names another path); the render
   cache stays under the recording. A first render takes minutes at 1080p and tens of minutes
   at 4K; run it in the background. A stop with `demo_layers_mismatch` means a
   schematic step's layers did not add up to KiCad's own render: fix the renderer on `main`,
   never work around it in the storyboard. Watch it through, then send the mp4 to the user.

## Hard rules

- Never edit, add or delete anything under `frames/` by hand; a missing or wrong frame means
  recording again.
- A delegated step that hands back mid-run is acted on at once; a run that waits for a reply
  nobody sends stalls.
- The demo project is committed locally and never pushed unless the user asks.
