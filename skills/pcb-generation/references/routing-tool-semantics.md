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

## Plan freshness

Every routing operation is a plan/apply pair: the `plan_*` tool is read-only, the matching
`route_*` / `repair_*` / via apply replays that plan after revalidating it; an apply tool is never
the first call. Routing plans (signal, multilayer, multi-pad, negotiated) and displacement-repair
plans survive other applies while their neighbourhood holds: the objects within 2 mm of the copper
they add or the footprints they move, everything on their nets, and the objects they target must be
unchanged since the board they were solved against; design rules (and, for repairs, placement
constraints) stay bound exactly. Special-route, plane-fanout and stitching plans, and any plan with
zone, outline or keepout operations, need the exact board.

## One rules model

Every copper planner runs under the project rules (`RoutingRules`), and the routing engine is the
only clearance model: two items keep the larger of their nets' netclass clearances, or a courtyard
rule that applies to them. A plan whose copper the engine refuses under those rules is never
stored (`rules_model_divergence`, naming the planner and rule). A clearance KiCad DRC still reports
on such copper is listed in `drc_delta.rules_model_divergence` with the rule KiCad named; a
hand-written `.kicad_dru` rule the engine cannot express is reported up front in
`design_rules.unmodelled_dru_rules`, and DRC is its only judge.

Board-level `gr_text` on copper is fixed, netless copper. The routing bridge plots just the text
with KiCad before using its glyph strokes and filled contours on their original layers. Coarse and
detailed search share this geometry with the engine's copper check. A plot failure is a provider
error.

## Routing parameters

With `allow_vias=false`, `layer="auto"` collapses to the single copper layer every selected pad
shares, and fails closed when no such layer exists — a two-layer plan with no legal transition is
not a routable problem. On a two-layer board `allow_vias=false` is a pathological setting, not a
conservative one.

`search.guides` passes soft corridors per net (for example a `plan_pcb_global_routes` corridor
polyline, half-width at least 0.75 of its coarse cell): a step outside its net's corridors costs
`outside_factor` (>= 1) times its price, inside is unchanged, and the area around the net's pads is
exempt. Pair nets are skipped unless `include_pairs`. `search.plane_damage` names the pour net and
the layers it will be poured on: track there and vias whose antipads leave less than `min_web_mm` of
plane copper cost more. Both are refused with `engine_capability_missing` by an engine that does not
declare them.

Multi-pad and negotiated tools accept `topology_strategy`; the response reports what ran in
`topology_resolution` (`strategy`, `roots`, `root_sources`, `euclidean_mst_nets`, `ran_by_net`, ...):

- Roots are per net. A net is rooted at the `source_pad_ids` entry among its pads; a
  `power_track` rail with no such entry is rooted at the workspace power tree's single source pin
  (`power_out`, `external_supply` or `user_confirmed_source` — this is how a connector-fed rail
  gets its source), else at its single `power_out` pad. `root_sources` says which.
- `source_rooted_tree` (the default for rooted nets) — a trunk-and-branch tree grown from the root;
  later edges may attach at a T-junction to existing tree copper. The trunk routes at rail width; a
  branch whose sinks are only logic or pull-up pins routes at signal width. Refused up front: a
  source pad on no selected net (`source_pad_not_in_selected_nets`), two on one net
  (`source_pad_ambiguous`), or no rooted net at all (`source_rooted_tree_without_source`).
- `euclidean_mst` (the default for unrooted nets) — deterministic Euclidean MST, pad to pad. It
  chains nearby pads regardless of the parts between them, so on a many-pad rail it can wrap a
  small part.
- `routed_cost_mst` — a spanning tree from obstacle-aware pair-route costs, probing the k=4 nearest
  neighbours of each pad.
- `signal_path_trunk` (reported in `ran_by_net`, not requested) — a net on a declared
  `pcb_guidance.signal_paths[]` entry that also has pads off the path. Its trunk (driver or host,
  receivers, series-element pins) joins first by the strategy above with the other pads kept off as
  obstacles (a trunk join that fits only across one is retried without them); then each branch tees
  onto the trunk's copper, priced without the reference-plane term.

## Differential pairs in the special router

