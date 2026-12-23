# PCB Routing Tool Semantics

This document holds only what spans more than one tool: how their outputs chain, what a field
means in domain terms, which sequences are legal, and where the capability boundary is. Tool names,
descriptions and complete input schemas come from the MCP server (a loaded tool definition is the
full schema; `get_tool_input_schema` only for a tool the profile or workflow phase hides). Every
failure is one error envelope (`success: false`, `error_code`, `message`, `reason`, and a structured
`recovery_action` `{kind, operation, arguments}`); a rejected argument's `recovery_action` names
`get_tool_input_schema`.

Workspace entry, artifact reading, mutation envelopes, freshness and publication semantics are in
`tool-semantics.md`. This file assumes a bound, fresh candidate and
covers only what happens to copper on it.

## The copper write

`apply_pcb_workspace_patch` is the one way to draw routed copper: `add_track`, `add_arc_track` and
`add_via` carry the geometry the agent decided. (`stitch_pcb_workspace_vias` places planned
stitching vias.) A patch may mix them with removals, footprint moves, rule ops and `fill_zones`; the
whole patch is judged on one staged board after all of it.

Preview (`dry_run=true`) and commit measure the same three things and report them in
`detail.copper`:

- `findings`: each added item against the project rules. `operation_index` is its position in your
  `operations` (absent for copper a macro expanded into).
- `not_joined`: `must_join` pairs without continuous copper. Filled zones count, so a pair that
  joins through a plane needs `fill_zones` last in the patch.
- `opened`: pad pairs of the written nets that were joined before and are not now. Nets the patch
  only removes from are not in this list.

`sealed_pads` is advisory: another net's unconnected pad whose last exit the new copper closed
(`by_net` closed `pad`). Lists show up to 20 entries; the counts are complete. A commit adds KiCad
DRC on the whole board and is refused when any of the four fails; `run_drc=false` has no effect.

Refused before anything is measured: track on a power rail with no netclass of its own
(`needs_power_budget`), and a via while the fine-via assignment is unsettled ("Via tiers").
Every workspace write is also refused when it puts a via into a pad (`via_in_pad_forbidden`);
overlaps the candidate already had stay as they are.

## One rules model

The preview check, the obstacle and spatial explanations, stitching and the placement gate share one
clearance model, resolved from the project: two items keep the larger of their nets' netclass
clearances, or a courtyard rule that applies to them. KiCad DRC stays the final judge. A clearance
it still reports on copper that passed the check is listed in `drc_delta.rules_model_divergence`
with the rule KiCad named; a hand-written `.kicad_dru` rule the model cannot express is reported up
front in `design_rules.unmodelled_dru_rules`, and only DRC judges it.

- The board-edge margin is `max(0.2 mm tool default, Board Setup min_copper_edge_clearance)`.
- Board Setup `min_hole_clearance` holds between a drill and foreign copper, `min_hole_to_hole`
  between drills. A thin-ring via (0.3/0.15) therefore sits further from copper than its ring
  suggests.
