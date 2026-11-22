# PCB Review Providers

## Project-owned provider

Prefer a project-owned structured evidence collector for stable board object refs, DRC mapping,
geometry, tracks, vias, zones, renders, and round-trip checks. Missing capabilities must remain
explicit required-check gaps; do not parse the full board in an agent prompt as the normal path.

The board graph is the package's own `pcb_graph.v1` (`pcb_graph.json`, the same graph PCB
generation uses): footprints with envelopes, pads, nets, tracks, arcs, vias, zones, keepouts, board
edges and relations, with `source.sha256` binding the artifact to the reviewed snapshot.

`evaluate_pcb_route_quality` metrics are deterministic track/via geometry — not field solving,
impedance, thermal behaviour, or manufacturing sign-off. Treat a high score as a ranking signal and
a prompt to look, never as a defect verdict on its own. With
`parallel_criterion="stackup_relative"` the nearest copper neighbour is not necessarily the return
plane, so the result is still a spacing guideline.

The same tool's default `footprint_wraps` block (`pcb_footprint_wrap.v1`) flags a net whose track
hugs a footprint at clearance over a third of its pad-hull ring and around a corner — usually a part
placed or turned so that it blocks the net. `pcb-review run` runs the same detector and
records each wrap as a `non_blocking` `pcb.routing.footprint_wrap.<ref>.net-<code>` item (shadow
provider `pcb_footprint_wrap`); the repair decision follows the "Footprint wraps" loop of pcb-generation
`references/routing-tool-semantics.md`.

## DRC and schematic parity

`pcb-review run` runs `kicad-cli pcb drc --severity-all` through kicad-auto-mcp's kicad-cli
adapter (`pcb_drc_report`; the executable is the one on `PATH`, else the standard KiCad install),
so the release gate is never weaker than the DRC PCB generation runs on its own candidates. It
checks the staged `.kicad_dru` with KiCad's own loader first and records the verdict as
`custom_rules` in the DRC envelope.

The DRC runs on a scratch copy of the board under its own basename, with the `.kicad_pro`,
`.kicad_dru` and library tables from beside the board, so rules and libraries resolve as they would
in place. When init bound a schematic, the copy also gets that schematic as `<board stem>.kicad_sch`
plus its sub-sheets, and the same run adds `--schematic-parity` for `pcb.schematic.parity`. The
JSON's `schematic_parity` list is always present, even when KiCad could not load the schematic, so
it is only evidence when kicad-cli's console count (`Found N schematic parity issues`) is present
and agrees with it.

## Board checks and region triage

`run_board_checks` (`pcb_board_checks.json`, provider `kicad_auto_mcp.run_board_checks`) is the
qualified provider for the eleven signal-path, reference-plane, stackup and power-via checks. It reads
the same inputs the dependency fingerprint hashes: the board graph, the declared stackup, and the
semantic handoff through the one fail-closed semantic reader. The reference net under a signal is
the filled copper on the adjacent layer at that point, never a layer role, so a mixed-net plane, a
split pour and a 2-layer board are each judged by the copper that is there; samples inside the
signal's own antipads are not gaps. A layer transition passes only on the same plane, across two
same-net planes joined by a via within the policy radius that touches both fills, or across two
nets with an evidenced coupling path; a nearby same-net via alone never passes, and a side with no
reference copper is `unknown`. The post-fill analysis runs for every plane net, and its islands and
necks fold into `pcb.reference_plane.via_slot`. Each check returns per-object findings with
`outcome` (`fail`/`unknown`), `level`, `exceedance` and `bbox_mm` (`null` for a board-level
finding).

`pcb.signal_path.match_group` sums copper delay at each layer’s microstrip or stripline rate
from the stackup. With no stackup it assumes 6.0 ps/mm on outer layers and 7.0 ps/mm on inner
layers. Each via contributes its barrel span in mm × 7.0 ps/mm. Relative to the reference member,
uncertainty is the copper uncertainty fraction (4% for stackup-derived rates, 15% for assumed
rates) × |Δcopper delay| + 0.5 × |Δvia delay| + internal skew. Equal-span vias share the same delay estimate, so their contribution is proportional to
the difference in counts.

`pcb_board_checks.v2` reports one `pcb.reference_plane.via_slot.<lowest via ID>` per
connected group of narrow antipad webs, unioned across plane layers and plane nets. Its
measurements give the affected planes, via IDs, minimum web and any qualifying slot length.
The group keeps the worst layer exceedance, including the crossing multiplier. Post-fill
islands and necks retain separate findings.

The region triage (`pcb_review_triage.json`) reads the routing-review per-net confidence and folds
in electrical deductions; when the review binary is not built it ranks without it and says so in
`route_quality_error` and the residual risks. Renders need kicad-cli and inkscape; a missing renderer leaves an `error` on that render and a residual risk, never a gate
change, because ranking and renders are the model's input, not gate evidence.

## Connectivity authority

`pcb.connectivity.complete` is compiled from two providers (precedence: SKILL.md workflow step 4):

| Provider | Qualifies | Notes |
|---|---|---|
| `kicad_cli.pcb_drc` `unconnected_items` | Every net, including zone and arc copper | Authority. Computed over the board's **saved** copper. |
| `pcb_connectivity_analysis` (as `report_pcb_open_connections`) | Every net's copper-connected pad components | Independent corroborator; names the open connections for repair intent. Written to `pcb_connectivity.json` (`pcb_connectivity_report.v2`). |

The analyzer's required connections are the minimal spanning edges over a net's copper-connected
pad components, so a connection joined by a through-hole pad, redundant copper or a pour is not
open.

## Evidence qualification

A provider/check binding covers a required check only when all are true:

1. The provider version and live input schema are recorded.
2. The input board/config hashes match the reviewed snapshot.
3. The output identifies the affected rule and objects or supplies deterministic global evidence.
4. The evidence level meets the registry requirement.
5. Side effects are absent or confined to an audited isolated copy.
6. The binding is marked `qualified`, not `shadow`.

Successful process exit, an empty finding list, a provider-level PASS, or installation alone never
constitutes coverage.