A `differential_pair` profile routes in the routing engine, in two stages. Each lane first leaves
its pad on its own (vias and a neck allowed) to a pose in the end's merge region —
`max(escape_radius_mm, the end footprints' courtyard)` — then one coupled body joins the poses at
`target_spacing_mm`; no foreign copper may sit between the two lanes of the body.
`minimum_track_width_mm` is the neck width a lane may use to leave a fine-pitch pad. A leg whose
ends are a planar mirror (the positive pad on opposite sides of the line joining them) routes as
one crossing (`kind: differential_pair_polarity_crossing`): one net on its layer with no via, the
other hopping it with two; elsewhere an inverted order turns back in a U or swaps through fan-out
vias (`inversion`: `turn_back` / `via_swap`), unless a crossing costs less.
A pair's skew budget is in time (`skew.timing`, below); the router works to its planning limit
`skew_limit_mm`, the budget less its measurement margin on the slowest copper layer. Skew is tuned
only when it is past that limit (never below 0.01 mm), and then only back to half of it, never to
zero. Tuning uses 45° bumps on the shorter lane, each with a top and a gap to the
next of three track widths, never lower than one track width: within the coupling window first,
then — only while the skew is still past the limit — on its fan-outs and with taller body bumps
(`skew_sources` attributes corners, fan-outs and bumps). A CAN, RS-485 or LIN pair only reports a
skew past its limit; any other pair fails on it. A body that does not fit names what stands between
the ends (`failure_evidence.blocking_objects`). With `coupling: independent_fallback_allowed` the two
lanes route as independent nets when the coupled route does not fit or is more than 10 % longer
(`kind: differential_pair_independent_escape`); a profile without `coupling` is refused. A pair is
always octilinear and its topology is the profile's, so a `differential_pair` plan refuses
`search.allow_diagonal: false` and any `search.topology_strategy` (both still apply to the other
special kinds; omitted `topology_strategy` there is `routed_cost_mst`).

A v1 profile pairs exactly two pads per polarity. A pair with more pads (USB-C A6/B6 duplicates,
an ESD stop, a termination) needs `special_routing_profile.v2` `pair_nodes` / `pair_legs`: the trunk
legs (between `pair_ends`) route first, one by one, each accepted leg same-net copper the next may
join and an obstacle to the other polarity; then each other leg is a stub whose two lanes tee onto
their own trunk copper as ordinary nets (`kind: pair_stub`). A
leg whose two ends are duplicate pads of one footprint within 2.5 mm is a bridge, not a coupled
pair: its two nets route as ordinary nets (`kind: same_footprint_bridge`). Spacing is measured on
the coupled legs only. Length and skew are measured as an xSignal between `pair_ends`, the two
nodes the pair runs between, on the legs that join them; every other leg (a termination, a bridge)
is a stub and reported apart (`length_scope`). A plain path names its own ends; a branching tree
without `pair_ends` is refused. `coupled_regions` / `escape_regions` are declarations for the pair evaluator
and the placement corridors; the router does not read them.

Every pair route runs under the project rules the ordinary routers use: other nets keep the larger
of their netclass clearance and the pair's, and Board Setup `min_hole_clearance` /
`min_hole_to_hole` hold for the pair's tracks against foreign drills and for its via drills against
foreign copper. P against N stays at `clearance_mm`; the pair gap governs it. Do not lower the
global `clearance_mm` to get a pair out of a fine-pitch header — that applies everywhere.

### Impedance geometry comes from the fabricator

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
  constraint, not proof of impedance control, and neither is the router's route quality.

## Hard constraints are arguments, not style

The `rules` fields are hard constraints (`routing.md` routing rule 3) and live only on the planner; the apply
replays the plan solved under them.

- The resolved board-edge margin is `max(0.2 mm tool default, Board Setup min_copper_edge_clearance)`
  on every ordinary, negotiated and special route.
- `net_clearances_mm` governs copper-to-copper obstacles (pads, tracks, vias); footprint bodies and
  keepouts are not net-owned and stay on the base margin.