- Board-level `gr_text` on copper is fixed, netless copper, judged by its plotted strokes.
- An error-severity violation whose every cited item belongs to one footprint (a malformed library
  courtyard, a pad against the footprint's own NPTH) counts as `footprint_intrinsic_count`, not as
  an error, in workspace DRC deltas and the post-publication gate; pcb-review reports it as a
  library footprint defect.
- A `clearance` violation between two pads of **one** footprint (`footprint_intrinsic_pad_gaps`) is
  the land pattern's own pitch against the netclass. No path or placement move clears it: it is a
  rule decision, a footprint-local clearance equal to the measured gap, above the fabrication floor.

## Apply outcomes and the DRC gate

Apply outcomes: `status` (`previewed`, `committed`, `no_change`; refused applies are errors),
`applied` (true only when committed), `validation.checks` (`drc`, `copper_rules`, `connectivity`
with status and counts), `effects` (board and rules before/after, op counts), and the `receipt`
(`patch_receipt.v3`). Read `/detail/drc_delta` from `detail_artifact` using
`read_pcb_generation_artifact` and the workspace directory.

The DRC delta is measured against the board immediately before this apply
(`/detail/drc_delta/baseline_source` in the artifact). When KiCad cannot produce that reference,
`baseline_source` is `none` (`baseline_unavailable_reason` says why) and every after-apply finding
counts as introduced. `newly_introduced_violations` names type, severity and cited objects
(`newly_introduced_identity_count` can exceed `newly_introduced_count`); `after_counts_by_type` and
`after_unconnected_count` cover the whole board. The gate blocks only on error-severity findings
attributable to the apply, or on an unconnected-count increase on nets the apply writes; warnings,
`baseline_identity_drift_count` and pre-existing findings elsewhere never block. Zone-citing
clearance findings against a stale fill are deferred (`deferred_zone_violation_count`).

A copper write requires DRC, the copper rules and connectivity; stitching vias and teardrops require
DRC. A refused apply wrote nothing: it is an error envelope (`validation_rejected`, or
`validation_unavailable` when KiCad could not judge) naming the check in `rejection.check`, with the
staged board's evidence under `operations/<operation_id>/failure_evidence.json`. Placement and
raw-edit applies (`layout_pcb_workspace`, `refine_pcb_workspace_pad_distance`,
`apply_pcb_placement_patch`, `apply_pcb_workspace_patch` without copper, outline/zone editors) are
staged and journaled too but never refused by DRC: it is advisory there (`run_drc`), reported at
`/detail/drc_delta`.

A stitching plan binds the exact board it was solved on. After any other apply, plan it again.

## Removing and locking copper

To clear a net or part of it, use the patch op `remove_net_copper {net,
include_locked:false, region_mm?, dangling_only:false}`; it expands server-side into exact removals
and reports them under `macro_receipts`. `dangling_only:true` removes only what KiCad DRC calls
dangling (`track_dangling` / `via_dangling`), repeated to a fixpoint:

- a track is dangling when one end touches no other same-net copper (track body or end, via, pad,
  zone fill); one item touching both ends counts once, and a track lying inside one pad is never
  dangling. Removing it can free the next track, so a stub chain is pruned back to the pad, via or
  branch it hangs from;
- a via is dangling when everything it touches is on one copper layer, so a via left with only an
  inner plane (or only tracks on one layer) goes too;
- a track that is dangling only beyond a T (another track ending on its body, a via, pad or zone
  fill under it) is trimmed back to its last attachment (receipt `trimmed_aliases`, emitted as
  `remove_track` + `add_track`), never removed, so the T survives. A dangling arc, or a track that
  alone carries a T, is left and listed in `kept_dangling_aliases`.

Redundant copper that touches same-net copper at both ends (a parallel duplicate, a loop) is not
dangling and stays.

Redrawing over existing same-net copper is safe: an `add_track` that same-net, same-layer, collinear
copper of at least its width already covers is skipped or trimmed (receipt: `skipped` / `trimmed` /
`overlaps_narrower_copper` per operation).

New copper is written unlocked. Locked copper (KiCad `(locked yes)`) is a designer's fixture:
`remove_net_copper` leaves it alone unless `include_locked:true`. Lock or unlock with
`{"op": "set_copper_locked", "target": {"object_id": "<track/via alias or id>"}, "arguments":
{"locked": true}}` (`locked` defaults to true).

## Thermal spokes

A pad joined to a same-net zone by thermal relief connects through spokes, `thermal_bridge_width`
wide, crossing the zone's `thermal_gap` along the pad axes (45 degrees off them for a round pad).
KiCad drops a spoke whose landing is knocked out by foreign copper or left thinner than
`min_thickness`, and DRC reports `starved_thermal` when fewer than the project's
`min_resolved_spokes` (Board Setup, default 2) survive. The copper check therefore treats the best
`min(viable, min_resolved_spokes)` spokes of each thermal pad as obstacles for other nets: a finding
of kind `thermal_spoke` (object id `thermal_spoke:U5.3@F.Cu`) means your track would cut one. Go
round it, or make that pad's connection solid with `set_pad_zone_connection` (`pad`,
`zone_connection` `solid`/`thermal`/`none`/`thru_hole_only`/`inherit`; allowed on a locked
footprint; it drops the pad net's fills, so `fill_zones` follows).

The model reads pad copper as its bounding box, ignores `.kicad_dru` thermal overrides and zone
priority beyond "a same-net solid zone wins", and does not count a same-net track into the pour as a
spoke. DRC after the fill is the judge.

## Local clearance rules

The patch op `add_local_clearance_rule {footprint, clearance_mm, scope, layers?}` writes a
courtyard clearance rule for that footprint into the candidate `.kicad_dru` (replacing the
footprint's earlier one). The rule replaces the netclass clearance only for the item pairs its
`scope` covers; every other pair in the courtyard keeps its netclass value:

- `{net: GND, items: zone}`: that net's zone fill against any item in the courtyard
  (`A.Type == 'Zone' && A.NetName == 'GND' && B.intersectsCourtyard('J2')`). Use it when a pour
  cannot reach a fine-pitch pin of its own net between other nets' pins.
- `{nets: [...]}`: two pads/tracks/vias both in the courtyard, one of them on a listed net (zone
  fill excluded). Use it for a rail or signal escaping a pin field, or for a footprint's own pad
  gap between two nets.

There is no unscoped form: an unscoped rule would also lower a stricter netclass (a DP class) and
raise a looser one inside the courtyard. A kicad-auto rule without a scope is refused when read
(`local_clearance_rule_unscoped`, naming the rule): delete it and write it again. The copper
check and DRC judge the same pairs; `read_pcb_design_rules` lists each rule with its `scope` under
`local_clearance_rules`. It is refused below the project minimum clearance with
`local_clearance_below_fab_floor`, and for a net the board does not carry with `net_not_found`.
It relaxes copper clearance only: Board Setup `min_hole_clearance` still holds between foreign
copper and every drill. It is a rule decision that needs confirmation, and it
reaches the active project only through `publish_pcb_candidate_to_active(include_project_rules=true)`.

Example: 0.35 mm rails on a 0.5 mm pitch at 0.2 mm clearance need 0.55 mm; at 0.1 mm local
clearance scoped to the rail they fit. The `width_exceeds_pin_field` check prices a pin by its
nearest copper neighbour on the same footprint (paste-only apertures are ignored) with the
clearance the rules model requires between them, this rule included where its scope covers
the pair.

## Via tiers

The standard via is the Default netclass via (the fabrication profile's `via_tiers.standard`).
The profile's pre-approved fine via is never chosen at routing time. It serves the nets the
placement gate requires (`source: gate_required`) plus the nets the user elected
(`source: user_elected`): only when the user explicitly asks for or approves fine vias on a
footprint or nets in chat, record it with `confirm_pcb_fine_via_use(board_path, reason, reference |
nets)`, `reason` being their words verbatim, and apply the `apply_operation` it returns. Never elect
on your own judgement. `assign_fine_vias` writes the union into the candidate `.kicad_dru` as the
`kicad_auto_fine_via` rule (`placement.md` "Via tiers"). You choose the via of each `add_via`: use the
fine via on exactly the nets `via_tier_assignment.fine_via_nets` lists, and the netclass via
elsewhere. Stitching reads the rule itself.

DRC does not confine the fine via to those nets: `apply_pcb_fabrication_profile` refuses a fine via
below the Board Setup diameter/drill floors, so DRC admits a fine-size via on every net; the rule
only relaxes `min_via_annular_width` on its nets (when the fine ring is below it) and sets KiCad's
interactive-router default (`opt`). So never place the fine via elsewhere, never set it as a netclass
via, and never go below it: a closed field is a user decision, not a routing knob.

With a fine tier configured, a patch with vias and `plan_pcb_stitching_vias` are refused until the
assignment is settled: `fine_via_assignment_pending` (`fine_via_assignment` lists `pending_nets` /
`nets_to_remove`) or `fine_via_assignment_unverified` (no placement-gate verdict for the current
footprints, rules and elections, e.g. after a move or a new `confirm_pcb_fine_via_use`). Both carry a
`recovery_action` that calls `apply_pcb_workspace_patch` with `assign_fine_vias`: apply it without
asking, then send the patch again. Routing copper never makes the verdict stale. Rule writes do not either:
`apply_pcb_power_distribution_rules`, `add_local_clearance_rule` and `set_netclass_fields` re-run the
via-tier check under the rules they write and commit the verdict and the rule in the same
transaction (`via_tier_settlement` / an `assign_fine_vias` macro receipt with
`trigger: rules_changed`).

## Netclass rules

Netclass width, clearance, via and differential-pair geometry live in the candidate `.kicad_pro`. Change them with the patch op `set_netclass_fields` (fields, floors and receipts:
`tool-semantics.md` "Netclass rules"), never by editing the file.
A value below its Board Setup floor refuses the patch with `netclass_below_fab_floor`; never answer
that by relaxing a floor. A stitching plan solved before the change is refused; plan again. Existing copper keeps its width.
To move routed tracks to a new class width, put `update_track_width` ops in the same patch: the
rules are written first, so that patch's DRC already runs under them.

## Planes

A plane exists only if the layer table says so. Declare `stackup.layers[].plane_role`
(`ground_plane`, `power_plane`, `plane` or `signal`) in the fabrication profile and apply it with
`apply_pcb_fabrication_profile` (active board, SKILL operating rule 1 exception); it retypes the
layer `power`. Without a zone the default four-layer convention applies (`In1.Cu` GND, `In2.Cu`
power). No check refuses a signal track on a plane layer: keep it off yourself.

`classify_pcb_nets` gives each plane-class row a `plane_mode`: `plane_connected` (the net owns a
pour on a plane-role layer) or `power_track` (a rail carried by tracks). `fanout_layers` names the
same-net pours a via can drop into, signal-typed layers included.

Connecting a pad to its plane is an ordinary copper write: a stub at the rail's width, a via that
spans the pad's layer and the plane, `fill_zones` last, and the pad paired with another pad of the net
in `must_join`. Keep the stub short; 2–3 mm on GND adds nH of loop inductance. A pad already standing
on an outer pour is served only when that island reaches the rest of the net.

`plan_pcb_stitching_vias` covers the ground pour: the grid, the board edge ring, fences round named
footprints and the L1 reference-plane transitions. Its layer-change pass uses the signal via/layer
pairs, radius, plane span and fill-contact test of the `pcb.reference_plane.transition` check, and
lists a reason per unmet target. An `add_via` beside that signal via is the manual answer to
`no_legal_site_within_radius`. A reference-net change needs a coupling path, and a missing reference
needs plane repair.

## Impedance geometry comes from the fabricator

The width and gap behind an impedance-controlled profile come from the fabricator's calculator for
the board's named stackup, never from a generic microstrip formula or a generic FR-4 stackup; a
local formula is only a sanity check. For JLCPCB, `calculate_jlcpcb_l1_differential_pair` runs
JLCPCB's official calculator service and returns the L1 width for a non-coplanar pair over L2.
Coplanar routing, inner-layer pairs and single-ended targets are outside the tool: enter them in
JLCPCB's online calculator and record that result the same way.

- Read the stackup, copper weights, signal layer and its one continuous reference plane from
  `pcb-fabrication-profile.json` and the board before calculating. A route that crosses a reference
  split or changes layer has no valid geometry from this result.
- Record the result as `electrical_requirements.calculation_record` next to the
  `electrical_requirements.pairs` width/gap it produced: calculator URL, date, stackup code and its
  finished thickness, every input, width and gap in mm and mil, and a status — `uncomputed`,
  `calculator_sourced` (returned by the official calculator) or `manufacturer_confirmed` (order
  stackup and impedance-test option confirmed with the fabricator).
- Recalculate after any change to the stackup, copper weight, signal or reference layer, solder
  mask, route form (coplanar or not) or pair gap, and before quoting a later board revision; the
  web service is undocumented and its stackups change.
- Put the geometry in a purpose-specific netclass named for it (for example `MIPI_100R_FCu`),
  assign only the intended nets, and keep ordinary widths in `Default`. A netclass is a routing
  constraint, not proof of impedance control, and neither is a route-quality score.

## Connectivity truth

`report_pcb_open_connections` returns `drc_cross_check` on every call, comparing its open-net set
against the last DRC recorded for the same board directory
(`.kicad-auto/routing-evidence/drc-latest.json`, written by `read_pcb_drc_report`):

- `agree` — both name the same nets;
- `disagree` — with `checker_only_nets`, `drc_only_nets`, `authority: "drc"` and a top-level
  `warning`. `checker_only` is the known false-positive mode (the traversal splitting a net into
  phantom components over sub-0.1 mm segments); `drc_only` means this report missed a real open;
- `stale_drc_evidence` — the recorded DRC ran against a different board hash; no divergence is
  claimed in either direction;
- `no_drc_evidence` — nothing recorded yet, so the report is not adjudicable. One
  `read_pcb_drc_report` makes it so; the cross-check never runs DRC itself.

KiCad DRC `unconnected_items` and the apply receipt's `validation.checks.connectivity` are
authoritative. `check_pcb_target_pad_connectivity` walks specific surviving
objects, so on a net with redundant or overlapping same-net copper it can report a false negative;
when it disagrees with DRC, trust DRC and note the checker result instead of ripping working copper.
That checker does not cover filled-zone copper; for a zone-carried net the evidence is DRC.

**Zone-fragment opens.** An `unconnected_items` record that cites the same zone twice
(`Zone [GND] on TOP` ↔ `Zone [GND] on TOP`, at the zone's anchor) is one pour filled as islands
that are separate copper clusters of its net, typically a fragment held only by a pad. It is a real
open: every gate counts it, tags it `kind: "zone_fragment"`, and reports
`zone_fragment_unconnected_count`. On a fresh fill `drc_delta.zone_fragments` and
`read_pcb_drc_report`'s `zone_fragments` locate each split (`zone` alias, per fragment its `fills`,
`pads` and `via_count`). `located: false` (`zone_fill_is_one_cluster`) means the board model sees
one piece where KiCad does not: trust DRC and render the zone. On a stale fill it is deferred with
the other zone-citing opens; it blocks an apply only as an open increase on a net the patch writes,
and blocks the final DRC, publication and pcb-review like any open.

## Obstacles and seals

`explain_pcb_obstacle` with the routed `net` returns the exact region a track centre of that net may
not enter, instead of a half-width back-solved from DRC's `actual` figure. A track reports
`shape: "segment"` with `inflate_mm`; `modelled: false` means the object is no obstacle to that net.

`explain_pcb_connection_spatial_context` judges the straight corridor between two pads. `sealed`
means the straight line is closed on every layer, not that the connection is impossible: other paths
and layer changes are outside it. Before you rip up copper or move a part on a `sealed` verdict,
check that the blocker's distance from the centreline is below the required width, that
`explain_pcb_obstacle` shows it at its true shape, and that the render shows it there.

## Congestion diagnosis

`report_pcb_congestion_region` returns `pcb_congestion_region.v1` with
three bounded lists:

- `congested_regions[]` — proximity clusters of open required connections (corridor rects within
  ~1 mm), each with `bbox_mm` / `center_mm`, the `nets` and `footprints` involved, an aggregated
  `verdict` (`sealed` wins, then `tight`, then `pass`), `sealed_count` / `tight_count` /
  `pass_count`, and `connections[]`.
- `open_connections[]` — per analyzed open connection: `connection_id`, `from`/`to` pad aliases and
  positions, `distance_mm`, `reason`, `track_width_mm` (per-net width), `required_width_mm`,
  `corridor_rect_mm`, `verdict` (`unavailable` with `reason_code: "provider_failed"` when the
  per-connection analysis failed), `available_window_mm`, `min_clearance_mm`,
  `placement_variable_hint`, `blocked_object_count`, and `primary_blockers[]` (at most 3, each with
  `alias`, `kind`, `net_name`, `layer`, `shape`, `blocked_rect_mm`, `width_mm`,
  `owner_footprint_reference`, and for `sealed`/`tight` connections `clearance_mm`).
- `congestion_points[]` — points where several connections' corridor rectangles overlap:
  `center_mm`, the merged `connection_ids` / `nets`, and `severity` (`crossing` when the two
  pad-to-pad centerlines intersect, `competition` when only the inflated corridors compete).

`counts` reports how many were analyzed and whether the response was truncated; `scope` carries the
resolved net codes and the width/clearance tier sources. A blocker net that also holds copper on
another layer can probably be redrawn there; `placement_variable_hint: true` says a movable
footprint bounds the gap.

## Style and route quality

The style gate (`check_pcb_workspace`, `pcb.routing.style_gate`) wants every segment at 0, 45, 90 or
135 degrees and no right-angle or acute corner, counting junctions with existing tracks. Chamfer a
corner with a 45-degree segment. When none fits, that is a placement or clearance problem, or a
deviation to record.

`pcb_routing_style_registry` publishes every factor a `style_profile.v1` may set: tier, type,
default, bounds or choices, unit and the review reasons it maps to. `review_limit` factors are the
thresholds an evaluator reports against (via budget per net, layer direction, parallel window,
right-angle policy); `board_review_metric` factors weight the score that ranks finished candidates.
A profile judges copper; it draws none, and it can never relax a hard constraint.
`compile_pcb_style_profile` fails closed on an unregistered factor, an out-of-range value or a
missing identity or source.

`evaluate_pcb_route_quality` scores routed copper into `pcb_route_quality.v1`. Every review reason
carries `maps_to`, naming the factors behind it; all items are `non_blocking`. `per_net` attributes
every finding to the net that owns it, with **untruncated** object IDs per finding kind, and adds a
`confidence_band` of `high`/`medium`/`low`: triage, not a correctness verdict. The parallel-run count
is a proximity proxy, not a coupling model: identified differential pairs are exempt by default;
`parallel_criterion="stackup_relative"` falls back to the fixed window, saying so, on a board with no
stackup.

## Declaring a pair for review

`declared_pairs` takes one entry per pair as `{"nets": [...], "profile": {...}}`. The profile needs
`schema_version`, `profile_id`, `kind`, a non-empty `evidence_refs`, `coupling`, and for a pair review
`skew`, `target_spacing_mm` and `spacing_tolerance_mm`. A bare `{kind, target_spacing_mm}`
fails schema and then produces a misleading `gap_deviation` finding.

`skew.timing` is the pair's intra-pair skew budget in time, judged on the `pair_ends` trunk with the
board stackup's per-layer delay, vias included. `basis`, best first: `limit` (a standard's or
datasheet's skew limit, `skew_ps` or `window_mm`; the only basis that can be `must`), `edge_rate`
(the driver's `rise_time_ns`; budget 0.1 × t_r), `bit_rate` (only `bit_rate_mbps` is known; budget
0.02 UI). `internal_skew {ps, note}` is the driver's own P/N skew (0 with a note when the datasheet
states none). The pair record's `skew` gives `delta_ps ± uncertainty_ps` against `budget_ps` and a
`verdict`; a range that straddles the budget is `undetermined`, never a pass. `max_skew_mm` is
refused.

```json
{"declared_pairs": [{
  "nets": ["/usb_p", "/usb_m"],
  "profile": {
    "schema_version": "special_routing_profile.v1", "profile_id": "dp-usb",
    "kind": "differential_pair", "coupling": "continuous",
    "evidence_refs": [{"source": "datasheet", "ref": "sha256:<evidence-hash>",
                       "note": "USB 2.0 pair: 90 ohm nominal"}],
    "skew": {"timing": {"basis": "limit", "skew_ps": 100,
                        "note": "USB 2.0 HS intra-pair skew limit",
                        "internal_skew": {"ps": 0, "note": "PHY P/N skew not stated"}}},
    "target_spacing_mm": 0.4, "spacing_tolerance_mm": 0.05}}]}
```

A v2 profile's `pair_nodes` bound the measured pair: each polarity is measured along its shortest
copper path through its node pads, so a branch to another pad (a termination resistor on one
polarity) adds neither length, vias nor an uncoupled span. Without `pair_nodes` the whole net is
measured.

## The pair evaluator

`evaluate_pcb_differential_pairs` emits `pcb_diff_pair_quality.v1`: per-polarity routed length,
absolute and relative skew, coupled versus uncoupled length with the longest uncoupled span, gap
statistics along the coupled run (`gap_mm.target_mm` is the copper gap, `gap_mm.centerline_target_mm`
the centre-to-centre pitch; a profile's `target_spacing_mm` is the pitch, a `.kicad_dru` gap or
netclass `diff_pair_gap` the gap, and the other follows from `gap_mm.trace_width_mm`), and symmetry
(per-polarity via count, layer sequence, bend count). Identification is tiered and the tier is in
every record: `declared` (a profile you pass in, or a `.kicad_dru` rule naming the nets),
`netclass` (a shared class defining `diff_pair_gap`/`diff_pair_width`), or `name_convention`
(KiCad's case-sensitive `+`/`-` and `P`/`N` suffix rule, minus a power/plane exclusion so
`VIN+`/`VIN-` is not a pair). Only a tolerance from a declared source can raise a `must`; where a
`.kicad_dru` rule already covers an aspect, KiCad DRC owns that gate and the item says so. Arc
copper, zone copper and half-routed pairs come back as `unknown` with a reason, never as a pass.
With `coupled_regions`/`escape_regions` declared, the evaluator enforces the target band only in
the coupled region and exempts the escape region.

## Acid angles

Decide each `evaluate_pcb_acid_angles` violation, in order: (1) `routing` lever → remove one track by
alias and redraw it as a short single stub out of the pad with the branch 45°/135° off-pad; (2)
`displacement` lever → redraw from another same-net pad if the pad need not be the hub, and only
then hand the violation to `placement.md`; (3) when both tracks are individually best and
restructuring would destroy working copper, accept and record it as a known deviation. Each repair
is a normal hash-bound transaction. By default only the acute-V band `[5, 43]` is reported; add
`[75, 105]` explicitly to review the right-angle house rule. Run the scan after open connections
are repaired: an unconnected pad is worse than a bad angle.

## Copper under connectors

`connector_underbody` (`pcb_connector_underbody.v1`) runs only over the references the bound
`component_roles.v1` calls `connector`. The body is the F.Fab outline, else the silk outline, else
the courtyard. Findings (all `severity: "should"`): `component_side_copper_under_connector`
(another net's track on the connector's side under its body; the connector's own nets only when it
has SMD pads, and only beyond the SMD pad field plus 0.25 mm; through-hole pins leaving under their
housing are not reported), `untented_via_under_connector` (mask open on the connector's side), and
`pair_under_connector` (a pair net that does not end on this connector, under its body on any
layer). Runs under 0.1 mm are pad exits and are dropped; arc tracks are not sampled.

## Footprint wraps

A wrap is footprint F × net N where N's track runs at clearance from F's pad hull (within
`w/2 + clamp(w, 0.1, 0.25)` mm, parallel within 30°) over ≥ 1/3 of the hull's clearance ring, and
that stretch turns ≥ 85°. Pad entries and tracks touching F's own pads never count; a straight run
along one side never qualifies. A compact response keeps the top five. Per wrap, beyond the tool
description: `connected_pads` (F's pads on N; empty: N only passes by), `hugging_tracks` (usable
directly as `remove_track` targets), `rotation_evidence.airwire_conflicts` /
`nearest_airwire_sum_mm` (`rotate_180_helps` when a 180° turn uncrosses, or shortens without adding
a conflict), and `rip_tracks` / `reconnect` — the copper to remove before re-posing F and the pad
sets to route afterwards: for N and every net on F's pads, the tracks on that layer reachable from
F's pads (and the hugging tracks) through connected copper, stopping at another footprint's pad or
a via. `reconnect[].vias` names via ends.

Decide each after rendering `region_mm`: (1) rotate the part (`place_footprint` with the new
absolute `rotation_deg`) when the evidence says it helps; (2) otherwise move one to three
neighbours through `placement.md`; (3) remove exactly `rip_tracks` (one `remove_track` per
alias) before the pose change, since rotating or moving F detaches every track on its pads; then
draw each `reconnect` pad set again in the same patch (`must_join`), and reconnect any listed via
end. The rip set covers re-posing F only; a neighbour moved in (2)
detaches its own tracks. Keep the result only when the scoped length and via count are not worse,
DRC and connectivity stay clean, and the wrap is gone; otherwise restore the checkpoint and record
the wrap as accepted with the reason.

## Zones

Copper may be drawn through an existing pour of another net: the preview does not count that fill as
an obstacle, and the next refill flows round the track. A pour that must stay intact (a split plane,
an impedance reference) is yours to route round. Zone fill uses KiCad IPC explicit-zone refill; it
is never simulated by writing `filled_polygon` expressions.

A copper write on a stale fill has `drc_phase="intermediate"`: only clearance or unconnected
findings that cite a copper-zone UUID are deferred until refill, while every other finding blocks. A
`fill_zones` mutation produces `drc_phase="final"`.

For pad and via teardrops after routing, submit
`{"op":"fill_zones","arguments":{"teardrops":true}}` through `apply_pcb_workspace_patch`.
KiCad fits them to the available copper clearance even on boards without pours. The explicit switch
requires final DRC. Check `detail.zone_fill.filled_teardrop_count` for the copper actually saved.
Plain `fill_zones` retains board settings. Use `false` to turn off pad and via teardrops.

## Current unsupported boundary

- No tool searches for a path, orders nets, tunes length or moves a part to open a channel.
- Arc connectivity is evaluated separately from straight-track connectivity, and Edge.Cuts arcs are
  sampled with their chord error added to the margin.
- Impedance and coupling are not field-solved; `analyze_pcb_postfill` neck and return-path results
  are sampled estimates, not thermal simulation or fabrication sign-off.
- Only registered style factors exist, and a profile applies to the whole board.
