# PCB Review Providers

## Project-owned provider

Prefer a project-owned structured evidence collector for stable board object refs, DRC mapping,
geometry, tracks, vias, zones, renders, and round-trip checks. Missing capabilities must remain
explicit required-check gaps; do not parse the full board in an agent prompt as the normal path.

The board graph is the package's own `pcb_graph.v1` (`read_pcb_graph`, the same reader PCB
generation uses): footprints with envelopes, pads, nets, tracks, arcs, vias, zones, keepouts, board
edges and relations, with `source.sha256` binding the artifact to the reviewed snapshot. pcb-review
has no parser of its own.

The graph is a staged artifact, not a conversational payload. Keep only its path/hash and compact
counts in the orchestrator context; use a bounded object/net projection or a hash-verified JSON
Pointer slice for follow-up evidence. Do not repeat the full graph, nested pads, or envelopes after
a worker or generation receipt already binds the same snapshot.

The geometric connectivity corroborator is the package's open-connection analysis
(`open_connection_report`, behind `report_pcb_open_connections`): a net's required connections are
the minimal spanning edges over its copper-connected pad components, so a connection joined by a
through-hole pad, redundant copper or a pour is not open. It is written to `pcb_connectivity.json`
as `pcb_connectivity_report.v2` (`status`, `disconnected_nets`).

`evaluate_pcb_route_quality` is the qualified provider for board-level routing style. It emits
`pcb_route_quality.v1`: total length, via count, bends bucketed by angle, right-angle count,
sub-threshold fragments, parallel foreign-net runs with their edge distance and overlap length,
layer-direction conflict length, and nets whose routed length exceeds their own straight-line MST
lower bound by more than the declared ratio. Pass the project's `style_profile.v1` when one exists so
the layer-axis and via-budget reasons are evaluated against actual design intent.

Its `review_items` drop straight into the report. Each carries `maps_to`, naming the registered
routing factors that could act on the finding, which is what lets a low score become an actionable
repair intent instead of an opinion. Two boundaries are fixed. The routing-style contract items
are `must` and block release: `right_angle_bend` and `non_octilinear_track` (a 90° bend or an
off-45° track). Every other item is `should`/`may`, `non_blocking`, and the score never participates
in the gate. The metrics are deterministic track/via geometry — not field solving, impedance,
thermal behaviour, or manufacturing sign-off. Treat a high score as a ranking signal and a prompt to
look, never as a defect verdict on its own.

The same tool's default `footprint_wraps` block (`pcb_footprint_wrap.v1`) flags a net whose track
hugs a footprint at clearance over a third of its pad-hull ring and around a corner — usually a part
placed or turned so that it blocks the net. `pcb-review run` runs the same detector and
records each wrap as a `non_blocking` `pcb.routing.footprint_wrap.<ref>.net-<code>` item (shadow
provider `pcb_footprint_wrap`); the repair decision follows the pcb-routing "Footprint wraps" loop.

The parallel-run figure needs two qualifications. It exempts identified differential pairs, because
the two polarities of a pair are foreign nets running deliberately close and parallel — exactly the
pattern the check reports — and `differential_pairs.removed_parallel_finding_count` says how many
findings that removed. And it remains a distance measurement: `parallel_criterion` may be switched to
`stackup_relative`, which scales the window by the dielectric height between each copper layer and its
nearest copper neighbour, but that neighbour is not necessarily the return plane and the result is
still a spacing guideline. `stackup_status` reports honestly when the board declares no stackup, in
which case the fixed window applies unchanged.

`evaluate_pcb_differential_pairs` is the qualified provider for differential-pair symmetry and
length. It emits `pcb_diff_pair_quality.v1` with one record per pair: skew, coupled/uncoupled length
and the longest uncoupled span, gap statistics along the coupled run, and per-polarity via count,
layer sequence and bend count. Read the `identification.tier` before reading anything else. A
`name_convention` pair rests on KiCad's net-name suffix rule alone, which is a convention, not a
declaration, and matches supply rails — the analyzer excludes those with a stated reason, and every
excluded net is listed. Items from that tier are observations against an assumed threshold that the
item names, and they never block. Only a `declared` tolerance (a `special_routing_profile.v1` or a
`.kicad_dru` rule) can produce `blocks_release`, and when a `.kicad_dru` rule already covers the
aspect, KiCad's own diff-pair DRC owns that gate and the item complements it instead of duplicating
it. No item carries `maps_to`: no registered routing factor executes differential-pair intent, so the
repair path is `plan_pcb_special_routes` with an evidence-bound profile, not a style-profile tweak.