- Any error-severity violation whose every cited item belongs to one footprint (a malformed
  library courtyard, a pad against the footprint's own NPTH, its own undersized drills) counts as
  `footprint_intrinsic_count`, not as an error, in workspace DRC deltas and the post-publication
  gate, and pcb-review reports it as a library footprint defect.
- A `clearance` violation between two pads of **one** footprint (`root_cause.kind =
  footprint_intrinsic_pad_gap` in DRC digests, `footprint_intrinsic_pad_gaps` in workspace DRC
  summaries) is the land pattern's own pitch against the netclass. No route or placement move
  clears it; it is a rule decision: a footprint-local clearance equal to the measured gap, after
  checking it is above the fabrication floor.
- `high_speed_keepout` (`nets`: codes, names or globs such as `/CSI_*`) on the negotiated,
  multi-pad and plane-fanout planners keeps every via of another net `keepout_mm` (default 3x the
  widest track of those nets) edge to edge from their copper; `exempt_nets` (default `["GND"]`) are
  exempt, and tracks may still cross. It binds only vias placed by that call, so pass it on every
  routing call once MIPI/USB pairs exist.

## Naming nets, and the order they route in

Supply exactly one of `nets` (names, `net:<code>` or codes, expanded server-side) and
`net_pad_groups`. Every pad argument accepts the `reference.number` alias (`U1.3`); verify a name
with `resolve_pcb_pad_refs`, which lists every pad of a bare reference and reports
`no_footprint_on_board` / `ambiguous_pad` / `no_such_pad`. Expansion refuses an unknown net and a
net with fewer than two pads rather than dropping it.

`route_order` is solve-affecting: the net that routes last competes only for the copper the earlier
nets left. Nets not named keep their planner-relative order behind the ones that are, and a
`route_order` naming a net that is not being routed is refused.

Without an explicit `route_order`, `search.route_order_policy="auto"` orders units -- a net, or a
differential pair as one unit -- by routing tier first (0 high-speed, clock, analog-sensitive; 1
power trunk, switching; 2 ordinary; 3 low-speed), then `footprint_count * (1 + competitor_count)`
(how many footprints the net spans times how many other selected nets contend for its pad extent),
span and net code. The role comes from the project's netclass role map, then the semantic handoff's
`signal_paths` class, then the netclass name, then the net name; a disagreement between the first
two comes back as `role_findings`. `route_order_resolution` reports the derivation and each row of
`route_order_resolution.nets` names its `role` and `tier`. `"planner"` leaves the request order.
`search.bus_groups` keeps each declared bus contiguous in any of these orders. Every negotiation
round routes in this order (a pair at its earlier net's place), and a negotiation that does not
converge keeps the higher tier first.

## Apply outcomes and the DRC gate

Apply outcomes: `status` (`previewed`, `committed`, `no_change`; refused applies are errors),
`applied` (true only when committed), `validation.checks` (`drc`, `connectivity` with status and
counts), `effects` (board and rules before/after, op counts), `remaining` (open connections of a
committed partial), and the `receipt` (`patch_receipt.v3`). Read `/detail/drc_delta` from
`detail_artifact` using `read_pcb_generation_artifact` and the workspace directory. The connectivity
evidence is the patch's connectivity artifact (`pad_checks`).

The DRC delta is measured against the board immediately before this apply
(`/detail/drc_delta/baseline_source` in the artifact). When KiCad cannot produce that reference, `baseline_source` is
`none` (`baseline_unavailable_reason` says why) and every after-apply finding counts as introduced.
`newly_introduced_violations` names type, severity and cited objects; `after_counts_by_type` and
`after_unconnected_count` cover the whole board. The gate blocks only on error-severity findings
attributable to the apply, or on an unconnected-count increase on nets the apply writes; warnings
never block, and pre-existing findings elsewhere do not. Zone-citing clearance findings against a
stale fill are deferred (`deferred_zone_violation_count`) and are not in
`blocking_newly_introduced_identity_count`.

Every routing apply (`route_pcb_workspace_negotiated`, `_net`, `_signal`, `_multilayer_signal`,
`_special`, `repair_pcb_workspace_*`, `stitch_pcb_workspace_vias`,
`fanout_pcb_workspace_plane_vias`) runs on a staged copy under that gate as a required check, and
all but the via applies also under their connectivity check. A refused apply wrote nothing; it is
an error envelope (`validation_rejected`, or `validation_unavailable` when KiCad could not judge)
naming the check in `rejection.check`, with the staged board's evidence under
`operations/<operation_id>/failure_evidence.json`. A committed apply always has a zero blocking count
and joined target pads (a declared partial: every connection it routed). A manual-copper patch
(`apply_pcb_workspace_patch` with `manual_copper_id`) is judged the same way: DRC required, and a
connectivity check that no pad pair of a justified net joined before the apply is open after it
(`pcb.connectivity.manual_copper_no_regression`); `run_drc` is ignored. Placement and raw-edit
applies (`layout_pcb_workspace`, `refine_pcb_workspace_pad_distance`, `apply_pcb_placement_patch`,
`apply_pcb_workspace_patch` without copper, outline/zone editors) are staged and journaled too but
never refused by DRC: it is advisory there (`run_drc`), reported at `/detail/drc_delta` in the detail artifact.

## Manual copper

Dry-run the justified patch first. Read `detail.checks` on the staged copper (full includes all
findings), and apply only when the items the patch touches are clear.

`apply_pcb_workspace_patch` refuses any `add_track` / `add_arc_track` / `add_via` without a
`manual_copper_id` (`manual_copper_justification_required`). The id comes from
`record_pcb_manual_copper_justification`, which writes an immutable
`pcb_manual_copper_justification.v2` beside the active board. Each citation must intersect
`region_mm` and a justified net, and their union must cover every justified net.

- `routing_plan` cites a failed/partial routing plan with an open endpoint in the region.
- `plan_unmet_targets` cites a plan and its unmet target IDs: stitching finding IDs or the
  unique `pad` aliases of fan-out rows with status `unserved`.
- `check_finding` cites a finding reproduced by its owning L1 check on this candidate.
- `review_finding` cites a finding in a staged or published review bound to this candidate hash.

Routing intents require the six-step ladder and at least one routing plan or finding.
`return_via` and `stitching_via` require a local unserved stitching target, omit the ladder
and admit only `add_via`. `list_pcb_manual_copper` returns the evidence IDs, live object geometry
and missing UUIDs. Under the id, an addition on another net or with a point outside `region_mm`
is refused (`manual_copper_outside_justification`); every addition is written locked. The patch
record in `workspace.json` carries `manual_copper: {justification_id, sha256, objects}`, the KiCad
UUIDs of the copper the apply created, which is how pcb-review finds the span on the board.

## Copper modes and locked copper

`copper_mode` on the negotiated, multi-pad and net routers:

- `"incremental"` (default) — existing same-net copper stays. The router computes the net's
  connected components from its pads, tracks and vias, routes only the missing connections, and
  removes only what `ripup_object_ids` / `ripup_nets` name. It never removes locked copper. A
  missing connection between two components that carry copper may end on any pad, track or via of
  either, routed cheapest lower bound first, and the route with the lowest `length + vias x via
  cost` wins, so an island whose track ends a few millimetres from the other island's copper closes
  there instead of re-drawing a path from a pad. Each connection's `from` / `target` name the ends
  it joined.
- `"replace"` — re-route each selected net from scratch, removing its unlocked copper first.

Replans inside the call (negotiation retries, salvage) keep the incremental, source-rooted and
routed-cost topology of the first solve.

To clear a net without re-routing it, use the patch op `remove_net_copper {net,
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

Locked copper (KiCad `(locked yes)`) survives every mode:

- manual copper is locked on creation ("Manual copper");
- lock or unlock existing copper with `{"op": "set_copper_locked", "target": {"object_id":
  "<track/via alias or id>"}, "arguments": {"locked": true}}` (`locked` defaults to true);
- rip-up tools and `remove_net_copper` (unless `include_locked:true`) leave locked targets alone.

## Pin-access reservation

The router always keeps a soft escape corridor at every unconnected pad on the board, selected net
or not, priced as a negotiable resource, and refuses a commit that would seal a foreign pad (no
remaining exit): `failure_kind: "enclosure"` with `enclosed_pad` and `enclosing_net`, all listed
under top-level `enclosures`. "Exit" follows the request's neck rule (`escape.allow_neckdown`): a
pin-field pad that only a neck can leave, such as a sense pin between two wide motor outputs, keeps
that neck's corridor and counts as open while the neck still fits. Negotiation shares congestion
history only inside one call, so large negotiated batches are preferred over many small ones.

## Thermal-spoke reservation

A pad joined to a same-net zone by thermal relief connects through spokes, `thermal_bridge_width`
wide, crossing the zone's `thermal_gap` along the pad axes (45 degrees off them for a round pad).
KiCad drops a spoke whose landing is knocked out by foreign copper or left thinner than
`min_thickness`, and DRC reports `starved_thermal` when fewer than the project's
`min_resolved_spokes` (Board Setup, default 2) survive. Pin-access reservation only protects pads of
the nets being routed.

Every router and the coarse global planner therefore model the spokes of every thermally connected
pad of a zone's net (zone `pad_connection`, pad or footprint `zone_connect` overrides, pad thermal
overrides). The best `min(viable, min_resolved_spokes)` spokes of each pad become hard obstacles
for every other net; spare spokes stay free.

- The negotiated plan reports `metrics.thermal_spoke_reservation.reserved_spoke_count`. The plan
  predicts no starved thermals; DRC after the fill is the judge.
- A connection blocked by a reserved spoke names a blocker `kind: "thermal_spoke"`,
  `violation: "thermal_spoke"` (object id `thermal_spoke:U5.3@F.Cu` gives the pad and layer).
- One pad's own connection is the workspace op `set_pad_zone_connection` (`pad`,
  `zone_connection` `solid`/`thermal`/`none`/`thru_hole_only`/`inherit`, optional thermal
  dimensions; allowed on a locked footprint). It drops the pad net's fills: `fill_zones` follows.

Limits: the model reads pad copper as its bounding box (custom pads included), ignores `.kicad_dru`
thermal overrides and zone priority beyond "a same-net solid zone wins", and does not count a
same-net track into the pour as a spoke (KiCad does), so it can reserve where KiCad would not need
it; its misses call a spoke dead that KiCad keeps (the safe direction).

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
(`local_clearance_rule_unscoped`, naming the rule): delete it and write it again. Routers and DRC
judge the same pairs; `read_pcb_design_rules` lists each rule with its `scope` under
`local_clearance_rules`. It is refused below the project minimum clearance with
`local_clearance_below_fab_floor`, and for a net the board does not carry with `net_not_found`.
It relaxes copper clearance only: routers and planners still keep Board Setup `min_hole_clearance`
between foreign copper and every drill. It is a rule decision that needs confirmation, and it
reaches the active project only through `publish_pcb_candidate_to_active(include_project_rules=true)`.

Example: 0.35 mm rails on a 0.5 mm pitch at 0.2 mm clearance need 0.55 mm; at 0.1 mm local
clearance scoped to the rail they fit. The `width_exceeds_pin_field` check prices a pin by its
nearest copper neighbour on the same footprint (paste-only apertures are ignored) with the
clearance the routing engine requires between them, this rule included where its scope covers
the pair.

## Via tiers

The standard via is the Default netclass via (the fabrication profile's `via_tiers.standard`).
The profile's pre-approved fine via is never chosen at routing time. It serves the nets the
placement gate requires (`source: gate_required`) plus the nets the user elected
(`source: user_elected`): only when the user explicitly asks for or approves fine vias on a
footprint or nets in chat, record it with `confirm_pcb_fine_via_use(board_path, reason, reference |
nets)`, `reason` being their words verbatim, and apply the `apply_operation` it returns. Never elect
on your own judgement. `assign_fine_vias` writes the union into the candidate `.kicad_dru` as the
`kicad_auto_fine_via` rule (`placement.md` "Via tiers"). Every router, the global planner, plane
fan-out and stitching drop the fine via on exactly those nets, and the special router uses it when
every selected net has it. Responses name them under `design_rules.fine_via`.

DRC does not confine the fine via to those nets: `apply_pcb_fabrication_profile` refuses a fine via
below the Board Setup diameter/drill floors, so DRC admits a fine-size via on every net; the rule
only relaxes `min_via_annular_width` on its nets (when the fine ring is below it) and sets KiCad's
interactive-router default (`opt`). The confinement is kicad-auto's routers reading the rule and the
planner refusals below. So never hand-place the fine via elsewhere, never set it as a netclass via,
and never go below it: a closed field is a user decision, not a routing knob.

With a fine tier configured, every plan tool that can drop vias refuses until the assignment is
settled: `fine_via_assignment_pending` (`fine_via_assignment` lists `pending_nets` /
`nets_to_remove`) or `fine_via_assignment_unverified` (no placement-gate verdict for the current
footprints, rules and elections, e.g. after a move or a new `confirm_pcb_fine_via_use`). Both carry a
`recovery_action` that calls `apply_pcb_workspace_patch` with `assign_fine_vias`: apply it without
asking, then plan again. Routing copper never makes the verdict stale. Rule writes do not either:
`apply_pcb_power_distribution_rules`, `add_local_clearance_rule` and `set_netclass_fields` re-run the
via-tier check under the rules they write and commit the verdict and the rule in the same
transaction (`via_tier_settlement` / an `assign_fine_vias` macro receipt with
`trigger: rules_changed`).

## Netclass rules

Routers resolve netclass width, clearance, via and differential-pair geometry from the candidate
`.kicad_pro`. Change them with the patch op `set_netclass_fields` (fields, floors and receipts:
`tool-semantics.md` "Netclass rules"), never by editing the file.
A value below its Board Setup floor refuses the patch with `netclass_below_fab_floor`; never answer
that by relaxing a floor. Any `plan_id` replay solved before the change is refused with "routing
plan was solved under different project design rules"; plan again. Existing copper keeps its width.
To move routed tracks to a new class width, put `update_track_width` ops in the same patch: the
rules are written first, so that patch's DRC already runs under them.

## Plane layers and plane fan-out

A plane exists only if the layer table says so. Declare `stackup.layers[].plane_role`
(`ground_plane`, `power_plane`, `plane` or `signal`) in the fabrication profile and apply it with
`apply_pcb_fabrication_profile` (active board, SKILL operating rule 1 exception); it retypes the
layer `power`. A layer called a reference plane only in prose but typed `signal` is an ordinary
routing layer. Without a zone the default four-layer convention applies (`In1.Cu` GND, `In2.Cu`
power; a plane layer whose zones mix nets is a generic plane, never the default); once a plane layer
carries a zone, only that zone's nets may use it. An ordinary signal explicitly routed onto a plane
layer fails closed with `PlaneLayerReservedError`.

The net classifier gives each plane-class row a `plane_mode`: `plane_connected` (the net owns a pour
on a plane-role layer) or `power_track` (a rail carried by tracks). Routing a `plane_connected` net
pad to pad is refused with `plane_net_use_fanout`.

`plan_pcb_plane_fanout` → `fanout_pcb_workspace_plane_vias(plan_id)`, beyond its tool description:

- sites are checked against foreign pads, tracks, vias, drill spacing, keepouts and the Board Setup
  edge. Foreign copper keeps the copper clearance from the via ring and Board Setup
  `min_hole_clearance` from its drill, so a thin-ring via (0.3/0.15) sits further out than the
  copper clearance alone suggests. A via site no octilinear stub reaches is not a site; when none
  fits the pad is `unserved` with `stub_*` counts in `blocked_by`;
- no via and stub may seal another net's pad: the router's enclosure check judges the planned
  groups in order. A pad whose cheaper site would seal one reports `seal_avoided` with the pads it
  kept open; a pad with no site that does not seal is `unserved` with `reason: "seals_pad"` and
  `would_seal`. Connect such a pad another way (its outer pour, or route the sealed net first);
- an ambiguous `J1.9` in `pad_aliases` errors and lists the object aliases (`J1.obj1`, ...);
- `already_served` means real copper reaches a via or the plane: each fill island counts on its
  own, so a pad on an outer-pour fragment with no via is planned, not served;
- the apply uses the routing DRC gate; stitching applies behave the same.

The stitching layer-change pass uses the L1 transition check's signal via/layer pairs, policy
radius, plane span and fill-contact test. It tries the two rings, then a nearest-first 0.1 mm
grid. The plan records existing/planned service or a reason per target. The compact response
lists unmet targets and the nearest rejected site for exhausted searches. Cite that target ID
under `plan_unmet_targets` for a manual return via.

Fix `degraded` and `unserved` pads (move a part, clear a site) rather than routing them pad to pad;
a 2–3 mm GND stub adds nH of loop inductance.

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

KiCad DRC `unconnected_items` and the apply receipt's `validation.checks.connectivity` /
connectivity-artifact `pad_checks` are authoritative. `plan.routed_connections` lists what the
planner drew, not what is connected. `check_pcb_target_pad_connectivity` walks specific surviving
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

## Explaining an obstacle

Diagnose a geometry-shaped failure with `explain_pcb_obstacle`, passing the failing plan's `net` and
any explicit `track_width_mm` / `clearance_mm`, instead of reading pad size and rotation out of the
`.kicad_pcb` and back-solving a half-width from DRC's `actual` figure.

## Congestion diagnosis

`report_pcb_congestion_region` (`routing.md` routing rule 14) returns `pcb_congestion_region.v1` with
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
resolved net codes and the width/clearance tier sources. A `primary_blockers[]` net that also holds
copper on another layer drives the rip-and-re-route repair, `placement_variable_hint: true` drives a
bounded displacement proposal, and an otherwise unactionable `sealed` verdict is itself the
placement-invariant evidence.

## Global planning

The global planner is a read-only coarse PathFinder over board cells (`coarse_grid_mm`; 0 derives a
quarter of the finest pitch among the selected pads) on the requested layers (default the two outer
layers). Cell, boundary and via-site capacities are judged by the same legality check the detailed
router uses, so every rule it obeys (netclass widths and clearances, the board-edge margin,
courtyard clearance rules, keepouts, hole clearances, the fine via of a fine-via net) shapes the
capacity. Cells close to a connection's own pads always let it through: the detailed router owns
the escape. Each net is a Euclidean MST of its pads, except a declared signal path with branches:
its trunk pads form the MST and each branch (pull-up, test point) is one connection onto the trunk's
cells, so it asks one escape of its own pad (`topology_kind: "signal_path_trunk"`, rec10's false
`demand 2 / capacity 1` at the SD pull-ups). Rounds re-route every net with the overflow
history grown, up to `max_iterations`, and keep the least overflowed round. A positive `capacity`
caps every free cell, boundary and via site. Per pad it reports the free lanes leaving it in each
direction against its tree degree (`pad_escape`, deficits in `layout_feedback.pad_escape_deficits`).
It emits no patch operations. Feeding `overflow_resource_feedback` back as `resource_feedback` is
how a multi-round repair keeps what it learned instead of pushing one problem around the board.

## Negotiated detailed routing

The negotiated planner routes the batch together (PathFinder): other batch nets' new copper is
priced, not an obstacle, and every round reroutes the nets in overused cells with the congestion
history grown, until nothing is overused or the rounds or time run out. A batch that does not
converge is made legal in order of (routing tier, fewest contested cells, unit order), keeps what
stays open as `failure_kind: "congestion"`, and reports `congestion_hotspots`. Each connection first
tries a clean octilinear shape (straight, L, Z) between its ends and falls back to an A* over the
octilinear lattice, halving the grid down to its floor before a geometry verdict.

`differential_pairs` (`net_pad_groups` `[[P pads], [N pads]]` with two pads each,
`target_spacing_mm`, `skew`, `escape_radius_mm`, `minimum_track_width_mm`) negotiate with the
batch's nets: each pair is one unit, both lanes rerouted together, its own unlocked copper
replaced. Its report is one entry of `routes`; a pair that does not route leaves both lanes in
`unrouted_connections`.

Pre-existing copper is removable only through `ripup_object_ids` (track/via ids of the selected
nets) or `ripup_nets`. Workspace apply commits removals and all new copper as one patch and then
saves connectivity evidence for every selected pad group.

## Partial commit

Set `partial_ok=true` to keep the connections that did route when the run fails. The plan's
`success` stays false. Applying it commits exactly the routed operations and their rip-up as one
patch and returns `success: true` for that transaction with `complete: false`, the open connections
in `remaining` and `detail.completion_gate`; read those rather than `success`. An incomplete plan
solved without `partial_ok`, or one that routes no connection, is refused with
`plan_not_applicable` and a `reason` (`partial_ok_required` / `nothing_routed`), and writes nothing.
The patch manifest records `unrouted_connections`, so a later session reads what is open instead of
inferring it from the copper present.

A kept spanning-tree edge fixes the **topology**, since it pins its intermediate terminals; a later
repair may rip that same-net edge to re-choose the topology at no cost. At the negotiated level the
salvage runs once, after negotiation has already failed, in the last order it reached.

## Routing-feedback displacement

Local displacement consumes routing feedback, freezes locked/anchored footprints, and searches only
inside the declared trust region. With no board outline it still checks exact footprint/courtyard/
Fab/pad-envelope collisions, footprint keepouts, and semantic relative constraints; only board
containment and edge-access are deferred. Moving a footprint requires exact-UUID removal of all
existing track/via copper on every incident net and complete caller-supplied ordinary pad groups for
those nets. The workspace tool plans the move and reroute on scratch, then commits removals, move,
and new copper as one patch with connectivity evidence; no partial move is committed.

A compiled profile's `repair_strategy` tier prices each candidate's collateral: `displacement_penalty`
against travel distance and `preserve_good_routes` against the routed length the move destroys,
reported per candidate as `ripped_copper_mm` and `repair_cost`. That price is the **third** tier of
the selection key, under routability and placement legality: it only decides between candidates
that tie on both. With no profile the tier is flat.

`plan_pcb_placement_repair_loop` replans against fresh routability feedback each round, escalates
from one footprint to the blocking cluster's joint displacement when a single move stops improving,
and stops on `routable`, `no_improvement`, `no_improving_candidate`, `cycle_detected` or the round
budget. It returns the *best* round's snapshot as final poses plus the incident-copper closure
computed on the original graph, then reroutes the incident nets (`reroute` options), so the plan
replays as one transaction. `memory` carries accumulated congestion, `abandoned_footprint_ids`
(footprints a round moved without improving; later rounds stop proposing them) and a
visited-placement set; `cycle_detected` means the loop reproduced a visited placement, so placement
is not the lever.

## Shape

Every emitted track runs at 0, 45, 90 or 135 degrees. After a search the engine shortens each run,
then cuts every remaining right angle with the largest legal 45° chamfer, then applies the style
gate: every segment octilinear, no acute corner, and (with diagonals allowed) no right angle,
counting the junctions with tracks already ending at the connection's ends. With diagonals a
shortcut may leave a right angle only where the chamfer can still cut it. A right angle the gate
still refuses is re-routed locally: a 45°-only search in a window round the corner that meets the
path (and the end junctions) at 45° at most, widening a vertex at a time (`metrics.corner_repair_count`
counts them). Only then does a failed gate fail the connection (`failure_kind: "style"`, plan
`routing_style_gate.status: "fail"`) and the apply refuse the plan (`reason:
"routing_style_gate_failed"`), unless the call set `allow_diagonal=false` (`right_angle_policy:
"allowed"`). A surviving right angle means no 45° path fits round that corner: a placement or
clearance problem to repair, or a deliberate human acceptance to record.

## Style profiles and route quality

`pcb_routing_style_registry` publishes every executable routing factor: its tier, type, default,
bounds or choices, unit, normalization, risk and the review reasons it maps to. It is the
authoritative list of what a profile may say.

A `style_profile.v1` document carries `profile_id`, `version`, a non-empty `source` and a sparse
`factors` map. `compile_pcb_style_profile` validates it and returns four separated tiers:
`local_routing_cost` (per-step A* terms), `search_action` (action-set switches),
`board_review_metric` (weights that rank complete candidates; they never enter A*) and
`repair_strategy` (bounds and prices for the placement/rip-up loop). Compilation fails closed on an
unregistered factor, an out-of-range value, a wrong type, a missing profile identity or source, and
on any attempt to set a hard constraint. Omitted factors take their registered default. The routing
engine prices by routing role (each net's role plus the project's `kicad_auto.routing_cost`), not by
a style profile: `plan_pcb_negotiated_routes` and the placement planners validate a profile they are
given, the review reads it, and the router takes only `allow_vias` and `search.allow_diagonal` from
the caller.

`evaluate_pcb_route_quality` scores routed copper into `pcb_route_quality.v1`. Every review reason
carries `maps_to`, naming the registered factors that can act on it; all items are `non_blocking`.
`per_net` attributes every board-level finding to the net that owns it, with **untruncated**
object IDs per finding kind, and adds a `confidence` with itemised `confidence_deductions` and a
`confidence_band` of `high`/`medium`/`low`: a triage heuristic, not a probability and not a
correctness verdict. The parallel-run count is a proximity proxy, not a coupling model: identified
differential pairs are exempted by default; `parallel_criterion="stackup_relative"` reports
`parallel_criterion.stackup_status` and falls back to the fixed window, saying so, on a board with
no stackup; `exempt_differential_pairs=false` shows the raw geometry.

### Declaring a pair for review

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

### The pair evaluator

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

Decide each `evaluate_pcb_acid_angles` violation, in order: (1) `routing` lever → rip one track by
alias and re-route it as a short single stub out of the pad with the branch 45°/135° off-pad; (2)
`displacement` lever → re-route from another same-net pad if the pad need not be the hub, and only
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
route each `reconnect` pad set (`plan_pcb_multi_pad_route` → `route_pcb_workspace_net`), and
reconnect any listed via end. The rip set covers re-posing F only; a neighbour moved in (2)
detaches its own tracks. Keep the result only when the scoped length and via count are not worse,
DRC and connectivity stay clean, and the wrap is gone; otherwise restore the checkpoint and record
the wrap as accepted with the reason.

## Zones

A zone is a derived mutation, not an input to ordinary global/detailed routing: it is visible to
the router only when `zones_block=true`. Zone fill uses KiCad IPC explicit-zone refill; it is never simulated by writing `filled_polygon` expressions. Do
not build default pre-fill, island, neck, thermal, or return-path optimization loops.

A routing-batch apply on a stale fill has `drc_phase="intermediate"`: only clearance or unconnected
findings that cite a copper-zone UUID are deferred until refill, while every non-zone finding
remains blocking. A `fill_zones` mutation produces `drc_phase="final"`.

For pad and via teardrops after routing, submit
`{"op":"fill_zones","arguments":{"teardrops":true}}` through `apply_pcb_workspace_patch`.
KiCad fits them to the available copper clearance even on boards without pours. The explicit switch
requires final DRC. Check `detail.zone_fill.filled_teardrop_count` for the copper actually saved.
Plain `fill_zones` retains board settings. Use `false` to turn off pad and via teardrops.

## Current unsupported boundary

- Arc tracks and analytic exact curved geometry: curves use deterministic bounded polygonization,
  and Edge.Cuts arcs are conservatively sampled with their chord-error bound added to routing
  margin. Arc connectivity is evaluated separately from straight-track connectivity.
- Special-net APIs create and post-validate evidence-bound candidates. Meanders are limited to a
  pair's skew bumps and `plan_pcb_length_tuning` (match groups measured as pcb-review measures
  them: single-ended bumps, or with `pairs` the group's pairs re-routed with coupled bumps);
  field-solver impedance proof remains outside the router.
- Blocker attribution covers obstacle geometry the router indexes; a probe it cannot attribute is
  counted, never dropped.
- `analyze_pcb_postfill` neck and return-path results are deterministic sampled/section
  estimates, not field solving, thermal simulation, or fabrication sign-off.
- Only registered factors are executable. A new cost term, action or heuristic needs a registry
  version bump with tests and benchmarks; proposing one in prose grants it no execution path.
- A style profile applies to the whole board. Per-netclass factor overrides are not implemented.
