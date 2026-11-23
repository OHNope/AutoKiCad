# Storyboard

`.kicad-auto/demo-recording/storyboard.json` decides what the video shows. Without it, every frame
after `0000-start` is shown, captioned by its tool name.

```json
{
  "schema_version": "kicad_auto_demo_storyboard.v1",
  "title": "kicad-auto",
  "subtitle": "Stamp-P4 camera recorder, main board",
  "tagline": "Requirements to schematic, PCB and Gerber  |  build 612721e",
  "steps": [
    {"frame": "0001-create_schematic", "caption": "Empty schematic and project created",
     "section": {"number": "1", "title": "Schematic",
                 "subtitle": "From written requirements to a reviewed KiCad schematic"}},
    {"frame": "0014-apply_schematic_edit_transaction",
     "caption": "Net labels: SDMMC, CAN, UART, boot and reset"},
    {"frame": "0042-route_pcb_workspace_special", "label": "PCB",
     "caption": "CAN_H / CAN_L routed as a coupled pair: 0.14 mm skew, no vias"}
  ],
  "fabrication": {"number": "4", "title": "Gerber and drill", "subtitle": "kicad-cli export",
                  "caption": "Every copper layer of the published board",
                  "detail": "11 Gerber layers + Excellon PTH/NPTH"},
  "end": {"title": "Done", "subtitle": "DRC 0  |  unconnected 0  |  schematic parity 0",
          "detail": "31 recorded steps"}
}
```

- `steps` lists the shown frames in order, by the names `demo_video.py frames` prints. A frame
  left out is not lost: the files are cumulative, so the next shown step includes its change.
  Show one step per change worth seeing and fold small edits into the step that completes them.
- A step is a schematic step when its frame, or the last frame before it that changed anything,
  changed a `.kicad_sch`; otherwise it is a board step and shows the board that changed (a
  workspace candidate before the project board).
- What a step animates comes from the diff against the previous shown step, so a caption should
  describe the folded change as a whole. A schematic step is played from the objects that
  changed: the camera stops where objects appeared or changed (up to three places, then pulls
  back to all of them), moved objects slide from their old place, and removed ones fade; a
  board step plays out its outline,
  new parts with their ratsnest and the netlist, placement, pours, new copper net by net (the
  routed nets and their lengths are listed beside the board) and new stitching vias. A board
  step that changed no copper (publication) shows the KiCad 3D render.
- Timing is set by the renderer, not the storyboard: a step plays slower the more it changed
  (up to a fixed bound), then holds its caption for about one second per 20 characters. Nets
  that own a plane are drawn in their plane's colour, other nets in the accent colour.
- `label` overrides the corner label (`Schematic` or `PCB`). `zoom: false` keeps a schematic step
  on the whole drawing instead of moving onto what changed; use it for steps that change the
  whole sheet (placing every symbol, frames, field placement).
- `section` puts a title card before its step.
- `fabrication` adds a card before the copper layers of the last board, shown pulled apart as
  a stack; without it the stack is shown untitled. The stack and the 3D hero shot appear
  whenever the run has a board with an outline.
- Only the root sheet of a hierarchical schematic is shown.