`pcb-review run` runs `kicad-cli pcb drc --severity-all` through kicad-auto-mcp's kicad-cli
adapter (`pcb_drc_report`; the executable is the one on `PATH`, else the standard KiCad install)
so the release gate is never weaker than the DRC that PCB generation runs on its own candidates. The run is only qualified when
the board's own `.kicad_pro` sits beside it; otherwise KiCad silently applies default rules and the
check is recorded as `shadow`/`unknown` with the assumption spelled out. Likewise kicad-cli exits 0
and drops every custom rule when the `.kicad_dru` does not parse or a condition does not compile;
the run checks the staged rules with KiCad's own loader first, records the verdict as
`custom_rules` in the DRC envelope, and a rejected or unproven file makes `pcb.drc.clean`
`shadow`/`unknown` (`must`) with the parse error as its reason.

The DRC runs on a scratch copy of the board under its own basename, with the `.kicad_pro`,
`.kicad_dru` and library tables from beside the board, so rules and libraries resolve as they would
in place. When init bound a schematic, the copy also gets that schematic as `<board stem>.kicad_sch`
plus its sub-sheets, and the same run adds `--schematic-parity` for `pcb.schematic.parity`. The
JSON's `schematic_parity` list is only evidence when kicad-cli's console count
(`Found N schematic parity issues`) is present and agrees with it.

## Board checks and region triage

`run_board_checks` (`pcb_board_checks.json`, provider `kicad_auto_mcp.run_board_checks`) is the
qualified provider for the ten signal-path, reference-plane, stackup and power-via checks, all
required by the review policy. It reads the same inputs the dependency fingerprint hashes: the
board graph, the declared stackup, and the semantic handoff through the one fail-closed semantic
reader (no handoff: the signal-intent checks are `not_applicable`; an invalid bound handoff stops
the run). The reference net under a signal is the filled copper on the adjacent layer at that
point, never a layer role, so a mixed-net plane, a split pour and a 2-layer board are each judged
by the copper that is there; samples inside the signal's own antipads are not gaps. A
layer transition passes only on the same plane, across two same-net planes joined by a via within
the policy radius that touches both fills, or across two nets with an evidenced coupling path; a
nearby same-net via alone never passes, and a side with no reference copper is `unknown`. The
post-fill analysis runs for every plane net, and its islands and necks fold into
`pcb.reference_plane.via_slot`. Each check returns per-object findings with `outcome`
(`fail`/`unknown`), `level`, `exceedance` and `bbox_mm` (`null` for a board-level finding).
Thresholds come from the review policy and are provisional until calibrated; a policy default
backs at most `should`.

The region triage (`pcb_review_triage.json`) ranks those findings for the model. It reads the
routing-review per-net confidence (`evaluate_route_quality`, Rust) and folds in electrical
deductions; when the review binary is not built it ranks without it and says so in
`route_quality_error` and the residual risks. Renders need kicad-cli, the KiCad pcbnew python and
inkscape; a missing renderer leaves an `error` on that render and a residual risk, never a gate
change, because ranking and renders are the model's input, not gate evidence.

## Connectivity authority

`pcb.connectivity.complete` is compiled from two providers rather than one:

| Provider | Qualifies | Notes |
|---|---|---|
| `kicad_cli.pcb_drc` `unconnected_items` | Every net, including zone and arc copper | Authority. Computed over the board's **saved** copper. |
| `pcb_connectivity_analysis` (`open_connection_report`) | Every net's copper-connected pad components | Independent corroborator; names the open connections for repair intent. |

Verified on KiCad 10.0.4: a zone with no persisted `filled_polygon` yields one unconnected item,
and the same board with the fill saved yields none. KiCad does not refill before checking, so fill
freshness needs no separate gate — a stale or unfilled zone already reads as unconnected.

Precedence: KiCad reporting unconnected items is `fail`. KiCad clean while the analyzer reports
disconnected islands is `conflict`, never `pass`; that disagreement is exactly the signal that
exposed the footprint-rotation defect, so it must reach the gate instead of being averaged away.
When no `.kicad_pro` sits beside the board, DRC is unqualified and connectivity falls back to the
analyzer alone, leaving zone and arc nets `unknown`.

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
